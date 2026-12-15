#!/usr/bin/env python3
"""Provision agent mail (stdlib only). Keys come ONLY from STDIN, are never printed, never put in argv.

    agent_bus_provision.py po-init --listen peer.example:19890 [--db PATH]
    python3 -c 'import secrets; print(secrets.token_urlsafe(32)); print(secrets.token_hex(32))' > /dev/fd/3 ...   # generate however you like
    agent_bus_provision.py po-add-host peer     < keyfile      # stores bearer hash and independent mail key (0600)
    agent_bus_provision.py client-config --host peer --po-url http://peer.example:19890/api/agents/po \
        --dashboard-url https://santawork.example.com [--projects-root ~/projects] [--no-accept-requests] < keyfile
    agent_bus_provision.py enable | disable                    # flips client.json "enabled"
    agent_bus_provision.py po-info                             # print {"po_url": ...} from this host's po.json
    agent_bus_provision.py po-purge (--thread letter:ID ... | --stale) [--min-age-hours 12] [--protect letter:ID ...]
                           [--dry-run | --confirm]          # hub admin: export + delete terminal threads from po.db
    agent_bus_provision.py join --host peer --hub master [--rotate] [--po-url URL] [--dashboard-url URL]
                                                               # one-command join: register the key on the hub
                                                               # over ssh (key on STDIN only), then client.json

Files live in $HOME/.santawork/agent-bus/ (directory 0700, files 0600, written atomically). The dashboard
picks changes up on its next start. Output never contains a key or a key hash.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

HOST_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
LISTEN_RE = re.compile(r"^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+):(\d{1,5})$")
URL_RE = re.compile(r"^https?://[^\s/]+(/\S*)?$")
MIN_KEY_LEN = 16


def bus_dir() -> Path:
    return Path(os.environ.get("SANTAWORK_HOME") or Path.home() / ".santawork") / "agent-bus"


def _fail(msg: str, code: int = 2) -> int:
    print(f"agent_bus_provision: {msg}", file=sys.stderr)
    return code


def _ensure_dir() -> Path:
    d = bus_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


def _read(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise SystemExit(_fail(f"{path.name} is unreadable ({type(exc).__name__}); repair it first"))
    if not isinstance(data, dict):
        raise SystemExit(_fail(f"{path.name} is not a JSON object; repair it first"))
    return data


def _sync_dir(d):
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path: Path, data: dict) -> None:
    """Atomic 0600 write: temp file created 0600 in the same directory, fsync, rename."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _sync_dir(path.parent)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)


def _key_from_stdin() -> tuple[str, str]:
    if sys.stdin is None or sys.stdin.isatty():
        raise SystemExit(_fail("pipe the key on STDIN (it is never accepted as an argument)"))
    key, _, mail_key = sys.stdin.read().strip().partition("\n")
    if mail_key and (not re.fullmatch("[0-9a-f]{64}", mail_key) or mail_key == key):
        raise SystemExit(_fail("second line must be an independent 32-byte hex mail key"))
    if not key or any(c.isspace() for c in key):
        raise SystemExit(_fail("STDIN must contain exactly one key without whitespace"))
    if len(key) < MIN_KEY_LEN or len(key) > 512:
        raise SystemExit(_fail(f"key length must be {MIN_KEY_LEN}..512 characters"))
    return key, mail_key


def cmd_po_init(a: argparse.Namespace) -> int:
    listen = list(a.listen or [])
    for addr in listen:
        m = LISTEN_RE.match(addr)
        if not m or not 0 < int(m.group(2)) < 65536:
            return _fail(f"--listen must be ip:port, got {addr!r}")
    d = _ensure_dir()
    path = d / "po.json"
    cfg = _read(path) or {}
    cfg["listen"] = listen
    if a.db:
        cfg["db"] = a.db
    _write(path, cfg)
    keys = d / "po-keys.json"
    if not keys.exists():
        _write(keys, {"hosts": {}})
    print(f"post office configured: {len(listen)} extra listener(s); restart the dashboard to apply")
    return 0


