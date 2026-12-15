"""Agent mail client runtime: config, durable outbox + flusher, cached reads, session directory, PO listeners.

Binding contracts: plans/agent-bus-contract{,-spawn,-live,-coalesce}.md. The post office store itself is
agent_bus_store.PostOffice; a host's agents reach it only over HTTP with the host key (master included: its client
talks to its own loopback dashboard), never by opening po.db.

Pieces
- `load_client_config(home)`: ~/.santawork/agent-bus/client.json; None (bus OFF) when missing, malformed or
  `enabled` is not true. `start()` also honours env SANTA_BUS=0.
- `Client`: HTTP transport (`request`), cached reads (`read` / `read_full`: 3 s timeout, last good answer with
  `stale: true` when the PO is unreachable) and the durable outbox (`enqueue` / `write` / `flush_once`) in
  ~/.santawork/agent-bus/outbox.db. Every write is queued first and delivered FIFO. A pending (not in-flight)
  `status`-class letter, peer event, receipt or directory batch with the same key is collapsed into the queued
  row (latest body wins, the row keeps its id and queue position). 2xx and 4xx other than 401/408/425/429 are
  final: the answer is stored under the row id and the row leaves the queue, so a refused write never blocks it.
  Transport errors, 5xx and those 4xx keep the row and back off exponentially to 60 s.
- `Directory`: every 5 s builds registry rows from the events DB (own long-lived read-only connection,
  incremental by event id), the pipeline snapshots and the in-process chat registry; only rows whose content
  changed are queued. Each cycle starts with a cheap change check (events DB `PRAGMA data_version` + max id and
  counts, per-snapshot mtime/size/runner alive, chat registry mtime + busy set): when nothing moved the cycle
  does no row building, hashing or JSON at all. A row is rebuilt only when its cheap fingerprint (the row
  builder's own inputs) moved, and hashed only when the rebuilt content differs; a periodic full resync
  (DIRECTORY_RESYNC) and a next-status-flip deadline keep the running -> idle -> done timings unchanged.
- `Runtime`: one per dashboard process: client + flusher thread + directory thread + optional PO (only with
  po.json) + one extra listener thread per `listen` address (serves ONLY /api/agents/po/*; bind failure =
  warning + status flag + retry every 60 s) + the mail watcher (lazy `agent_watcher.Watcher(client, chat,
  events_db, pipelines_dir)`, then `.start()`).

Locks: `Client._lock` guards only in-memory state and the single-drainer flag; it is never held during HTTP or
SQLite I/O. Nothing here shares a lock with the existing dashboard handlers.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import http.server
import json
import logging
import os
import re
import socketserver
import subprocess
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:  # sibling modules (agent_bus_store, agent_watcher) whether imported or loaded by path
    sys.path.insert(0, _HERE)

import agent_bus_store  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from chat_registry import registry_owners, validate_registry
from boss_policy import load_prompts, project_roots, resolve_boss_context

_MAIL_ERRORS = load_prompts()["mailErrors"]

log = logging.getLogger("santaclaude.agent_bus")

READ_TIMEOUT = 3.0
WRITE_TIMEOUT = 10.0
BACKOFF_MAX = 60.0
DIRECTORY_INTERVAL = 5.0
DIRECTORY_RESYNC = 60.0  # periodic full source refresh + row pass (safety net behind the change check)
HOOK_RUNNING_S = 120.0   # age at which a hook session leaves `running`
HOOK_IDLE_S = 1800.0     # age at which an idle hook session counts as `done`
LISTENER_RETRY = 60.0
MAX_PO_BODY = 4 * 1024 * 1024
UPSERT_CHUNK = 200

HOST_RE = agent_bus_store.HOST_RE
SID_RE = agent_bus_store.SID_RE
ID_RE = agent_bus_store.ID_RE
STATUS_KINDS = agent_bus_store.STATUS_CLASS
WRITE_SUBS = frozenset({"messages", "sessions/upsert", "read", "receipts", "spawn-claim", "watch", "unwatch",
                        "events", "thread/continue", "thread/close", "thread/reopen"})
CLAIM_REPORT_RE = re.compile(r"^spawn-claim/[A-Za-z0-9._:-]{1,128}/(opened|failed|resolve-opening)$")
RETRYABLE_4XX = frozenset({401, 408, 425, 429})
PO_ALIASES = {"threads/continue": "thread/continue", "threads/close": "thread/close",
              "threads/reopen": "thread/reopen"}
TUNNEL_HOSTS: frozenset = frozenset()  # remote access is governed by ~/.santawork/server-auth.json


def bus_dir(home: str | os.PathLike) -> Path:
    """$SANTAWORK_HOME/agent-bus or ~/.santawork/agent-bus. Never falls back to any other product's dir."""
    return (Path(os.environ.get("SANTAWORK_HOME") or (Path(home) / ".santawork"))) / "agent-bus"


def _expand(p: str, home: Path) -> Path:
    if p == "~":
        return home
    if p.startswith("~/"):
        return home / p[2:]
    return Path(p)


