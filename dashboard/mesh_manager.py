"""SantaWork Mesh (Req 10): Master role management, invites, topology sync, heartbeat.

State lives atomically (0600) in <santawork_home>/mesh.json. `mesh_secret` never leaves this process except to
authenticated peers. Any node may promote any other node (`set_master`); the new epoch is broadcast to all peers.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

if __package__:
    from . import mesh_config_sync
else:
    import mesh_config_sync

log = logging.getLogger("santawork.mesh")

HEARTBEAT_S = 10.0
NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
URL_RE = re.compile(r"^https?://[^\s/]+(?::\d+)?$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
INVITE_TTL_MAX = 7 * 24 * 3600


def _digests_differ(remote: Any, local: dict) -> bool:
    if not isinstance(remote, dict) or not local:
        return False
    return any(remote.get(sec) != d for sec, d in local.items())


def santawork_home() -> Path:
    return Path(os.environ.get("SANTAWORK_HOME") or (Path.home() / ".santawork"))


def local_port() -> int:
    return int(os.environ.get("SANTAWORK_PORT") or os.environ.get("SANTA_DASHBOARD_PORT") or 19898)


class MeshError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _write_json(path: Path, obj: Any) -> None:
    _atomic_write(path, json.dumps(obj, indent=2).encode("utf-8"))

def _read_dict(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text("utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}

def _sha256(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def _request(url: str, method: str = "GET", body: dict | None = None, token: str = "",
             timeout: float = 4.0) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json", "User-Agent": "SantaWorkMesh/1.0"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read() or b"{}"
            return r.status, json.loads(raw)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": f"http_{e.code}"}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return 0, {"error": f"{type(e).__name__}: {e}"}


def _check_node(node_id: Any, url: Any) -> tuple[str, str]:
    if not isinstance(node_id, str) or not NODE_RE.match(node_id):
        raise MeshError(400, "node_id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    if not isinstance(url, str) or not URL_RE.match(url):
        raise MeshError(400, "url must be http(s)://host[:port] without a path")
    return node_id, url.rstrip("/")


def _lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent for UDP connect
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"

def _preferred_ip() -> str:
    """Prefer Tailscale CGNAT IPv4 (100.64.0.0/10) so cross-machine mesh works over the tailnet, else LAN IP."""
    ts_net = ipaddress.ip_network("100.64.0.0/10")
    for cmd in (["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "ip", "-4"],
                ["C:\\Program Files\\Tailscale\\tailscale.exe", "ip", "-4"],
                ["tailscale", "ip", "-4"]):
        try:
            out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=1.5)
        except Exception:  # noqa: BLE001 - absent Tailscale is the normal case
            continue
        for line in out.splitlines():
            cand = line.strip()
            try:
                if ipaddress.ip_address(cand) in ts_net:
                    return cand
            except ValueError:
                continue
    return _lan_ip()


def _digest(secret: str, *parts: str) -> str:
    return hashlib.sha256((":".join(parts) + ":" + secret).encode()).hexdigest()


class MeshManager:
    def __init__(self, home: str | os.PathLike | None = None, central: Any = None) -> None:
        self.home = Path(home) if home is not None else santawork_home()
        self.path = self.home / "mesh.json"
        self._lock = threading.RLock()
        self._central: Any = central
        self._hb_stop = threading.Event()
        self._hb_thread: threading.Thread | None = None
        try:
            self._state: dict = json.loads(self.path.read_text("utf-8")) if self.path.exists() else {}
        except (OSError, ValueError):
            log.warning("mesh: mesh.json unreadable; starting standalone")
            self._state = {}
        if not isinstance(self._state, dict):
            self._state = {}
        existing_bus_host = _read_dict(self._bus_dir() / "client.json").get("host")
        default_id = existing_bus_host if isinstance(existing_bus_host, str) and NODE_RE.match(existing_bus_host) \
            else ("node-" + secrets.token_hex(4))
        self._state.setdefault("node_id", default_id)
        self._state.setdefault("node_name", socket.gethostname()[:63])
        self._state.setdefault("advertise_url", f"http://{_preferred_ip()}:{local_port()}")
        self._state.setdefault("enabled", True)
        for k, v in (("role", "standalone"), ("mesh_id", None), ("mesh_secret", None), ("master_node_id", None),
                     ("master_url", None), ("master_epoch", 0), ("peers", []), ("invites", [])):
            self._state.setdefault(k, v)

    # ------------------------------------------------------------------ persistence
    def attach_central(self, central: Any) -> None:
        with self._lock:
            self._central = central
            self._apply_central()

    def _save(self) -> None:
        _write_json(self.path, self._state)

    @property
    def secret(self) -> str:
        return self._state.get("mesh_secret") or ""

    def authorized(self, token: str) -> bool:
        return bool(token) and bool(self.secret) and secrets.compare_digest(token, self.secret)

    def nodes(self) -> list[dict]:
        """Every machine this dashboard can switch to (self first), for the view switcher and config sync fan-out."""
        with self._lock:
            s = self._state
            out: list[dict] = []
            seen: set[str] = set()
            self_id = str(s.get("node_id") or "")

            def add(entry: dict) -> None:
                nid = str(entry.get("node_id") or "")
                if not nid or nid in seen:
                    return
                seen.add(nid)
                is_self = nid == self_id
                out.append({
                    "node_id": nid,
                    "node_name": str(entry.get("node_name") or nid),
                    "url": entry.get("url"),
                    "role": str(entry.get("role") or "standalone"),
                    "is_self": is_self,
                    "healthy": True if is_self else entry.get("healthy"),
                    "latency_ms": 0.0 if is_self else entry.get("latency_ms"),
                    "last_seen": time.time() if is_self else entry.get("last_seen"),
                    "view_path": "/" if is_self else f"/mesh-node/{nid}/",
                })

            add({"node_id": self_id, "node_name": s.get("node_name") or self_id,
                 "url": s.get("advertise_url"), "role": s.get("role") or "standalone"})
            if s.get("role") != "standalone":
                master_id = str(s.get("master_node_id") or "")
                if s.get("role") == "peer" and master_id and master_id != self_id:
                    mp = next((p for p in (s.get("peers") or []) if isinstance(p, dict) and p.get("node_id") == master_id), {})
                    add({
                        "node_id": master_id,
                        "node_name": mp.get("node_name") or s.get("master_node_name") or master_id,
                        "url": s.get("master_url") or mp.get("url"),
                        "role": "master",
                        "healthy": s.get("master_healthy") if s.get("master_healthy") is not None else mp.get("healthy"),
                        "latency_ms": s.get("master_latency_ms") if s.get("master_latency_ms") is not None else mp.get("latency_ms"),
                        "last_seen": s.get("master_last_seen") or mp.get("last_seen"),
                    })
                for p in (s.get("peers") or []):
                    if isinstance(p, dict):
                        add({**p, "role": "master" if master_id and p.get("node_id") == master_id else (p.get("role") or "peer")})
            return out

    def resolve_peer_url(self, node_id: str) -> tuple[str | None, str | None]:
        """`(url, error)`: `"self"` for this machine, else the advertise URL of a known mesh node."""
        if not isinstance(node_id, str) or not NODE_RE.match(node_id):
            return None, "invalid mesh node id"
        with self._lock:
            s = self._state
            if node_id == s.get("node_id"):
                return "self", None
            if s.get("role") == "standalone":
                return None, "this machine is not connected to a mesh network"
            url = str(next((n.get("url") or "" for n in self.nodes() if n.get("node_id") == node_id), "")).rstrip("/")
            return (url, None) if url and URL_RE.match(url) else (None, f"unknown mesh node '{node_id}'")

    # ------------------------------------------------------------------ views
    def status(self) -> dict:
        with self._lock:
            s = self._state
            peers = []
            for p in s["peers"]:
                q = {k: p.get(k) for k in ("node_id", "node_name", "url", "role", "joined_at", "healthy",
                                           "latency_ms", "last_seen")}
                q["agent_mail"] = self._agent_mail_status(p.get("node_id"))
                peers.append(q)
            return {
                "node_id": s["node_id"], "node_name": s["node_name"], "advertise_url": s["advertise_url"],
                "enabled": s["enabled"], "role": s["role"], "mesh_id": s["mesh_id"],
                "master_node_id": s["master_node_id"], "master_node_name": s.get("master_node_name"),
                "master_url": s["master_url"],
                "master_epoch": s["master_epoch"], "peers": peers, "nodes": self.nodes(), "state_path": str(self.path),
                "master_healthy": s.get("master_healthy"), "master_latency_ms": s.get("master_latency_ms"),
                "master_last_seen": s.get("master_last_seen"),
                "is_master": s["role"] == "master",
                "central_services": "local" if s["role"] != "peer" else f"forwarded:{s['master_url']}",
                "invites": [{k: i.get(k) for k in ("id", "created_at", "expires_at", "single_use", "used_by")}
                            for i in s["invites"]],
            }

    def _agent_mail_status(self, node_id: str | None) -> str:
        try:
            import agent_bus
            cfg = agent_bus.load_client_config(self.home)
            if cfg is None:
                return "off"
            return "provisioned" if cfg.get("po_url") else "client"
        except Exception:  # noqa: BLE001 - status view must never raise
            return "unknown"

    def ping(self) -> dict:
        with self._lock:
            s = self._state
            resp = {"ok": True, "node_id": s["node_id"], "node_name": s["node_name"], "role": s["role"],
                    "mesh_id": s["mesh_id"], "master_node_id": s["master_node_id"],
                    "master_node_name": s["node_name"] if s["role"] == "master" else s.get("master_node_name"),
                    "master_url": s["master_url"], "master_epoch": s["master_epoch"],
                    "config_digests": mesh_config_sync.local_digests(home=self.home, node_id=s["node_id"])}
            if s["role"] == "master":
                keys = ("node_id", "node_name", "url", "role", "joined_at", "healthy", "latency_ms", "last_seen")
                resp["peers"] = [{"node_id": s["node_id"], "node_name": s["node_name"], "url": s["advertise_url"],
                                  "role": "master", "healthy": True, "latency_ms": 0.0, "last_seen": time.time()},
                                 *[{k: p.get(k) for k in keys} for p in s["peers"]
                                   if isinstance(p, dict) and p.get("node_id") != s["node_id"]]]
            return resp

    # ------------------------------------------------------------------ central services hook
    def _apply_central(self) -> None:
        s = self._state
        if self._central is None:
            return
        if s["role"] == "master":
            self._central.configure_mesh_routing(True, None, s["mesh_secret"])
        elif s["role"] == "peer":
            self._central.configure_mesh_routing(False, s["master_url"], s["mesh_secret"])
        else:
            self._central.configure_mesh_routing(True, None, None)

    def _bus_dir(self) -> Path:
        import agent_bus
        return agent_bus.bus_dir(self.home)

    def _reload_bus(self) -> None:
        try:
            import agent_bus
            agent_bus.reload_or_restart(self.home)
        except Exception as exc:  # noqa: BLE001 - mesh state change must not fail because of the bus
            log.warning("mesh: agent bus reload failed: %s", exc)

    def _po_url(self, url: str) -> str:
        # ponytail: the post-office extra listener sits on advertise_port+1; upgrade when po.json is user-editable.
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or "127.0.0.1"
        base_port = parsed.port or local_port()
        existing_po = _read_dict(self._bus_dir() / "po.json").get("listen")
        if isinstance(existing_po, list) and existing_po:
            ehost, _, eport = str(existing_po[0]).rpartition(":")
            if ehost == host and eport.isdigit():
                return f"http://{host}:{eport}/api/agents/po"
        return f"http://{host}:{base_port + 1}/api/agents/po"

    def _ensure_host_key(self, node_id: str, bearer: str | None = None,
                         mail_key: str | None = None) -> tuple[str, str]:
        """Register or preserve a host's bearer hash + mail_key in po-keys.json (PostOffice format)."""
        d = self._bus_dir()
        raw = _read_dict(d / "po-keys.json")
        hosts = dict(raw.get("hosts")) if isinstance(raw.get("hosts"), dict) else {}
        mail_keys = dict(raw.get("mail_keys")) if isinstance(raw.get("mail_keys"), dict) else {}
        bearer = bearer or secrets.token_urlsafe(32)
        if not mail_key or not HEX64_RE.fullmatch(mail_key):
            existing_mk = mail_keys.get(node_id)
            mail_key = existing_mk if isinstance(existing_mk, str) and HEX64_RE.fullmatch(existing_mk) else secrets.token_hex(32)
        hosts[node_id] = _sha256(bearer)
        mail_keys[node_id] = mail_key
        _write_json(d / "po-keys.json", {"hosts": hosts, "mail_keys": mail_keys})
        return bearer, mail_key

    def _provision_master_bus(self, mail_key: str | None = None) -> dict:
        """This node is the post office: po.json + po-keys.json + client.json (0700/0600, atomic, preserving history)."""
        s = self._state
        d = self._bus_dir()
        nid = s["node_id"]
        po_url = self._po_url(s["advertise_url"])
        listen_addr = urllib.parse.urlsplit(po_url).netloc
        existing_po = _read_dict(d / "po.json")
        db_path = existing_po.get("db") or str(d / "po.db")
        _write_json(d / "po.json", {"listen": [listen_addr], "db": db_path})

        existing_client = _read_dict(d / "client.json")
        existing_hosts = _read_dict(d / "po-keys.json").get("hosts")
        existing_hosts = existing_hosts if isinstance(existing_hosts, dict) else {}
        cur_key = existing_client.get("key") if existing_client.get("host") == nid else None
        if isinstance(cur_key, str) and cur_key and existing_hosts.get(nid) == _sha256(cur_key):
            cur_mk = mail_key or existing_client.get("mail_key")
            bearer, resolved_mk = self._ensure_host_key(
                nid, bearer=cur_key, mail_key=cur_mk if isinstance(cur_mk, str) else None)
        else:
            bearer, resolved_mk = self._ensure_host_key(nid, mail_key=mail_key)

        client_doc = {
            **{k: v for k, v in existing_client.items()
               if k in ("accept_requests", "dashboard_url", "projects_root", "projects_roots", "spawn_effort")},
            "enabled": True,
            "host": nid,
            "po_url": po_url,
            "key": bearer,
            "mail_key": resolved_mk,
        }
        _write_json(d / "client.json", client_doc)
        return {"po_url": po_url, "bearer": bearer, "mail_key": resolved_mk}

    def _provision_peer_bus(self, ab: dict) -> None:
        d = self._bus_dir()
        existing_client = _read_dict(d / "client.json")
        po_url = str(ab.get("po_url") or existing_client.get("po_url") or "").rstrip("/")
        bearer = str(ab.get("bearer") or existing_client.get("key") or "")
        mail_key = str(ab.get("mail_key") or existing_client.get("mail_key") or "")
        client_doc = {
            **{k: v for k, v in existing_client.items()
               if k in ("accept_requests", "dashboard_url", "projects_root", "projects_roots", "spawn_effort")},
            "enabled": True,
            "host": self._state["node_id"],
            "po_url": po_url,
            "key": bearer,
        }
        if mail_key:
            client_doc["mail_key"] = mail_key
        _write_json(d / "client.json", client_doc)
        # A peer must not run a competing local PO listener if it was previously Master.
        try:
            (d / "po.json").unlink(missing_ok=True)
        except OSError:
            pass

    def _issue_peer_bus_credentials(self, peer_node_id: str) -> dict:
        po_url = self._po_url(self._state["advertise_url"])
        bearer, mail_key = self._ensure_host_key(peer_node_id)
        return {"po_url": po_url, "bearer": bearer, "mail_key": mail_key}

    # ------------------------------------------------------------------ actions
    def init_master(self, node_id: str | None = None, node_name: str | None = None,
                    advertise_url: str | None = None) -> dict:
        with self._lock:
            s = self._state
            if node_id or advertise_url:
                nid, url = _check_node(node_id or s["node_id"], advertise_url or s["advertise_url"])
                s["node_id"], s["advertise_url"] = nid, url
            if node_name:
                if not isinstance(node_name, str) or not node_name.strip() or len(node_name) > 63:
                    raise MeshError(400, "node_name must be 1-63 chars")
                s["node_name"] = node_name.strip()
            s.update(role="master", mesh_id="mesh-" + secrets.token_hex(8), mesh_secret=secrets.token_hex(32),
                     master_node_id=s["node_id"], master_url=s["advertise_url"], master_epoch=1, peers=[],
                     invites=[])
            self._save()
            self._provision_master_bus()
            self._apply_central()
            self._reload_bus()
            return self.status()

    def create_invite(self, ttl_seconds: int = 3600, single_use: bool = True) -> dict:
        with self._lock:
            s = self._state
            if s["role"] != "master":
                raise MeshError(409, "only the master creates invites")
            try:
                ttl = int(ttl_seconds)
            except (TypeError, ValueError):
                raise MeshError(400, "ttl_seconds must be an integer")
            if not 60 <= ttl <= INVITE_TTL_MAX:
                raise MeshError(400, f"ttl_seconds must be within 60..{INVITE_TTL_MAX}")
            inv = {"id": "inv-" + secrets.token_hex(4), "token": secrets.token_urlsafe(24), "created_at": time.time(),
                   "expires_at": time.time() + ttl, "single_use": bool(single_use), "used_by": None}
            s["invites"].append(inv)
            self._save()
            return {**{k: v for k, v in inv.items() if k != "token"}, "invite_token": inv["token"],
                    "master_url": s["master_url"], "mesh_id": s["mesh_id"]}

    def join_mesh(self, master_url: str, invite_token: str, node_id: str, node_name: str,
                  advertise_url: str) -> dict:
        if not isinstance(master_url, str) or not URL_RE.match(master_url.rstrip("/")):
            raise MeshError(400, "master_url must be http(s)://host[:port]")
        nid, url = _check_node(node_id, advertise_url)
        if not isinstance(invite_token, str) or not invite_token or not isinstance(node_name, str) or not node_name.strip():
            raise MeshError(400, "invite_token and node_name are required")
        master_url = master_url.rstrip("/")
        status, res = _request(master_url + "/api/mesh/accept-join", "POST",
                               {"invite_token": invite_token, "node_id": nid, "node_name": node_name.strip()[:63],
                                "advertise_url": url}, timeout=8.0)
        if status != 200:
            raise MeshError(502 if status == 0 else status, res.get("error") or res.get("message") or f"join failed ({status})")
        with self._lock:
            s = self._state
            s.update(node_id=nid, node_name=node_name.strip()[:63], advertise_url=url, role="peer",
                     mesh_id=res["mesh_id"], mesh_secret=res["mesh_secret"], master_node_id=res["master_node_id"],
                     master_url=res["master_url"], master_node_name=res.get("master_node_name"),
                     master_epoch=int(res.get("master_epoch") or 0), invites=[],
                     peers=res.get("peers") or [])
            self._save()
            self._provision_peer_bus(res.get("agent_bus") or {})
            self._apply_central()
            self._reload_bus()
            mesh_config_sync.trigger_sync_async(home=self.home, manager=self)
            return self.status()

    def accept_join(self, body: dict) -> dict:
        """Unauthenticated caller holding a valid invite. Trust boundary: every field is validated."""
        if not isinstance(body, dict):
            raise MeshError(400, "body must be a json object")
        nid, url = _check_node(body.get("node_id"), body.get("advertise_url"))
        name = body.get("node_name")
        if not isinstance(name, str) or not name.strip():
            raise MeshError(400, "node_name is required")
        token = body.get("invite_token")
        with self._lock:
            s = self._state
            if s["role"] != "master":
                raise MeshError(409, "this node is not the master")
            inv = next((i for i in s["invites"] if isinstance(token, str) and secrets.compare_digest(i["token"], token)), None)
            now = time.time()
            if inv is None or inv["expires_at"] < now or (inv["single_use"] and inv["used_by"]):
                raise MeshError(403, "invite_invalid")
            if nid == s["node_id"] or nid == s["master_node_id"]:
                raise MeshError(409, "node_id_conflict")
            peer = {"node_id": nid, "node_name": name.strip()[:63], "url": url, "role": "peer", "joined_at": now,
                    "healthy": None, "latency_ms": None, "last_seen": None}
            s["peers"] = [p for p in s["peers"] if p.get("node_id") != nid] + [peer]
            if inv["single_use"]:
                inv["used_by"] = nid
            self._save()
            return {"mesh_id": s["mesh_id"], "mesh_secret": s["mesh_secret"], "master_node_id": s["master_node_id"],
                    "master_node_name": s["node_name"], "master_url": s["master_url"],
                    "master_epoch": s["master_epoch"], "peers": [p for p in s["peers"] if p.get("node_id") != nid],
                    "agent_bus": self._issue_peer_bus_credentials(nid)}

    # ------------------------------------------------------------------ master switch
    def set_master(self, target_node_id: str, force: bool = False) -> dict:
        if not isinstance(target_node_id, str) or not NODE_RE.match(target_node_id):
            raise MeshError(400, "invalid target_node_id")
        with self._lock:
            s = self._state
            if s["role"] == "master":
                return self._promote(target_node_id)
            if s["role"] != "peer":
                raise MeshError(409, "standalone: init a master first")
            status, res = _request(s["master_url"] + "/api/mesh/set-master", "POST",
                                   {"target_node_id": target_node_id, "force": bool(force)}, token=self.secret)
            if status == 200:
                return res
            if force and target_node_id == s["node_id"]:
                return self._takeover()  # master unreachable: take over locally with epoch+1
            raise MeshError(502 if status == 0 else status, res.get("error") or res.get("message") or "master unreachable")

    def _takeover(self) -> dict:
        s = self._state
        peers = [{**p, "role": "peer"} for p in s["peers"]
                 if p.get("node_id") not in (s["node_id"], s["master_node_id"])]  # old master is re-added below
        old = {"node_id": s["master_node_id"], "node_name": s["master_node_id"], "url": s["master_url"], "role": "peer",
               "joined_at": time.time(), "healthy": None, "latency_ms": None, "last_seen": None}
        if old["node_id"] and old["url"]:
            peers.append(old)
        s.update(role="master", master_node_id=s["node_id"], master_url=s["advertise_url"],
                 master_epoch=int(s["master_epoch"]) + 1, peers=peers)
        self._save()
        self._provision_master_bus()
        self._apply_central()
        self._reload_bus()
        return self._broadcast()

    def _promote(self, target_node_id: str) -> dict:
        """On the master: hand the role to a peer (or keep it when targeting ourselves)."""
        s = self._state
        if target_node_id == s["node_id"]:
            return {"ok": True, "already_master": True, **self.status()}
        target = next((p for p in s["peers"] if p.get("node_id") == target_node_id), None)
        if target is None:
            raise MeshError(404, "unknown peer")
        new_master = dict(target, role="master")
        peers = [p for p in s["peers"] if p.get("node_id") != target_node_id]
        s.update(role="peer", master_node_id=target_node_id, master_url=target["url"],
                 master_epoch=int(s["master_epoch"]) + 1, peers=peers)
        self._save()
        # Tell the new master first (it adopts the topology and becomes master), then everybody else.
        payload = self._sync_payload()
        payload["peers"] = [*peers, {"node_id": s["node_id"], "node_name": s["node_name"], "url": s["advertise_url"],
                                      "role": "peer", "joined_at": time.time(), "healthy": None,
                                      "latency_ms": None, "last_seen": None}]
        st, sync_res = _request(target["url"] + "/api/mesh/topology-sync", "POST", payload, token=self.secret)
        if st != 200:
            # roll back
            s.update(role="master", master_node_id=s["node_id"], master_url=s["advertise_url"],
                     master_epoch=int(s["master_epoch"]) - 1, peers=peers + [target])
            self._save()
            raise MeshError(502 if st == 0 else st, "target did not accept the master role")
        s["peers"].append({"node_id": new_master["node_id"], "node_name": new_master["node_name"],
                           "url": new_master["url"], "role": "master", "joined_at": time.time(), "healthy": None,
                           "latency_ms": None, "last_seen": None})
        self._save()
        peer_creds = (sync_res.get("peer_bus") or {}).get(s["node_id"]) if isinstance(sync_res, dict) else None
        self._provision_peer_bus(peer_creds or {"po_url": self._po_url(new_master["url"])})
        self._apply_central()
        self._reload_bus()
        if isinstance(sync_res, dict) and isinstance(sync_res.get("peer_bus"), dict):
            payload["peer_bus"] = sync_res["peer_bus"]
        self._broadcast_to([p for p in peers], payload)
        return {"ok": True, "master_node_id": target_node_id, "master_epoch": s["master_epoch"]}

    def _sync_payload(self, peer_bus: dict | None = None) -> dict:
        s = self._state
        master_url = s["master_url"] if s["role"] == "peer" else s["advertise_url"]
        if peer_bus is None and s["role"] == "master":
            peer_bus = {p["node_id"]: self._issue_peer_bus_credentials(p["node_id"])
                        for p in s["peers"] if isinstance(p, dict) and p.get("node_id")}
        out = {"mesh_id": s["mesh_id"], "mesh_secret": s["mesh_secret"], "master_node_id": s["master_node_id"],
               "master_url": master_url, "master_epoch": s["master_epoch"],
               "peers": [dict(p, role="master" if p.get("node_id") == s["master_node_id"] else "peer")
                         for p in s["peers"]]}
        if peer_bus:
            out["peer_bus"] = peer_bus
        return out

    def topology_sync(self, body: dict) -> dict:
        """Bearer-authenticated (checked by svc_mesh). Adopted when incoming epoch >= local epoch."""
        if not isinstance(body, dict):
            raise MeshError(400, "body must be a json object")
        with self._lock:
            s = self._state
            try:
                epoch = int(body.get("master_epoch"))
                mid, secret = body.get("mesh_id"), body.get("mesh_secret")
                murl = body.get("master_url")
                if s["role"] != "standalone" and mid != s["mesh_id"]:
                    raise MeshError(409, "mesh_id_mismatch")
                if not isinstance(secret, str) or not secret or not isinstance(murl, str) or not URL_RE.match(murl):
                    raise ValueError
                peers = []
                for p in body.get("peers") or []:
                    pid, url = _check_node(p.get("node_id"), p.get("url"))
                    peers.append({**p, "node_id": pid, "url": url})
            except (ValueError, TypeError, AttributeError):
                raise MeshError(400, "malformed topology")
            if epoch < int(s["master_epoch"]):
                return {"ok": True, "stale": True, "master_epoch": s["master_epoch"]}
            mnode = body.get("master_node_id")
            s.update(mesh_id=mid, mesh_secret=secret, master_node_id=mnode, master_url=murl.rstrip("/"),
                     master_epoch=epoch, peers=[p for p in peers if p.get("node_id") != s["node_id"]])
            issued: dict[str, dict] = {}
            if mnode == s["node_id"]:
                s["role"] = "master"
                s["master_url"] = s["advertise_url"]
                self._provision_master_bus()
                self._apply_central()
                for p in s["peers"]:
                    if p.get("node_id"):
                        issued[p["node_id"]] = self._issue_peer_bus_credentials(p["node_id"])
                self._reload_bus()
            else:
                s["role"] = "peer"
                peer_ab = (body.get("peer_bus") or {}).get(s["node_id"]) if isinstance(body.get("peer_bus"), dict) else None
                self._provision_peer_bus(peer_ab or body.get("agent_bus") or {"po_url": self._po_url(s["master_url"])})
                self._apply_central()
                self._reload_bus()
            self._save()
            return {"ok": True, "role": s["role"], "master_epoch": s["master_epoch"],
                    **({"peer_bus": issued} if issued else {})}

    def _broadcast(self, peer_bus: dict | None = None) -> dict:
        payload = self._sync_payload(peer_bus)
        self._broadcast_to(list(self._state["peers"]), payload)
        return {"ok": True, "master_node_id": self._state["master_node_id"], "master_epoch": self._state["master_epoch"]}

    def _broadcast_to(self, peers: list, payload: dict) -> None:
        for p in peers:
            url = p.get("url")
            if not url:
                continue
            st, _ = _request(url + "/api/mesh/topology-sync", "POST", payload, token=payload["mesh_secret"])
            if st != 200:
                log.warning("mesh: topology sync to %s failed (%s)", p.get("node_id"), st)

    def leave_mesh(self) -> dict:
        with self._lock:
            s = self._state
            s.update(role="standalone", mesh_id=None, mesh_secret=None, master_node_id=None, master_url=None,
                     master_epoch=0, peers=[], invites=[])
            self._save()
            self._apply_central()
            self._reload_bus()
            return self.status()

    # ------------------------------------------------------------------ heartbeat
    def start_background(self, central_manager: Any = None, interval: float = HEARTBEAT_S) -> None:
        if central_manager is not None:
            self._central = central_manager
            self._apply_central()
        if self._hb_thread and self._hb_thread.is_alive():
            return
        self._hb_stop.clear()
        self._hb_thread = threading.Thread(target=self._heartbeat_loop, args=(interval,), name="mesh-heartbeat", daemon=True)
        self._hb_thread.start()

    def stop_background(self) -> None:
        self._hb_stop.set()
        t, self._hb_thread = self._hb_thread, None
        if t and t.is_alive():
            t.join(timeout=5)

    def _heartbeat_loop(self, interval: float) -> None:
        while not self._hb_stop.wait(interval):
            try:
                self.heartbeat_once()
            except Exception as exc:  # noqa: BLE001 - background loop must survive
                log.warning("mesh: heartbeat error: %s", exc)

    def heartbeat_once(self) -> dict:
        with self._lock:
            s = self._state
            role = s["role"]
            if role == "master":
                peers = [(p["node_id"], p["url"]) for p in s["peers"] if p.get("node_id") and p.get("url")]
            elif role == "peer" and s["master_url"]:
                peers = []
            else:
                return {"ok": False, "reason": "not_a_peer"}
            url, token, nid = s["master_url"], self.secret, s["node_id"]
        if role == "master":
            # Master side: probe every peer and compare config digests (pull safety net for missed pushes).
            need_sync = False
            for pid, purl in peers:
                t0 = time.monotonic()
                st, res = _request(purl + "/api/mesh/ping", "GET", token=token, timeout=3.0)
                lat = round((time.monotonic() - t0) * 1000, 1)
                self.touch_peer(pid, st == 200 and res.get("node_id") == pid, lat if st == 200 else None)
                if st == 200 and res.get("node_id") == pid and _digests_differ(
                        res.get("config_digests"), mesh_config_sync.local_digests(home=self.home)):
                    need_sync = True
            if need_sync:
                mesh_config_sync.sync_with_mesh_now(home=self.home, manager=self)
            return {"ok": True, "probed": len(peers)}
        t0 = time.monotonic()
        st, res = _request(url + "/api/mesh/ping?node_id=" + nid, "GET", token=token, timeout=3.0)
        latency = round((time.monotonic() - t0) * 1000, 1)
        with self._lock:
            s = self._state
            if st == 200 and res.get("node_id") == s["master_node_id"]:
                now = time.time()
                s["master_healthy"], s["master_latency_ms"], s["master_last_seen"] = True, latency, now
                mname = res.get("master_node_name") or res.get("node_name")
                if isinstance(mname, str) and mname.strip():
                    s["master_node_name"] = mname.strip()[:63]
                # Adopt the master's peer list so this node can switch views to machines it never talked to.
                synced = [{"node_id": pid, "node_name": str(p.get("node_name") or pid)[:63], "url": purl.rstrip("/"),
                           "role": "master" if pid == s["master_node_id"] else "peer", "joined_at": p.get("joined_at"),
                           "healthy": True if pid == s["master_node_id"] else p.get("healthy"),
                           "latency_ms": latency if pid == s["master_node_id"] else p.get("latency_ms"),
                           "last_seen": now if pid == s["master_node_id"] else p.get("last_seen")}
                          for p in (res.get("peers") if isinstance(res.get("peers"), list) else [])
                          if isinstance(p, dict) and isinstance(pid := p.get("node_id"), str) and NODE_RE.match(pid)
                          and pid != s["node_id"] and isinstance(purl := p.get("url"), str) and URL_RE.match(purl.rstrip("/"))]
                if synced:
                    s["peers"] = synced
            else:
                s["master_healthy"], s["master_latency_ms"] = False, None
        if st == 200 and _digests_differ(res.get("config_digests"), mesh_config_sync.local_digests(home=self.home)):
            mesh_config_sync.sync_with_mesh_now(home=self.home, manager=self)
        return {"ok": st == 200, "latency_ms": latency}

    def touch_peer(self, node_id: str, healthy: bool, latency_ms: float | None) -> None:
        """Master side: record a peer's ping."""
        with self._lock:
            for p in self._state["peers"]:
                if p.get("node_id") == node_id:
                    p.update(healthy=healthy, latency_ms=latency_ms, last_seen=time.time() if healthy else p.get("last_seen"))
            self._save()


def start_background(central_manager: Any = None, interval: float = HEARTBEAT_S) -> MeshManager:
    """Module-level boot hook invoked by server.run_server()."""
    import svc_mesh
    mgr = svc_mesh.get_manager()
    mgr.start_background(central_manager=central_manager, interval=interval)
    return mgr