def cmd_po_add_host(a: argparse.Namespace) -> int:
    if not HOST_RE.match(a.host):
        return _fail("host must match [a-z0-9][a-z0-9_-]{0,31}")
    key, mail_key = _key_from_stdin()
    d = _ensure_dir()
    path = d / "po-keys.json"
    data = _read(path) or {}
    hosts = data.get("hosts") if isinstance(data.get("hosts"), dict) else {}
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    if any(h != a.host and v == digest for h, v in hosts.items()):
        return _fail("this key is already registered for another host; generate a new one")
    replaced = a.host in hosts
    if replaced and a.no_replace:
        return _fail(f"host {a.host} already has a key; pass --rotate to replace it")
    hosts[a.host] = digest
    data["hosts"] = hosts
    mail_keys = data.setdefault("mail_keys", {})
    if mail_key:
        mail_keys[a.host] = mail_key
    if key in mail_keys.values() or digest in mail_keys.values():
        return _fail("mail keys must be independent of bearer keys")
    _write(path, data)
    print(f"host {a.host} {'key replaced' if replaced else 'added'} (hash stored)")
    return 0


def cmd_po_info(a: argparse.Namespace) -> int:
    cfg = _read(bus_dir() / "po.json")
    if cfg is None:
        return _fail("no po.json here: this host is not the post office (run po-init first)")
    listen = cfg.get("listen")
    addr = listen[0] if isinstance(listen, list) and listen and isinstance(listen[0], str) else None
    m = LISTEN_RE.match(addr) if addr else None
    if not m or not 0 < int(m.group(2)) < 65536:
        return _fail("po.json names no usable listener; run po-init --listen <ip:port> first")
    print(json.dumps({"po_url": f"http://{addr}/api/agents/po"}))
    return 0