def _read_json_file(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        log.warning("agent bus: %s unreadable (%s)", path.name, type(exc).__name__)
        return None
    return data if isinstance(data, dict) else None


def load_client_config(home: str | os.PathLike) -> Optional[dict]:
    """Validated client.json, or None when the bus is OFF (missing / disabled / malformed)."""
    home = Path(home)
    raw = _read_json_file(bus_dir(home) / "client.json")
    if raw is None or raw.get("enabled") is not True:
        return None
    host, po_url, key = raw.get("host"), raw.get("po_url"), raw.get("key")
    if not isinstance(host, str) or not HOST_RE.match(host):
        log.warning("agent bus: client.json host is invalid; bus stays off")
        return None
    if not isinstance(po_url, str) or not re.match(r"^https?://[^\s/]+", po_url):
        log.warning("agent bus: client.json po_url is invalid; bus stays off")
        return None
    if not isinstance(key, str) or not key.strip():
        log.warning("agent bus: client.json has no key; bus stays off")
        return None
    roots = [os.path.realpath(home / "projects")]
    configured = {k: raw[k] for k in ("projects_root", "projects_roots", "projects") if k in raw}
    if configured and configured != {"projects_root": "~/projects"}:
        try:
            roots = project_roots(home, configured)
        except (OSError, ValueError, subprocess.SubprocessError):
            roots = []
        if not roots:
            log.warning("agent bus: cannot resolve configured project roots; bus stays off")
            return None
    dash = raw.get("dashboard_url")
    return {"host": host, "po_url": po_url.rstrip("/"), "key": key.strip(),
            "mail_key": raw.get("mail_key"),
            "dashboard_url": dash if isinstance(dash, str) and re.match(r"^https?://", dash) else None,
            "accept_requests": raw.get("accept_requests", True) is not False,
            "cross_host_autoland": raw.get("cross_host_autoland", True) is True,
            "projects_root": roots[0], "projects_roots": roots,
            "spawn_models": raw.get("spawn_models"), "spawn_effort": raw.get("spawn_effort", "medium")}


def load_po_config(home: str | os.PathLike) -> Optional[dict]:
    """po.json -> {"listen": [...], "db": path, "limits": {...}|None}, or None (this host is not the post office)."""
    home = Path(home)
    raw = _read_json_file(bus_dir(home) / "po.json")
    if raw is None:
        return None
    listen = raw.get("listen") or []
    if isinstance(listen, str):
        listen = [listen]
    if not isinstance(listen, list):
        log.warning("agent bus: po.json listen must be a list; no extra listener")
        listen = []
    db = raw.get("db")
    limits = raw.get("limits") if isinstance(raw.get("limits"), dict) else None
    return {"listen": [a for a in listen if isinstance(a, str)],
            "db": str(_expand(db, home)) if isinstance(db, str) and db else str(bus_dir(home) / "po.db"),
            "limits": limits}


def flat_query(q: Any) -> dict:
    """parse_qs dict (lists) or a plain dict -> single-scalar dict."""
    out: dict[str, Any] = {}
    for k, v in (q or {}).items():
        if isinstance(v, (list, tuple)):
            v = v[0] if v else None
        if v is not None:
            out[str(k)] = v
    return out


def header(headers: Any, name: str) -> Optional[str]:
    """Case-insensitive header lookup on an http.client.HTTPMessage or a plain dict."""
    if headers is None:
        return None
    v = headers.get(name) if hasattr(headers, "get") else None
    if v is None and isinstance(headers, Mapping):
        low = name.lower()
        for k, val in headers.items():
            if str(k).lower() == low:
                return val
    return v


def origin_ok(origin: Optional[str], host: Optional[str], extra: bool = False) -> bool:
    """No Origin = non-browser client. Otherwise server.py's rule (loopback or a tunnel host, netloc == Host);
    on the extra PO listener only an origin whose netloc equals the Host header (nothing serves pages there)."""
    if not origin:
        return True
    p = urllib.parse.urlparse(origin)
    if not host or p.netloc != host:
        return False
    if extra:
        return p.scheme in ("http", "https")
    if p.scheme == "https" and p.hostname in TUNNEL_HOSTS:
        return True
    return p.hostname in ("127.0.0.1", "localhost")


# ---------------------------------------------------------------- client: transport, outbox, cache
class Client:
    """One host's bus client. Thread-safe; one SQLite connection per thread."""

    def __init__(self, config: dict, root: str | os.PathLike, *, clock: Callable[[], float] = time.time,
                 read_timeout: float = READ_TIMEOUT, write_timeout: float = WRITE_TIMEOUT) -> None:
        self._key = config["key"]
        key = config.get("mail_key")
        self._mail_key = key if (isinstance(key, str) and agent_bus_store.HEX64_RE.fullmatch(key)
                                 and key not in (self._key, hashlib.sha256(self._key.encode()).hexdigest())) else None
        self.config = {k: v for k, v in config.items() if k not in ("key", "mail_key")}  # the key never sits where it can be dumped
        self.host: str = config["host"]
        self.po_url: str = config["po_url"].rstrip("/")
        self.po_host = urllib.parse.urlparse(self.po_url).netloc
        self.root = Path(root)
        self.db_path = self.root / "outbox.db"
        self._rotation = self.root / "pending_rotation.json"
        self.clock = clock
        self.read_timeout, self.write_timeout = read_timeout, write_timeout
        self.backoff_base, self.backoff_max = 1.0, BACKOFF_MAX
        self.wake = threading.Event()  # new outbox row
        self.kick = threading.Event()  # someone reached the PO: end a backoff early
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._draining = False
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via an env proxy
        self._state: dict[str, Any] = {"po_reachable": None, "last_flush_error": None, "last_flush_at": None,
                                       "last_refused": None, "backoff_s": 0.0, "delivered_total": 0,
                                       "refused_total": 0, "purged_total": 0}
        self._purged_warned: set[str] = set()  # threads whose `409 purged` refusal was already logged once
        self._last_prune = 0.0
        self._init_db()
        self.sync_key_gen()

    # ------------------------------------------------------------ storage
    def _init_db(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.db_path.exists():
            os.close(os.open(str(self.db_path), os.O_CREAT | os.O_WRONLY, 0o600))
        self._conn().execute("PRAGMA journal_mode=WAL")
        with self._tx() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS outbox (seq INTEGER PRIMARY KEY AUTOINCREMENT,
                uuid TEXT NOT NULL UNIQUE, sub TEXT NOT NULL, body TEXT NOT NULL, ckey TEXT,
                created_at REAL NOT NULL, updated_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                inflight INTEGER NOT NULL DEFAULT 0, last_error TEXT)""")
            c.execute("CREATE INDEX IF NOT EXISTS outbox_ckey ON outbox(ckey) WHERE ckey IS NOT NULL")
            c.execute("DROP TABLE IF EXISTS outbox_alias")
            c.execute("""CREATE TABLE IF NOT EXISTS results (uuid TEXT PRIMARY KEY, sub TEXT NOT NULL,
                code INTEGER NOT NULL, body TEXT NOT NULL, done_at REAL NOT NULL)""")
            c.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, body TEXT NOT NULL, at REAL NOT NULL)")
            c.execute("""CREATE TABLE IF NOT EXISTS directory (address TEXT PRIMARY KEY, sig TEXT NOT NULL,
                origin TEXT, first_seen REAL, ended INTEGER NOT NULL DEFAULT 0, at REAL NOT NULL)""")
            c.execute("PRAGMA user_version=1")
            # a crash mid-send left a row in flight: every write route is idempotent on the PO, resend it
            c.execute("UPDATE outbox SET inflight=0 WHERE inflight=1")

    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(str(self.db_path), timeout=10, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA busy_timeout=10000")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = c
            with self._conns_lock:
                self._conns.append(c)
        return c

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        c = self._conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")

    def close_thread(self) -> None:
        """Release a request thread's handle without closing the background threads' connections."""
        c = getattr(self._local, "conn", None)
        if c is not None:
            self._local.conn = None
            with self._conns_lock:
                if c in self._conns:
                    self._conns.remove(c)
            c.close()

    def close(self) -> None:
        with self._conns_lock:
            conns, self._conns = self._conns, []
        for c in conns:
            try:
                c.close()
            except sqlite3.Error as exc:
                log.warning("agent bus: outbox close failed: %s", exc)
        self._local = threading.local()

    def current_project_roots(self) -> set[Path]:
        config = load_client_config(self.root.parent.parent)
        if (not config or config["host"] != self.host or config["po_url"] != self.po_url
                or set(config["projects_roots"]) != set(self.config.get("projects_roots", ()))):
            return set()
        return set(map(Path, config["projects_roots"]))

    def project_dir(self, name: Any) -> Optional[Path]:
        if not isinstance(name, str) or not name or "/" in name or "\\" in name or "\x00" in name \
                or name.startswith("."):
            return None
        roots = self.current_project_roots()
        if not roots:
            return None
        matches = set()
        for root in roots:
            try:
                with os.scandir(root) as entries:
                    for entry in entries:
                        if entry.name.lower() != name.lower():
                            continue
                        real = Path(os.path.realpath(entry.path))
                        if real.parent == root and real not in roots and entry.is_dir(follow_symlinks=False):
                            matches.add(real)
            except OSError:
                continue
        exact = {p for p in matches if p.name == name}
        choices = exact or matches
        if len(choices) == 1:
            return next(iter(choices))
        if not choices and name.lower() in ("host", "_host", "system"):
            host_dir = self.root.parent / "chat" / "no-project"
            try:
                host_dir.mkdir(parents=True, exist_ok=True)
                return Path(os.path.realpath(host_dir))
            except OSError:
                return None
        return None

    def project_work_dir(self, project: Path) -> Path:
        host_dir = Path(os.path.realpath(self.root.parent / "chat" / "no-project"))
        if Path(os.path.realpath(project)) == host_dir:
            return host_dir
        env = {**os.environ, "HOME": str(self.root.parent.parent)}
        env.pop("SANTA_SWARM", None)
        env.pop("SANTA_NO_PROJECT", None)
        context = resolve_boss_context(cwd=project, env=env, channel="dashboard")
        if (context["mode"] != "project" or context["project"] != project.name
                or context["physicalProject"] != str(project) or context["cwd"] != str(project)):
            raise ValueError("project_binding_changed")
        return Path(context["workDir"])

    def project_binding(self, project: Path) -> Optional[list[str]]:
        try:
            return [str(project), str(self.project_work_dir(project))]
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def mail_key_gen(self) -> str:
        if not self._mail_key:
            return ""
        return hashlib.sha256(f"mail-key-gen:{self.host}:{self._mail_key}".encode()).hexdigest()[:32]

    def sync_key_gen(self) -> None:
        """Keep deliver/.key_gen aligned with the current mail key and clear stale .reply files on key change."""
        gen = self.mail_key_gen()
        if not gen:
            return
        deliver = self.root / "deliver"
        if not deliver.is_dir():
            return
        gen_path = deliver / ".key_gen"
        prior = None
        try:
            prior = json.loads(gen_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prior = None
        if prior == gen:
            return
        tmp = deliver / f"..key_gen.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(gen, f)
                    f.flush()
                    os.fsync(f.fileno())
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
            os.replace(tmp, gen_path)
            os.chmod(gen_path, 0o600)
        except OSError:
            tmp.unlink(missing_ok=True)
        sessions = self.root / "sessions"
        if prior is not None and sessions.is_dir():
            for p in sessions.glob("*.reply"):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass

    def _signed_outbox_row(self, sub: str, body: dict) -> bool:
        return sub == "messages" and (
            "session_proof" in body or bool(self._mail_key and
            self.from_addr(body) not in (f"{self.host}/anonymous", f"{self.host}/dashboard-human"))
        )

    def _has_unverified_outbox(self) -> bool:
        if not self._mail_key:
            return False
        for row in self._conn().execute("SELECT uuid, sub, body FROM outbox WHERE sub='messages' ORDER BY seq"):
            try:
                body = json.loads(row["body"])
            except ValueError:
                return True
            if not isinstance(body, dict):
                return True
            if self._signed_outbox_row(row["sub"], body):
                if body.get("id") != row["uuid"] or not agent_bus_store.valid_session_proof(self._mail_key, body):
                    return True
        return False

    def mail_error(self) -> Optional[str]:
        if self._rotation.exists():
            return _MAIL_ERRORS["migration"]
        if not self._mail_key:
            return _MAIL_ERRORS["missing"]
        if (self._conn().execute("SELECT 1 FROM outbox WHERE last_error LIKE 'outbox_session_proof_unverified%' "
                                 "OR last_error LIKE 'session_proof_required%' LIMIT 1").fetchone()
                or self._has_unverified_outbox()):
            return _MAIL_ERRORS["outbox"]
        nonce = uuid.uuid4().hex
        code, reply = self.request("POST", "mail-ready", {"nonce": nonce}, timeout=2)
        if code == 200:
            signed = {"nonce": nonce, **{k: reply[k] for k in ("protocol_version", "capabilities") if k in reply}}
            proof = reply.get("proof")
            if not (isinstance(proof, str) and agent_bus_store.HEX64_RE.fullmatch(proof) and hmac.compare_digest(
                    proof, agent_bus_store.route_proof(self._mail_key, self.host, "mail-ready-response", signed))):
                return _MAIL_ERRORS["mismatch"]
            caps = signed.get("capabilities")
            for capability in agent_bus_store.MAIL_CAPABILITIES:
                if not isinstance(caps, list) or capability not in caps:
                    return _MAIL_ERRORS[capability]
            version = signed.get("protocol_version")
            if type(version) is not int or version != agent_bus_store.MAIL_PROTOCOL:
                return _MAIL_ERRORS["protocol"]
            return _MAIL_ERRORS["migration"] if self._rotation.exists() else None
        if code in (404, 405):
            return _MAIL_ERRORS["incompatible"]
        if code == 401 or reply.get("error") == "mail_key_not_provisioned_or_mismatched":
            return _MAIL_ERRORS["mismatch"]
        return _MAIL_ERRORS["unavailable"]

    def mail_ready(self) -> bool:
        return self.mail_error() is None

    def session_token(self, sid: str, *, standalone=False, lifetime="") -> str:
        if not self._mail_key or not SID_RE.fullmatch(sid) or sid in ("dashboard-human", "anonymous"):
            return ""
        if standalone:
            scope = f"cli-reply:{self.host}/{sid}" + (f":{lifetime}" if lifetime else "")
            return hmac.digest(self._mail_key.encode(), scope.encode(), "sha256").hex()
        return hmac.digest(self._mail_key.encode(), f"session:{self.host}/{sid}".encode(), "sha256").hex()

    def verify_session(self, sid, token, *, standalone=False, lifetime=""):
        expected = self.session_token(sid, standalone=standalone, lifetime=lifetime)
        return bool(expected and isinstance(token, str) and token.isascii() and hmac.compare_digest(expected, token))

    def session_message(self, body: dict) -> dict:
        if not self._mail_key:
            raise ValueError("mail key not provisioned")
        body = dict(body)
        body.setdefault("id", uuid.uuid4().hex)
        body["session_proof"] = agent_bus_store.session_proof(self._mail_key, body)
        return body

    def confirm_human(self, action: str, body: dict) -> bool:
        body["by"] = "dashboard-human"
        body.setdefault("id" if action == "messages" else "client_id", uuid.uuid4().hex)
        code, result = self.request("POST", "approval", {"action": action, "body": body}, timeout=32)
        if code == 409 and result.get("error") == "legacy_deferred_recovery_required":
            raise agent_bus_store.BusError(code, result["error"], action="restore_recipient_watcher_ledger")
        if code != 200 or not isinstance(result.get("human_proof"), str):
            return False
        body["human_proof"] = result["human_proof"]
        return True

    def request(self, method: str, sub: str, data: Optional[dict] = None,
                timeout: Optional[float] = None) -> tuple[int, dict]:
        """One HTTP call to the PO. Returns (code, json dict); code 0 = transport failure (unreachable)."""
        method = method.upper()
        if method == "POST" and (sub in ("mail-ready", "spawn-claim", "handoff") or CLAIM_REPORT_RE.fullmatch(sub)):
            if not self._mail_key:
                return 503, {"error": "mail_key_not_provisioned"}
            data = dict(data or {})
            if sub == "spawn-claim" and "_local_project" in data:
                local = data.pop("_local_project")
                project = self.project_dir(local.get("name")) if isinstance(local, dict) else None
                if not project or not local.get("binding") or self.project_binding(project) != local["binding"]:
                    return 409, {"reason": "project_binding_changed"}
            data["mail_proof"] = agent_bus_store.route_proof(self._mail_key, self.host, sub, data)
        url = f"{self.po_url}/{sub.strip('/')}"
        payload = None
        if method == "GET":
            params = {k: v for k, v in flat_query(data).items() if v is not None}
            if params:
                url += "?" + urllib.parse.urlencode(params)
        else:
            payload = json.dumps(data or {}).encode("utf-8")
        req = urllib.request.Request(url, payload, method=method, headers={
            "Authorization": "Bearer " + self._key, "Content-Type": "application/json",
            "Accept": "application/json", "User-Agent": "SantaAgentBus/1"})
        try:
            with self._opener.open(req, timeout=timeout or self.read_timeout) as r:
                code, raw = r.status, r.read()
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                raw = exc.read()
            except (OSError, http.client.HTTPException):
                raw = b""
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            self._note_reach(False)
            return 0, {"error": "po_unreachable",
                       "detail": reason[:100] if isinstance(reason, str) else type(reason).__name__}
        self._note_reach(True)
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError):
            body = None
        if not isinstance(body, dict):
            return (502 if 200 <= code < 300 else code), {"error": "bad_response", "http": code}
        return code, body

    def _note_reach(self, ok: bool) -> None:
        with self._lock:
            self._state["po_reachable"] = ok
        if ok:
            self.kick.set()

    # ------------------------------------------------------------ cached reads
    @staticmethod
    def cache_key(sub: str, params: Optional[dict] = None) -> str:
        p = {k: v for k, v in flat_query(params).items() if v not in (None, "")}
        return sub.strip("/") + "?" + urllib.parse.urlencode(sorted((k, str(v)) for k, v in p.items()))

    def cache_get(self, key: str) -> Optional[tuple[dict, float]]:
        r = self._conn().execute("SELECT body, at FROM cache WHERE key=?", (key,)).fetchone()
        if r is None:
            return None
        try:
            return json.loads(r["body"]), r["at"]
        except ValueError:
            return None

    def cache_put(self, key: str, body: dict) -> None:
        now = self.clock()
        try:
            with self._tx() as c:
                c.execute("INSERT OR REPLACE INTO cache(key, body, at) VALUES (?,?,?)", (key, json.dumps(body), now))
                if now - self._last_prune > 3600:
                    self._last_prune = now
                    c.execute("DELETE FROM cache WHERE at < ?", (now - 7 * 86400,))
                    c.execute("DELETE FROM results WHERE sub!='spawn-claim' AND done_at < ?", (now - 2 * 86400,))
        except sqlite3.Error as exc:  # costs only a later cache miss; logged so it is visible
            log.warning("agent bus: cache write failed: %s", exc)

    def read_full(self, sub: str, params: Optional[dict] = None, timeout: Optional[float] = None, *,
                  cache: bool = True) -> tuple[int, dict]:
        """GET from the PO, optionally storing responses and falling back to stale data on failure."""
        params = {k: v for k, v in flat_query(params).items() if v not in (None, "")}
        code, body = self.request("GET", sub, params, timeout=timeout or self.read_timeout)
        if code == 200:
            if cache:
                self.cache_put(self.cache_key(sub, params), body)
            return 200, {**body, "stale": False}
        if code == 0 or code >= 500 or code == 401:
            cached = self.cache_get(self.cache_key(sub, params)) if cache else None
            err = body.get("error") or f"http_{code}"
            if cached is not None:
                return 200, {**cached[0], "stale": True, "cached_at": cached[1], "error": err}
            return 503, {"stale": True, "error": err}
        return code, {**body, "stale": False}

    def read(self, sub: str, params: Optional[dict] = None) -> dict:
        return self.read_full(sub, params)[1]

    # ------------------------------------------------------------ outbox
    def from_addr(self, body: dict) -> str:
        if body.get("from"):
            return str(body["from"])
        if body.get("from_session_id"):
            return f"{self.host}/{body['from_session_id']}"
        return f"{self.host}/anonymous"

    def collapse_key(self, sub: str, body: dict) -> Optional[str]:
        """Key under which a pending row is replaced by a newer one (coalesce contract §1/§4)."""
        if sub == "messages" and not body.get("human_proof") and body.get("kind") in STATUS_KINDS and body.get("thread"):
            return "\x1f".join(("msg", str(body["thread"]), self.from_addr(body), str(body.get("to")), "status"))
        if sub == "events" and body.get("session_address"):
            phase = "start" if body.get("event") == "turn_started" else "end"
            return "\x1f".join(("evt", str(body["session_address"]), str(body.get("suppress_peer") or ""), phase))
        if sub == "receipts" and body.get("id"):  # one pending row per letter, state, reason and revision
            rev = body.get("revision")
            return "\x1f".join(("rcpt", str(body["id"]), str(body.get("recipient")), str(body.get("state")),
                                 str(body.get("reason") or ""), f"r{rev}" if rev else ""))
        if sub == "sessions/upsert":
            return "sessions"
        return None

    @staticmethod
    def _merge_batches(old: dict, new: dict) -> Optional[dict]:
        merged: dict[str, dict] = {}
        for e in list(old.get("batch") or []) + list(new.get("batch") or []):
            if isinstance(e, dict):
                k = str(e.get("address") or e.get("session_id"))
                merged[k] = {**merged.get(k, {}), **e}
        if len(merged) > UPSERT_CHUNK:
            return None  # would exceed the PO's batch cap: queue separately
        return {**new, "batch": list(merged.values())}

    def enqueue(self, sub: str, body: dict, ckey: Optional[str] = None) -> str:
        """Queue one write durably and wake the flusher. Returns the row id used to correlate the answer; for
        `messages`/`events` it is also the letter / event id sent to the PO (the caller's `id` when given, the
        pending row's id when the write was collapsed into it)."""
        sub = (sub or "").strip("/")
        if sub not in WRITE_SUBS and not CLAIM_REPORT_RE.match(sub):
            raise ValueError(f"not an agent bus write route: {sub!r}")
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        body = dict(body)
        if sub == "messages" and "session_proof" in body and not agent_bus_store.valid_session_proof(self._mail_key, body):
            raise ValueError("invalid session proof")
        idd = sub in ("messages", "events")
        if idd:
            if body.get("id") is not None and not (isinstance(body["id"], str) and ID_RE.match(body["id"])):
                raise ValueError("invalid id")
            body.setdefault("id", uuid.uuid4().hex)
            rid = body["id"]
        else:
            rid = body.get("client_id") if isinstance(body.get("client_id"), str) and \
                ID_RE.match(body["client_id"]) else uuid.uuid4().hex
            if sub in ("spawn-claim", "thread/continue", "thread/close", "thread/reopen"):
                body["client_id"] = rid
        key = ckey if ckey is not None else self.collapse_key(sub, body)
        now = self.clock()
        with self._tx() as c:
            if sub == "messages" and "session_proof" in body:
                if self._rotation.exists():
                    raise ValueError("migration_incomplete")
                current = _read_json_file(self.root / "client.json")
                if current and (current.get("host") != self.host or current.get("mail_key") != self._mail_key):
                    raise ValueError("mail key changed; restart the dashboard")
            same = c.execute("SELECT seq, body, inflight, attempts FROM outbox WHERE uuid=?", (rid,)).fetchone()
            if same is not None:  # the caller retried its own id: newest body if not yet on the wire
                prior_epoch = json.loads(same["body"]).get("epoch") if sub == "events" else None
                downgrade = prior_epoch is not None and (body.get("epoch") is None or body["epoch"] < prior_epoch)
                if not same["inflight"] and not same["attempts"] and not downgrade:
                    c.execute("UPDATE outbox SET body=?, updated_at=? WHERE seq=?", (json.dumps(body), now, same["seq"]))
                self.wake.set()
                return rid
            old = None
            if key is not None:
                # Once attempted, the PO may have committed even if its response was lost.
                # Reusing that id for newer content would make PO idempotency discard the update.
                old = c.execute("SELECT seq, uuid, sub, body FROM outbox WHERE ckey=? AND inflight=0 AND attempts=0 "
                                "ORDER BY seq DESC LIMIT 1", (key,)).fetchone()
            if old is not None:
                prev = json.loads(old["body"])
                if sub == "events" and prev.get("epoch") is not None and (
                        body.get("epoch") is None or body["epoch"] < prev["epoch"]):
                    old = None  # late/legacy work cannot erase newer causal evidence; keep both queued
                if sub == "sessions/upsert":
                    merged = self._merge_batches(prev, body)
                    if merged is None:
                        old = None
                    else:
                        body = merged
            if old is not None:  # replace in place: keeps FIFO position and the id already handed out
                rid = old["uuid"]
                if idd:
                    if sub == "events" and old["sub"] == "events" and body["id"] != prev.get("id", rid):
                        body["own_id"] = body["id"]
                    body["id"] = prev.get("id", rid)
                if sub == "spawn-claim":
                    body["client_id"] = rid
                if sub == "messages" and body.get("session_proof") and self._mail_key:
                    if not agent_bus_store.valid_session_proof(self._mail_key, prev):
                        raise ValueError("invalid queued mail proof")
                    body = self.session_message(body)
                c.execute("UPDATE outbox SET body=?, updated_at=? WHERE seq=?", (json.dumps(body), now, old["seq"]))
            else:
                c.execute("INSERT INTO outbox(uuid, sub, body, ckey, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                          (rid, sub, json.dumps(body), key, now, now))
        self.wake.set()
        return rid

    def outbox_rows(self) -> list[dict]:
        return [{"uuid": r["uuid"], "sub": r["sub"], "body": json.loads(r["body"]), "attempts": r["attempts"],
                 "inflight": bool(r["inflight"]), "last_error": r["last_error"], "created_at": r["created_at"]}
                for r in self._conn().execute("SELECT * FROM outbox ORDER BY seq")]

    def depth(self) -> int:
        return self._conn().execute("SELECT COUNT(*) FROM outbox").fetchone()[0]

    def pending(self, rid: str) -> bool:
        return self._conn().execute("SELECT 1 FROM outbox WHERE uuid=?", (rid,)).fetchone() is not None

    def result(self, rid: str) -> Optional[tuple[int, dict]]:
        r = self._conn().execute("SELECT code, body FROM results WHERE uuid=?", (rid,)).fetchone()
        return (r["code"], json.loads(r["body"])) if r is not None else None

    def handoff(self, sid, bindings, token, *, release=False, rekey=None):
        code, reply = self.request("POST", "handoff", {"session_address": f"{self.host}/{sid}", "bindings": bindings,
                                                      "token": token, "release": release,
                                                      **({"rekey": rekey} if rekey else {})})
        if code == 409 and reply.get("letter_id") in bindings:
            extra = {"letter_id": reply["letter_id"]}
            if reply.get("opening_pending") is True:
                extra["opening_pending"] = True
            raise agent_bus_store.BusError(409, reply["error"], **extra)
        return code == 200 and reply.get("token") == token

    def ack_claim(self, rid: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM results WHERE uuid=? AND sub='spawn-claim'", (rid,))

    @staticmethod
    def _final(code: int) -> bool:
        return 200 <= code < 300 or (400 <= code < 500 and code not in RETRYABLE_4XX)

    def _claim_head(self) -> Optional[sqlite3.Row]:
        with self._tx() as c:
            if self._rotation.exists():
                return None
            r = c.execute("SELECT * FROM outbox ORDER BY seq LIMIT 1").fetchone()
            if r is None:
                return None
            if r["sub"] == "messages" and self._mail_key:
                current = _read_json_file(self.root / "client.json")
                if current and (current.get("host") != self.host or current.get("mail_key") != self._mail_key):
                    return None
            c.execute("UPDATE outbox SET inflight=1, attempts=attempts+1 WHERE seq=?", (r["seq"],))
            return r

    def _drain(self, stop_after: Optional[str] = None, deadline: Optional[float] = None) -> tuple[int, bool, bool]:
        """Deliver FIFO until empty, a non-final answer, `stop_after` finalized or the monotonic `deadline`.
        Returns (finalized, failed, busy); busy = another thread is the drainer right now (nothing done)."""
        with self._lock:
            if self._draining:
                return 0, False, True
            self._draining = True
        n, failed = 0, False
        try:
            while True:
                timeout = self.write_timeout
                if deadline is not None:
                    timeout = min(timeout, deadline - time.monotonic())
                    if timeout <= 0.05:
                        break
                row = self._claim_head()
                if row is None:
                    break
                body = json.loads(row["body"])
                signed = self._signed_outbox_row(row["sub"], body)
                if signed and (body.get("id") != row["uuid"] or not agent_bus_store.valid_session_proof(self._mail_key, body)):
                    code, resp = 503, {"error": "outbox_session_proof_unverified"}
                else:
                    code, resp = self.request("POST", row["sub"], body, timeout=timeout)
                now = self.clock()
                if self._final(code) and not (code == 403 and resp.get("error") == "session_proof_required"):
                    with self._tx() as c:
                        c.execute("INSERT OR REPLACE INTO results(uuid, sub, code, body, done_at) VALUES (?,?,?,?,?)",
                                  (row["uuid"], row["sub"], code, json.dumps(resp), now))
                        c.execute("DELETE FROM outbox WHERE seq=?", (row["seq"],))
                    n += 1
                    with self._cv:
                        self._state["last_flush_at"] = now
                        self._state["last_flush_error"] = None
                        if code >= 400:
                            self._state["refused_total"] += 1
                            self._state["last_refused"] = {"sub": row["sub"], "code": code,
                                                           "error": resp.get("error"), "at": now}
                        else:
                            self._state["delivered_total"] += 1
                        self._cv.notify_all()
                    if code == 409 and resp.get("error") == "purged":
                        self._note_purged(row["sub"], json.loads(row["body"]).get("thread"), 1)
                    elif code >= 400:
                        log.warning("agent bus: PO refused %s (%s %s); removed from the outbox",
                                    row["sub"], code, resp.get("error"))
                    if stop_after is not None and row["uuid"] == stop_after:
                        break
                    continue
                err = f"{resp.get('error') or 'error'} (http {code})" if code else \
                    f"po_unreachable ({resp.get('detail')})"
                with self._tx() as c:
                    c.execute("UPDATE outbox SET inflight=0, last_error=? WHERE seq=? AND body=?",
                              (err, row["seq"], row["body"]))
                with self._lock:
                    first = self._state["last_flush_error"] is None
                    self._state["last_flush_error"] = err
                if first:
                    log.warning("agent bus: outbox delivery to %s failed: %s; retrying with backoff", self.po_host, err)
                failed = True
                break
        finally:
            with self._cv:
                self._draining = False
                self._cv.notify_all()
        return n, failed, False

    def flush_once(self) -> int:
        """Drain the outbox once in the calling thread (FIFO). Returns how many rows got a final answer."""
        return self._drain()[0]

    def _note_purged(self, sub: str, thread: Any, n: int) -> None:
        """A write for a purged thread is final (never retried); warn once per thread, count every row."""
        key = thread if isinstance(thread, str) and thread else "(no thread)"
        with self._lock:
            self._state["purged_total"] += n
            first = key not in self._purged_warned
            if first:
                if len(self._purged_warned) >= 1000:
                    self._purged_warned.clear()
                self._purged_warned.add(key)
        if first:
            log.warning("agent bus: %s for purged thread %s is final (409 purged); removed from the outbox "
                        "(later rows for this thread are dropped without another warning)", sub, key)

    def discard_thread(self, thread: str, letter_ids: Iterable[str] = (), claim_ids: Iterable[str] = ()) -> int:
        """The PO purged `thread`: drop queued (not in-flight) writes that it can only refuse now: letters and
        claims/thread actions naming the thread, receipts of its letters, reports of its claims. Each row gets a
        final `409 purged` answer under its id (a waiting `write` returns it). Peer `events` are kept: the PO
        still records lifecycle state when the thread is gone. Returns how many rows left the queue."""
        ids, claims = set(letter_ids), set(claim_ids)
        now = self.clock()
        gone: list[str] = []
        with self._tx() as c:
            for r in c.execute("SELECT seq, uuid, sub, body FROM outbox WHERE inflight=0").fetchall():
                try:
                    body = json.loads(r["body"])
                except ValueError:
                    continue
                sub = r["sub"]
                m = CLAIM_REPORT_RE.match(sub)
                hit = (sub in ("messages", "spawn-claim", "thread/continue", "thread/close", "thread/reopen")
                       and body.get("thread") == thread) or (sub == "receipts" and body.get("id") in ids) \
                    or (m is not None and sub.split("/")[1] in claims)
                if not hit:
                    continue
                c.execute("INSERT OR REPLACE INTO results(uuid, sub, code, body, done_at) VALUES (?,?,?,?,?)",
                          (r["uuid"], sub, 409, json.dumps({"error": "purged", "thread": thread, "discarded": True}),
                           now))
                c.execute("DELETE FROM outbox WHERE seq=?", (r["seq"],))
                gone.append(sub)
        if gone:
            self._note_purged(gone[0], thread, len(gone))
            with self._cv:
                self._cv.notify_all()
        return len(gone)

    def write(self, sub: str, body: dict, wait: bool = True, timeout: Optional[float] = None) -> tuple[int, dict]:
        """Queue a write first; with wait=True return the PO's answer for exactly this row. Not answered within
        `timeout` (PO unreachable, rows ahead) -> (202, {"queued": true, "id": <row id>}): the row stays queued
        and `result(<row id>)` gives the answer once delivered."""
        rid = self.enqueue(sub, body)
        if not wait:
            return 202, {"queued": True, "id": rid}
        deadline = time.monotonic() + (timeout if timeout is not None else self.write_timeout)
        tried_inline = False
        while True:
            r = self.result(rid)
            if r is not None:
                return r
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._lock:
                    err = self._state["last_flush_error"]
                return 202, {"queued": True, "id": rid, "error": err}
            if not tried_inline:
                _, failed, busy = self._drain(stop_after=rid, deadline=deadline)
                if not busy:
                    tried_inline = True
                    self.wake.set()  # rows queued behind ours: the flusher thread takes over
                    if failed and self.result(rid) is None:  # PO down: say "queued" now, not after the timeout
                        with self._lock:
                            err = self._state["last_flush_error"]
                        return 202, {"queued": True, "id": rid, "error": err}
                    continue
            with self._cv:
                self._cv.wait(min(remaining, 0.25))

    def run_flusher(self, stop: threading.Event) -> None:
        backoff = 0.0
        while not stop.is_set():
            if backoff:
                self.kick.clear()
                self.kick.wait(backoff)  # any call that reaches the PO ends the backoff early
            else:
                self.wake.wait(30.0)
            if stop.is_set():
                break
            self.wake.clear()
            try:
                _, failed, busy = self._drain()
            except sqlite3.Error as exc:
                log.warning("agent bus: outbox storage error: %s", exc)
                with self._lock:
                    self._state["last_flush_error"] = f"outbox_storage: {type(exc).__name__}"
                failed, busy = True, False
            if busy:
                stop.wait(0.2)
                self.wake.set()
                continue
            backoff = min(max(backoff * 2, self.backoff_base), self.backoff_max) if failed else 0.0
            with self._lock:
                self._state["backoff_s"] = backoff

    # ------------------------------------------------------------ directory bookkeeping
    def dir_state(self) -> dict[str, sqlite3.Row]:
        return {r["address"]: r for r in self._conn().execute("SELECT * FROM directory")}

    def dir_put(self, rows: list[tuple]) -> None:
        now = self.clock()
        with self._tx() as c:
            c.executemany("INSERT OR REPLACE INTO directory(address, sig, origin, first_seen, ended, at) "
                          "VALUES (?,?,?,?,?,?)", [(*r, now) for r in rows])

    def status(self) -> dict:
        with self._lock:
            st = dict(self._state)
        try:
            st["outbox_depth"] = self.depth()
        except sqlite3.Error:
            st["outbox_depth"] = None
        return {"host": self.host, "po_host": self.po_host, **st}


# ---------------------------------------------------------------- directory (session registry builder)
def _num(v: Any) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1e11 else None


def _sid_part(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._@+-]", "-", s).strip("-.")[:50]


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return True  # unknown runner: never declared dead on a guess (same rule as server.runner_gone)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Directory:
    """Builds this host's registry rows; queues only changed ones (merged `sessions/upsert` outbox rows)."""

    HOOK_WINDOW = 86400.0
    PIPELINE_WINDOW = 7 * 86400.0

    def __init__(self, client: Client, events_db: Optional[Path], pipelines_dir: Optional[Path], chat: Any = None,
                 *, clock: Callable[[], float] = time.time, interval: float = DIRECTORY_INTERVAL) -> None:
        self.client, self.chat, self.clock, self.interval = client, chat, clock, interval
        self.events_db = Path(events_db) if events_db else None
        self.pipelines_dir = Path(pipelines_dir) if pipelines_dir else None
        self.projects_roots = sorted(client.config.get("projects_roots") or [client.config.get("projects_root", "/nonexistent")],
                                     key=lambda root: len(str(root)), reverse=True)
        self._agg: dict[str, dict] = {}
        self._sub_agg: dict[tuple[str, str], dict] = {}  # (session, hook agent id) of Agent-tool subagents
        self._last_id: Optional[int] = None
        self._events_conn: Optional[sqlite3.Connection] = None
        self._events_file: Optional[tuple[int, int]] = None
        self._events_version: Optional[tuple] = None
        self._hook_cache: dict[str, dict] = {}
        self.live_cli = None
        self._chat_cache: dict[str, dict] = {}
        self._chat_entries: dict[str, dict] = {}
        self._chat_busy: set[str] = set()
        self._chat_stamp: Optional[tuple[int, int, int]] = None
        self._chat_inputs: dict[str, tuple] = {}
        self._pipeline_cache: dict[str, dict[str, dict]] = {}
        self._pipeline_stamps: dict[str, tuple[int, int, bool]] = {}
        self._pipeline_pids: dict[str, Any] = {}
        self._pipeline_due: dict[str, float] = {}
        self._pipeline_dir_stamp: Optional[tuple[int, int, int, int]] = None
        self._fingerprints: dict[str, tuple] = {}
        self._published: Optional[dict[str, sqlite3.Row]] = None
        self._hook_due: dict[str | tuple[str, str], float] = {}
        self._titles: dict[str, str] = {}
        self._ended: dict[str, float] = {}
        self._sub_ended: dict[tuple[str, str], float] = {}
        self._dirty_addresses: set[str] = set()
        self._last_resync: Optional[float] = None
        self._source_fault = False
        self._status: dict[str, Any] = {"last_build_at": None, "last_error": None, "rows_queued_total": 0}

    def _project(self, cwd: Optional[str], fallback: Optional[str] = None) -> Optional[str]:
        if cwd:
            physical = Path(os.path.realpath(cwd))
            for root in self.projects_roots:
                try:
                    rel = physical.relative_to(root)
                    if rel.parts:
                        return rel.parts[0][:128]
                except ValueError:
                    pass
        return (fallback or (Path(cwd).name if cwd else None) or None)

    # ------------------------------------------------------------ sources
    def _events_connection(self) -> Optional[sqlite3.Connection]:
        if self.events_db is None:
            self.close()
            self._dirty_addresses.update(self._hook_cache)
            self._hook_cache.clear()
            return None
        try:
            stat = self.events_db.stat()
        except FileNotFoundError:
            self.close()
            self._dirty_addresses.update(self._hook_cache)
            self._last_id = None
            self._agg.clear()
            self._sub_agg.clear()
            self._hook_cache.clear()
            self._hook_due.clear()
            return None
        identity = (stat.st_dev, stat.st_ino)
        if self._events_conn is not None and identity == self._events_file:
            return self._events_conn
        self.close()
        self._dirty_addresses.update(self._hook_cache)
        self._last_id = None
        self._agg.clear()
        self._sub_agg.clear()
        self._hook_cache.clear()
        self._hook_due.clear()
        self._titles.clear()
        self._ended.clear()
        self._sub_ended.clear()
        self._events_conn = sqlite3.connect(self.events_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5,
                                            isolation_level=None, check_same_thread=False)
        self._events_file = identity
        return self._events_conn

    def close(self) -> None:
        conn, self._events_conn = self._events_conn, None
        self._events_file = None
        self._events_version = None
        if conn is not None:
            conn.close()

    def _hook_rows(self, now: float, *, resync: bool = False) -> dict[str, dict]:
        """Refresh only sessions with new events, metadata or a due status/expiry transition."""
        conn = self._events_connection()
        if conn is None:
            return {}
        try:
            version = conn.execute("PRAGMA data_version").fetchone()[0]
            max_id, count = conn.execute("SELECT max(id), count(*) FROM events").fetchone()
            schema = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            sessions_marker = conn.execute("SELECT count(*), max(rowid) FROM sessions").fetchone() \
                if "sessions" in schema else (0, 0)
            ended_marker = conn.execute("SELECT count(*), max(rowid) FROM ended").fetchone() \
                if "ended" in schema else (0, 0)
            marker = (version, max_id or 0, count, tuple(sessions_marker), tuple(ended_marker))
            due = {key for key, when in self._hook_due.items() if now >= when}
            if marker == self._events_version and not due and not resync:
                return self._hook_cache
            metadata_changed = self._events_version is not None and (
                marker[3:] != self._events_version[3:] or
                (version != self._events_version[0] and marker[1:3] == self._events_version[1:3]))
            if resync and self._last_id is not None:
                self._agg.clear()
                self._sub_agg.clear()
                self._last_id = None
                self._hook_due.clear()
            self._events_version = marker
            dirty: set[str | tuple[str, str]] = set()
            cols = "id, ts, session_id, agent_id, event_type, tool_name, cwd, source_app, role"
            if self._last_id is None:
                rows = conn.execute(f"SELECT {cols} FROM events WHERE ts > ? ORDER BY id", (now - self.HOOK_WINDOW,))
                self._last_id = 0
                dirty.update(self._agg)
                dirty.update(self._sub_agg)
            elif marker[1] < self._last_id:
                self._agg.clear()
                self._sub_agg.clear()
                self._last_id = 0
                rows = conn.execute(f"SELECT {cols} FROM events WHERE ts > ? ORDER BY id", (now - self.HOOK_WINDOW,))
            else:
                rows = conn.execute(f"SELECT {cols} FROM events WHERE id > ? ORDER BY id LIMIT 50000", (self._last_id,))
            for eid, ts, sid, aid, etype, tool, cwd, app, erole in rows:
                self._last_id = max(self._last_id, eid)
                if not sid or not isinstance(sid, str) or not SID_RE.match(sid) or not isinstance(ts, (int, float)):
                    continue
                dirty.add(sid)
                a = self._agg.setdefault(sid, {"first": ts, "last": ts, "cwd": None, "app": None,
                                               "activity": None, "ended_at": None})
                a["first"], a["last"] = min(a["first"], ts), max(a["last"], ts)
                a["cwd"] = a["cwd"] or cwd
                a["app"] = a["app"] or app
                a["activity"] = " ".join(x for x in (etype, tool) if x)[:200] or a["activity"]
                is_boss = aid in (None, "", "boss", sid[:8])
                if is_boss and (ts > a.get("owner_ts", 0) or etype == "SessionEnd" and ts == a.get("owner_ts")):
                    a["owner_ts"] = ts
                    a["ended_at"] = ts if etype == "SessionEnd" else None
                if not is_boss and isinstance(aid, str) and ":w-" not in aid:  # swarm workers: the pipeline rows
                    dirty.add((sid, aid))
                    sa = self._sub_agg.setdefault((sid, aid), {"first": ts, "last": ts, "cwd": None, "app": None,
                                                               "activity": None, "ended_at": None, "role": None})
                    sa["first"], sa["last"] = min(sa["first"], ts), max(sa["last"], ts)
                    sa["cwd"] = sa["cwd"] or cwd
                    sa["app"] = sa["app"] or app
                    sa["role"] = sa["role"] or (erole if isinstance(erole, str) and erole else None)
                    sa["activity"] = " ".join(x for x in (etype, tool) if x)[:200] or sa["activity"]
                    if etype == "SubagentStop":
                        sa["ended_at"] = ts
                    elif sa["ended_at"] is not None and ts > sa["ended_at"]:
                        sa["ended_at"] = None  # resumed after its end
            if metadata_changed or resync:
                dirty.update(self._agg)
                dirty.update(self._sub_agg)
            dirty.update(due)
            sids = list(self._agg) if resync or metadata_changed else list({
                key if isinstance(key, str) else key[0] for key in dirty})
            titles, ended, sub_ended = self._titles, self._ended, self._sub_ended
            if sids:
                tables = schema
                for i in range(0, len(sids), 500):
                    chunk = sids[i:i + 500]
                    marks = ",".join("?" * len(chunk))
                    if "sessions" in tables:
                        for s in chunk:
                            titles.pop(s, None)
                        titles.update({s: t for s, t in conn.execute(
                            f"SELECT session_id, title FROM sessions WHERE session_id IN ({marks})", chunk) if t})
                    if "ended" in tables:
                        for s in chunk:
                            ended.pop(s, None)
                        for key in [key for key in sub_ended if key[0] in chunk]:
                            del sub_ended[key]
                        for s, a_id, t in conn.execute(
                                f"SELECT session_id, agent_id, MAX(ended_at) FROM ended WHERE session_id IN ({marks}) "
                                "GROUP BY session_id, agent_id", chunk):
                            if not t:
                                continue
                            if a_id == s[:8]:
                                ended[s] = t
                            else:
                                sub_ended[(s, a_id)] = t
        except sqlite3.Error:
            self.close()
            raise
        out = self._hook_cache
        if resync:
            self._dirty_addresses.update(out)
        dash = self.client.config.get("dashboard_url")
        host = self.client.host
        dirty_bosses = {key for key in dirty if isinstance(key, str)}
        dirty_subs = {key for key in dirty if isinstance(key, tuple)}
        if dirty_bosses:
            dirty_subs.update(key for key in self._sub_agg if key[0] in dirty_bosses)
        self._dirty_addresses.update(f"{host}/{sid}" for sid in dirty_bosses)
        for sid in dirty_bosses:
            addr = f"{host}/{sid}"
            a = self._agg.get(sid)
            if a is None or now - a.get("owner_ts", a["last"]) > self.HOOK_WINDOW:
                self._agg.pop(sid, None)
                out.pop(addr, None)
                self._hook_due.pop(sid, None)
                continue
            end = a["ended_at"]
            owner_ts = a.get("owner_ts", a["last"])
            if end is None and sid in ended and ended[sid] >= owner_ts:
                end = ended[sid]
            live_cli = self.live_cli
            if end and live_cli and live_cli(sid, end):
                end = None
            age = now - owner_ts
            status = "done" if end else "running" if age < HOOK_RUNNING_S else "idle" if age < HOOK_IDLE_S else "done"
            title = titles.get(sid)
            out[addr] = {"address": addr, "session_id": sid, "name": (title or sid[:8])[:200],
                         "title": title[:300] if title else None, "project": self._project(a["cwd"], a["app"]),
                         "role": "boss", "origin": "hook", "status": status, "cwd": a["cwd"],
                         "dashboard_url": dash, "started_at": a["first"], "last_seen": owner_ts,
                         "ended_at": end, "last_activity": a["activity"]}
            self._hook_due[sid] = owner_ts + (HOOK_RUNNING_S if not end and age < HOOK_RUNNING_S else
                                               HOOK_IDLE_S if not end and age < HOOK_IDLE_S else self.HOOK_WINDOW)
            if end or age >= HOOK_IDLE_S:
                self._hook_due[sid] += 0.000001  # expiry is strictly greater than the 24 h window
        for sid, aid in dirty_subs:
            sa = self._sub_agg.get((sid, aid))
            sub = _sid_part(aid.split(":", 1)[1] if ":" in aid else aid)
            addr = f"{host}/subagent:{sid}:{sub}"
            self._dirty_addresses.add(addr)
            boss = self._agg.get(sid)
            if sa is None or now - sa["last"] > self.HOOK_WINDOW or not sub or len(addr) > 170 or boss is None:
                self._sub_agg.pop((sid, aid), None)
                out.pop(addr, None)
                self._hook_due.pop((sid, aid), None)
                continue
            end = sa["ended_at"]
            if end is None and sub_ended.get((sid, aid), 0) >= sa["last"] - 1:
                end = sub_ended[(sid, aid)]
            boss_end = boss["ended_at"]
            if boss_end is None and ended.get(sid, 0) >= boss["last"] - 1:
                boss_end = ended[sid]
            if end is None and boss_end is not None and boss_end >= sa["last"] - 1:
                end = boss_end  # the boss is over: so are its subagents
            age = now - sa["last"]
            status = "done" if end else "running" if age < HOOK_RUNNING_S else "idle" if age < HOOK_IDLE_S else "done"
            role = re.sub(r"[\x00-\x1f\x7f\s]+", " ", sa["role"] or "").strip()[:80] or "subagent"  # hook-supplied text
            out[addr] = {"address": addr, "session_id": addr.split("/", 1)[1], "name": f"{role} {sub}"[:200],
                         "title": None, "project": self._project(sa["cwd"] or boss["cwd"], sa["app"] or boss["app"]),
                         "role": "subagent", "origin": "hook", "status": status, "parent": f"{host}/{sid}",
                         "cwd": sa["cwd"] or boss["cwd"], "dashboard_url": dash, "started_at": sa["first"],
                         "last_seen": sa["last"], "ended_at": end, "last_activity": sa["activity"]}
            self._hook_due[(sid, aid)] = sa["last"] + (HOOK_RUNNING_S if not end and age < HOOK_RUNNING_S else
                                                      HOOK_IDLE_S if not end and age < HOOK_IDLE_S else self.HOOK_WINDOW)
            if end or age >= HOOK_IDLE_S:
                self._hook_due[(sid, aid)] += 0.000001
        return out

    def _chat_rows(self, *, resync: bool = False) -> dict[str, dict]:
        chat = self.chat
        if chat is None or not hasattr(chat, "_load_registry"):
            return {}
        states = getattr(chat, "_session_states", None) or {}
        busy = {sid for sid, state in list(states.items()) if getattr(state, "busy", False)}
        path = Path(getattr(chat, "STATE_DIR", "")) / "chats.json"
        try:
            stat = path.stat()
            stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        except OSError:
            stamp = None
        if self._chat_stamp == stamp and self._chat_busy == busy and not resync:
            return self._chat_cache
        if stamp != self._chat_stamp or resync:
            try:
                entries = chat._load_registry()
                validate_registry(entries, registry_owners(self._chat_entries))
                self._chat_entries = {sid: dict(e) for sid, e in entries.items()}
                self._status.pop("registry_error", None)
            except (OSError, ValueError) as exc:
                if not self._status.get("registry_error"):
                    log.warning("agent bus: retaining last chat registry: %s", exc)
                self._status["registry_error"] = str(exc)
                return self._chat_cache
        reg = self._chat_entries
        self._chat_stamp, self._chat_busy = stamp, busy
        dash = self.client.config.get("dashboard_url")
        out = self._chat_cache
        seen: set[str] = set()
        for sid, e in reg.items():
            is_busy = sid in busy
            addr = f"{self.client.host}/{e.get('mail_sid', sid)}"
            seen.add(addr)
            fields = (sid, e.get("origin"), e.get("model"), e.get("cwd"), e.get("title"), e.get("parent"),
                      e.get("no_project"), e.get("created"), e.get("updated"), is_busy)
            if not resync and self._chat_inputs.get(addr) == fields:
                continue
            self._chat_inputs[addr] = fields
            self._dirty_addresses.add(addr)
            mail = e.get("origin") == "mail"
            model = e.get("model") if isinstance(e.get("model"), str) and e.get("model") else None
            cwd = e.get("cwd") if isinstance(e.get("cwd"), str) and e.get("cwd") else None
            title = e.get("title") if isinstance(e.get("title"), str) and e.get("title") else None
            parent = e.get("parent") if isinstance(e.get("parent"), str) else None
            out[addr] = {"address": addr, "session_id": e.get("mail_sid", sid), "name": (title or sid[:8])[:200],
                         "title": title[:300] if title else None,
                         "project": None if e.get("no_project") else self._project(cwd),
                         "role": "boss" if mail else "human", "origin": "mail" if mail else "chat",
                         "status": "running" if is_busy else "idle", "state": "busy" if is_busy else "idle",
                         "parent": parent, "provider": model.split("/", 1)[0] if model and "/" in model else None,
                         "model": model, "cwd": cwd, "dashboard_url": dash,
                         "started_at": _num(e.get("created")), "last_seen": _num(e.get("updated")),
                         "ended_at": None, "last_activity": None}
        for addr in set(out) - seen:
            del out[addr]
            self._chat_inputs.pop(addr, None)
            self._dirty_addresses.add(addr)
        return out

    def _pipeline_rows(self, now: float, files: Optional[list[Path]] = None) -> dict[str, dict]:
        out: dict[str, dict] = {}
        if self.pipelines_dir is None or not self.pipelines_dir.is_dir():
            return out
        host, dash = self.client.host, self.client.config.get("dashboard_url")
        for f in sorted(files if files is not None else self.pipelines_dir.glob("*.json")):
            try:
                mtime = f.stat().st_mtime
                if now - mtime > self.PIPELINE_WINDOW:
                    continue
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            pid = _sid_part(str(data.get("pipelineId") or f.stem))
            if not pid:
                continue
            running = data.get("status") not in ("completed", "failed", "cancelled")
            if running and data.get("runner_pid") is not None:
                self._pipeline_pids[f.name] = data["runner_pid"]
            else:
                self._pipeline_pids.pop(f.name, None)
            raw_ts = data.get("updated_at")
            ts = _num(raw_ts / 1000.0 if isinstance(raw_ts, (int, float)) and raw_ts > 1e11 else raw_ts) or mtime
            gone = data.get("status") not in ("completed", "failed") and not _pid_alive(data.get("runner_pid"))
            pstatus = "failed" if gone else {"completed": "done", "failed": "failed"}.get(data.get("status"), "running")
            tasks = [t for t in data.get("tasks") or [] if isinstance(t, dict)]
            cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else None
            name = str(data.get("name") or pid)
            paddr = f"{host}/pipeline:{pid}"
            boss = data.get("chat_sid") or data.get("session_id")
            finished = sum(1 for t in tasks if t.get("status") in ("completed", "failed"))
            out[paddr] = {"address": paddr, "session_id": paddr.split("/", 1)[1], "name": name[:200],
                          "title": name[:300], "project": self._project(cwd), "role": "pipeline",
                          "origin": "pipeline", "status": pstatus,
                          "parent": f"{host}/{boss}" if isinstance(boss, str) and SID_RE.match(boss) else None,
                          "pipeline_id": pid, "cwd": cwd, "dashboard_url": dash, "last_seen": ts,
                          "ended_at": ts if pstatus in ("done", "failed") else None,
                          "last_activity": f"{finished}/{len(tasks)} tasks {data.get('status') or ''}".strip()}
            for t in tasks:
                tid = _sid_part(str(t.get("id") or ""))
                if not tid:
                    continue
                taddr = f"{paddr}:{tid}"
                st = {"running": "running", "completed": "done", "failed": "failed", "skipped": "done"}.get(
                    t.get("status"), "idle")
                if gone and st in ("running", "idle"):
                    st = "failed"
                model = t.get("model") if isinstance(t.get("model"), str) and t.get("model") else None
                tail = t.get("live_log") if isinstance(t.get("live_log"), list) else []
                title = str(t.get("title") or tid)
                out[taddr] = {"address": taddr, "session_id": taddr.split("/", 1)[1], "name": title[:200],
                              "title": title[:300], "project": self._project(cwd), "role": "worker",
                              "origin": "pipeline", "status": st, "parent": paddr, "pipeline_id": pid,
                              "task_id": tid, "provider": model.split("/", 1)[0] if model and "/" in model else None,
                              "model": model.split("/", 1)[1] if model and "/" in model else model,
                              "cwd": t.get("worktree") if isinstance(t.get("worktree"), str) else None,
                              "dashboard_url": dash, "last_seen": ts,
                              "ended_at": ts if st in ("done", "failed") else None,
                              "last_activity": str(tail[-1])[:200] if tail else None}
        return out

    def _changed_pipelines(self, now: float, resync: bool) -> dict[str, dict]:
        scan = True
        dir_stamp = None
        files = {}
        if self.pipelines_dir is not None:
            try:
                st = self.pipelines_dir.stat()
                dir_stamp = (st.st_mtime_ns, st.st_size, st.st_dev, st.st_ino)
                scan = resync or dir_stamp != self._pipeline_dir_stamp
                if scan:
                    with os.scandir(self.pipelines_dir) as entries:
                        files = {entry.name: entry for entry in entries if entry.name.endswith(".json") and
                                 entry.is_file()}
                else:
                    files = {name: self.pipelines_dir / name for name, due in self._pipeline_due.items()
                             if due != float("inf") or name in self._pipeline_pids}
            except (FileNotFoundError, NotADirectoryError):
                scan, dir_stamp = True, None
            except OSError:
                self._pipeline_dir_stamp = None
                self._source_fault = True
                return {addr: row for part in self._pipeline_cache.values() for addr, row in part.items()}
        self._pipeline_dir_stamp = dir_stamp
        gone = self._pipeline_cache.keys() - files.keys() if scan else set()
        for name, entry in files.items():
            try:
                st = entry.stat()
            except (FileNotFoundError, NotADirectoryError):
                gone.add(name)
                continue
            except OSError:
                self._pipeline_dir_stamp = None
                self._source_fault = True
                continue
            # A dead runner changes a live pipeline's status even without another snapshot write.
            alive = _pid_alive(self._pipeline_pids.get(name))
            stamp = (st.st_mtime_ns, st.st_size, alive)
            if not resync and stamp == self._pipeline_stamps.get(name) and \
                    now < self._pipeline_due.get(name, 0):
                continue
            old = self._pipeline_cache.get(name, {})
            new = self._pipeline_rows(now, [self.pipelines_dir / name])
            self._pipeline_stamps[name] = stamp
            self._pipeline_due[name] = (float("inf") if now - st.st_mtime > self.PIPELINE_WINDOW
                                        else st.st_mtime + self.PIPELINE_WINDOW + 0.000001)
            self._pipeline_cache[name] = new
            self._dirty_addresses.update(set(old) | set(new))
        for name in gone:
            self._dirty_addresses.update(self._pipeline_cache.pop(name, {}))
            self._pipeline_stamps.pop(name, None)
            self._pipeline_pids.pop(name, None)
            self._pipeline_due.pop(name, None)
        return {addr: row for part in self._pipeline_cache.values() for addr, row in part.items()}

    # ------------------------------------------------------------ build
    def build_once(self) -> int:
        """Check sources each cycle; rebuild/hash only rows whose inputs actually moved."""
        now = self.clock()
        resync = self._last_resync is None or now - self._last_resync >= DIRECTORY_RESYNC
        self._dirty_addresses.clear()
        try:
            hooks = self._hook_rows(now, resync=resync)
        except (OSError, sqlite3.Error):
            self.close()  # retry on the next cycle with a new read-only handle
            self._source_fault = True
            raise
        if self._source_fault:
            resync = True
            self._source_fault = False
        chats = self._chat_rows(resync=resync)
        pipelines = self._changed_pipelines(now, resync)
        if self._source_fault:
            resync = True
            self._source_fault = False
        if resync:
            self._dirty_addresses.update(hooks)
            self._dirty_addresses.update(chats)
            self._dirty_addresses.update(pipelines)
            self._last_resync = now
        if self._published is None:
            self._published = self.client.dir_state()
            self._dirty_addresses.update(hooks)
            self._dirty_addresses.update(chats)
            self._dirty_addresses.update(pipelines)
        if not self._dirty_addresses:
            self._status["last_build_at"] = now
            return 0
        prev = self._published
        changed: list[dict] = []
        puts: list[tuple] = []
        updated: dict[str, tuple] = {}
        for addr in self._dirty_addresses:
            h = hooks.get(addr)
            c = chats.get(addr)
            r = dict(c or h) if (c or h) else pipelines.get(addr)
            if c is not None and h is not None:
                r["last_seen"] = max(x for x in (c["last_seen"], h["last_seen"]) if x is not None)
                r["last_activity"] = h["last_activity"]
                r["started_at"] = c["started_at"] or h["started_at"]
            old = prev.get(addr)
            if r is None:
                self._fingerprints.pop(addr, None)
                if old is None or old["ended"] or old["origin"] not in ("chat", "mail", "pipeline"):
                    continue
                gone = {"address": addr, "status": "done", "ended_at": now}
                if old["origin"] in ("chat", "mail"):
                    gone["state"] = "ended"
                changed.append(gone)
                puts.append((addr, "gone", old["origin"], old["first_seen"], 1))
                continue
            starts = [x for x in (old["first_seen"] if old is not None else None, r.get("started_at")) if x is not None]
            r["started_at"] = min(starts) if starts else now
            fingerprint = tuple(r.items())
            if self._fingerprints.get(addr) == fingerprint:
                continue
            sig = hashlib.sha256(json.dumps(r, sort_keys=True, default=str).encode()).hexdigest()
            updated[addr] = fingerprint
            if old is None or old["sig"] != sig:
                changed.append(r)
                puts.append((addr, sig, r["origin"], r["started_at"], 1 if r.get("ended_at") else 0))
        for i in range(0, len(changed), UPSERT_CHUNK):
            self.client.enqueue("sessions/upsert", {"batch": changed[i:i + UPSERT_CHUNK]})
        if puts:  # recorded after queuing: a crash in between re-queues (idempotent), never loses a change
            self.client.dir_put(puts)
            self._published = self.client.dir_state()
        self._fingerprints.update(updated)
        self._status["last_build_at"] = now
        self._status["rows_queued_total"] += len(changed)
        return len(changed)

    def run(self, stop: threading.Event) -> None:
        try:
            while not stop.is_set():
                try:
                    self.build_once()
                    self._status["last_error"] = None
                except Exception as exc:  # noqa: BLE001 - thread boundary: warning + status flag, keep running
                    if self._status["last_error"] is None:
                        log.warning("agent bus: directory build failed: %s", exc, exc_info=True)
                    self._status["last_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                stop.wait(self.interval)
        finally:
            self.close()

    def status(self) -> dict:
        return dict(self._status)


# ---------------------------------------------------------------- post office HTTP (loopback route + extra listener)
def po_handle(runtime: Optional["Runtime"], method: str, sub: str, query: Any, body: Any,
              headers: Any) -> tuple[int, dict]:
    """/api/agents/po/<sub>: bearer auth (host derived from the key), then PostOffice.dispatch."""
    if runtime is None or runtime.po is None:
        return 404, {"error": "not_post_office"}
    host = runtime.po.authenticate(header(headers, "Authorization"))
    if host is None:
        return 401, {"error": "unauthorized"}
    method = (method or "").upper()
    sub = (sub or "").strip("/")
    sub = PO_ALIASES.get(sub, sub)
    if method == "POST":
        if not isinstance(body, dict):
            return 400, {"error": "invalid:body"}
        data = dict(body)
        if sub in ("watch", "unwatch") and "peer" not in data and data.get("address"):
            data["peer"] = data.pop("address")
            sid = data.pop("as_session_id", None)
            data.setdefault("subscriber", f"{host}/{sid}" if sid else f"{host}/dashboard-human")
    elif method == "GET":
        data = flat_query(query)
    else:
        return 405, {"error": "method_not_allowed"}
    code, out = runtime.po.dispatch(method, sub, host, data)
    if sub in ("watch", "unwatch") and code == 200:
        out = {"ok": True, **out}
    return code, out


class _POServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


def _make_po_handler(runtime: "Runtime") -> type:
    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "SantaAgentBusPO/1"
        timeout = 75  # the longest PO poll is 55 s

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            try:
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def _go(self, method: str) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if not parsed.path.startswith("/api/agents/po/"):
                self.close_connection = True
                self._send(404, {"error": "not_found"})
                return
            if not origin_ok(self.headers.get("Origin"), self.headers.get("Host"), extra=True):
                self.close_connection = True
                self._send(403, {"error": "cross_origin"})
                return
            body = None
            if method == "POST":
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    n = -1
                if n < 0 or n > MAX_PO_BODY:
                    self.close_connection = True
                    self._send(413 if n > 0 else 411, {"error": "body_size"})
                    return
                try:
                    body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                except (UnicodeDecodeError, ValueError):
                    self._send(400, {"error": "invalid:json"})
                    return
            code, obj = po_handle(runtime, method, parsed.path[len("/api/agents/po/"):],
                                  urllib.parse.parse_qs(parsed.query), body, self.headers)
            self._send(code, obj)

        def do_GET(self) -> None:  # noqa: N802
            self._go("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._go("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self.close_connection = True
            self._send(405, {"error": "method_not_allowed"})

        do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_PUT

    return Handler


class ExtraListener:
    """Second listener for the PO routes only. Bind failure -> warning + flag, retry every `retry_s`."""

    def __init__(self, addr: str, runtime: "Runtime", retry_s: float = LISTENER_RETRY) -> None:
        self.addr, self.runtime, self.retry_s = addr, runtime, retry_s
        self.bound = False
        self.port: Optional[int] = None
        self.error: Optional[str] = None
        self.attempts = 0

    def _parse(self) -> tuple[str, int]:
        host, sep, port = self.addr.rpartition(":")
        if not sep or not host or not port.isdigit() or int(port) > 65535:
            raise ValueError(f"listen address must be ip:port, got {self.addr!r}")
        return host.strip("[]"), int(port)

    def run(self, stop: threading.Event) -> None:
        try:
            target = self._parse()
        except ValueError as exc:
            self.error = str(exc)
            log.warning("agent bus PO: %s", exc)
            return
        while not stop.is_set():
            self.attempts += 1
            try:
                srv = _POServer(target, _make_po_handler(self.runtime))
            except OSError as exc:
                self.bound, self.error = False, f"bind failed: {exc.strerror or type(exc).__name__}"
                log.warning("agent bus PO: cannot listen on %s (%s); retrying in %.0f s", self.addr, self.error,
                            self.retry_s)
                stop.wait(self.retry_s)
                continue
            srv.timeout = 0.5
            self.port, self.bound, self.error = srv.server_address[1], True, None
            log.info("agent bus PO: extra listener on %s", self.addr)
            try:
                while not stop.is_set():
                    srv.handle_request()  # not serve_forever: a shutdown() racing its start would hang
            finally:
                srv.server_close()
                self.bound = False
            return

    def status(self) -> dict:
        return {"addr": self.addr, "bound": self.bound, "port": self.port, "error": self.error,
                "attempts": self.attempts}


# ---------------------------------------------------------------- runtime
class Runtime:
    """All bus state of one dashboard process. Constructed only when the bus is ON; injectable for tests
    (several runtimes in one process, each with its own HOME, chat module object and clock)."""

    def __init__(self, home: str | os.PathLike, config: dict, *, events_db: Optional[str | os.PathLike] = None,
                 chat: Any = None, po_config: Optional[dict] = None, clock: Callable[[], float] = time.time,
                 listener_retry: float = LISTENER_RETRY, directory_interval: float = DIRECTORY_INTERVAL,
                 watcher_factory: Optional[Callable[..., Any]] = None, watcher: bool = True) -> None:
        self.home = Path(home)
        self.root = bus_dir(self.home)
        self.stop = threading.Event()
        self.chat = chat
        self.clock = clock
        self.client = Client(config, self.root, clock=clock)
        if chat is not None and hasattr(chat, "_bus_sinks"):
            chat._mail_token = self.client.session_token
        santawork_home = self.root.parent
        self.events_db = Path(events_db) if events_db else santawork_home / "events.db"
        self.pipelines_dir = santawork_home / "pipelines"
        self.directory = Directory(self.client, self.events_db, self.pipelines_dir, chat, clock=clock,
                                   interval=directory_interval)
        self.po: Optional[agent_bus_store.PostOffice] = None
        self.listeners: list[ExtraListener] = []
        if po_config is not None:
            self.po = agent_bus_store.PostOffice(po_config["db"], keys_path=self.root / "po-keys.json",
                                                 config=po_config.get("limits"), clock=clock)
            self.listeners = [ExtraListener(a, self, listener_retry) for a in po_config["listen"]]
        self.watcher: Any = None
        self.watcher_error: Optional[str] = None
        self._watcher_factory = watcher_factory
        self._watcher_enabled = watcher
        self._threads: list[threading.Thread] = []
        self.started = False

    def _spawn(self, name: str, target: Callable[[], None]) -> None:
        t = threading.Thread(target=target, name=name, daemon=True)
        t.start()
        self._threads.append(t)

    def start(self) -> "Runtime":
        if self.started:
            return self
        self.started = True
        self._spawn("agent-bus-flusher", lambda: self.client.run_flusher(self.stop))
        for ln in self.listeners:
            self._spawn(f"agent-bus-po-{ln.addr}", lambda ln=ln: ln.run(self.stop))
        if self._watcher_enabled:
            self._start_watcher()
        self._spawn("agent-bus-directory", lambda: self.directory.run(self.stop))
        return self

    def _start_watcher(self) -> None:
        factory = self._watcher_factory
        if factory is None:
            try:
                import agent_watcher  # lazy: optional module, owned by the watcher task
            except ModuleNotFoundError as exc:
                if exc.name != "agent_watcher":
                    self.watcher_error = f"import failed: {exc}"
                    log.warning("agent bus: watcher import failed: %s", exc)
                return
            except Exception as exc:  # noqa: BLE001 - a broken watcher must not take the dashboard down
                self.watcher_error = f"import failed: {type(exc).__name__}: {exc}"
                log.warning("agent bus: watcher import failed: %s", exc, exc_info=True)
                return
            factory = agent_watcher.Watcher
        try:
            self.watcher = factory(self.client, self.chat, self.events_db, self.pipelines_dir)
            self.watcher.start()
            self.directory.live_cli = getattr(self.watcher, "live_cli", None)
        except Exception as exc:  # noqa: BLE001 - status flag + warning, the bus keeps running without it
            self.watcher_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            log.warning("agent bus: watcher failed to start: %s", exc, exc_info=True)

    def close(self, timeout: float = 5.0) -> None:
        self.stop.set()
        self.client.wake.set()
        self.client.kick.set()
        self.directory.live_cli = None
        w = self.watcher
        if w is not None and hasattr(w, "stop"):
            try:
                w.stop()
            except Exception as exc:  # noqa: BLE001
                log.warning("agent bus: watcher stop failed: %s", exc)
        deadline = time.monotonic() + timeout
        for t in self._threads:
            t.join(max(0.0, deadline - time.monotonic()))
        self.directory.close()
        self.client.close()
        if self.po is not None:
            self.po.close()
        if current() is self:
            set_current(None)

    def status(self) -> dict:
        mail_error = self.client.mail_error()
        ready = mail_error is None
        c = self.client.status()
        w = self.watcher
        wst: dict[str, Any] = {"running": w is not None, "last_poll": None, "opened_total": 0,
                               "last_error": self.watcher_error}
        if w is not None and hasattr(w, "status"):
            try:
                wst.update(w.status())
            except Exception as exc:  # noqa: BLE001
                wst["last_error"] = f"status failed: {type(exc).__name__}"
        return {"configured": True, "enabled": True, "host": c["host"], "po_host": c["po_host"],
                "authenticated_mail": ready, "delivery_ready": ready,
                "mail_error": mail_error,
                "po_reachable": c["po_reachable"], "outbox_depth": c["outbox_depth"],
                "last_flush_error": c["last_flush_error"], "last_flush_at": c["last_flush_at"],
                "last_refused": c["last_refused"], "backoff_s": c["backoff_s"],
                "is_post_office": self.po is not None, "extra_listeners": [ln.status() for ln in self.listeners],
                "accept_requests": ready and bool(self.client.config.get("accept_requests")),
                "dashboard_url": self.client.config.get("dashboard_url"),
                "directory": self.directory.status(), "watcher": wst}


_current: Optional[Runtime] = None
_current_lock = threading.Lock()


def current() -> Optional[Runtime]:
    return _current


def set_current(rt: Optional[Runtime]) -> None:
    global _current
    with _current_lock:
        _current = rt


def reload_or_restart(home: Optional[str | os.PathLike] = None) -> Optional[Runtime]:
    """Mesh master switch rewrote po.json / client.json: stop the current runtime, start a fresh one."""
    old = current()
    if old is not None:
        old.stop.set()
        set_current(None)
    return start(home)


def start_background(events_db: Optional[str | os.PathLike] = None, chat: Any = None) -> None:
    """Gate before creating a thread; migrations or slow disks must not delay the dashboard listener."""
    if os.environ.get("SANTA_BUS") == "0" or load_client_config(Path.home()) is None:
        return
    threading.Thread(target=start, kwargs={"events_db": events_db, "chat": chat},
                     name="agent-bus-bootstrap", daemon=True).start()


def start(home: Optional[str | os.PathLike] = None, events_db: Optional[str | os.PathLike] = None, chat: Any = None,
          *, env: Optional[Mapping[str, str]] = None, clock: Callable[[], float] = time.time, threads: bool = True,
          listener_retry: float = LISTENER_RETRY, directory_interval: float = DIRECTORY_INTERVAL,
          watcher_factory: Optional[Callable[..., Any]] = None, watcher: bool = True,
          make_current: bool = True) -> Optional[Runtime]:
    """Bus ON -> a started Runtime (daemon threads; returns at once). OFF -> None and nothing else happens: no
    thread, no listener, no file written. Never raises: a broken setup is logged and leaves the bus off."""
    env = os.environ if env is None else env
    if str(env.get("SANTA_BUS", "")).strip() == "0":
        return None
    home = Path(home) if home is not None else Path.home()
    try:
        cfg = load_client_config(home)
        if cfg is None:
            return None
        root = bus_dir(home)
        if (root / "pending_rotation.json").exists():
            from agent_bus_provision import recover_rotation
            try:
                recover_rotation(root)
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, SystemExit):
                log.warning("agent bus: migration_incomplete; retry provisioning")
        rt = Runtime(home, cfg, events_db=events_db, chat=chat, po_config=load_po_config(home), clock=clock,
                     listener_retry=listener_retry, directory_interval=directory_interval,
                     watcher_factory=watcher_factory, watcher=watcher)
    except Exception as exc:  # noqa: BLE001 - startup boundary: the dashboard must come up regardless
        log.warning("agent bus: not started: %s", exc, exc_info=True)
        return None
    if threads:
        rt.start()
    if make_current:
        set_current(rt)
    return rt