def _load_store() -> Any:
    """Import the post-office store that sits next to this script (repo checkout on the hub)."""
    path = Path(__file__).resolve().parent.parent / "dashboard" / "agent_bus_store.py"
    spec = importlib.util.spec_from_file_location("agent_bus_store_cli", path)
    if spec is None or spec.loader is None:
        raise SystemExit(_fail(f"cannot load {path}"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def cmd_po_purge(a: argparse.Namespace) -> int:
    """Hub admin purge: calls PostOffice.purge_threads without `host`, so no per-host party filter applies.
    Never creates po.db: a host without po.json / an existing db is not the post office."""
    cfg = _read(bus_dir() / "po.json")
    if cfg is None:
        return _fail("no po.json here: this host is not the post office (run po-init first)")
    db = cfg.get("db")
    db_path = Path(os.path.expanduser(db)) if isinstance(db, str) and db else bus_dir() / "po.db"
    if not db_path.is_file():
        return _fail(f"{db_path} does not exist; nothing to purge")
    store = _load_store()
    try:
        po = store.PostOffice(db_path)
    except Exception as exc:  # open failure (schema newer, locked, corrupt) must surface, not be swallowed
        return _fail(f"cannot open {db_path}: {type(exc).__name__}: {exc}", 1)
    try:
        result = po.purge_threads(a.thread or None, stale=a.stale, by=a.by, min_age_hours=a.min_age_hours,
                                  dry_run=a.dry_run or not a.confirm, protect=a.protect or None)
    except store.BusError as exc:
        return _fail(f"purge refused: {exc.error} ({exc.code})")
    finally:
        po.close()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


@contextmanager
def _client_lock(d):
    fd = os.open(d, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _key_gen(host: str, mail_key: str) -> str:
    return hashlib.sha256(f"mail-key-gen:{host}:{mail_key}".encode()).hexdigest()[:32]


def _sync_key_gen(d: Path, host: str, mail_key: str) -> None:
    """Fence cached CLI reply slots and clear stale .reply tokens on key-generation change."""
    if not host or not mail_key:
        return
    gen = _key_gen(host, mail_key)
    deliver = d / "deliver"
    if deliver.is_dir():
        gen_path = deliver / ".key_gen"
        fd, tmp = tempfile.mkstemp(prefix="..key_gen.", suffix=".tmp", dir=str(deliver))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(gen, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, gen_path)
            _sync_dir(deliver)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        os.chmod(gen_path, 0o600)
    sessions = d / "sessions"
    if sessions.is_dir():
        for p in sessions.glob("*.reply"):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        _sync_dir(sessions)


def _rotate(d, cfg, previous, register=None, hub=None, *, resume=False):
    marker = d / "pending_rotation.json"
    outbox = d / "outbox.db"
    host, mail_key = cfg["host"], cfg["mail_key"]
    db = None
    try:
        if outbox.exists():
            db = sqlite3.connect(outbox, timeout=10)
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            store = _load_store()
            for rid, raw in db.execute("SELECT uuid,body FROM outbox WHERE sub='messages'").fetchall():
                body = json.loads(raw)
                if not isinstance(body, dict) or body.get("id") != rid:
                    raise ValueError("invalid outbox message")
                if "session_proof" not in body and not body.get("from_session_id") and body.get("from") in (
                        None, f"{host}/anonymous", f"{host}/dashboard-human"):
                    continue
                if not (store.valid_session_proof(previous, body) or resume and store.valid_session_proof(mail_key, body)):
                    raise ValueError("outbox session proof unverified")
                body["session_proof"] = store.session_proof(mail_key, body)
                db.execute("UPDATE outbox SET body=?, last_error=NULL WHERE uuid=?", (json.dumps(body), rid))
        if not resume:
            _write(marker, dict(previous=previous, target=cfg, hub=hub, outbox=db is not None))
        if register:
            register(cfg["key"], mail_key)
        _sync_key_gen(d, host, mail_key)
        _write(d / "client.json", cfg)
        if db:
            db.commit()
        marker.unlink()
        _sync_dir(d)
    finally:
        if db:
            db.close()


def recover_rotation(d):
    with _client_lock(d):
        pending = _read(d / "pending_rotation.json")
        if pending is None:
            return
        cfg = _read(d / "client.json")
        if not cfg or cfg != pending.get("target") or (pending["outbox"] and not (d / "outbox.db").exists()):
            raise ValueError("migration_incomplete")
        _rotate(d, cfg, pending["previous"], resume=True)


def _write_client(host: str, po_url: str, dashboard_url: str, projects_root: str, key: str,
                  mail_key: str, accept_requests: bool, register=None, hub=None) -> None:
    d = _ensure_dir()
    try:
        with _client_lock(d):
            pending = _read(d / "pending_rotation.json")
            if pending is not None:
                target = pending["target"]
                if (host != target["host"] or po_url.rstrip("/") != target["po_url"] or hub != pending["hub"]
                        or pending["outbox"] and not (d / "outbox.db").exists()):
                    raise ValueError("migration_incomplete")
                _rotate(d, target, pending["previous"], register, hub, resume=True)
                if register or (key, mail_key) == (target["key"], target["mail_key"]):
                    return
            _configure_client(d, host, po_url, dashboard_url, projects_root, key, mail_key, accept_requests, register, hub)
    except (sqlite3.Error, ValueError, KeyError, TypeError, OSError) as exc:
        reason = "migration_incomplete" if (d / "pending_rotation.json").exists() else type(exc).__name__
        hint = ("; run `agent_bus_provision.py outbox-recover --verify-previous` with the prior mail key on STDIN, "
                "or `outbox-recover --quarantine --confirm` to export and quarantine unverifiable rows"
                if "outbox session proof unverified" in str(exc) else "")
        raise SystemExit(_fail(f"outbox migration failed ({reason}); queued mail retained{hint}"))


def _configure_client(d, host, po_url, dashboard_url, projects_root, key, mail_key, accept_requests, register, hub):
    cfg = _read(d / "client.json") or {}
    if cfg.get("host") != host:
        cfg.pop("mail_key", None)
    previous = cfg.get("mail_key")
    if isinstance(previous, str) and isinstance(cfg.get("key"), str) and previous in (
            cfg["key"], hashlib.sha256(cfg["key"].encode()).hexdigest()):
        previous = None
    cfg.update(host=host, po_url=po_url.rstrip("/"), key=key)
    cfg.setdefault("enabled", True)
    cfg.setdefault("dashboard_url", dashboard_url.rstrip("/"))
    if projects_root != "~/projects" or not cfg.keys() & {"projects", "projects_root", "projects_roots"}:
        cfg["projects_root"] = projects_root
    cfg.setdefault("accept_requests", True)
    if not accept_requests:
        cfg["accept_requests"] = False
    if mail_key:
        cfg["mail_key"] = mail_key
    if cfg.get("mail_key") in (key, hashlib.sha256(key.encode()).hexdigest()):
        raise SystemExit(_fail("mail key must be independent of the bearer key"))
    if mail_key and previous != mail_key and (previous or (d / "outbox.db").exists() or hub):
        _rotate(d, cfg, previous, register, hub)
    else:
        if register:
            register(key, mail_key)
        if cfg.get("mail_key"):
            _sync_key_gen(d, host, cfg["mail_key"])
        _write(d / "client.json", cfg)
    if not cfg.get("mail_key"):
        print("Authenticated mail disabled: provision an independent mail key on both ends", file=sys.stderr)


def cmd_client_config(a: argparse.Namespace) -> int:
    if not HOST_RE.match(a.host):
        return _fail("host must match [a-z0-9][a-z0-9_-]{0,31}")
    if not URL_RE.match(a.po_url):
        return _fail("--po-url must be an http(s) URL")
    if not URL_RE.match(a.dashboard_url):
        return _fail("--dashboard-url must be an http(s) URL")
    key, mail_key = _key_from_stdin()
    _write_client(a.host, a.po_url, a.dashboard_url, a.projects_root, key, mail_key, not a.no_accept_requests)
    print(f"client configured for host {a.host} -> {a.po_url.rstrip('/')}; restart the dashboard to apply")
    return 0


def _hub_run(a: argparse.Namespace, *remote: str, stdin_text: str | None = None) -> tuple[int, str, str]:
    """Run one provisioning command on the hub over ssh. Only `stdin_text` may carry a key: it goes to the
    child's STDIN, never argv, env, stdout or stderr. Returns (returncode, stdout, stderr)."""
    ssh = os.environ.get("SANTA_JOIN_SSH") or "ssh"
    try:
        r = subprocess.run([ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", a.hub,
                            "/usr/bin/python3", a.hub_provision, *remote],
                           input=stdin_text, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return 124, "", f"hub {remote[0]} timed out after 120s"
    except OSError as exc:
        return 127, "", f"cannot run {ssh}: {exc}"
    return r.returncode, r.stdout, r.stderr


def cmd_join(a: argparse.Namespace) -> int:
    """Register a fresh key on the hub, then (only after the hub answers success) write client.json here.
    The key reaches the hub on STDIN only. Interrupted rotations retain a private journal."""
    if not HOST_RE.match(a.host):
        return _fail("host must match [a-z0-9][a-z0-9_-]{0,31}")
    if _read(bus_dir() / "client.json") is not None and not a.rotate:
        return _fail("client.json already exists here; pass --rotate to replace the host key")
    if a.po_url and not URL_RE.match(a.po_url):
        return _fail("--po-url must be an http(s) URL")
    if not URL_RE.match(a.dashboard_url):
        return _fail("--dashboard-url must be an http(s) URL")
    po_url = a.po_url
    if not po_url:
        code, out, err = _hub_run(a, "po-info")
        if code != 0:
            return _fail(f"hub po-info failed (exit {code}):\n{err.strip() or '(no stderr from hub)'}")
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        po_url = data.get("po_url", "") if isinstance(data, dict) else ""
        if not URL_RE.match(po_url):
            return _fail("hub po-info returned no usable po_url")
    key, mail_key = secrets.token_urlsafe(32), secrets.token_hex(32)
    def register(key, mail_key):
        code, _, err = _hub_run(a, "po-add-host", a.host, *([] if a.rotate else ["--no-replace"]),
                                stdin_text=key + "\n" + mail_key)
        if code != 0:
            detail = ": host already has a key; pass --rotate to replace it" if "already has a key" in err else ""
            raise SystemExit(_fail(f"hub po-add-host failed (exit {code}){detail}"))
    _write_client(a.host, po_url, a.dashboard_url, a.projects_root, key, mail_key, not a.no_accept_requests,
                  register, a.hub if a.rotate else None)
    print(f"joined as host {a.host} -> {po_url.rstrip('/')}; restart the dashboard to apply")
    return 0


def _mail_key_from_stdin() -> str:
    if sys.stdin is None or sys.stdin.isatty():
        raise SystemExit(_fail("pipe the previous 32-byte hex mail key on STDIN"))
    lines = [line.strip() for line in sys.stdin.read().splitlines() if line.strip()]
    key = lines[-1] if lines else ""
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise SystemExit(_fail("STDIN must provide a 32-byte hex previous mail key"))
    return key


def cmd_outbox_recover(a: argparse.Namespace) -> int:
    """Safely recover or quarantine pre-journal mismatched outbox rows without blind re-signing."""
    d = _ensure_dir()
    with _client_lock(d):
        if (d / "pending_rotation.json").exists():
            return _fail("migration_incomplete; resume provisioning first")
        cfg = _read(d / "client.json")
        if not cfg or not cfg.get("host") or not cfg.get("mail_key"):
            return _fail("client.json must have host and an independent mail_key first")
        host, mail_key = cfg["host"], cfg["mail_key"]
        outbox = d / "outbox.db"
        if not outbox.exists():
            print(json.dumps({"recovered": 0, "quarantined": 0, "unverified": 0}, sort_keys=True))
            return 0
        prior_key = _mail_key_from_stdin() if a.verify_previous else None
        store = _load_store()
        db = sqlite3.connect(outbox, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT seq, uuid, sub, body, ckey, created_at, updated_at, attempts, last_error "
                              "FROM outbox WHERE sub='messages' ORDER BY seq").fetchall()
            mismatched = []
            for r in rows:
                try:
                    body = json.loads(r["body"])
                except ValueError:
                    mismatched.append((r, None))
                    continue
                if not isinstance(body, dict):
                    mismatched.append((r, None))
                    continue
                unsigned_human = (
                    "session_proof" not in body and not body.get("from_session_id")
                    and body.get("from") in (None, f"{host}/anonymous", f"{host}/dashboard-human")
                )
                if unsigned_human:
                    continue
                if body.get("id") == r["uuid"] and store.valid_session_proof(mail_key, body):
                    continue
                mismatched.append((r, body))
            if a.verify_previous:
                for r, body in mismatched:
                    if not isinstance(body, dict) or body.get("id") != r["uuid"] or not store.valid_session_proof(prior_key, body):
                        db.rollback()
                        return _fail("outbox row failed verification against the supplied previous mail key; "
                                     "nothing modified (never blindly re-signed). Use --quarantine to inspect/export.")
                for r, body in mismatched:
                    body["session_proof"] = store.session_proof(mail_key, body)
                    db.execute("UPDATE outbox SET body=?, last_error=NULL WHERE seq=?", (json.dumps(body), r["seq"]))
                db.commit()
                _sync_key_gen(d, host, mail_key)
                print(json.dumps({"mode": "verify-previous", "recovered": len(mismatched)}, sort_keys=True))
                return 0
            # --quarantine mode (dry-run unless --confirm)
            summary = [{
                "seq": r["seq"], "uuid": r["uuid"], "last_error": r["last_error"],
                "thread": body.get("thread") if isinstance(body, dict) else None,
                "from": body.get("from") if isinstance(body, dict) else None,
                "to": body.get("to") if isinstance(body, dict) else None,
                "kind": body.get("kind") if isinstance(body, dict) else None,
            } for r, body in mismatched]
            if a.dry_run or not a.confirm:
                db.rollback()
                print(json.dumps({"mode": "quarantine", "dry_run": True, "unverified": len(summary),
                                  "rows": summary}, indent=2, sort_keys=True))
                return 0
            export_path = None
            if mismatched:
                export_path = d / f"outbox-quarantine-{int(time.time())}-{secrets.token_hex(4)}.json"
                export_payload = {
                    "host": host, "exported_at": time.time(),
                    "rows": [{"seq": r["seq"], "uuid": r["uuid"], "sub": r["sub"], "body": body,
                              "raw_body": r["body"] if body is None else None,
                              "created_at": r["created_at"], "last_error": r["last_error"]}
                             for r, body in mismatched],
                }
                _write(export_path, export_payload)
                for r, _ in mismatched:
                    db.execute("DELETE FROM outbox WHERE seq=?", (r["seq"],))
            db.commit()
            print(json.dumps({"mode": "quarantine", "dry_run": False, "quarantined": len(mismatched),
                              "export": str(export_path) if export_path else None}, indent=2, sort_keys=True))
            return 0
        finally:
            db.close()


def _toggle(on: bool) -> int:
    d = _ensure_dir()
    with _client_lock(d):
        if (d / "pending_rotation.json").exists():
            return _fail("migration_incomplete; retry provisioning first")
        cfg = _read(d / "client.json")
        if cfg is None:
            return _fail("no client.json yet: run client-config first")
        cfg["enabled"] = on
        _write(d / "client.json", cfg)
    print(f"agent bus client {'enabled' if on else 'disabled'}; restart the dashboard to apply")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agent_bus_provision.py", description=__doc__.split("\n\n")[0])
    sp = p.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("po-init", help="make this host the post office")
    s.add_argument("--listen", action="append", default=[], help="extra listener ip:port (repeatable)")
    s.add_argument("--db", help="po.db path (default ~/.santawork/agent-bus/po.db)")
    s.set_defaults(fn=cmd_po_init)
    s = sp.add_parser("po-add-host", help="register a host key (key on STDIN; only its sha256 is stored)")
    s.add_argument("host")
    s.add_argument("--no-replace", action="store_true", help="fail instead of replacing an existing key")
    s.set_defaults(fn=cmd_po_add_host)
    s = sp.add_parser("po-info", help="print {\"po_url\": ...} from this host's po.json (first listener)")
    s.set_defaults(fn=cmd_po_info)
    s = sp.add_parser("po-purge", help="export and delete terminal threads from po.db (hub admin)")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--thread", action="append", help="thread id to purge (repeatable)")
    g.add_argument("--stale", action="store_true", help="purge every terminal thread older than --min-age-hours")
    s.add_argument("--min-age-hours", type=float, default=12)
    s.add_argument("--protect", action="append", help="thread id never to purge (repeatable)")
    s.add_argument("--by", default="dashboard-human", help="only dashboard-human may confirm a purge")
    s.add_argument("--confirm", action="store_true", help="apply the reviewed purge")
    s.add_argument("--dry-run", action="store_true", help="report what would be purged; write nothing")
    s.set_defaults(fn=cmd_po_purge)
    s = sp.add_parser("join", help="register a fresh key on the hub over ssh, then write client.json here")
    s.add_argument("--host", required=True)
    s.add_argument("--hub", required=True, help="ssh destination of the post office host")
    s.add_argument("--po-url", help="PO url (default: ask the hub with po-info)")
    s.add_argument("--dashboard-url", default=(os.environ.get("SANTAWORK_SERVER_URL") or os.environ.get("SANTAWORK_URL")
                           or "http://127.0.0.1:" + (os.environ.get("SANTAWORK_PORT") or os.environ.get("SANTA_DASHBOARD_PORT") or "19898")))
    s.add_argument("--projects-root", default="~/projects")
    s.add_argument("--no-accept-requests", action="store_true")
    s.add_argument("--rotate", action="store_true", help="replace an existing key on the hub and here")
    s.add_argument("--hub-provision", default="~/projects/SantaWork/scripts/agent_bus_provision.py",
                   help="path of agent_bus_provision.py on the hub (~ expanded by the remote shell)")
    s.set_defaults(fn=cmd_join)
    s = sp.add_parser("client-config", help="write client.json (key on STDIN)")
    s.add_argument("--host", required=True)
    s.add_argument("--po-url", required=True)
    s.add_argument("--dashboard-url", required=True)
    s.add_argument("--projects-root", default="~/projects")
    s.add_argument("--no-accept-requests", action="store_true")
    s.set_defaults(fn=cmd_client_config)
    s = sp.add_parser("outbox-recover", help="recover verified prior-key outbox rows or quarantine unverifiable rows")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--verify-previous", action="store_true",
                   help="re-sign outbox rows verified against the previous mail key piped on STDIN")
    g.add_argument("--quarantine", action="store_true",
                   help="inspect or export+remove unverifiable signed outbox rows (dry-run unless --confirm)")
    s.add_argument("--confirm", action="store_true", help="apply --quarantine after exporting to a 0600 file")
    s.add_argument("--dry-run", action="store_true", help="report unverifiable rows without modifying outbox.db")
    s.set_defaults(fn=cmd_outbox_recover)
    sp.add_parser("enable", help="set enabled=true").set_defaults(fn=lambda a: _toggle(True))
    sp.add_parser("disable", help="set enabled=false").set_defaults(fn=lambda a: _toggle(False))
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
