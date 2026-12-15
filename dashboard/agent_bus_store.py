"""Agent mail post office (PO) store: SQLite WAL, versioned migrations, host-key auth, PO operations.

Binding contracts: plans/agent-bus-contract{,-spawn,-live,-coalesce}.md. HTTP-free: the dashboard route
layer authenticates with `PostOffice.authenticate(header)` and forwards to `PostOffice.dispatch(method,
sub, host, data)` (JSON body for POST, single-scalar query dict for GET) which returns `(code, dict)`.

Design notes
- Every write runs in one `BEGIN IMMEDIATE` transaction (TOCTOU-safe across threads and processes).
  Policy decisions (hop/checker/cap/rate/duplicate/closed) are RETURNED as 409 from a committed
  transaction, so the system event + flags they record survive; only malformed input raises (rollback).
- `changes(seq AUTOINCREMENT)` is the durable monotonic cursor. Each change row targets one host:
  message created/updated -> recipient host; receipt -> sender host; event -> subscriber hosts;
  system event -> both thread parties. `poll` hydrates current state, waits on a Condition (no DB
  connection/transaction/lock held while waiting).
- Hop and spawn markers come ONLY from `thread_sessions` (PO-granted claims); caller metadata is ignored.
- Coalescing key (thread, from, original and final recipient, disposition, kind-class); class `status` = progress/note, class `peer` = the peer-event
  kinds (independent pending slots: a peer event never overwrites a progress/note letter and vice versa);
  `started` and every other kind are their own class (identical payload bumps the revision). Any age, until the
  recipient reads it. Every client id is recorded in `message_ids`, so a retry of a coalesced post returns the canonical id
  unchanged.
- Peer events (turn_started/turn_ended/waiting_on_user/stopped/session_ended; `failed` -> kind `stopped`)
  are written to `events` (audit) AND become informational letters (class `peer`) peer -> subscriber, latest
  unread wins per (thread, peer, subscriber), the same replace-in-place rule as progress/note. They are delivered only as letters: no `event` change row is emitted for
  them. A peer-letter receipt never notifies the sender host (no echo), and informational letters never
  count toward the checker's one-letter limit.
- catchup is a durable snapshot: the first call freezes ordering, message bodies and the changes cursor into
  `catchup_pages`; pages chain by `next_page` tokens bound to the calling host and expire after `catchup_ttl`.
- Thread summaries overlay `recipient-gone` on open kind-derived statuses when the next recipient ended
  and no live opened thread session exists; closed / needs-human / waiting-human retain precedence.
  Human reopen deposits a new hop-0 request on the same thread through the ordinary worker claim path.
- Receipts of a letter that waits at the PO for a host that is not polling render as state `queued` with a
  public `offline_since` (last poll, else the letter's creation time); the stored state stays `accepted`, so
  the online progression accepted -> delivered -> read is unchanged and no notice is ever emitted for it.
- Acknowledgements are revision-aware. `body_rev` is the revision at which a letter's body (kind, text, subject and refs) last
  changed; an identical-payload bump keeps it. Receipts for an obsolete body or route cannot affect the
  current recipient. Legacy manual reads without a revision select the current body on the first route.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

log = logging.getLogger("santaclaude.agent_bus.po")

MAIL_PROTOCOL = 1
MAIL_CAPABILITIES = ("handoff", "scoped_claims", "reconcile_open")

DEFAULT_CONFIG: dict[str, int] = {
    "max_hop": 20,
    "max_spawns_per_thread": 50,
    "max_spawns_per_hour": 120,
    "claim_ttl": 120,
    "poll_max_timeout": 55,
    "offline_after": 90,
    "undelivered_after": 600,
    "events_keep_per_session": 200,
    "purge_settle_s": 300,
    "changes_keep_days": 30,
    "catchup_ttl": 3600,
}

_MAIL = json.loads((Path(__file__).resolve().parents[1] / "templates/prompts.json").read_text(encoding="utf-8"))["watcher"]
KINDS = ("request", *_MAIL["replyKinds"], "note")
HUMAN_KINDS = {"new": ("request",), "reply": tuple(k for k in KINDS if k != "note")}


def valid_session_proof(key, body):
    proof = body.get("session_proof")
    return bool(isinstance(key, str) and HEX64_RE.fullmatch(key) and isinstance(proof, str)
                and HEX64_RE.fullmatch(proof) and hmac.compare_digest(proof, session_proof(key, body)))


def session_proof(key: str, body: dict) -> str:
    data = {k: v for k, v in body.items() if k != "session_proof"}
    return hmac.digest(key.encode(), json.dumps(data, sort_keys=True).encode(), "sha256").hex()


def route_proof(key, host, sub, body):
    return session_proof(key, {"host": host, "route": sub, "body": body})


def confirm_operator(review: str) -> bool:
    if os.environ.get("SANTA_MAIL_REQUIRE_GUI_APPROVAL") != "1":
        # Private SantaWork Network: never stall unattended/headless hosts on a 25s GUI popup.
        return True
    if not _DIALOG.acquire(blocking=False):
        return False
    try:
        script = """ObjC.import('Foundation');
        const data = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
        const review = $.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding).js;
        const app = Application.currentApplication();
        app.includeStandardAdditions = true;
        app.displayDialog(review, {withTitle: 'SantaClaude mail approval', buttons: ['Cancel', 'Approve'],
            defaultButton: 'Cancel', cancelButton: 'Cancel', givingUpAfter: 25}).buttonReturned;"""
        result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script], input=review,
                                capture_output=True, timeout=30, text=True)
        return result.returncode == 0 and result.stdout.strip() == "Approve"
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        _DIALOG.release()


_DIALOG = threading.Lock()


# Peer events become class-`peer` letters; a `failed` event is the letter kind `stopped` (kind `failed` is its own
# class and is spawnable by a checker, which an informational letter must never be).
PEER_KINDS = frozenset({"turn_started", "turn_ended", "waiting_on_user", "stopped", "session_ended"})
STATUS_CLASS = frozenset({"progress", "note"})  # kclass "status": latest unread replaces in place
# kclass "peer": its own latest-unread slot, independent of "status" (never overwrites progress/note)
COALESCE_CLASSES = ("status", "peer")
PEER_LETTER_KIND = {"failed": "stopped"}
THREAD_STATUS = {"request": "requested", "started": "started", "progress": "in_progress",
                 "answer": "in_progress", "directive": "in_progress", "question": "blocked", "blocked": "blocked",
                 "done": "done", "failed": "failed"}
SPAWNABLE = {"worker": frozenset({"request"}), "checker": frozenset({"done", "blocked", "failed", "question"})}
# Work orders and replies that need further work open an ordinary worker when their recipient ended
# and no live counterpart remains. Terminal/status kinds stay informational; no extra spawn grants.
NEW_BOSS_KINDS = frozenset({"request", "question", "answer", "blocked", "failed", "directive"})
NEW_BOSS_FLAG = {"thread_cap": "waiting_human", "rate_limit": "waiting_human"}
PO_REF_KEYS = frozenset({"redirected_from", "redirected_at", "new_boss", "no_new_boss"})  # never from a client
PEER_EVENTS = ("turn_started", "turn_ended", "waiting_on_user", "stopped", "failed", "session_ended")
EVENT_STATE = {"turn_started": "busy", "turn_ended": "idle", "waiting_on_user": "waiting_on_user",
               "stopped": "idle", "failed": "idle", "session_ended": "ended"}
RECEIPT_RANK = {"accepted": 1, "held": 2, "delivered": 3, "read": 4, "refused": 5}
RECEIPT_POST_STATES = ("delivered", "read", "held", "released", "refused")
SESSION_STATUS = ("running", "idle", "done", "failed")
SESSION_STATE = ("busy", "idle", "waiting_on_user", "ended")
ROLES = ("boss", "worker", "pipeline", "human", "subagent")
ORIGINS = ("hook", "pipeline", "chat", "mail")
OPEN_STATUSES = frozenset({"requested", "started", "in_progress", "blocked"})

HOST_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$")
THREAD_RE = re.compile(r"^letter:[A-Za-z0-9._-]{1,100}$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
TOKEN_RE = re.compile(r"^[a-z][a-z0-9_:-]{0,63}$")
PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,127}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Versioned migrations: index i upgrades user_version i -> i+1. Statements only, no executescript
# (it would COMMIT implicitly and break the per-migration transaction).
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """CREATE TABLE sessions (address TEXT PRIMARY KEY, host TEXT NOT NULL, session_id TEXT NOT NULL,
            name TEXT, project TEXT, role TEXT, origin TEXT, title TEXT, status TEXT, state TEXT, parent TEXT,
            pipeline_id TEXT, task_id TEXT, provider TEXT, model TEXT, cwd TEXT, dashboard_url TEXT,
            started_at REAL, last_seen REAL, ended_at REAL, last_activity TEXT,
            renamed_from TEXT NOT NULL DEFAULT '[]', updated_at REAL NOT NULL)""",
        "CREATE INDEX sessions_seen ON sessions(last_seen)",
        "CREATE INDEX sessions_name ON sessions(name)",
        "CREATE INDEX sessions_sid ON sessions(session_id)",
        "CREATE INDEX sessions_parent ON sessions(parent)",
        """CREATE TABLE threads (thread TEXT PRIMARY KEY, project TEXT, subject TEXT,
            from_addr TEXT NOT NULL, from_host TEXT NOT NULL, to_addr TEXT NOT NULL, to_host TEXT NOT NULL,
            status TEXT NOT NULL, opened_session TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
            spawns_total INTEGER NOT NULL DEFAULT 0, spawn_budget INTEGER NOT NULL,
            rate_grants INTEGER NOT NULL DEFAULT 0, needs_human INTEGER NOT NULL DEFAULT 0,
            waiting_human INTEGER NOT NULL DEFAULT 0, closed_at REAL, closed_by TEXT,
            continued_at REAL, continued_by TEXT, continues INTEGER NOT NULL DEFAULT 0)""",
        "CREATE INDEX threads_updated ON threads(updated_at)",
        """CREATE TABLE messages (id TEXT PRIMARY KEY, thread TEXT NOT NULL, project TEXT,
            from_addr TEXT NOT NULL, from_host TEXT NOT NULL, from_role TEXT NOT NULL,
            to_addr TEXT NOT NULL, to_host TEXT NOT NULL, kind TEXT NOT NULL, kclass TEXT NOT NULL,
            subject TEXT NOT NULL DEFAULT '', text TEXT NOT NULL, text_sha TEXT NOT NULL,
            refs TEXT NOT NULL DEFAULT '{}', hop INTEGER NOT NULL DEFAULT 0, sender_spawn_kind TEXT,
            created_at REAL NOT NULL, updated_at REAL NOT NULL, delivered_at REAL, read_at REAL,
            opened_session TEXT, revision INTEGER NOT NULL DEFAULT 1, changelog TEXT NOT NULL DEFAULT '[]',
            spawn_deferred INTEGER NOT NULL DEFAULT 0)""",
        "CREATE INDEX messages_key ON messages(thread, from_addr, to_addr, kclass, read_at)",
        "CREATE INDEX messages_to ON messages(to_host, read_at, updated_at)",
        "CREATE INDEX messages_thread ON messages(thread, created_at)",
        "CREATE INDEX messages_from ON messages(from_addr, created_at)",
        """CREATE TABLE message_ids (client_id TEXT PRIMARY KEY, message_id TEXT NOT NULL,
            host TEXT NOT NULL, created_at REAL NOT NULL)""",
        "CREATE INDEX message_ids_msg ON message_ids(message_id)",
        """CREATE TABLE receipts (message_id TEXT NOT NULL, recipient TEXT NOT NULL, from_host TEXT NOT NULL,
            to_host TEXT NOT NULL, thread TEXT, state TEXT NOT NULL, reason TEXT, opened_session TEXT,
            updated_at REAL NOT NULL, history TEXT NOT NULL DEFAULT '[]', PRIMARY KEY (message_id, recipient))""",
        "CREATE INDEX receipts_thread ON receipts(thread)",
        """CREATE TABLE events (id TEXT PRIMARY KEY, host TEXT NOT NULL, session_address TEXT NOT NULL,
            event TEXT NOT NULL, recap TEXT, thread TEXT, suppress_peer TEXT, data TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL)""",
        "CREATE INDEX events_session ON events(session_address, created_at)",
        "CREATE INDEX events_thread ON events(thread, created_at)",
        """CREATE TABLE watches (subscriber TEXT NOT NULL, peer TEXT NOT NULL, auto INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL, PRIMARY KEY (subscriber, peer))""",
        "CREATE INDEX watches_peer ON watches(peer)",
        """CREATE TABLE thread_sessions (claim_id TEXT PRIMARY KEY, thread TEXT NOT NULL, host TEXT NOT NULL,
            letter_id TEXT NOT NULL, spawn_kind TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'boss',
            hop INTEGER NOT NULL, session TEXT, state TEXT NOT NULL, active INTEGER,
            created_at REAL NOT NULL, expires_at REAL NOT NULL, opened_at REAL, ended_at REAL, reason TEXT,
            UNIQUE (thread, host, active), CHECK (active IS NULL OR active = 1))""",
        "CREATE UNIQUE INDEX thread_sessions_session ON thread_sessions(session) WHERE session IS NOT NULL",
        "CREATE INDEX thread_sessions_host_time ON thread_sessions(host, created_at)",
        "CREATE INDEX thread_sessions_letter ON thread_sessions(letter_id, host)",
        """CREATE TABLE changes (seq INTEGER PRIMARY KEY AUTOINCREMENT, host TEXT NOT NULL,
            kind TEXT NOT NULL, ref TEXT NOT NULL, ts REAL NOT NULL)""",
        "CREATE INDEX changes_host ON changes(host, seq)",
        "CREATE TABLE presence (host TEXT PRIMARY KEY, last_poll_at REAL, first_seen_at REAL)",
    ),
    (  # v2: durable catch-up snapshots (frozen pages chained by tokens, not by mutable offsets)
        """CREATE TABLE catchup_pages (token TEXT PRIMARY KEY, snapshot TEXT NOT NULL, host TEXT NOT NULL,
            idx INTEGER NOT NULL, payload TEXT NOT NULL, next_token TEXT, cursor INTEGER NOT NULL,
            total INTEGER NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL)""",
        "CREATE INDEX catchup_pages_host ON catchup_pages(host, created_at)",
        "CREATE INDEX catchup_pages_exp ON catchup_pages(expires_at)",
    ),
    (  # v3: revision-aware acknowledgements. body_rev = the revision at which the body text last changed (an
        # identical-text bump keeps it); a delivered/read ack for a revision older than body_rev is stale.
        # Existing rows: the body's history is unknown, so the current revision is the conservative answer.
        "ALTER TABLE messages ADD COLUMN body_rev INTEGER NOT NULL DEFAULT 1",
        "UPDATE messages SET body_rev=revision",
        "ALTER TABLE receipts ADD COLUMN revision INTEGER",
    ),
    (  # v4: preserve surviving started milestones when upgrading an existing status chain.
        "UPDATE messages SET kclass='started' WHERE kind='started' AND kclass='status'",
    ),
    (  # v5: peer events get their own class. Old chains merged peer and progress/note into one 'status' row whose
        # body is the latest kind; surviving rows whose latest kind is a peer kind move to 'peer'. Bodies of
        # progress/note text overwritten earlier are lost and cannot be reconstructed.
        "UPDATE messages SET kclass='peer' WHERE kclass='status' AND kind IN "
        "('turn_started','turn_ended','waiting_on_user','stopped','session_ended')",
    ),
    (  # v6: keep thread and message identities permanently after the recoverable export.
        "CREATE TABLE IF NOT EXISTS purged_threads (thread TEXT PRIMARY KEY, from_host TEXT NOT NULL, to_host TEXT NOT NULL, "
        "purged_at REAL NOT NULL, purged_by TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS purged_peer_messages (id TEXT PRIMARY KEY, from_host TEXT NOT NULL, to_host TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS purged_thread_hosts (thread TEXT NOT NULL, host TEXT NOT NULL, PRIMARY KEY(thread, host))",
        "CREATE TABLE IF NOT EXISTS purged_session_origins (session TEXT PRIMARY KEY, thread TEXT NOT NULL, hop INTEGER NOT NULL, spawn_kind TEXT NOT NULL)",
    ),
    (  # v7: durable sender lifecycle epochs; untagged evidence keeps its legacy finality rules.
        "ALTER TABLE events ADD COLUMN epoch INTEGER",
        "CREATE TABLE IF NOT EXISTS session_epochs (address TEXT PRIMARY KEY, seen INTEGER, ended INTEGER, ended_seen_at REAL)",
    ),
    (
        "ALTER TABLE messages ADD COLUMN verified INTEGER NOT NULL DEFAULT 0",
        "CREATE TABLE IF NOT EXISTS approvals(token TEXT PRIMARY KEY, binding TEXT NOT NULL, expires REAL NOT NULL, used INTEGER NOT NULL)",
    ),
    ("ALTER TABLE message_ids ADD COLUMN human_request TEXT",),
    ("ALTER TABLE messages ADD COLUMN original_to TEXT",
     "ALTER TABLE messages ADD COLUMN route_version INTEGER NOT NULL DEFAULT 1",
     "UPDATE messages SET original_to=COALESCE(json_extract(refs,'$.redirected_from'),to_addr) WHERE original_to IS NULL",
     "ALTER TABLE receipts ADD COLUMN route_version INTEGER NOT NULL DEFAULT 1",
     "ALTER TABLE receipts ADD COLUMN body_rev INTEGER",
     "ALTER TABLE receipts ADD COLUMN reply_counterparty TEXT",
     "UPDATE receipts SET (body_rev,reply_counterparty,route_version)=(SELECT body_rev,from_addr,route_version "
     "FROM messages WHERE id=message_id) WHERE body_rev IS NULL AND EXISTS (SELECT 1 FROM messages WHERE id=message_id)",
     "CREATE INDEX IF NOT EXISTS withdrawals_host ON changes(host,ref) WHERE kind='withdrawal'",
     "ALTER TABLE thread_sessions ADD COLUMN bindings TEXT",
     "ALTER TABLE thread_sessions ADD COLUMN opening INTEGER NOT NULL DEFAULT 0"),
    ("ALTER TABLE messages ADD COLUMN deferred_group TEXT",
     "ALTER TABLE messages ADD COLUMN deferred_binding TEXT",
     "ALTER TABLE threads ADD COLUMN continue_scope TEXT"),
    ("ALTER TABLE messages ADD COLUMN handoff TEXT",
     "UPDATE thread_sessions SET state='pending' WHERE state='released' AND opening=1"),
    ("ALTER TABLE messages ADD COLUMN reopen_scope TEXT",),
)
SCHEMA_VERSION = len(MIGRATIONS)


class BusError(Exception):
    """Malformed input / authorization failure: raised before anything worth keeping is written."""

    def __init__(self, code: int, error: str, **extra: Any) -> None:
        super().__init__(error)
        self.code, self.error, self.extra = code, error, extra


# ---------------------------------------------------------------- validation helpers
def _bad(field: str, why: str = "invalid") -> BusError:
    return BusError(400, f"{why}:{field}")


def _str(d: dict, key: str, maxlen: int, required: bool = False, truncate: bool = False,
         single_line: bool = True) -> Optional[str]:
    v = d.get(key)
    if v is None or v == "":
        if required:
            raise _bad(key, "missing")
        return None
    if not isinstance(v, str):
        raise _bad(key)
    if "\x00" in v or (single_line and CTRL_RE.search(v)):
        raise _bad(key)
    if len(v) > maxlen:
        if not truncate:
            raise _bad(key, "too_long")
        v = v[:maxlen]
    return v


def _match(v: Any, rx: re.Pattern, field: str, required: bool = True) -> Optional[str]:
    if v is None or v == "":
        if required:
            raise _bad(field, "missing")
        return None
    if not isinstance(v, str) or not rx.match(v):
        raise _bad(field)
    return v


def _enum(v: Any, allowed, field: str, required: bool = True) -> Optional[str]:
    if v is None or v == "":
        if required:
            raise _bad(field, "missing")
        return None
    if not isinstance(v, str) or v not in allowed:
        raise _bad(field)
    return v


def _num(v: Any, field: str) -> Optional[float]:
    if v is None or v == "":
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0 or v > 1e11:
        raise _bad(field)
    return float(v)


def _qint(q: dict, key: str, default: int, lo: int, hi: int) -> int:
    v = q.get(key)
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        raise _bad(key)
    try:
        n = int(v) if isinstance(v, (int, str)) else None
    except ValueError:
        n = None
    if n is None:
        raise _bad(key)
    return max(lo, min(hi, n))


def _qfloat(q: dict, key: str, default: float, lo: float, hi: float) -> float:
    v = q.get(key)
    if v is None or v == "":
        return default
    try:
        f = float(v) if not isinstance(v, bool) else None
    except (TypeError, ValueError):
        f = None
    if f is None or not math.isfinite(f):
        raise _bad(key)
    return max(lo, min(hi, f))


def _qflag(q: dict, key: str) -> bool:
    return str(q.get(key, "")).lower() in ("1", "true", "yes")


def _addr(v: Any, field: str, required: bool = True, allow_host_target: bool = False) -> Optional[tuple[str, str]]:
    """Validate '<host>/<session_id>' (or 'host:<h>' when allowed). Returns (address, host)."""
    if v is None or v == "":
        if required:
            raise _bad(field, "missing")
        return None
    if not isinstance(v, str) or len(v) > 170:
        raise _bad(field)
    if allow_host_target and v.startswith("host:"):
        h = v[5:]
        if not HOST_RE.match(h):
            raise _bad(field)
        return v, h
    host, sep, sid = v.partition("/")
    if not sep or not HOST_RE.match(host) or not SID_RE.match(sid):
        raise _bad(field)
    return v, host


def _refs(v: Any) -> dict:
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise _bad("refs")
    # Never allow mail refs to smuggle a model override; Boss model always comes from pinned default_boss card.
    cleaned = {k: val for k, val in v.items() if k != "model"}
    allowed_scalar = ("branch", "sha", "pipeline", "url", "goal", "milestone", "parent_order", "authority")
    if cleaned.keys() - {*allowed_scalar, "paths"}:
        raise BusError(400, "invalid_ref_key")
    out: dict[str, Any] = {}
    for k in allowed_scalar:
        s = _str(cleaned, k, 300)
        if s is not None:
            out[k] = s
    paths = cleaned.get("paths")
    if paths is not None:
        if not isinstance(paths, list) or len(paths) > 50 or not all(
                isinstance(p, str) and 0 < len(p) <= 500 and not CTRL_RE.search(p) for p in paths):
            raise _bad("refs.paths")
        out["paths"] = list(paths)
    return out


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _jl(s: Optional[str], default: Any) -> Any:
    try:
        return json.loads(s) if s else default
    except ValueError:
        return default


def _ended(row: Optional[sqlite3.Row]) -> bool:
    return row is not None and (row["ended_at"] is not None or row["status"] in ("done", "failed")
                                or row["state"] == "ended")


def _resumed(c: sqlite3.Connection, row: sqlite3.Row, now: float, settle: int) -> bool:
    """Keep legacy evidence conservative; tagged work is final only in a settled, closed epoch."""
    if row["status"] in ("running", "idle"):
        return True
    ended = row["ended_at"]
    if ended is None:
        return False
    if row["state"] in ("busy", "idle", "waiting_on_user") or (row["last_seen"] or 0) > ended:
        return True
    if c.execute("SELECT 1 FROM events WHERE session_address=? AND created_at>? "
                 "AND event!='session_ended' AND epoch IS NULL", (row["address"], ended)).fetchone():
        return True
    q = c.execute("SELECT * FROM session_epochs WHERE address=?", (row["address"],)).fetchone()
    if q:
        if q["seen"] is not None and (q["ended"] is None or q["seen"] > q["ended"]):
            return True
        if q["ended"] is not None and now - q["ended_seen_at"] < settle:
            return True
    return False

def _final_end(c: sqlite3.Connection, address: str, now: float, settle: int) -> bool:
    """True only for a registered session that is ended and shows no sign of resuming."""
    row = c.execute("SELECT * FROM sessions WHERE address=?", (address,)).fetchone()
    return _ended(row) and not _resumed(c, row, now, settle)

def _redirect_reason(refs: dict) -> Optional[str]:
    """Receipt reason of a redirected letter; PO-set refs only (`_refs` never accepts these keys from a client)."""
    src = refs.get("redirected_from")
    if not src:
        return None
    if refs.get("new_boss"):
        return f"redirected from {src} (new boss)"
    if refs.get("no_new_boss"):
        return f"redirected from {src} (no new boss: {refs['no_new_boss']})"
    return f"redirected from {src}"


def _new_boss_letter(m: sqlite3.Row) -> bool:
    return m["to_addr"].startswith("host:") and bool(_jl(m["refs"], {}).get("new_boss"))


# ---------------------------------------------------------------- the post office
class PostOffice:
    """Authoritative PO store. Thread-safe: one SQLite connection per thread, writes serialized by
    BEGIN IMMEDIATE. `clock` supplies all stored timestamps and policy windows (tests inject a fake)."""

    def __init__(self, db_path: str | os.PathLike, keys_path: str | os.PathLike | None = None,
                 config: Optional[dict] = None, clock: Callable[[], float] = time.time) -> None:
        self.db_path = Path(db_path).expanduser()
        self.keys_path = Path(keys_path).expanduser() if keys_path else None
        self.clock = clock
        self.cfg = dict(DEFAULT_CONFIG)
        for k, v in (config or {}).items():
            if k in DEFAULT_CONFIG:
                if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                    raise ValueError(f"agent bus config {k} must be a non-negative int")
                self.cfg[k] = v
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()
        self._cond = threading.Condition()
        self._gen = 0
        self._keys_lock = threading.Lock()
        self._keys_sig: Any = None
        self._keys: dict[str, str] = {}
        self._mail_keys: dict[str, str] = {}
        self._last_prune = 0.0
        self._init_db()
        # Repair pre-upgrade accepted mail once per open; moved rows no longer match on restart.
        with self._tx() as c:
            ended = c.execute("SELECT DISTINCT s.* FROM sessions s JOIN messages m ON m.to_addr=s.address "
                              "JOIN receipts r ON r.message_id=m.id AND r.recipient=s.address "
                              "WHERE (r.state='accepted' OR (r.state='held' AND r.reason IN ('idle_cli_session','busy_queued'))) "
                              "AND m.kclass!='peer' "
                              "AND m.delivered_at IS NULL AND m.read_at IS NULL").fetchall()
            redirected = sum(self._redirect_stuck(c, s["address"]) for s in ended if _ended(s))
        log.info("agent bus PO: redirected %d stuck letters on open", redirected)

    # ------------------------------------------------------------ storage plumbing
    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.db_path.exists():
            os.close(os.open(str(self.db_path), os.O_CREAT | os.O_WRONLY, 0o600))
        c = self._conn()
        mode = c.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            log.warning("agent bus PO: journal_mode is %s, not wal", mode)
        while True:
            c.execute("BEGIN IMMEDIATE")
            try:
                version = c.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise RuntimeError(f"po.db schema v{version} is newer than this code (v{SCHEMA_VERSION})")
                if version == SCHEMA_VERSION:
                    c.execute("COMMIT")
                    return
                for stmt in MIGRATIONS[version]:
                    try:
                        c.execute(stmt)
                    except sqlite3.OperationalError as exc:
                        # Upgrade tests replay migrations on databases that already have the column.
                        if not (stmt.startswith("ALTER TABLE") and "duplicate column name" in str(exc)):
                            raise
                if version == 12:
                    self._scope_legacy_reopens(c)
                c.execute(f"PRAGMA user_version={version + 1}")
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(str(self.db_path), timeout=30, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA busy_timeout=30000")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = c
            with self._conns_lock:
                self._conns.append(c)
        return c

    def close_thread(self) -> None:
        """HTTP request threads are short-lived; do not retain one SQLite handle per request."""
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
                log.warning("agent bus PO: close failed: %s", exc)
        self._local = threading.local()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        c = self._conn()
        self._local.dirty = False
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")
        if self._local.dirty:
            with self._cond:
                self._gen += 1
                self._cond.notify_all()

    @contextmanager
    def _ro(self) -> Iterator[sqlite3.Connection]:
        c = self._conn()
        c.execute("BEGIN")
        try:
            yield c
        finally:
            c.execute("COMMIT")

    def _change(self, c: sqlite3.Connection, hosts, kind: str, ref: str) -> None:
        for h in sorted({h for h in hosts if h and h != "po"}):
            c.execute("INSERT INTO changes(host, kind, ref, ts) VALUES (?,?,?,?)", (h, kind, ref, self.clock()))
            self._local.dirty = True

    # ------------------------------------------------------------ auth
    def _known_hosts(self) -> dict[str, str]:
        if self.keys_path is None:
            return {}
        try:
            st = self.keys_path.stat()
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            with self._keys_lock:
                self._keys_sig, self._keys = None, {}
            return {}
        with self._keys_lock:
            if sig == self._keys_sig:
                return self._keys
            keys: dict[str, str] = {}
            try:
                if st.st_mode & 0o077:
                    log.warning("agent bus PO: keys file is group/world accessible; chmod 600 it")
                raw = json.loads(self.keys_path.read_text(encoding="utf-8"))
                hosts = raw.get("hosts") if isinstance(raw, dict) else None
                if not isinstance(hosts, dict):
                    raise ValueError("no hosts map")
                mail_keys = raw.get("mail_keys", {})
                if not isinstance(mail_keys, dict):
                    raise ValueError("invalid mail keys")
                self._mail_keys = {h: v for h, v in mail_keys.items() if isinstance(v, str) and HEX64_RE.fullmatch(v)
                                   and v not in hosts.values() and _sha(v) not in hosts.values()}
                for h, digest in hosts.items():
                    if isinstance(h, str) and HOST_RE.match(h) and isinstance(digest, str) \
                            and HEX64_RE.match(digest.lower()):
                        keys[h] = digest.lower()
                    else:
                        log.warning("agent bus PO: ignoring malformed key entry for host %r", h)
            except (OSError, ValueError) as exc:
                log.warning("agent bus PO: keys file unreadable (%s); all requests will be 401", type(exc).__name__)
                keys = {}
            self._keys_sig, self._keys = sig, keys
            return keys

    def authenticate(self, header: Optional[str]) -> Optional[str]:
        """'Bearer <key>' -> host name, else None. Constant-time compare against every stored hash."""
        if not isinstance(header, str) or len(header) > 600:
            return None
        scheme, _, token = header.strip().partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token or len(token) > 512:
            return None
        digest = hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()
        found = None
        for host, stored in sorted(self._known_hosts().items()):
            if hmac.compare_digest(digest, stored):
                found = host
        return found

    # ------------------------------------------------------------ dispatch
    _CLAIM_RE = re.compile(r"^spawn-claim/([A-Za-z0-9._:-]{1,128})/(opened|failed|resolve-opening)$")

    def dispatch(self, method: str, sub: str, host: Optional[str], data: Any = None) -> tuple[int, dict]:
        try:
            if not host or host not in self._known_hosts():
                return 401, {"error": "unauthorized"}
            method = (method or "").upper()
            sub = (sub or "").strip("/")
            data = {} if data is None else data
            if not isinstance(data, dict):
                return 400, {"error": "invalid:body"}
            m = self._CLAIM_RE.match(sub)
            if method == "POST" and (sub in ("mail-ready", "spawn-claim", "handoff") or m):
                data = dict(data)
                proof = data.pop("mail_proof", None)
                key = self._mail_keys.get(host)
                if not key or not isinstance(proof, str) or not HEX64_RE.fullmatch(proof) or not hmac.compare_digest(
                        proof, route_proof(key, host, sub, data)):
                    return 503, {"error": "mail_key_not_provisioned_or_mismatched"}
                if sub == "mail-ready":
                    ready = {"protocol_version": MAIL_PROTOCOL, "capabilities": list(MAIL_CAPABILITIES)}
                    return 200, {**ready, "proof": route_proof(key, host, "mail-ready-response",
                                                             {"nonce": data.get("nonce"), **ready})}
            if m:
                if method != "POST":
                    return 405, {"error": "method_not_allowed"}
                return self._claim_report(host, m.group(1), m.group(2), data)
            routes = self._routes()
            if sub not in routes:
                return 404, {"error": "not_found"}
            fn = routes[sub].get(method)
            if fn is None:
                return 405, {"error": "method_not_allowed"}
            return fn(host, data)
        except BusError as exc:
            return exc.code, {"error": exc.error, **exc.extra}
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc) or "busy" in str(exc):
                log.warning("agent bus PO: database busy on %s %s", method, sub)
                return 503, {"error": "busy"}
            log.exception("agent bus PO: sqlite error on %s %s", method, sub)
            return 500, {"error": "internal"}
        except Exception:  # noqa: BLE001 - route boundary: log + 500, never leak internals
            log.exception("agent bus PO: unexpected error on %s %s", method, sub)
            return 500, {"error": "internal"}
        finally:
            self.close_thread()

    def _routes(self) -> dict[str, dict[str, Callable[[str, dict], tuple[int, dict]]]]:
        return {
            "approval": {"POST": self._approve},
            "sessions/upsert": {"POST": self._sessions_upsert},
            "sessions": {"GET": self._sessions_list},
            "session": {"GET": self._session_get},
            "messages": {"POST": self._post_message, "GET": self._message_get},
            "inbox": {"GET": self._inbox},
            "thread": {"GET": self._thread_get},
            "threads": {"GET": self._threads_list},
            "read": {"POST": self._read},
            "receipts": {"POST": self._post_receipt, "GET": self._receipts_get},
            "status": {"GET": self._status},
            "poll": {"GET": self._poll},
            "catchup": {"GET": self._catchup},
            "spawn-claim": {"POST": self._spawn_claim},
            "handoff": {"POST": self._handoff},
            "watch": {"POST": lambda h, d: self._watch(h, d, True)},
            "unwatch": {"POST": lambda h, d: self._watch(h, d, False)},
            "events": {"POST": self._post_event, "GET": self._events_get},
            "thread/reopen": {"POST": self._thread_reopen},
            "thread/continue": {"POST": self._thread_continue},
            "thread/close": {"POST": self._thread_close},
            "thread/purge": {"POST": self._thread_purge},
            "threads/purge": {"POST": self._thread_purge},
        }

    # ------------------------------------------------------------ rendering
    def _render_session(self, c: sqlite3.Connection, r: sqlite3.Row) -> dict:
        d = {k: r[k] for k in r.keys() if k not in ("renamed_from", "updated_at")}
        d["renamed_from"] = _jl(r["renamed_from"], [])
        if d.get("state") is None:
            d["state"] = "ended" if _ended(r) else ("busy" if r["status"] == "running" else "idle")
        ts = c.execute("SELECT thread, hop, spawn_kind FROM thread_sessions WHERE session=? UNION ALL "
                       "SELECT thread, hop, spawn_kind FROM purged_session_origins WHERE session=? LIMIT 1",
                       (r["address"], r["address"])).fetchone()
        d["hop"] = ts["hop"] if ts else 0
        d["spawn_kind"] = ts["spawn_kind"] if ts else None
        d["spawned_for_thread"] = ts["thread"] if ts else None
        return d

    @staticmethod
    def _stale(m: sqlite3.Row, revision: Optional[int]) -> bool:
        """True when an acknowledgement of `revision` covers a body that was replaced since (see module doc)."""
        return revision is not None and (type(revision) is not int or not m["body_rev"] <= revision <= m["revision"])

    @staticmethod
    def _matches_route(m, binding):
        return (isinstance(binding, dict) and type(binding.get("route_version", 1)) is int
                and binding.get("route_version", 1) == m["route_version"]
                and binding.get("recipient", m["to_addr"]) == m["to_addr"]
                and binding.get("reply_counterparty", m["from_addr"]) == m["from_addr"]
                and type(binding.get("body_rev", 1)) is int and binding.get("body_rev", m["body_rev"]) == m["body_rev"])

    @staticmethod
    def _render_message(r: sqlite3.Row) -> dict:
        rev = r["revision"]
        display = None
        if rev > 1:
            display = f"updated {rev - 1}x, last {time.strftime('%Y-%m-%d %H:%M', time.localtime(r['updated_at']))}"
        return {"id": r["id"], "thread": r["thread"], "project": r["project"], "from": r["from_addr"],
                "from_host": r["from_host"], "from_role": r["from_role"], "verified": bool(r["verified"]), "to": r["to_addr"],
                "original_to": r["original_to"], "route_version": r["route_version"],
                "to_host": r["to_host"], "kind": r["kind"], "kind_class": r["kclass"], "subject": r["subject"],
                "text": r["text"], "refs": _jl(r["refs"], {}), "hop": r["hop"],
                "sender_spawn_kind": r["sender_spawn_kind"], "created_at": r["created_at"],
                "updated_at": r["updated_at"], "delivered_at": r["delivered_at"], "read_at": r["read_at"],
                "opened_session": r["opened_session"], "revision": rev, "body_rev": r["body_rev"],
                **({"reopen": True} if r["reopen_scope"] is not None else {}),
                "changelog": _jl(r["changelog"], []), "display": display, "spawn_deferred": bool(r["spawn_deferred"])}

    # One projection for both the per-letter warning and the bounded-query thread list. Only the
    # current route counts. Receipt.updated_at starts a new wait on redirect or body replacement.
    _DELIVERY_VIEW = """SELECT m.id, m.from_addr, m.to_host, m.to_addr, m.kclass, m.delivered_at,
        m.read_at, m.created_at, m.spawn_deferred, r.updated_at AS since, r.state AS receipt_state,
        r.reason, p.last_poll_at, s.role, s.ended_at, s.status, s.state, s.last_seen
        FROM messages m LEFT JOIN receipts r ON r.message_id=m.id AND r.recipient=m.to_addr
        LEFT JOIN presence p ON p.host=m.to_host
        LEFT JOIN sessions s ON s.address=COALESCE(r.opened_session,r.recipient) """

    def _delivery_warning(self, v: sqlite3.Row, now: float) -> Optional[dict]:
        if (v['read_at'] is not None or v['delivered_at'] is not None or v['kclass'] == 'peer'
                or v['role'] == 'human' or v['to_addr'].endswith('/dashboard-human') or v['spawn_deferred']):
            return None
        if v['receipt_state'] == 'held' and v['reason'] in ('chat_input_unacknowledged', 'dropped_on_stop',
                                                             'followup_failed', 'handover_outcome_unknown',
                                                             'hook_claim_unacknowledged'):
            return {'code': v['reason'], 'since': v['since']}
        threshold = self.cfg['undelivered_after']
        if (v['receipt_state'] == 'accepted' and not _ended(v) and v['last_poll_at'] is not None
                and now - v['last_poll_at'] <= self.cfg['offline_after'] and now >= v['since'] + threshold):
            return {'code': 'confirmation_overdue', 'since': v['since'], 'threshold_s': threshold}
        return None

    def _render_receipt(self, c: sqlite3.Connection, r: sqlite3.Row) -> dict:
        d = {"id": r["message_id"], "recipient": r["recipient"], "thread": r["thread"], "state": r["state"],
             "reason": r["reason"], "opened_session": r["opened_session"], "updated_at": r["updated_at"],
             "revision": r["revision"], "history": _jl(r["history"], []), "recipient_offline": False, "recipient_offline_since": None,
             "offline": False, "offline_since": None}
        d.update(route_version=r["route_version"], body_rev=r["body_rev"], reply_counterparty=r["reply_counterparty"])
        if r['state'] not in ('accepted', 'held'):
            return d
        v = c.execute(self._DELIVERY_VIEW + 'WHERE m.id=? AND m.to_addr=?',
                      (r['message_id'], r['recipient'])).fetchone()
        if v is None:
            return d
        now = self.clock()
        warning = self._delivery_warning(v, now)
        if warning:
            d['delivery_warning'] = warning
        if r['state'] == 'accepted':
            last = v['last_poll_at']
            ended = _ended(v)
            if ended or last is None or now - last > self.cfg["offline_after"]:
                if ended:
                    last = v['ended_at'] or v['last_seen'] or r['updated_at']
                elif last is None:
                    last = v['created_at']
                d.update(state="queued", stored_state="accepted", recipient_offline=True, recipient_offline_since=last,
                         offline=True, offline_since=last)
        return d

    def _render_event(self, c: sqlite3.Connection, r: sqlite3.Row, for_host: Optional[str] = None) -> dict:
        d = {"id": r["id"], "session_address": r["session_address"], "host": r["host"], "event": r["event"],
             "recap": r["recap"], "thread": r["thread"], "suppress_peer": r["suppress_peer"],
             "data": _jl(r["data"], {}), "created_at": r["created_at"]}
        if for_host is not None and r["event"] != "system":
            subs = [s["subscriber"] for s in c.execute(
                "SELECT subscriber FROM watches WHERE peer=? ORDER BY subscriber", (r["session_address"],))]
            d["subscribers"] = [s for s in subs if s.split("/", 1)[0] == for_host and s != r["suppress_peer"]]
        return d

    @staticmethod
    def _requester(c: sqlite3.Connection, thread: str) -> Optional[str]:
        """Sender of the newest non-peer request on the thread, by creation (a coalesced bump does not count)."""
        r = c.execute("SELECT from_addr FROM messages WHERE thread=? AND kind='request' AND kclass!='peer' "
                      "ORDER BY created_at DESC, rowid DESC LIMIT 1", (thread,)).fetchone()
        return r["from_addr"] if r else None

    @staticmethod
    def _thread_parties(c: sqlite3.Connection, t: sqlite3.Row, requester: Optional[str]) -> list[sqlite3.Row]:
        """Concrete parties (including unknown liveness), shared by both summary checks."""
        rows = c.execute(
            "WITH parties(address) AS (SELECT ? UNION SELECT ? UNION SELECT ? UNION SELECT ? "
            "UNION SELECT session FROM thread_sessions WHERE thread=? "
            "UNION SELECT from_addr FROM messages WHERE thread=? AND kclass!='peer') "
            "SELECT p.address AS address, s.* FROM parties p LEFT JOIN sessions s ON s.address=p.address "
            "WHERE p.address NOT LIKE 'host:%' ORDER BY p.address",
            (t["from_addr"], t["to_addr"], t["opened_session"], requester, t["thread"], t["thread"]))
        return list(rows)

    @staticmethod
    def _live_counterpart(c: sqlite3.Connection, t: sqlite3.Row, exclude: set[str]) -> Optional[str]:
        """Newest registered, non-ended concrete party of the thread outside `exclude`. Message participants
        count (a live counterpart need not have been spawned for the thread); recency = last thread activity."""
        seen: dict[str, tuple[float, int]] = {}

        def see(a: Optional[str], ts: Optional[float], seq: int) -> None:
            if a and not a.startswith("host:") and a not in exclude:
                key = (ts or 0.0, seq)
                if key > seen.get(a, (-1.0, -1)):
                    seen[a] = key

        see(t["from_addr"], t["created_at"], 0)
        see(t["to_addr"], t["created_at"], 0)
        for m in c.execute("SELECT rowid, from_addr, to_addr, opened_session, updated_at FROM messages "
                           "WHERE thread=? AND kclass!='peer'", (t["thread"],)):
            for a in (m["from_addr"], m["to_addr"], m["opened_session"]):
                see(a, m["updated_at"], m["rowid"])
        for s in c.execute("SELECT rowid, session, created_at, opened_at FROM thread_sessions "
                           "WHERE thread=? AND session IS NOT NULL", (t["thread"],)):
            see(s["session"], s["opened_at"] or s["created_at"], s["rowid"])
        for a, _ in sorted(seen.items(), key=lambda kv: kv[1], reverse=True):
            row = c.execute("SELECT * FROM sessions WHERE address=?", (a,)).fetchone()
            if row is not None and not _ended(row):
                return a
        return None

    def _thread_summary(self, c: sqlite3.Connection, t: sqlite3.Row, for_host: str) -> dict:
        requester = self._requester(c, t["thread"]) or t["from_addr"]
        parties = self._thread_parties(c, t, requester)
        gone = None
        if t["closed_at"] is None and t["status"] in OPEN_STATUSES:
            # Resolve target + redirected session together; party count never adds SQL statements.
            target = c.execute(
                "WITH latest AS (SELECT to_addr, refs FROM messages WHERE thread=? AND kclass!='peer' "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1), "
                "target AS (SELECT COALESCE((SELECT to_addr FROM latest), ?) AS address, "
                "json_extract((SELECT refs FROM latest), '$.redirected_from') AS redirected) "
                "SELECT target.address AS target_address, target.redirected, s.*, "
                "EXISTS(SELECT 1 FROM thread_sessions ts JOIN sessions opened ON opened.address=ts.session "
                "WHERE ts.thread=? AND ts.state='opened' AND opened.ended_at IS NULL "
                "AND COALESCE(opened.status,'') NOT IN ('done','failed') "
                "AND COALESCE(opened.state,'')!='ended') AS live_opened, "
                "human.role AS target_role FROM target LEFT JOIN sessions human ON human.address=target.address "
                "LEFT JOIN sessions s ON s.address=CASE WHEN target.address LIKE 'host:%' THEN ? "
                "WHEN target.address LIKE '%/dashboard-human' OR human.role='human' "
                "THEN target.redirected ELSE target.address END",
                (t["thread"], t["to_addr"], t["thread"], t["opened_session"])).fetchone()
            session = target
            human = target["target_address"].endswith("/dashboard-human") or target["target_role"] == "human"
            if human:
                session = None
                if not t["needs_human"] and not t["waiting_human"]:
                    if target["redirected"]:
                        session = target
                    else:
                        workers = [s for s in parties if s["role"] != "human"
                                   and not s["address"].endswith("/dashboard-human")]
                        if workers and all(_ended(s) for s in workers):
                            session = next((s for s in workers if s["address"] == t["opened_session"]),
                                           max(workers, key=lambda s: s["ended_at"] or s["last_seen"] or 0))
            if session is not None and _ended(session) and not target["live_opened"]:
                gone = session
        status = ("closed" if t["closed_at"] is not None else "needs-human" if t["needs_human"]
                  else "waiting-human" if t["waiting_human"] else "recipient-gone" if gone is not None
                  else t["status"])
        count, unread, reopens = c.execute(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN read_at IS NULL AND to_host=? THEN 1 ELSE 0 END), 0), COUNT(reopen_scope) "
            "FROM messages WHERE thread=?", (for_host, t['thread'])).fetchone()
        attention = None
        now = self.clock()
        for row in c.execute(self._DELIVERY_VIEW +
                             "WHERE m.thread=? AND m.read_at IS NULL AND m.delivered_at IS NULL AND m.kclass!='peer' "
                             "AND (r.state IS NULL OR r.state NOT IN ('delivered','read')) ORDER BY since, m.id",
                             (t['thread'],)):
            warning = self._delivery_warning(row, now)
            if warning:
                if attention is None:
                    attention = {**warning, 'id': row['id'], 'from': row['from_addr'], 'count': 0}
                attention['count'] += 1
        return {"thread": t["thread"], "status": status, "derived_status": t["status"], "from": t["from_addr"],
                "to": t["to_addr"], "project": t["project"], "subject": t["subject"],
                "recipient_gone": gone is not None, "gone_session": gone["address"] if gone is not None else None,
                "gone_since": (gone["ended_at"] if gone["ended_at"] is not None else gone["last_seen"])
                              if gone is not None else None,
                "requester": requester, "ended_parties": [s["address"] for s in parties if _ended(s)],
                "opened_session": t["opened_session"], "created_at": t["created_at"],
                "updated_at": t["updated_at"], "count": count, "unread": unread, "delivery_attention": attention,
                "spawns": t["spawns_total"], "spawn_budget": t["spawn_budget"] + reopens + int(t["continue_scope"] is not None),
                "needs_human": bool(t["needs_human"]), "waiting_human": bool(t["waiting_human"]),
                "closed_at": t["closed_at"], "closed_by": t["closed_by"],
                "continued_at": t["continued_at"], "continued_by": t["continued_by"]}

    # ------------------------------------------------------------ shared write helpers
    def _system_event(self, c: sqlite3.Connection, key: str, thread: Optional[str], reason: str,
                      text: str, data: dict, extra_hosts=()) -> None:
        eid = f"sys:{key}"[:200]
        cur = c.execute("INSERT OR IGNORE INTO events(id, host, session_address, event, recap, thread, data, "
                        "created_at) VALUES (?,?,?,?,?,?,?,?)",
                        (eid, "po", "po/system", "system", text[:400], thread,
                         json.dumps({"reason": reason, **data}), self.clock()))
        if cur.rowcount:
            hosts = set(extra_hosts)
            t = c.execute("SELECT from_host, to_host FROM threads WHERE thread=?", (thread,)).fetchone() if thread else None
            if t:
                hosts |= {t["from_host"], t["to_host"]}
            self._change(c, hosts, "event", eid)

    def _resolve_msg(self, c: sqlite3.Connection, mid: str) -> Optional[sqlite3.Row]:
        r = c.execute("SELECT message_id FROM message_ids WHERE client_id=?", (mid,)).fetchone()
        return c.execute("SELECT * FROM messages WHERE id=?", (r["message_id"] if r else mid,)).fetchone()

    def _receipt_changed(self, c: sqlite3.Connection, m: sqlite3.Row, recipient: str) -> None:
        # informational peer letters keep their receipt row but never wake the sender host (no echo)
        if m["kind"] not in PEER_KINDS:
            self._change(c, [m["from_host"]], "receipt", json.dumps([m["id"], recipient]))

    def _set_receipt(self, c: sqlite3.Connection, m: sqlite3.Row, recipient: str, state: str,
                     reason: Optional[str], opened: Optional[str], revision: Optional[int] = None) -> bool:
        now = self.clock()
        released = state == "released"
        if released:
            state, reason = "accepted", "pending"
        if reason is None:
            reason = _redirect_reason(_jl(m["refs"], {}))
        old = c.execute("SELECT * FROM receipts WHERE message_id=? AND recipient=?", (m["id"], recipient)).fetchone()
        if old is None:
            hist = [{"ts": now, "state": state, "reason": reason, **({"revision": revision} if revision else {})}]
            c.execute("INSERT INTO receipts(message_id, recipient, from_host, to_host, thread, state, reason, "
                      "opened_session, updated_at, history, revision, route_version, body_rev, reply_counterparty) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (m["id"], recipient, m["from_host"], m["to_host"], m["thread"], state, reason, opened, now,
                       json.dumps(hist), revision, m["route_version"], m["body_rev"], m["from_addr"]))
        else:
            o_state = old["state"]
            terminal = o_state in ("read", "refused")
            if (state == "held" and reason in ("busy_queued", "idle_cli_session") and
                    (old["reason"] == "pending" or o_state == "held" and old["reason"] not in ("busy_queued", "idle_cli_session"))):
                return False
            if released and (o_state != "held" or old["reason"] not in ("idle_cli_session", "busy_queued", "hook_claim_unacknowledged")):
                return False
            advance = released or not terminal and RECEIPT_RANK[state] > RECEIPT_RANK[o_state]
            same = state == o_state and (reason != old["reason"] or (opened and opened != old["opened_session"]))
            if not (advance or same):
                if opened and not old["opened_session"]:
                    c.execute("UPDATE receipts SET opened_session=?, updated_at=? WHERE message_id=? AND recipient=?",
                              (opened, now, m["id"], recipient))
                    self._receipt_changed(c, m, recipient)
                    return True
                return False
            hist = (_jl(old["history"], []) + [{"ts": now, "state": state, "reason": reason,
                                                 **({"revision": revision} if revision else {})}])[-10:]
            c.execute("UPDATE receipts SET state=?, reason=?, opened_session=COALESCE(?, opened_session), "
                      "updated_at=?, history=?, revision=COALESCE(?, revision) WHERE message_id=? AND recipient=?",
                      (state, reason, opened, now, json.dumps(hist), revision, m["id"], recipient))
        self._receipt_changed(c, m, recipient)
        return True

    def _auto_watch(self, c: sqlite3.Connection, a: str, b: str) -> None:
        if a == b or a.startswith("host:") or b.startswith("host:"):
            return
        for s, p in ((a, b), (b, a)):
            c.execute("INSERT OR IGNORE INTO watches(subscriber, peer, auto, created_at) VALUES (?,?,1,?)",
                      (s, p, self.clock()))

    def _new_boss_denied(self, c: sqlite3.Connection, t: Optional[sqlite3.Row], host: str, hop: int,
                         spawn_kind: Optional[str]) -> Optional[str]:
        """Why a worker for this letter could not be granted on `host` right now (None: it could). The same
        rules as `_spawn_claim`, which re-checks them atomically: this only avoids routing to a claim that would
        be denied. `t` None = the thread is created by this letter."""
        if spawn_kind == "checker":
            return "checker"
        if t is not None and t["closed_at"] is not None:
            return "closed"
        if hop + 1 > self.cfg["max_hop"]:
            return "hop_limit"
        spawns, budget = (t["spawns_total"], t["spawn_budget"]) if t is not None \
            else (0, self.cfg["max_spawns_per_thread"])
        if spawns >= budget:
            return "thread_cap"
        recent = c.execute("SELECT COUNT(*) FROM thread_sessions WHERE host=? AND created_at > ?",
                           (host, self.clock() - 3600)).fetchone()[0]
        if recent >= self.cfg["max_spawns_per_hour"]:
            return "rate_limit"
        return None

    def _redirect_route(self, c: sqlite3.Connection, t: Optional[sqlite3.Row], sender: str, ended_address: str,
                        kind: str, hop: int, spawn_kind: Optional[str]) -> tuple[str, dict, Optional[str]]:
        """(target, PO refs, thread flag to raise). A live party first, never the sender (an unregistered human
        address is still usable). With none left: an actionable kind goes to `host:<ended host>` tagged
        `new_boss` (an ordinary worker claim there, no extra budget/rate grant) when a claim could be granted,
        else to that host's dashboard-human tagged `no_new_boss: <reason>` (cap/rate also flag the thread)."""
        exclude = {sender, ended_address}
        exclude.update(r[0] for r in c.execute("SELECT session FROM thread_sessions WHERE spawn_kind='checker' "
                                                "AND session IS NOT NULL"))
        if t is not None:
            for address in (self._requester(c, t["thread"]), t["from_addr"]):
                if address and address not in exclude and not address.startswith("host:"):
                    row = c.execute("SELECT * FROM sessions WHERE address=?", (address,)).fetchone()
                    if not _ended(row) and (row is not None or address.endswith("/dashboard-human")):
                        return address, {}, None
            counterpart = self._live_counterpart(c, t, exclude)
            if counterpart:
                return counterpart, {}, None
        host = ended_address.split("/", 1)[0]
        if kind not in NEW_BOSS_KINDS:
            return f"{host}/dashboard-human", {}, None
        why = self._new_boss_denied(c, t, host, hop, spawn_kind)
        if why is None:
            return f"host:{host}", {"new_boss": True}, None
        return f"{host}/dashboard-human", {"no_new_boss": why}, NEW_BOSS_FLAG.get(why)

    def _record_redirect(self, c: sqlite3.Connection, m: sqlite3.Row, ended_address: str,
                         flag: Optional[str] = None) -> None:
        refs = _jl(m["refs"], {})
        if flag:  # the new boss was refused by a cap/rate limit: the thread waits for the human, like a denied claim
            c.execute(f"UPDATE threads SET {flag}=1 WHERE thread=?", (m["thread"],))
        self._set_receipt(c, m, m["to_addr"], "accepted", _redirect_reason(refs), None)
        self._system_event(c, f"redirect:{m['id']}:{ended_address}", m["thread"], "redirected",
                           f"letter {m['id']} redirected from {ended_address} to {m['to_addr']}",
                           {"letter_id": m["id"], "from": m["from_addr"], "ended_address": ended_address,
                            "to": m["to_addr"], "new_boss": bool(refs.get("new_boss")),
                            "no_new_boss": refs.get("no_new_boss")}, extra_hosts=[m["to_host"]])

    def _redirect_stuck(self, c: sqlite3.Connection, ended_address: str) -> int:
        """Move only unconfirmed queued non-peer mail, under the caller's write transaction."""
        if ended_address.endswith("/dashboard-human") or ended_address.startswith("host:"):
            return 0
        rows = c.execute("SELECT m.* FROM messages m JOIN receipts r ON r.message_id=m.id "
                         "AND r.recipient=m.to_addr WHERE m.to_addr=? AND (r.state='accepted' OR "
                         "(r.state='held' AND r.reason IN ('idle_cli_session','busy_queued'))) "
                         "AND m.kclass!='peer' AND m.sender_spawn_kind IS NOT 'checker' AND m.delivered_at IS NULL AND m.read_at IS NULL "
                         "AND m.handoff IS NULL AND m.opened_session IS NULL AND NOT EXISTS (SELECT 1 FROM thread_sessions ts "
                         "WHERE (ts.letter_id=m.id OR EXISTS (SELECT 1 FROM json_each(ts.bindings) WHERE key=m.id)) "
                         "AND (ts.state IN ('opened','ended') OR ts.opening=1)) "
                         "AND NOT EXISTS (SELECT 1 FROM receipts x WHERE x.message_id=m.id "
                         "AND x.state IN ('delivered','read')) ORDER BY m.created_at, m.rowid",
                         (ended_address,)).fetchall()
        for m in rows:
            c.execute("UPDATE thread_sessions SET active=NULL,state='failed',reason='stale_route' "
                      "WHERE state IN ('pending','released') AND (letter_id=? OR EXISTS "
                      "(SELECT 1 FROM json_each(bindings) WHERE key=?))", (m["id"], m["id"]))
            t = self._thread_row(c, m["thread"])  # re-read: an earlier move in this loop may have raised a flag
            target, extra, flag = self._redirect_route(c, t, m["from_addr"], ended_address, m["kind"], m["hop"],
                                                       m["sender_spawn_kind"])
            target_host = target[5:] if target.startswith("host:") else target.split("/", 1)[0]
            refs = {**_jl(m["refs"], {}), "redirected_from": ended_address, "redirected_at": self.clock(), **extra}
            self._detach_deferred(c, m)
            c.execute("UPDATE messages SET to_addr=?, to_host=?, refs=?, route_version=route_version+1 WHERE id=?",
                      (target, target_host, json.dumps(refs), m["id"]))
            c.execute("DELETE FROM receipts WHERE message_id=? AND recipient=?", (m["id"], ended_address))
            moved = c.execute("SELECT * FROM messages WHERE id=?", (m["id"],)).fetchone()
            self._record_redirect(c, moved, ended_address, flag)
            if target_host != m["to_host"]:
                self._change(c, [m["to_host"]], "withdrawal", m["id"])
            self._change(c, [target_host], "message", m["id"])
        return len(rows)

    def _end_thread_sessions(self, c: sqlite3.Connection, address: str) -> None:
        c.execute("UPDATE thread_sessions SET state='ended', active=NULL, ended_at=? WHERE session=? "
                  "AND state='opened'", (self.clock(), address))
        self._redirect_stuck(c, address)

    def _release_expired(self, c: sqlite3.Connection) -> None:
        c.execute("UPDATE thread_sessions SET state='released', active=NULL, reason='expired' "
                  "WHERE state='pending' AND opening=0 AND expires_at < ?", (self.clock(),))

    def _thread_row(self, c: sqlite3.Connection, thread: str) -> sqlite3.Row:
        t = c.execute("SELECT * FROM threads WHERE thread=?", (thread,)).fetchone()
        if t is None:
            if c.execute("SELECT 1 FROM purged_threads WHERE thread=?", (thread,)).fetchone():
                raise BusError(409, "purged")
            raise BusError(404, "unknown_thread")
        return t

    # ------------------------------------------------------------ sessions
    _SESSION_STR = {"name": 200, "project": 200, "title": 300, "parent": 300, "pipeline_id": 200,
                    "task_id": 200, "provider": 100, "model": 200, "cwd": 1000, "dashboard_url": 500}

    def _parse_session(self, host: str, e: Any) -> dict:
        if not isinstance(e, dict):
            raise _bad("entry")
        sid = _match(e.get("session_id"), SID_RE, "session_id", required=False)
        a = _addr(e.get("address"), "address", required=False)
        if a is None:
            if sid is None:
                raise _bad("address", "missing")
            a = (f"{host}/{sid}", host)
        if a[1] != host:
            raise BusError(403, "host_mismatch")
        sid_from_addr = a[0].split("/", 1)[1]
        if sid is not None and sid != sid_from_addr:
            raise _bad("session_id")
        out: dict[str, Any] = {"address": a[0], "host": host, "session_id": sid_from_addr}
        for k, n in self._SESSION_STR.items():
            if k in e:
                out[k] = _str(e, k, n)
        if out.get("dashboard_url") and not re.match(r"^https?://", out["dashboard_url"]):
            raise _bad("dashboard_url")
        if "last_activity" in e:
            out["last_activity"] = _str(e, "last_activity", 200, truncate=True)
        for k, allowed in (("role", ROLES), ("origin", ORIGINS), ("status", SESSION_STATUS), ("state", SESSION_STATE)):
            if k in e:
                out[k] = _enum(e.get(k), allowed, k, required=False)
        for k in ("started_at", "last_seen", "ended_at"):
            if k in e:
                out[k] = _num(e.get(k), k)
        return out  # hop/spawn_kind/renamed_from from the caller are deliberately ignored

    def _sessions_upsert(self, host: str, d: dict) -> tuple[int, dict]:
        batch = d.get("batch")
        if not isinstance(batch, list) or len(batch) > 500:
            raise _bad("batch")
        parsed, errors = [], []
        for i, e in enumerate(batch):
            try:
                parsed.append(self._parse_session(host, e))
            except BusError as exc:
                errors.append({"index": i, "error": exc.error})
        cols = ["address", "host", "session_id", *self._SESSION_STR, "last_activity", "role", "origin",
                "status", "state", "started_at", "last_seen", "ended_at"]
        with self._tx() as c:
            now = self.clock()
            for e in parsed:
                old = c.execute("SELECT * FROM sessions WHERE address=?", (e["address"],)).fetchone()
                if old is None:
                    vals = [e.get(k) for k in cols]
                    c.execute(f"INSERT INTO sessions({','.join(cols)}, renamed_from, updated_at) "
                              f"VALUES ({','.join('?' * len(cols))}, '[]', ?)", (*vals, now))
                else:
                    if (old["state"] == "ended" and e.get("origin") == "hook" and e.get("role") == "boss"
                            and e.get("status") in ("running", "idle") and e.get("ended_at") is None
                            and (e.get("last_seen") or 0) > (old["last_seen"] or 0)):
                        e.setdefault("state", None)
                    renamed = _jl(old["renamed_from"], [])
                    new_name = e.get("name")
                    if new_name and old["name"] and new_name != old["name"]:
                        renamed = ([n for n in renamed if n not in (old["name"], new_name)] + [old["name"]])[-20:]
                    sets = [k for k in cols[3:] if k in e]
                    c.execute(f"UPDATE sessions SET {''.join(k + '=?,' for k in sets)} renamed_from=?, updated_at=? "
                              "WHERE address=?", (*[e[k] for k in sets], json.dumps(renamed), now, e["address"]))
                row = c.execute("SELECT * FROM sessions WHERE address=?", (e["address"],)).fetchone()
                if _ended(row):
                    self._end_thread_sessions(c, e["address"])
        return 200, {"upserted": len(parsed), "errors": errors}

    def _sessions_list(self, host: str, q: dict) -> tuple[int, dict]:
        where, args = [], []
        for k, rx in (("host", HOST_RE), ("project", PROJECT_RE)):
            v = _match(q.get(k), rx, k, required=False)
            if v:
                where.append(f"{k}=?")
                args.append(v)
        role = _enum(q.get("role"), ROLES, "role", required=False)
        status = _enum(q.get("status"), SESSION_STATUS, "status", required=False)
        state = _enum(q.get("state"), SESSION_STATE, "state", required=False)
        if role:
            where.append("role=?")
            args.append(role)
        if status:
            where.append("status=?")
            args.append(status)
        if state:
            where.append("COALESCE(state, '')=?")
            args.append(state)
        text = _str(q, "q", 200)
        if text:
            where.append("(name LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\' OR address LIKE ? ESCAPE '\\' "
                         "OR project LIKE ? ESCAPE '\\')")
            pat = "%" + re.sub(r"([\\%_])", r"\\\1", text) + "%"
            args += [pat] * 4
        if _qflag(q, "active"):
            where.append("ended_at IS NULL AND COALESCE(status,'') NOT IN ('done','failed') "
                         "AND COALESCE(state,'') != 'ended'")
        limit = _qint(q, "limit", 200, 1, 1000)
        sql = "SELECT * FROM sessions" + (" WHERE " + " AND ".join(where) if where else "")
        with self._ro() as c:
            rows = c.execute(sql + " ORDER BY COALESCE(last_seen, 0) DESC LIMIT ?", (*args, limit)).fetchall()
            return 200, {"sessions": [self._render_session(c, r) for r in rows]}

    def _session_get(self, host: str, q: dict) -> tuple[int, dict]:
        addr = _addr(q.get("address"), "address")[0]
        with self._ro() as c:
            r = c.execute("SELECT * FROM sessions WHERE address=?", (addr,)).fetchone()
            if r is None:
                raise BusError(404, "unknown_session")
            out = self._render_session(c, r)
            out["children"] = [self._render_session(c, x) for x in c.execute(
                "SELECT * FROM sessions WHERE parent=? ORDER BY COALESCE(last_seen,0) DESC LIMIT 200", (addr,))]
            out["letters"] = [self._render_message(m) for m in c.execute(
                "SELECT * FROM messages WHERE from_addr=? OR to_addr=? OR opened_session=? "
                "ORDER BY updated_at DESC LIMIT 50", (addr, addr, addr))]
            out["watching"] = [w[0] for w in c.execute("SELECT peer FROM watches WHERE subscriber=?", (addr,))]
            out["watched_by"] = [w[0] for w in c.execute("SELECT subscriber FROM watches WHERE peer=?", (addr,))]
            return 200, out

    # ------------------------------------------------------------ letters
    def _resolve_target(self, c: sqlite3.Connection, to: Any) -> tuple[str, str]:
        if not isinstance(to, str) or not to:
            raise _bad("to", "missing")
        if to.startswith("host:") or "/" in to:
            return _addr(to, "to", allow_host_target=True)
        if len(to) > 200 or CTRL_RE.search(to):
            raise _bad("to")
        live = ("ended_at IS NULL AND COALESCE(status,'') NOT IN ('done','failed') AND COALESCE(state,'') != 'ended'")
        rows = c.execute(f"SELECT address, host FROM sessions WHERE session_id=? AND {live} "
                         "ORDER BY COALESCE(last_seen,0) DESC", (to,)).fetchall()
        if not rows:
            rows = c.execute(f"SELECT address, host FROM sessions WHERE name=? AND {live} "
                             "ORDER BY COALESCE(last_seen,0) DESC", (to,)).fetchall()
        if not rows:  # previous names (rename history) act as aliases
            rows = c.execute(f"SELECT address, host FROM sessions WHERE {live} AND EXISTS (SELECT 1 FROM "
                             "json_each(renamed_from) WHERE value=?) ORDER BY COALESCE(last_seen,0) DESC",
                             (to,)).fetchall()
        if not rows:  # an exact (ended) session id still resolves: the spawn rules handle a gone target
            rows = c.execute("SELECT address, host FROM sessions WHERE session_id=? "
                             "ORDER BY COALESCE(last_seen,0) DESC LIMIT 1", (to,)).fetchall()
        if not rows:
            raise BusError(404, "unknown_target")
        if len(rows) > 1:
            raise BusError(409, "ambiguous_target", candidates=[r["address"] for r in rows[:20]])
        return rows[0]["address"], rows[0]["host"]

    def _route(self, c, th, from_addr, to_addr, kind, hop=0, spawn_kind=None):
        original = to_addr
        extra, flag = {}, None
        if kind not in PEER_KINDS and not to_addr.startswith("host:") and not to_addr.endswith("/dashboard-human"):
            target = c.execute("SELECT * FROM sessions WHERE address=?", (to_addr,)).fetchone()
            if spawn_kind != "checker" and (_ended(target) or c.execute(
                    "SELECT 1 FROM thread_sessions WHERE session=? AND spawn_kind='checker'", (to_addr,)).fetchone()):
                to_addr, extra, flag = self._redirect_route(c, th, from_addr, to_addr, kind, hop, spawn_kind)
        return {"original": original, "target": to_addr, "extra": extra, "flag": flag}

    @staticmethod
    def _human_thread(host, body):
        return body.get("thread") or "letter:" + _sha(host + ":" + _match(body.get("id"), ID_RE, "id"))[:32]

    @staticmethod
    def _message_review(route, t, thread, project):
        if t and project and project != t["project"]:
            raise BusError(409, "review_changed")
        return {**route, "thread_id": thread, "thread_exists": t is not None,
                "project": t["project"] if t else project}

    def _post_message(self, host: str, d: dict) -> tuple[int, dict]:
        cid = _match(d.get("id"), ID_RE, "id")
        if cid.startswith("peer:"):  # reserved for PO-generated status letters, not client-controlled ids
            raise _bad("id")
        kind = _enum(d.get("kind"), KINDS, "kind")
        text = _str(d, "text", 64000, required=True, single_line=False)
        subject = _str(d, "subject", 120, truncate=True) or ""
        refs = _refs(d.get("refs"))
        thread = _match(d.get("thread"), THREAD_RE, "thread", required=False)
        project = _match(d.get("project"), PROJECT_RE, "project", required=False)
        if d.get("from") and d.get("from_session_id"):
            raise _bad("from")
        if d.get("from"):
            from_addr, from_host = _addr(d.get("from"), "from")
        elif d.get("from_session_id"):
            from_addr, from_host = f"{host}/{_match(d.get('from_session_id'), SID_RE, 'from_session_id')}", host
        else:
            from_addr, from_host = f"{host}/anonymous", host
        if from_host != host:
            raise BusError(403, "sender_host_mismatch")
        _enum(d.get("from_role"), ROLES, "from_role", required=False)
        known = self._known_hosts()
        human = from_addr == f"{host}/dashboard-human"
        if human:
            thread = self._human_thread(host, d)
        anonymous = from_addr == f"{host}/anonymous"
        # Private SantaWork Network: host Bearer auth is already verified by PostOffice.authenticate();
        # per-session SANTA_MAIL_TOKEN / session_proof is optional so Antigravity/CLI/Swarm workers can send freely.
        with self._tx() as c:
            now = self.clock()
            if thread and c.execute("SELECT 1 FROM purged_threads WHERE thread=?", (thread,)).fetchone():
                raise BusError(409, "purged")
            alias = c.execute("SELECT message_id, host, human_request FROM message_ids WHERE client_id=?", (cid,)).fetchone()
            if alias is not None:
                if human:
                    self._consume(c, host, "messages", d, duplicate=True)
                    if alias["human_request"] != self._request_hash(host, "messages", d):
                        raise BusError(409, "id_conflict")
                if alias["host"] != host:
                    raise BusError(409, "id_conflict")
                m = c.execute("SELECT * FROM messages WHERE id=?", (alias["message_id"],)).fetchone()
                if m is None:
                    raise BusError(409, "purged")
                return 200, {"id": m["id"], "thread": m["thread"], "duplicate": True, "revision": m["revision"],
                             "to": m["to_addr"], "redirected_from": _jl(m["refs"], {}).get("redirected_from")}
            try:
                to_addr, to_host = self._resolve_target(c, d.get("to"))
            except BusError as exc:
                if human and exc.error == "unknown_target":
                    raise BusError(409, "review_changed") from exc
                raise
            if to_host not in known:
                raise BusError(404, "unknown_target")
            th = c.execute("SELECT * FROM threads WHERE thread=?", (thread,)).fetchone() if thread else None
            if kind not in HUMAN_KINDS["new"] and th is None:
                raise BusError(404, "unknown_thread")
            if th is not None and host not in (th["from_host"], th["to_host"]):
                raise BusError(403, "not_party")
            if th is not None:
                project = th["project"]
            elif not project:
                raise _bad("project", "missing")
            sreg = c.execute("SELECT role FROM sessions WHERE address=?", (from_addr,)).fetchone()
            # On trusted owner tailnet hosts, any named non-anonymous session defaults to "boss" even before
            # the directory poller upserts it, so fresh CLI/Antigravity/Swarm sessions inherit full authority.
            from_role = "human" if human else (sreg["role"] if sreg else None) or ("unknown" if anonymous else "boss")
            if not human and from_role == "human":
                from_role = "boss"
            if anonymous:
                from_role = "unknown"
            # Authoritative markers: only PO-granted claims make a session "spawned by a letter".
            mark = c.execute("SELECT thread, hop, spawn_kind FROM thread_sessions WHERE session=? UNION ALL "
                             "SELECT thread, hop, spawn_kind FROM purged_session_origins WHERE session=? LIMIT 1",
                             (from_addr, from_addr)).fetchone()
            hop = mark["hop"] if mark else 0
            spawn_kind = mark["spawn_kind"] if mark else None
            if spawn_kind == "worker" and not anonymous and not human:
                from_role = "boss"

            route = self._route(c, th, from_addr, to_addr, kind, hop, spawn_kind)
            if human:
                selected = self._message_review(route, th, thread, d.get("project"))
                if not self._consume(c, host, "messages", d, selected):
                    raise BusError(403, "approval_used")

            def reject(reason: str) -> tuple[int, dict]:
                self._system_event(c, f"reject:{reason}:{cid}", thread, reason,
                                   f"letter {cid} ({kind}) from {from_addr} refused: {reason}",
                                   {"letter_id": cid, "kind": kind, "from": from_addr, "to": to_addr, "hop": hop},
                                   extra_hosts=[host, to_host])
                c.execute("INSERT OR IGNORE INTO receipts(message_id, recipient, from_host, to_host, thread, state, "
                          "reason, updated_at, history) VALUES (?,?,?,?,?,?,?,?,?)",
                          (cid, to_addr, host, to_host, thread, "refused", reason, now,
                           json.dumps([{"ts": now, "state": "refused", "reason": reason}])))
                self._change(c, [host], "receipt", json.dumps([cid, to_addr]))
                return 409, {"error": reason, "id": cid, "thread": thread}

            if kind not in HUMAN_KINDS["reply"] and spawn_kind != "checker":
                return reject("note_requires_checker")
            if spawn_kind == "checker":
                # Count acknowledgements durably, not by mutable kind (legacy chains could overwrite note).
                ack_key = "sys:checker-ack:" + from_addr
                sent = c.execute("SELECT 1 FROM events WHERE id=?", (ack_key,)).fetchone()
                previous = c.execute("SELECT 1 FROM messages WHERE from_addr=? AND sender_spawn_kind='checker'",
                                     (from_addr,)).fetchone()
                if sent or previous or kind != "note" or thread != mark["thread"]:
                    return reject("checker_limit")
                original = c.execute("SELECT m.from_addr FROM thread_sessions s JOIN messages m ON m.id=s.letter_id "
                                     "WHERE s.session=? AND s.state='opened'", (from_addr,)).fetchone()
                if not original or original[0] != to_addr:
                    raise BusError(403, "checker_counterparty")
                self._system_event(c, "checker-ack:" + from_addr, thread, "checker_ack",
                                   f"checker {from_addr} used its acknowledgement", {"letter_id": cid})
            if kind == "request" and hop >= self.cfg["max_hop"]:
                return reject("hop_limit")

            if thread is None:
                thread = f"letter:{uuid.uuid4().hex}"
            original_target, to_addr, flag = to_addr, route["target"], route["flag"]
            redirected_from = original_target if original_target != to_addr else None
            if redirected_from:
                to_host = to_addr[5:] if to_addr.startswith("host:") else to_addr.split("/", 1)[0]
                refs.update(redirected_from=redirected_from, redirected_at=now, **route["extra"])
            out = self._deposit(c, cid=cid, thread=thread, th=th, project=project, from_addr=from_addr,
                                from_host=host, from_role=from_role, to_addr=to_addr, to_host=to_host, kind=kind,
                                subject=subject, text=text, refs=refs, hop=hop, spawn_kind=spawn_kind, now=now)
            if human:
                c.execute("UPDATE message_ids SET human_request=? WHERE client_id=?",
                          (self._request_hash(host, "messages", d), cid))
            if redirected_from:
                if th is None:  # Preserve the original thread destination even for a new request.
                    c.execute("UPDATE threads SET to_addr=?, to_host=? WHERE thread=?",
                              (original_target, original_target.split("/", 1)[0], thread))
                m = c.execute("SELECT * FROM messages WHERE id=?", (out["id"],)).fetchone()
                self._record_redirect(c, m, redirected_from, flag)
            delivery = {"to": to_addr, "redirected_from": redirected_from}
            if out["coalesced"]:
                if out["kclass"] not in COALESCE_CLASSES:
                    self._system_event(c, f"dup:{cid}", thread, "duplicate",
                                       f"identical {kind} coalesced into {out['id']}",
                                       {"letter_id": cid, "original": out["id"]})
                return 200, {"id": out["id"], "client_id": cid, "thread": thread, "coalesced": True,
                             "duplicate": out["kclass"] not in COALESCE_CLASSES, "revision": out["revision"], "hop": hop,
                             **delivery}
            if kind == "request":
                self._auto_watch(c, from_addr, to_addr)
            return 200, {"id": cid, "thread": thread, "accepted": True, "revision": out["revision"], "hop": hop,
                         "created_at": now, **delivery}

    def _deposit(self, c: sqlite3.Connection, *, cid: str, thread: str, th: Optional[sqlite3.Row],
                 project: Optional[str], from_addr: str, from_host: str, from_role: str, to_addr: str,
                 to_host: str, kind: str, subject: str, text: str, refs: dict, hop: int,
                 spawn_kind: Optional[str], now: float, new_thread_status: str = "requested",
                 coalesce: bool = True) -> dict:
        """Store one letter (thread row created when `th` is None): coalesce into the unread letter with the same
        key or insert a new row, always with a receipt, a change for the recipient host and a client-id alias.
        Shared by posted letters and by peer-event letters: one unread row / revision / changelog."""
        status = new_thread_status
        if th is not None:
            status = THREAD_STATUS.get(kind, th["status"])
            # Follow-up mail remains visible but cannot restart finished work. A request explicitly starts a new cycle.
            if th["status"] in ("done", "failed") and kind != "request" and status in OPEN_STATUSES:
                status = th["status"]
        kclass = "status" if kind in STATUS_CLASS else "peer" if kind in PEER_KINDS else kind
        sha = _sha(text)
        original = refs.get("redirected_from", to_addr)
        cand = c.execute("SELECT * FROM messages WHERE thread=? AND from_addr=? AND to_addr=? AND kclass=? "
                         "AND original_to=? AND json_extract(refs,'$.new_boss') IS ? "
                         "AND json_extract(refs,'$.no_new_boss') IS ? "
                         "AND read_at IS NULL AND (kclass IN ('status','peer') OR text_sha=?) "
                         "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                         (thread, from_addr, to_addr, kclass, original, refs.get("new_boss"),
                          refs.get("no_new_boss"), sha)).fetchone() if coalesce else None
        revision = 1
        if cand is not None:
            previous = _jl(cand["refs"], {})
            if kclass == "peer" and not subject:
                subject = cand["subject"]
            authored = {k: v for k, v in refs.items() if k not in PO_REF_KEYS}
            prior = {k: v for k, v in previous.items() if k not in PO_REF_KEYS}
            changed = (kind, text, subject, authored) != (cand["kind"], cand["text"], cand["subject"], prior)
            if (changed or "untrusted_recap" in previous) and kclass not in COALESCE_CLASSES:
                revision = cand["revision"] + 1
                cand = None
        entry = {"ts": now, "kind": kind, "summary": text[:60]}
        if cand is not None:
            refs = {**authored, **{k: v for k, v in previous.items() if k in PO_REF_KEYS}}
            log5 = (_jl(cand["changelog"], []) + [entry])[-5:]
            c.execute("UPDATE messages SET kind=?, subject=?, text=?, text_sha=?, refs=?, updated_at=?, "
                      "revision=revision+1, body_rev=CASE WHEN ? THEN revision+1 ELSE body_rev END, changelog=? "
                      "WHERE id=?",
                      (kind, subject, text, sha, json.dumps(refs), now, int(changed), json.dumps(log5),
                       cand["id"]))
            if changed:
                # Delivery of the previous unread body does not acknowledge its replacement. Keep one receipt
                # row/history; queued is rendered from presence, never emitted as a new session notice.
                self._detach_deferred(c, cand)
                c.execute("UPDATE messages SET delivered_at=NULL, handoff=NULL WHERE id=?", (cand["id"],))
                c.execute("UPDATE receipts SET state='accepted', reason=CASE WHEN state='accepted' THEN reason END, "
                          "updated_at=?, revision=?, body_rev=? WHERE message_id=? AND state IN ('accepted','delivered','held')",
                          (now, cand["revision"] + 1, cand["revision"] + 1, cand["id"]))
            c.execute("INSERT INTO message_ids(client_id, message_id, host, created_at) VALUES (?,?,?,?)",
                      (cid, cand["id"], from_host, now))
            c.execute("UPDATE threads SET status=?, updated_at=? WHERE thread=?",
                      (status, now, thread))
            self._change(c, [to_host], "message", cand["id"])
            return {"id": cand["id"], "coalesced": True, "revision": cand["revision"] + 1, "kclass": kclass}
        if th is None:
            c.execute("INSERT INTO threads(thread, project, subject, from_addr, from_host, to_addr, to_host, "
                      "status, created_at, updated_at, spawn_budget) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (thread, project, subject, from_addr, from_host, to_addr, to_host, status, now, now,
                       self.cfg["max_spawns_per_thread"]))
        else:
            c.execute("UPDATE threads SET status=?, updated_at=? WHERE thread=?",
                      (status, now, thread))
        c.execute("INSERT INTO messages(id, thread, project, from_addr, from_host, from_role, to_addr, to_host, "
                  "kind, kclass, subject, text, text_sha, refs, hop, sender_spawn_kind, created_at, updated_at, "
                  "changelog, verified, revision, body_rev, original_to) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (cid, thread, project, from_addr, from_host, from_role, to_addr, to_host, kind, kclass, subject,
                   text, sha, json.dumps(refs), hop, spawn_kind, now, now, json.dumps([entry]),
                   from_role != "unknown" and kclass != "peer", revision, revision, original))
        c.execute("INSERT INTO message_ids(client_id, message_id, host, created_at) VALUES (?,?,?,?)",
                  (cid, cid, from_host, now))
        m = c.execute("SELECT * FROM messages WHERE id=?", (cid,)).fetchone()
        self._set_receipt(c, m, to_addr, "accepted", None, None)
        self._change(c, [to_host], "message", cid)
        return {"id": cid, "coalesced": False, "revision": revision, "kclass": kclass}

    def _message_get(self, host: str, q: dict) -> tuple[int, dict]:
        mid = _match(q.get("id"), ID_RE, "id")
        with self._ro() as c:
            m = self._resolve_msg(c, mid)
            if m is None:
                raise BusError(404, "unknown_letter")
            return 200, {"message": self._render_message(m)}

    def _inbox(self, host: str, q: dict) -> tuple[int, dict]:
        agent = q.get("agent") or "all-local"
        if agent == "all-local":
            where, args = "to_host=?", [host]
        elif isinstance(agent, str) and agent.startswith("host:"):
            where, args = "to_host=?", [_addr(agent, "agent", allow_host_target=True)[1]]
        else:
            a = _addr(agent, "agent", allow_host_target=True)[0]
            where, args = "(to_addr=? OR opened_session=?)", [a, a]
        if _qflag(q, "unread"):
            where += " AND read_at IS NULL"
        limit = _qint(q, "limit", 100, 1, 500)
        with self._ro() as c:
            rows = c.execute(f"SELECT * FROM messages WHERE {where} ORDER BY updated_at DESC LIMIT ?",
                             (*args, limit)).fetchall()
            return 200, {"messages": [self._render_message(r) for r in rows]}

    def _thread_get(self, host: str, q: dict) -> tuple[int, dict]:
        thread = _match(q.get("thread"), THREAD_RE, "thread")
        exclude_peer = _qflag(q, "exclude_peer")
        message_filter = " AND kclass!='peer'" if exclude_peer else ""
        receipt_filter = (" AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.id=receipts.message_id AND m.kclass='peer')"
                          if exclude_peer else "")
        event_filter = " AND event='system'" if exclude_peer else ""
        with self._ro() as c:
            t = self._thread_row(c, thread)
            msgs = c.execute(f"SELECT * FROM messages WHERE thread=?{message_filter} ORDER BY created_at, rowid",
                             (thread,)).fetchall()
            recs = c.execute(f"SELECT * FROM receipts WHERE thread=?{receipt_filter} ORDER BY updated_at",
                             (thread,)).fetchall()
            evs = c.execute(f"SELECT * FROM events WHERE thread=?{event_filter} ORDER BY created_at, rowid LIMIT 500",
                            (thread,)).fetchall()
            claims = c.execute("SELECT claim_id, host, letter_id, spawn_kind, hop, session, state, created_at, "
                               "opened_at, ended_at, reason, opening, bindings FROM thread_sessions WHERE thread=? ORDER BY created_at",
                               (thread,)).fetchall()
            return 200, {"thread": self._thread_summary(c, t, host),
                         "messages": [self._render_message(m) for m in msgs],
                         "receipts": [self._render_receipt(c, r) for r in recs],
                         "events": [self._render_event(c, e) for e in evs],
                         "spawns": [{**{k: x[k] for k in x.keys() if k != "bindings"},
                                     "letter_ids": list(_jl(x["bindings"], {})) or [x["letter_id"]]} for x in claims]}

    def _threads_list(self, host: str, q: dict) -> tuple[int, dict]:
        where, args = [], []
        h = _match(q.get("host"), HOST_RE, "host", required=False)
        if h:
            where.append("(from_host=? OR to_host=?)")
            args += [h, h]
        p = _match(q.get("project"), PROJECT_RE, "project", required=False)
        if p:
            where.append("project=?")
            args.append(p)
        status = q.get("status") or None
        if status is not None and status not in set(THREAD_STATUS.values()) | {"closed", "needs-human", "waiting-human", "recipient-gone"}:
            raise _bad("status")
        limit = _qint(q, "limit", 50, 1, 500)
        include_latest = _qflag(q, "include_latest")
        sql = "SELECT * FROM threads" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY updated_at DESC"
        out = []
        with self._ro() as c:
            for t in c.execute(sql, args):
                s = self._thread_summary(c, t, host)
                if status is None or s["status"] == status:
                    if include_latest:
                        latest_row = c.execute(
                            "SELECT * FROM messages WHERE thread=? "
                            "ORDER BY kclass='peer', COALESCE(updated_at, created_at) DESC, created_at DESC, rowid DESC LIMIT 1",
                            (t["thread"],),
                        ).fetchone()
                        if latest_row is not None:
                            latest_recs = c.execute(
                                "SELECT * FROM receipts WHERE message_id=? ORDER BY updated_at",
                                (latest_row["id"],),
                            ).fetchall()
                            s["_latest"] = {
                                "message": self._render_message(latest_row),
                                "receipts": [self._render_receipt(c, r) for r in latest_recs],
                            }
                        else:
                            s["_latest"] = None
                    out.append(s)
                    if len(out) >= limit:
                        break
            return 200, {"threads": out}

    @staticmethod
    def _parse_read(d: dict) -> dict[str, Optional[int]]:
        """{id: observed revision | None}. `ids` holds ids (legacy) or `{id, revision}` objects; an optional
        `revisions` map {id: revision} names the revision the reader actually saw."""
        ids = d.get("ids")
        if not isinstance(ids, list) or not ids or len(ids) > 500:
            raise _bad("ids")
        revs = d.get("revisions")
        if revs is not None and (not isinstance(revs, dict) or len(revs) > 500):
            raise _bad("revisions")
        out: dict[str, Optional[int]] = {}
        for e in ids:
            i, r = (e.get("id"), e.get("revision")) if isinstance(e, dict) else (e, None)
            _match(i, ID_RE, "ids")
            if r is None and revs is not None:
                r = revs.get(i)
            if r is not None and (not isinstance(r, int) or isinstance(r, bool) or r < 1):
                raise _bad("revision")
            out.setdefault(i, r)
        return out

    def _read(self, host: str, d: dict) -> tuple[int, dict]:
        wanted = self._parse_read(d)
        routes = d.get("routes", {})
        if not isinstance(routes, dict):
            raise _bad("routes")
        done, skipped = [], []
        with self._tx() as c:
            now = self.clock()
            for i, rev in wanted.items():
                m = self._resolve_msg(c, i)
                if m is None:
                    skipped.append({"id": i, "error": "unknown_letter"})
                    continue
                if m["to_host"] != host:
                    skipped.append({"id": i, "error": "not_recipient"})
                    continue
                if not self._matches_route(m, routes.get(i, {})):
                    skipped.append({"id": i, "error": "stale_route"})
                    continue
                if self._stale(m, rev):  # the reader saw a body that was replaced since: the new one stays unread
                    skipped.append({"id": m["id"], "error": "stale_revision", "revision": rev,
                                    "current_revision": m["revision"], "body_rev": m["body_rev"]})
                    continue
                if c.execute("SELECT 1 FROM receipts WHERE message_id=? AND state='refused'", (m["id"],)).fetchone():
                    skipped.append({"id": i, "error": "refused"})
                    continue
                if m["read_at"] is None:
                    c.execute("UPDATE messages SET read_at=? WHERE id=?", (now, m["id"]))
                    self._change(c, [m["to_host"]], "message", m["id"])
                self._set_receipt(c, m, m["to_addr"], "read", None, None, rev or m["revision"])
                done.append(m["id"])
        return 200, {"read": done, "skipped": skipped}

    def _post_receipt(self, host: str, d: dict) -> tuple[int, dict]:
        mid = _match(d.get("id"), ID_RE, "id")
        recipient = _addr(d.get("recipient"), "recipient", allow_host_target=True)
        state = _enum(d.get("state"), RECEIPT_POST_STATES, "state")
        reason = _match(d.get("reason"), TOKEN_RE, "reason", required=False)
        opened = _addr(d.get("opened_session"), "opened_session", required=False)
        rev = d.get("revision", d.get("body_rev"))
        if rev is not None and (not isinstance(rev, int) or isinstance(rev, bool) or rev < 1):
            raise _bad("revision")
        if opened and state not in ("delivered", "read"):
            raise _bad("opened_session")
        if recipient[1] != host or (opened and opened[1] != host):
            raise BusError(403, "host_mismatch")
        with self._tx() as c:
            m = self._resolve_msg(c, mid)
            if m is None:
                raise BusError(404, "unknown_letter")
            if m["to_host"] != host:
                raise BusError(403, "not_recipient")
            now = self.clock()
            if (not self._matches_route(m, d) or self._stale(m, rev)
                    or (rev is None and "body_rev" not in d and m["body_rev"] != 1)):
                r = c.execute("SELECT * FROM receipts WHERE message_id=? AND recipient=?",
                              (m["id"], recipient[0])).fetchone()
                return 200, {"receipt": self._render_receipt(c, r) if r else None, "changed": False, "stale": True,
                             "revision": rev, "current_revision": m["revision"], "body_rev": m["body_rev"]}
            current = c.execute("SELECT * FROM receipts WHERE message_id=? AND recipient=?", (m["id"], recipient[0])).fetchone()
            if current and (current["state"] in ("refused", "read") or current["state"] == "delivered" and state != "read"):
                return 200, {"changed": False, "receipt": self._render_receipt(c, current)}
            if opened and not m["opened_session"]:
                c.execute("UPDATE messages SET opened_session=? WHERE id=?", (opened[0], m["id"]))
                if m["kind"] == "request":
                    c.execute("UPDATE threads SET opened_session=COALESCE(opened_session, ?) WHERE thread=?",
                              (opened[0], m["thread"]))
            if state in ("delivered", "read") and m["delivered_at"] is None:
                c.execute("UPDATE messages SET delivered_at=? WHERE id=?", (now, m["id"]))
            if state == "read" and m["read_at"] is None:  # read ends the coalescing chain
                c.execute("UPDATE messages SET read_at=? WHERE id=?", (now, m["id"]))
            changed = self._set_receipt(c, m, recipient[0], state, reason, opened[0] if opened else None,
                                        rev or m["body_rev"])
            r = c.execute("SELECT * FROM receipts WHERE message_id=? AND recipient=?", (m["id"], recipient[0])).fetchone()
            return 200, {"receipt": self._render_receipt(c, r), "changed": changed}

    def _receipts_get(self, host: str, q: dict) -> tuple[int, dict]:
        with self._ro() as c:
            if q.get("thread"):
                t = _match(q.get("thread"), THREAD_RE, "thread")
                rows = c.execute("SELECT * FROM receipts WHERE thread=? ORDER BY updated_at", (t,)).fetchall()
            else:
                mid = _match(q.get("id"), ID_RE, "id")
                m = self._resolve_msg(c, mid)
                rows = c.execute("SELECT * FROM receipts WHERE message_id=?", (m["id"] if m else mid,)).fetchall()
            return 200, {"receipts": [self._render_receipt(c, r) for r in rows]}

    # ------------------------------------------------------------ events and watches
    def _watch(self, host: str, d: dict, on: bool) -> tuple[int, dict]:
        sub = _addr(d.get("subscriber"), "subscriber")
        peer = _addr(d.get("peer"), "peer")
        if sub[1] != host:
            raise BusError(403, "host_mismatch")
        if sub[0] == peer[0]:
            raise _bad("peer")
        with self._tx() as c:
            if on:
                c.execute("INSERT OR IGNORE INTO watches(subscriber, peer, auto, created_at) VALUES (?,?,0,?)",
                          (sub[0], peer[0], self.clock()))
            else:
                c.execute("DELETE FROM watches WHERE subscriber=? AND peer=?", (sub[0], peer[0]))
        return 200, {"subscriber": sub[0], "peer": peer[0], "watching": on}

    def _post_event(self, host: str, d: dict) -> tuple[int, dict]:
        eid = _match(d.get("id"), ID_RE, "id")
        if eid.startswith("sys:"):
            raise _bad("id")
        sa = _addr(d.get("session_address"), "session_address")
        event = _enum(d.get("event"), (*PEER_EVENTS, "system"), "event")
        recap = _str(d, "recap", 8000, single_line=False)
        recap = recap[:400] if recap else None
        thread = _match(d.get("thread"), THREAD_RE, "thread", required=False)
        sup = _addr(d.get("suppress_peer"), "suppress_peer", required=False)
        epoch = d.get("epoch")
        if "epoch" in d and (isinstance(epoch, bool) or not isinstance(epoch, int) or not 0 < epoch < 2**62):
            raise _bad("epoch")
        open_from = d.get("open_from")
        if "open_from" in d and (event != "session_ended" or epoch is None or isinstance(open_from, bool)
                                 or not isinstance(open_from, int) or not 0 < open_from <= epoch):
            raise _bad("open_from")
        if sa[1] != host:
            raise BusError(403, "host_mismatch")
        known = self._known_hosts()
        with self._tx() as c:
            if event == "system":
                # Clients may audit a model retry, not impersonate PO policy decisions.
                if not thread or d.get("reason") != "model_fallback":
                    raise _bad("reason")
                t = self._thread_row(c, thread)
                if host not in (t["from_host"], t["to_host"]):
                    raise BusError(403, "not_party")
                data = d.get("data")
                if not isinstance(data, dict):
                    raise _bad("data")
                details = {k: _str(data, k, 400, single_line=False)
                           for k in ("from_model", "to_model", "error", "session") if k in data}
                self._system_event(c, f"client:{host}:{eid}", thread, "model_fallback",
                                   recap or "Spawn model retry", details, extra_hosts=[host])
                return 200, {"id": f"sys:client:{host}:{eid}"}
            if thread and c.execute("SELECT 1 FROM threads WHERE thread=?", (thread,)).fetchone() is None \
                    and c.execute("SELECT 1 FROM purged_threads WHERE thread=?", (thread,)).fetchone():
                thread = None  # lifecycle state must still land; the purged thread is only a routing hint
            if thread:
                t = self._thread_row(c, thread)
                if host not in (t["from_host"], t["to_host"]):
                    raise BusError(403, "not_party")
            old = c.execute("SELECT host, session_address FROM events WHERE id=?", (eid,)).fetchone()
            if old is not None:
                if old["host"] != host:
                    raise BusError(409, "id_conflict")
                # A collapsed lifecycle body: the pending row's id can be known from a crash replay while this is new work.
                # The answer and every row stay main's; only the evidence that keeps the session from being final is raised.
                own = d.get("own_id")
                if (event != "session_ended" and epoch is not None and isinstance(own, str) and ID_RE.match(own)
                        and old["session_address"] == sa[0]):
                    c.execute("INSERT INTO session_epochs(address, seen) VALUES (?,?) "
                              "ON CONFLICT(address) DO UPDATE SET seen=MAX(COALESCE(seen,0),excluded.seen)", (sa[0], epoch))
                return 200, {"id": eid, "duplicate": True}
            now = self.clock()
            c.execute("INSERT INTO events(id, host, session_address, event, recap, thread, suppress_peer, created_at, epoch) "
                      "VALUES (?,?,?,?,?,?,?,?,?)", (eid, host, sa[0], event, recap, thread, sup[0] if sup else None, now, epoch))
            stale = live_owner = False
            if epoch is not None:
                q = c.execute("SELECT ended, seen FROM session_epochs WHERE address=?", (sa[0],)).fetchone()
                stale = event != "session_ended" and q is not None and q["ended"] is not None and epoch <= q["ended"]
                if event == "session_ended":
                    if open_from is not None or q and (q["seen"] or 0) > epoch:
                        live_owner = c.execute("SELECT 1 FROM sessions WHERE address=? AND origin='hook' AND role='boss'",
                                               (sa[0],)).fetchone() is not None
                    closed = epoch if open_from is None else open_from - 1
                    # A hub clock step must not shorten the wire epoch's settle window.
                    c.execute("INSERT INTO session_epochs(address, ended, ended_seen_at) VALUES (?,?,?) "
                              "ON CONFLICT(address) DO UPDATE SET ended=CASE WHEN excluded.ended IS NULL "
                              "THEN ended ELSE MAX(COALESCE(ended,0),excluded.ended) END, "
                              "ended_seen_at=CASE WHEN ended IS NULL OR ?>ended "
                              "THEN CASE WHEN ended_seen_at IS NULL THEN excluded.ended_seen_at "
                              "ELSE MAX(ended_seen_at,excluded.ended_seen_at) END ELSE ended_seen_at END",
                              (sa[0], closed or None, now, epoch))
                if event != "session_ended" or open_from is not None:
                    c.execute("INSERT INTO session_epochs(address, seen) VALUES (?,?) "
                              "ON CONFLICT(address) DO UPDATE SET seen=MAX(COALESCE(seen,0),excluded.seen)",
                              (sa[0], epoch if open_from is None else open_from))
            if event == "turn_started" and epoch is not None and not stale:
                c.execute("UPDATE sessions SET status='running', ended_at=NULL WHERE address=? "
                          "AND origin='hook' AND role='boss' AND ended_at IS NOT NULL", (sa[0],))
            state = EVENT_STATE[event]
            c.execute("UPDATE sessions SET state=CASE WHEN ? THEN state ELSE ? END, "
                      "last_seen=CASE WHEN ? IS NULL THEN MAX(COALESCE(last_seen,0), ?) ELSE last_seen END, "
                      "last_activity=COALESCE(?, last_activity), ended_at=CASE WHEN ?='ended' THEN "
                      "COALESCE(ended_at, ?) ELSE ended_at END, updated_at=? WHERE address=?",
                      (stale or live_owner, state, epoch, now, recap[:200] if recap else None,
                       None if live_owner else state, now, now, sa[0]))
            if event == "session_ended" and not live_owner:
                self._end_thread_sessions(c, sa[0])
            # The event row is audit only. Delivery is a class-`peer` letter peer -> subscriber per thread,
            # with its own unread row / revision / changelog, independent of progress/note (no `event` change row).
            cutoff = now - self.cfg['purge_settle_s']
            subs = []
            for r in c.execute("SELECT w.subscriber, s.ended_at, s.status, s.state, "
                               "COALESCE(s.ended_at,s.updated_at) AS ended_since FROM watches w "
                               "LEFT JOIN sessions s ON s.address=w.subscriber WHERE w.peer=? ORDER BY w.subscriber",
                               (sa[0],)):
                subscriber = r['subscriber']
                if sup and subscriber == sup[0]:
                    continue
                if not subscriber.endswith('/dashboard-human') and _ended(r) and r['ended_since'] < cutoff:
                    continue
                subs.append(subscriber)
            letters = [] if live_owner else self._peer_letters(c, known, eid, sa[0], event, recap, thread, subs, now)
            hosts = sorted({l["to_host"] for l in letters})
            keep = self.cfg["events_keep_per_session"]
            c.execute("DELETE FROM events WHERE session_address=? AND id NOT IN (SELECT id FROM events "
                      "WHERE session_address=? ORDER BY created_at DESC, rowid DESC LIMIT ?)", (sa[0], sa[0], keep))
            return 200, {"id": eid, "hosts": hosts, "letters": [{k: l[k] for k in ("id", "thread", "to", "revision")}
                                                              for l in letters]}

    def _peer_threads(self, c: sqlite3.Connection, peer: str, sub: str, hint: Optional[str],
                      project: Optional[str], now: float) -> list[tuple[str, Optional[sqlite3.Row], bool]]:
        """Threads that carry `peer`'s status to `sub`: the event's own open thread, else every open
        conversation between the two, else (explicit watch, no conversation) one stable deterministic thread."""
        if hint:
            t = c.execute("SELECT * FROM threads WHERE thread=?", (hint,)).fetchone()
            if t is not None and sub.split("/", 1)[0] in (t["from_host"], t["to_host"]):
                return [(hint, t, False)] if t["closed_at"] is None else []
        rows = c.execute(
            "SELECT * FROM threads WHERE closed_at IS NULL AND thread NOT LIKE 'letter:peer-%' AND "
            "((from_addr=:s AND (to_addr=:p OR opened_session=:p)) "
            "OR (from_addr=:p AND (to_addr=:s OR opened_session=:s))) ORDER BY updated_at DESC, rowid DESC LIMIT 20",
            {"s": sub, "p": peer}).fetchall()
        if rows:
            return [(t["thread"], t, False) for t in rows]
        name = "letter:peer-" + hashlib.sha256(f"{sub}\0{peer}".encode()).hexdigest()[:24]
        t = c.execute("SELECT * FROM threads WHERE thread=?", (name,)).fetchone()
        if (t is not None and t["closed_at"] is not None) or c.execute(
                "SELECT 1 FROM purged_threads WHERE thread=?", (name,)).fetchone():
            return []
        return [(name, t, t is None)]

    def _peer_letters(self, c: sqlite3.Connection, known: dict, eid: str, peer: str, event: str,
                      recap: Optional[str], hint: Optional[str], subs: list[str], now: float) -> list[dict]:
        kind = PEER_LETTER_KIND.get(event, event)
        text = recap or kind.replace("_", " ")
        reg = c.execute("SELECT role, project FROM sessions WHERE address=?", (peer,)).fetchone()
        role = (reg["role"] if reg and reg["role"] else None) or "boss"
        peer_host = peer.split("/", 1)[0]
        out = []
        for sub in subs:
            sub_host = sub.split("/", 1)[0]
            if sub_host not in known:
                continue
            sreg = c.execute("SELECT project FROM sessions WHERE address=?", (sub,)).fetchone()
            project = (reg["project"] if reg and reg["project"] else None) or (
                sreg["project"] if sreg and sreg["project"] else None) or "peer"
            if not PROJECT_RE.match(project):
                project = "peer"
            for thread, th, create in self._peer_threads(c, peer, sub, hint, project, now):
                # Hash the full event identity, not a truncated prefix; durable aliases outlive audit pruning.
                cid = "peer:" + hashlib.sha256(f"{peer}\0{eid}\0{sub}\0{thread}".encode()).hexdigest()
                previous = self._resolve_msg(c, cid)
                if previous is None and c.execute("SELECT 1 FROM message_ids WHERE client_id=?", (cid,)).fetchone():
                    continue  # purged alias: replayed lifecycle audit must not recreate an old peer letter
                if previous is not None:
                    if previous["from_addr"] != peer or previous["thread"] != thread or previous["to_addr"] != sub:
                        raise BusError(409, "id_conflict")
                    out.append({"id": previous["id"], "revision": previous["revision"],
                                "thread": thread, "to": sub, "to_host": sub_host})
                    continue
                if th is not None:
                    project_t = th["project"]
                else:
                    project_t = project
                r = self._deposit(c, cid=cid, thread=thread, th=None if create else th, project=project_t,
                                  from_addr=peer, from_host=peer_host, from_role=role, to_addr=sub,
                                  to_host=sub_host, kind=kind, subject="peer status" if create else "", text=text,
                                  refs={}, hop=0, spawn_kind=None, now=now, new_thread_status="done")
                out.append({**r, "thread": thread, "to": sub, "to_host": sub_host})
        return out

    def _events_get(self, host: str, q: dict) -> tuple[int, dict]:
        limit = _qint(q, "limit", 100, 1, 500)
        with self._ro() as c:
            if q.get("thread"):
                t = _match(q.get("thread"), THREAD_RE, "thread")
                rows = c.execute("SELECT * FROM events WHERE thread=? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                                 (t, limit)).fetchall()
            else:
                s = _addr(q.get("session"), "session")[0]
                rows = c.execute("SELECT * FROM events WHERE session_address=? ORDER BY created_at DESC, rowid DESC "
                                 "LIMIT ?", (s, limit)).fetchall()
            return 200, {"events": [self._render_event(c, r) for r in reversed(rows)]}

    # ------------------------------------------------------------ spawn claims
    @staticmethod
    def _spawn_binding(m):
        return {"recipient": m["to_addr"], "route_version": m["route_version"],
                "body_rev": m["body_rev"], "reply_counterparty": m["from_addr"]}

    def _scope_legacy_reopens(self, c):
        pending = c.execute("SELECT m.* FROM events e JOIN messages m ON m.id=json_extract(e.data,'$.letter_id') "
                            "AND m.thread=e.thread WHERE e.id GLOB 'sys:reopen:*' AND e.host='po' "
                            "AND m.reopen_scope IS NULL AND m.kind='request' AND m.from_role='human' "
                            "AND m.body_rev=1 AND m.route_version=1 AND m.to_addr='host:'||m.to_host "
                            "AND m.from_addr=json_extract(e.data,'$.by') AND m.opened_session IS NULL "
                            "AND m.to_host=substr(json_extract(e.data,'$.gone_session'),1,"
                            "instr(json_extract(e.data,'$.gone_session'),'/')-1) "
                            "AND NOT EXISTS (SELECT 1 FROM thread_sessions WHERE letter_id=m.id)").fetchall()
        for m in pending:
            if c.execute("UPDATE threads SET spawn_budget=spawn_budget-1, rate_grants=rate_grants-1 "
                         "WHERE thread=? AND spawn_budget>spawns_total AND rate_grants>0", (m["thread"],)).rowcount:
                c.execute("UPDATE messages SET reopen_scope=? WHERE id=?", (self._reopen_scope(m), m["id"]))
                self._change(c, [m["to_host"]], "message", m["id"])
        c.execute("UPDATE threads SET rate_grants=0 WHERE rate_grants>0")

    def _reopen_scope(self, m):
        return _sha(json.dumps([m["id"], m["thread"], m["project"], m["to_host"], self._spawn_binding(m),
                                m["kind"], m["subject"], m["text"], m["text_sha"], m["refs"]], sort_keys=True))

    @staticmethod
    def _opening(c, m):
        return c.execute("SELECT 1 FROM thread_sessions s, json_each(s.bindings) b WHERE s.thread=? "
                         "AND (s.opening=1 OR s.state IN ('opened','ended')) AND b.key=? AND json_extract(b.value,'$.body_rev')=?",
                         (m["thread"], m["id"], m["body_rev"])).fetchone()

    def _handoff(self, host, d):
        target, owner = _addr(d.get("session_address"), "session_address")
        token = _match(d.get("token"), ID_RE, "token")
        bindings = d.get("bindings")
        if owner != host:
            raise BusError(403, "host_mismatch")
        if not isinstance(bindings, dict) or not bindings:
            raise _bad("bindings")
        rekey_cands: list[str] = []
        if "rekey" in d:
            entry = d["rekey"]
            if not isinstance(entry, dict) or set(entry.keys()) != {"session_id", "mail_sid", "aliases"}:
                raise _bad("rekey")
            sid = _match(entry.get("session_id"), SID_RE, "session_id")
            stable = target.split("/", 1)[1]
            aliases = entry.get("aliases")
            if (entry.get("mail_sid") != stable or sid == stable
                    or not isinstance(aliases, list) or not aliases or stable not in aliases
                    or sid in aliases or len(set(aliases)) != len(aliases) or len(aliases) > 32
                    or not all(isinstance(n, str) and re.fullmatch(r"[0-9a-fA-F-]{8,64}", n) for n in (sid, *aliases))):
                raise _bad("rekey")
            rekey_cands = [f"{host}/{n}" for n in (sid, *aliases) if n != stable]
        with self._tx() as c:
            rekey_aliases = {
                addr for addr in rekey_cands
                if not c.execute("SELECT 1 FROM sessions WHERE address=?", (addr,)).fetchone()
                and not c.execute("SELECT 1 FROM thread_sessions WHERE session=?", (addr,)).fetchone()
            }
            ended = set()
            for mid, binding in bindings.items():
                m = c.execute("SELECT * FROM messages WHERE id=? AND to_host=?", (mid, host)).fetchone()
                if not m or not self._matches_route(m, binding) or binding != self._spawn_binding(m):
                    if d.get("release") is True:
                        continue
                    raise BusError(409, "stale_route", letter_id=mid)
                if d.get("release") is True:
                    if c.execute("UPDATE messages SET handoff=NULL, opened_session=NULL WHERE id=? AND handoff=? "
                                 "AND COALESCE(opened_session,to_addr)=? AND delivered_at IS NULL AND read_at IS NULL",
                                 (mid, token, target)).rowcount:
                        ended.add(m["to_addr"])
                    continue
                if m["reopen_scope"] is not None:
                    raise BusError(409, "reopen_requires_spawn", letter_id=mid)
                if (m["handoff"] not in (None, token) or m["opened_session"] not in (None, target)
                        or self._opening(c, m)):
                    raise BusError(409, "handoff_reserved", letter_id=mid)
                worker = target != m["to_addr"]
                if worker and m["to_addr"] not in rekey_aliases and not c.execute(
                        "SELECT 1 FROM thread_sessions WHERE thread=? AND host=? AND session=? "
                        "AND spawn_kind='worker' AND active=1 AND state='opened'", (m["thread"], host, target)).fetchone():
                    pending_open = bool(c.execute(
                        "SELECT 1 FROM thread_sessions WHERE thread=? AND host=? AND session=? "
                        "AND spawn_kind='worker' AND active=1 AND state='pending'", (m["thread"], host, target)).fetchone())
                    raise BusError(409, "worker_not_open", letter_id=mid,
                                   **({"opening_pending": True} if pending_open else {}))
                c.execute("UPDATE messages SET handoff=?,opened_session=? WHERE id=?",
                          (token, target if worker else m["opened_session"], mid))
                if worker and not m["opened_session"]:
                    self._change(c, [host], "message", mid)
            for addr in ended:
                if _ended(c.execute("SELECT * FROM sessions WHERE address=?", (addr,)).fetchone()):
                    self._redirect_stuck(c, addr)
        return 200, {"token": token}

    def _spawn_claim(self, host: str, d: dict) -> tuple[int, dict]:
        thread = _match(d.get("thread"), THREAD_RE, "thread")
        letter_id = _match(d.get("letter_id"), ID_RE, "letter_id")
        sk = _enum(d.get("spawn_kind"), SPAWNABLE, "spawn_kind")
        reserved = _addr(d.get("session_address"), "session_address", required=False)
        if reserved and (reserved[1] != host or reserved[0].split("/")[1] in ("dashboard-human", "anonymous")):
            raise BusError(403, "host_mismatch")
        if d.get("host") not in (None, "", host):
            raise BusError(403, "host_mismatch")
        with self._tx() as c:
            now = self.clock()
            self._release_expired(c)
            if c.execute("SELECT 1 FROM purged_threads WHERE thread=?", (thread,)).fetchone():
                raise BusError(409, "purged")
            m = self._resolve_msg(c, letter_id)
            if m is None:
                raise BusError(404, "unknown_letter")
            if m["thread"] != thread:
                raise _bad("thread", "mismatch")
            if m["to_host"] != host:
                raise BusError(403, "not_recipient")
            members = {m["id"]: m}
            bindings = d.get("bindings")
            if bindings is not None:
                if not isinstance(bindings, dict) or m["id"] not in bindings:
                    raise _bad("bindings")
                for mid, binding in bindings.items():
                    member = c.execute("SELECT * FROM messages WHERE id=? AND thread=? AND to_addr=?",
                                       (mid, thread, m["to_addr"])).fetchone()
                    if (member is None or not self._matches_route(member, binding)
                            or not {"recipient", "route_version", "body_rev", "reply_counterparty"} <= binding.keys()):
                        return 409, {"granted": False, "reason": "stale_route"}
                    members[mid] = member
            if not self._matches_route(m, d) or self._stale(m, d.get("revision")):
                return 409, {"granted": False, "reason": "stale_route"}
            if d.get("restore_deferred") is True:
                if (not bindings or not m["spawn_deferred"] or m["kind"] not in SPAWNABLE[sk]
                        or any(bindings[mid] != self._spawn_binding(row) or row["handoff"] or row["opened_session"]
                               or row["delivered_at"] or row["sender_spawn_kind"] == "checker"
                               or row["deferred_group"] not in (None, m["id"])
                               or (mid != m["id"] and row["spawn_deferred"] and not row["deferred_group"])
                               or self._opening(c, row) for mid, row in members.items())):
                    raise BusError(409, "legacy_deferred_recovery_required")
                if m["deferred_group"]:
                    expected = {"spawn_kind": sk, "bindings": bindings}
                    if self._deferred_groups(c, thread, m["id"]).get(m["id"]) != expected:
                        raise BusError(409, "review_changed")
                else:
                    if c.execute("SELECT 1 FROM thread_sessions s,json_each(?) b WHERE s.thread=? AND "
                                 "(s.letter_id=b.key OR EXISTS (SELECT 1 FROM json_each(s.bindings) prior "
                                 "WHERE prior.key=b.key))", (json.dumps(bindings), thread)).fetchone():
                        raise BusError(409, "legacy_deferred_recovery_required")
                    self._store_deferred(c, host, m["id"], sk, bindings)
                t = self._thread_row(c, thread)
                active = m["id"] in _jl(t["continue_scope"], {})
                return 200, {"restored": True, "generation": t["continues"] - int(active)}
            if d.get("reconcile") is True:
                if not reserved or not bindings:
                    raise _bad("session_address")
                claim = c.execute("SELECT * FROM thread_sessions WHERE session=?", (reserved[0],)).fetchone()
                if not claim:
                    return 409, {"reason": "no_claim"}
                if (claim["letter_id"] != m["id"] or claim["spawn_kind"] != sk or
                        claim["thread"] != thread or bindings != _jl(claim["bindings"], {})):
                    return 409, {"reason": "stale_route"}
                return 200, {"claim_state": claim["state"], "opening": bool(claim["opening"]),
                             "session": claim["session"], "claim_id": claim["claim_id"], "hop": claim["hop"]}
            if any(row["handoff"] for row in members.values()):
                return 409, {"granted": False, "reason": "handoff_reserved"}
            if "open_claim" in d:
                claim_id = _match(d["open_claim"], ID_RE, "open_claim")
                claim = c.execute("SELECT * FROM thread_sessions WHERE claim_id=? AND state='pending' AND host=? "
                                  "AND letter_id=? AND session=? AND spawn_kind=?",
                                  (claim_id, host, m["id"], reserved[0] if reserved else None, sk)).fetchone()
                if not claim or not bindings or bindings != _jl(claim["bindings"], {}):
                    return 409, {"granted": False, "reason": "stale_route"}
                if not claim["active"] or not claim["session"]:
                    return 409, {"granted": False, "reason": "handoff_reserved"}
                c.execute("UPDATE thread_sessions SET opening=1 WHERE claim_id=?", (claim_id,))
                return 200, {"granted": True, "claim_id": claim_id}
            t = self._thread_row(c, thread)
            new_hop = m["hop"] + 1
            group = {"spawn_kind": sk, "bindings": {mid: self._spawn_binding(row) for mid, row in members.items()}}
            scope = _jl(t["continue_scope"], {})
            reopened = m["reopen_scope"] is not None
            if any(row["reopen_scope"] is not None for row in members.values()) and (
                    len(members) != 1 or sk != "worker" or letter_id != m["id"]
                    or m["reopen_scope"] != self._reopen_scope(m)):
                reopen_ids = ([mid for mid, row in members.items()
                               if row["reopen_scope"] is not None and row["reopen_scope"] == self._reopen_scope(row)]
                              if len(members) > 1 and sk == "worker" else [])
                return 409, {"granted": False, "reason": "review_changed",
                             **({"reopen_ids": reopen_ids} if reopen_ids else {})}
            continued = scope.get(m["id"]) == group
            approved = reopened or continued
            if any(row["spawn_deferred"] and row["deferred_group"] is None for row in members.values()):
                raise BusError(409, "legacy_deferred_recovery_required", action="restore_recipient_watcher_ledger")
            if m["id"] in scope or any(row["spawn_deferred"] for row in members.values()):
                pending = self._deferred_groups(c, thread, m["id"])
                if pending.get(m["id"]) != group or (m["id"] in scope and not continued):
                    return 409, {"granted": False, "reason": "review_changed"}

            def deny(reason: str, flag: Optional[str] = None, **extra: Any) -> tuple[int, dict]:
                if new_boss and reason in NEW_BOSS_FLAG:
                    # The allowance may have been consumed since deposit. Keep the fallback atomic with
                    # this denial; an automatic redirect never earns a free grant or remains host-stranded.
                    flag = "waiting_human"
                    target = f"{host}/dashboard-human"
                    refs = {**_jl(m["refs"], {}), "new_boss": False, "no_new_boss": reason}
                    c.execute("UPDATE messages SET to_addr=?, refs=?, route_version=route_version+1, spawn_deferred=0 WHERE id=?",
                              (target, json.dumps(refs), m["id"]))
                    c.execute("DELETE FROM receipts WHERE message_id=? AND recipient=?", (m["id"], m["to_addr"]))
                    moved = c.execute("SELECT * FROM messages WHERE id=?", (m["id"],)).fetchone()
                    self._record_redirect(c, moved, refs["redirected_from"], flag)
                    extra["fallback_to"] = target
                    self._change(c, [m["to_host"]], "message", m["id"])
                elif flag:
                    extra["generation"] = t["continues"]
                    c.execute(f"UPDATE threads SET {flag}=1 WHERE thread=?", (thread,))
                    self._store_deferred(c, host, m["id"], sk, group["bindings"])
                self._system_event(c, f"claim:{reason}:{m['id']}:{host}:{t['continues']}", thread, reason,
                                   f"no {sk} spawn on {host} for letter {m['id']}: {reason}",
                                   {"letter_id": m["id"], "host": host, "spawn_kind": sk, "hop": new_hop, **extra})
                return 409, {"granted": False, "reason": reason, **extra}

            # A PO-tagged new-boss letter (actionable kind redirected to `host:<h>`) opens a worker like a request,
            # through every check below (hop, checker sender, closed, cap, rate); never a checker.
            new_boss = _new_boss_letter(m)
            if (m["kind"] not in SPAWNABLE[sk] and not (sk == "worker" and new_boss)) or (sk == "checker" and new_boss):
                return deny("not_spawnable")
            if m["to_addr"].endswith("/dashboard-human"):
                return deny("not_spawnable")
            if m["sender_spawn_kind"] == "checker":  # letters from a checker never cause a spawn
                return deny("checker")
            if t["closed_at"] is not None:
                return deny("closed")
            if new_hop > self.cfg["max_hop"]:
                return deny("hop_limit")
            prev = c.execute("SELECT * FROM thread_sessions WHERE letter_id=? AND host=? AND state IN "
                             "('pending','opened','ended') ORDER BY created_at DESC LIMIT 1", (m["id"], host)).fetchone()
            if prev is not None:
                return deny("active_exists" if prev["active"] else "already_spawned",
                            claim_id=prev["claim_id"], session=prev["session"],
                            claim_state=prev["state"], hop=prev["hop"])
            if any(self._opening(c, row) for row in members.values()):
                return deny("handoff_reserved")
            act = c.execute("SELECT * FROM thread_sessions WHERE thread=? AND host=? AND active=1",
                            (thread, host)).fetchone()
            if act is not None and act["session"] and act["state"] == "opened":
                reg = c.execute("SELECT * FROM sessions WHERE address=?", (act["session"],)).fetchone()
                if _ended(reg):
                    self._end_thread_sessions(c, act["session"])
                    act = None
            if act is not None and not (act["spawn_kind"] == "checker" and sk == "worker" and act["state"] == "opened"):
                return deny("active_exists", spawn_kind=act["spawn_kind"], claim_id=act["claim_id"], session=act["session"],
                            claim_state=act["state"], hop=act["hop"])
            if not approved and t["spawns_total"] >= t["spawn_budget"]:
                return deny("thread_cap", flag="needs_human")
            # every claim counts (failed/expired too): a crash-looping spawn must not dodge the caps
            recent = c.execute("SELECT COUNT(*) FROM thread_sessions WHERE host=? AND created_at > ?",
                               (host, now - 3600)).fetchone()[0]
            use_grant = recent >= self.cfg["max_spawns_per_hour"]
            if use_grant and not approved:
                return deny("rate_limit", flag="waiting_human")
            if reserved and c.execute("SELECT 1 FROM thread_sessions WHERE session=?", (reserved[0],)).fetchone():
                return deny("session_in_use")
            if act is not None:
                c.execute("UPDATE thread_sessions SET active=NULL WHERE claim_id=?", (act["claim_id"],))
            claim_id = uuid.uuid4().hex
            # Reserve identity before Popen: the first input can send mail before /opened arrives.
            c.execute("INSERT INTO thread_sessions(claim_id, thread, host, letter_id, spawn_kind, hop, state, active, "
                      "created_at, expires_at, session, bindings) VALUES (?,?,?,?,?,?,'pending',1,?,?,?,?)",
                      (claim_id, thread, host, m["id"], sk, new_hop, now, now + self.cfg["claim_ttl"],
                       reserved[0] if reserved else None, json.dumps(bindings) if bindings else None))
            c.execute("UPDATE threads SET spawns_total=spawns_total+1, "
                      "spawn_budget=spawn_budget+?, continue_scope=CASE WHEN ? THEN NULL ELSE continue_scope END, "
                      "updated_at=? WHERE thread=?", (approved, continued, now, thread))
            if reopened:
                c.execute("UPDATE messages SET reopen_scope=NULL WHERE id=?", (m["id"],))
            for mid, member in members.items():
                if member["spawn_deferred"]:
                    c.execute("UPDATE messages SET spawn_deferred=0, deferred_group=NULL, deferred_binding=NULL WHERE id=?", (mid,))
                    self._change(c, [m["to_host"]], "message", mid)
            self._system_event(c, f"granted:{claim_id}", thread, "spawn_granted",
                               f"{sk} spawn granted on {host} for letter {m['id']} (hop {new_hop})",
                               {"claim_id": claim_id, "letter_id": m["id"], "host": host, "spawn_kind": sk,
                                "hop": new_hop, "rate_grant_used": use_grant})
            return 200, {"granted": True, "claim_id": claim_id, "hop": new_hop, "thread": thread,
                         "letter_id": m["id"], "spawn_kind": sk, "expires_at": now + self.cfg["claim_ttl"]}

    def _claim_report(self, host: str, claim_id: str, what: str, d: dict) -> tuple[int, dict]:
        sess = _addr(d.get("session_address"), "session_address", required=(what == "opened"))
        reason = _match(d.get("reason"), TOKEN_RE, "reason", required=False)
        if sess and (sess[1] != host or sess[0].split("/")[1] in ("dashboard-human", "anonymous")):
            raise BusError(403, "host_mismatch")
        with self._tx() as c:
            now = self.clock()
            self._release_expired(c)
            cl = c.execute("SELECT * FROM thread_sessions WHERE claim_id=?", (claim_id,)).fetchone()
            if cl is None:
                raise BusError(404, "unknown_claim")
            if cl["host"] != host:
                raise BusError(403, "not_claim_host")
            if what == "resolve-opening":
                if d.get("claim_id") != claim_id or cl["thread"] != d.get("thread"):
                    raise BusError(409, "claim_mismatch")
                plan = self._thread_review(c, self._thread_row(c, cl["thread"]), host, what, d)
                if not self._consume(c, host, what, d, plan):
                    raise BusError(403, "approval_used")
                what = "opened" if d["outcome"] == "opened" else "failed"
            m = c.execute("SELECT * FROM messages WHERE id=?", (cl["letter_id"],)).fetchone()
            if what == "failed":
                if cl["state"] in ("opened", "ended"):
                    raise BusError(409, "claim_already_opened")
                if cl["opening"] and (not sess or sess[0] != cl["session"] or c.execute(
                        "SELECT 1 FROM sessions WHERE address=?", (cl["session"],)).fetchone()):
                    raise BusError(409, "opening_requires_reconciliation")
                if cl["state"] == "failed":
                    return 200, {"claim_id": claim_id, "state": "failed", "duplicate": True}
                if cl["opening"]:
                    reason = "confirmed_non_open"
                elif reason == "confirmed_non_open":
                    raise _bad("reason")
                c.execute("UPDATE thread_sessions SET state='failed', opening=0, active=NULL, reason=? WHERE claim_id=?",
                          (reason or "failed", claim_id))
                self._system_event(c, f"failed:{claim_id}", cl["thread"], "spawn_failed",
                                   f"{cl['spawn_kind']} spawn on {host} failed: {reason or 'failed'}",
                                   {"claim_id": claim_id, "letter_id": cl["letter_id"]})
                if m and _ended(c.execute("SELECT * FROM sessions WHERE address=?", (m["to_addr"],)).fetchone()):
                    self._redirect_stuck(c, m["to_addr"])
                return 200, {"claim_id": claim_id, "state": "failed"}
            if cl["state"] in ("opened", "ended"):
                if cl["session"] == sess[0]:
                    return 200, {"claim_id": claim_id, "state": cl["state"], "session": cl["session"], "duplicate": True}
                raise BusError(409, "claim_already_opened")
            if cl["session"] and cl["session"] != sess[0]:
                raise BusError(409, "session_mismatch")
            if cl["state"] == "failed":
                raise BusError(409, "claim_failed")
            if cl["bindings"] and not cl["opening"]:
                raise BusError(409, "claim_not_validated")
            if cl["state"] == "released" or not cl["active"]:
                t = c.execute("SELECT closed_at FROM threads WHERE thread=?", (cl["thread"],)).fetchone()
                if t is None or t["closed_at"] is not None:
                    raise BusError(409, "closed")
                other = c.execute("SELECT 1 FROM thread_sessions WHERE thread=? AND host=? AND active=1",
                                  (cl["thread"], host)).fetchone()
                if other is not None:
                    raise BusError(409, "claim_expired")
            try:
                c.execute("UPDATE thread_sessions SET state='opened', opening=0, active=1, session=?, opened_at=? "
                          "WHERE claim_id=?", (sess[0], now, claim_id))
            except sqlite3.IntegrityError:
                raise BusError(409, "session_in_use")
            if m is not None:
                if m["opened_session"] is None:
                    c.execute("UPDATE messages SET opened_session=? WHERE id=?", (sess[0], m["id"]))
                    self._change(c, [m["to_host"]], "message", m["id"])
                if cl["spawn_kind"] == "worker":
                    # A reopened thread follows its newest worker, not the first (ended) one.
                    c.execute("UPDATE threads SET opened_session=? WHERE thread=?",
                              (sess[0], cl["thread"]))
                for mid, binding in _jl(cl["bindings"], {}).items():
                    if mid == m["id"]:
                        continue
                    sibling = self._resolve_msg(c, mid)
                    if sibling and self._matches_route(sibling, binding):
                        c.execute("UPDATE messages SET opened_session=? WHERE id=?", (sess[0], mid))
                        self._set_receipt(c, sibling, sibling["to_addr"], "accepted", None, sess[0])
                        self._change(c, [host], "message", mid)
                self._set_receipt(c, m, m["to_addr"], "accepted", None, sess[0])
                self._auto_watch(c, m["from_addr"], sess[0])
            self._system_event(c, f"opened:{claim_id}", cl["thread"], "spawn_opened",
                               f"{cl['spawn_kind']} session {sess[0]} opened (hop {cl['hop']})",
                               {"claim_id": claim_id, "session": sess[0], "hop": cl["hop"]})
            if _ended(c.execute("SELECT * FROM sessions WHERE address=?", (sess[0],)).fetchone()):
                self._end_thread_sessions(c, sess[0])
                return 200, {"claim_id": claim_id, "state": "ended", "session": sess[0]}
            return 200, {"claim_id": claim_id, "state": "opened", "session": sess[0], "hop": cl["hop"]}

    @staticmethod
    def _live_session(c: sqlite3.Connection, address: str, now: float, settle: int) -> bool:
        """A registered session that is not finally ended (never-registered addresses cannot have a watcher)."""
        return c.execute("SELECT 1 FROM sessions WHERE address=?", (address,)).fetchone() is not None \
            and not _final_end(c, address, now, settle)

    def purge_threads(self, threads=None, *, stale=False, by="dashboard-human", min_age_hours=12,
                      dry_run=True, protect=None, host=None):
        body = dict(threads=threads, stale=stale, by=by, min_age_hours=min_age_hours, dry_run=dry_run, protect=protect)
        if dry_run is False:
            body.update(self._approve(host, {"action": "purge", "body": body})[1])
        return self._thread_purge(host, body)[1]

    def _purge_threads(self, threads: Optional[list[str]] = None, *, stale: bool = False,
                      by: str = "dashboard-human", min_age_hours: float = 12, dry_run: bool = True,
                      protect: Optional[list[str]] = None, host: Optional[str] = None,
                      approval: Optional[dict] = None) -> dict:
        """Export and remove terminal threads atomically with permanent replay barriers.

        `host` limits HTTP callers to their own parties; omission is the hub admin path.
        Export intentionally occurs while the SQLite write transaction is held, before any deletion.
        """
        if not isinstance(stale, bool) or not isinstance(dry_run, bool):
            raise _bad("flags")
        if threads is not None and not isinstance(threads, list):
            raise _bad("threads")
        if protect is not None and not isinstance(protect, list):
            raise _bad("protect")
        requested = list(dict.fromkeys(_match(x, THREAD_RE, "thread") for x in (threads or [])))
        protected = set(_match(x, THREAD_RE, "protect") for x in (protect or []))
        if bool(requested) == stale:
            raise _bad("selection")
        if isinstance(min_age_hours, bool) or not isinstance(min_age_hours, (int, float)) \
                or not math.isfinite(min_age_hours) or min_age_hours < 0:
            raise _bad("min_age_hours")
        by = _match(by, SID_RE, "by")
        selected, skipped, export_path = [], [], None
        with self._tx() as c:
            now, settle = self.clock(), self.cfg["purge_settle_s"]
            rows = c.execute("SELECT * FROM threads ORDER BY updated_at DESC, thread").fetchall()
            found = set()
            exports = []
            for t in rows:
                tid = t["thread"]
                if not stale and tid not in requested:
                    continue
                found.add(tid)
                if host and host not in (t["from_host"], t["to_host"]):
                    if not stale:
                        raise BusError(403, "not_party")
                    continue
                summary = self._thread_summary(c, t, host or t["from_host"])
                status = summary["status"]
                receipts = c.execute("SELECT * FROM receipts WHERE thread=? OR message_id IN "
                                     "(SELECT id FROM messages WHERE thread=?)", (tid, tid)).fetchall()
                item = {"thread": tid, "status": status, "subject": t["subject"],
                        "updated_at": t["updated_at"], "messages": summary["count"], "receipts": len(receipts)}
                reason = None
                if tid in protected:
                    reason = "protected"
                elif status not in ("recipient-gone", "closed", "done", "failed"):
                    reason = "open_status"
                elif status == "recipient-gone" and not _final_end(c, summary["gone_session"], now, settle):
                    reason = "recipient_resumed"
                elif c.execute("SELECT 1 FROM thread_sessions WHERE thread=? AND "
                               "(state IN ('pending','opened') OR active=1)", (tid,)).fetchone():
                    reason = "active_claim"
                elif c.execute("SELECT 1 FROM thread_sessions WHERE thread=? AND created_at>?",
                               (tid, self.clock() - 3600)).fetchone():
                    reason = "recent_claim"  # claims feed the per-host hourly spawn cap, failed ones included
                elif any(not _final_end(c, r["session"], now, settle) for r in c.execute(
                        "SELECT DISTINCT session FROM thread_sessions WHERE thread=? AND session IS NOT NULL "
                        "AND NOT (state='failed' AND reason IS 'confirmed_non_open' AND NOT EXISTS "
                        "(SELECT 1 FROM sessions WHERE address=thread_sessions.session))", (tid,))):
                    reason = "live_origin"  # hop/checker lineage of a session is read from its claim row
                elif tid.startswith("letter:peer-") and not any(
                        _final_end(c, a, now, settle) for a in (t["from_addr"], t["to_addr"])):
                    reason = "peer_live"  # a resumed pair may create new letters; only old aliases are barred
                elif any(self._live_session(c, m["to_addr"], now, settle) for m in c.execute(
                        "SELECT DISTINCT to_addr FROM messages WHERE thread=? AND delivered_at IS NULL "
                        "AND read_at IS NULL", (tid,))):
                    # No delivered/read receipt yet: the recipient's watcher (or an offline host catching up) may
                    # still hold or fetch the letter, and the purge drops its `message` change rows.
                    reason = "undelivered"
                elif self.clock() - t["updated_at"] < min_age_hours * 3600:
                    reason = "young"
                if reason:
                    skipped.append({**item, "reason": reason})
                    continue
                item["routes"] = [tuple(r) for r in c.execute(
                    "SELECT id, revision, to_addr FROM messages WHERE thread=? ORDER BY rowid", (tid,))]
                selected.append(item)
                if not dry_run:
                    messages = c.execute("SELECT * FROM messages WHERE thread=?", (tid,)).fetchall()
                    exports.append({"thread": dict(t), "messages": [dict(x) for x in messages],
                                    "receipts": [dict(x) for x in receipts],
                                    "thread_sessions": [dict(x) for x in c.execute(
                                        "SELECT * FROM thread_sessions WHERE thread=?", (tid,))],
                                    "events": [dict(x) for x in c.execute(
                                        "SELECT * FROM events WHERE thread=?", (tid,))],
                                    "message_ids": [dict(x) for x in c.execute(
                                        "SELECT * FROM message_ids WHERE message_id IN "
                                        "(SELECT id FROM messages WHERE thread=?)", (tid,))]})
            for tid in requested:
                if tid not in found:
                    skipped.append({"thread": tid, "reason": "not_found"})
            if not dry_run:
                self._consume(c, host, "purge", approval or {}, selected)
            if exports:
                directory = self.db_path.parent / "purged"
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.chmod(directory, 0o700)
                stamp = datetime.fromtimestamp(self.clock(), timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                final = directory / f"{stamp}-{len(exports)}-{uuid.uuid4().hex}-threads.json"
                fd, temp_name = tempfile.mkstemp(prefix=".purge-", dir=directory)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump({"threads": exports}, f, ensure_ascii=False)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(temp_name, final)
                    dirfd = os.open(directory, os.O_RDONLY)
                    try:
                        os.fsync(dirfd)
                    finally:
                        os.close(dirfd)
                except BaseException:
                    if os.path.exists(temp_name):
                        os.unlink(temp_name)
                    raise
                export_path = str(final)
                for entry in exports:
                    t = entry["thread"]
                    tid = t["thread"]
                    hosts = {t["from_host"], t["to_host"]}
                    for m in entry["messages"]:
                        hosts.update((m["from_host"], m["to_host"]))
                    for receipt in entry["receipts"]:
                        hosts.update((receipt["from_host"], receipt["to_host"]))
                    hosts.update(r[0] for r in c.execute("SELECT host FROM changes WHERE kind='withdrawal' AND ref IN "
                                                        "(SELECT id FROM messages WHERE thread=?)", (tid,)))
                    if not tid.startswith("letter:peer-"):
                        c.executemany("INSERT INTO purged_thread_hosts VALUES (?,?)", [(tid, h) for h in hosts])
                        c.execute("INSERT INTO purged_threads VALUES (?,?,?,?,?)",
                                  (tid, t["from_host"], t["to_host"], self.clock(), by))
                    else:
                        c.execute("INSERT OR IGNORE INTO purged_peer_messages SELECT id, from_host, to_host "
                                  "FROM messages WHERE thread=?", (tid,))
                    c.execute("DELETE FROM changes WHERE (kind IN ('message','withdrawal') AND ref IN "
                              "(SELECT id FROM messages WHERE thread=?)) OR (kind='event' AND ref IN "
                              "(SELECT id FROM events WHERE thread=?)) OR (kind='receipt' AND "
                              "json_valid(ref) AND json_extract(ref, '$[0]') IN "
                              "(SELECT message_id FROM receipts WHERE thread=? OR message_id IN "
                              "(SELECT id FROM messages WHERE thread=?)))", (tid, tid, tid, tid))
                    c.execute("DELETE FROM receipts WHERE thread=? OR message_id IN "
                              "(SELECT id FROM messages WHERE thread=?)", (tid, tid))
                    c.execute("INSERT OR IGNORE INTO purged_session_origins SELECT session, thread, hop, spawn_kind "
                              "FROM thread_sessions WHERE thread=? AND session IS NOT NULL", (tid,))
                    c.execute("DELETE FROM thread_sessions WHERE thread=?", (tid,))
                    c.execute("DELETE FROM events WHERE thread=?", (tid,))
                    c.execute("DELETE FROM messages WHERE thread=?", (tid,))
                    c.execute("DELETE FROM threads WHERE thread=?", (tid,))
                    # Invalidate entire frozen snapshots rather than serving deleted messages on a later page.
                    c.execute("DELETE FROM catchup_pages WHERE snapshot IN (SELECT snapshot FROM catchup_pages, "
                              "json_each(catchup_pages.payload) WHERE json_extract(json_each.value, '$.thread.thread')=?)",
                              (tid,))
                    if tid.startswith("letter:peer-"):
                        for m in entry["messages"]:
                            self._change(c, (m["from_host"], m["to_host"]), "message_purged", m["id"])
                    else:
                        self._change(c, hosts, "thread_purged", tid)
        return {"purged": selected, "skipped": skipped, "export_path": export_path, "dry_run": dry_run}

    @staticmethod
    def _request_hash(host, action, body):
        fields = {k: v for k, v in body.items() if k != "human_proof"}
        return _sha(json.dumps([host, action, fields], sort_keys=True, allow_nan=False))

    def _binding(self, host, action, body, selected):
        return self._request_hash(host, action, body) + _sha(json.dumps(selected, sort_keys=True, allow_nan=False))

    def _approve(self, host: str, d: dict) -> tuple[int, dict]:
        action, body = d.get("action"), d.get("body")
        if action not in ("purge", "reopen", "continue", "close", "messages", "resolve-opening") or not isinstance(body, dict) or \
                body.get("by") != "dashboard-human" or "human_proof" in body:
            raise BusError(403, "human_only")
        selected = None
        if action == "purge":
            selected = self._thread_purge(host, dict(body, dry_run=True))[1]["purged"]
        else:
            with self._ro() as c:
                thread = _match(body.get("thread"), THREAD_RE, "thread", required=action != "messages")
                if action == "messages":
                    thread = self._human_thread(host, body)
                t = c.execute("SELECT * FROM threads WHERE thread=?", (thread,)).fetchone()
                if action == "messages":
                    selected = self._route(c, t, f"{host}/dashboard-human", self._resolve_target(c, body.get("to"))[0],
                                           _enum(body.get("kind"), KINDS, "kind"))
                    selected = self._message_review(selected, t, thread, body.get("project"))
                elif t and host in (t["from_host"], t["to_host"]):
                    if action == "continue" and c.execute("SELECT 1 FROM messages WHERE thread=? AND spawn_deferred=1 "
                                                          "AND deferred_group IS NULL", (thread,)).fetchone():
                        raise BusError(409, "legacy_deferred_recovery_required", action="restore_recipient_watcher_ledger")
                    selected = self._thread_review(c, t, host, action, body)
        binding = self._binding(host, action, body, selected)
        review = json.dumps({"host": host, "action": action, "request": body,
                             "reviewed_target": selected.get("target") if isinstance(selected, dict) else selected,
                             "effective": selected}, ensure_ascii=True, indent=2)
        if not confirm_operator(review):
            raise BusError(403, "human_only")
        token = secrets.token_hex(32)
        with self._tx() as c:
            c.execute("DELETE FROM approvals WHERE expires<=?", (self.clock(),))
            c.execute("INSERT INTO approvals VALUES (?,?,?,0)",
                      (_sha(token), binding, self.clock() + 60))
        return 200, {"human_proof": token}

    def _consume(self, c, host, action, body, selected=None, *, duplicate=False):
        token = body.get("human_proof")
        if body.get("by") != "dashboard-human" or not isinstance(token, str) or not HEX64_RE.fullmatch(token):
            raise BusError(403, "human_only")
        key = _sha(token)
        row = c.execute("SELECT * FROM approvals WHERE token=? AND expires>?", (key, self.clock())).fetchone()
        binding = self._binding(host, action, body, selected)
        if not row or row["binding"][:64] != binding[:64]:
            raise BusError(403, "human_only")
        if row["used"]:
            if action == "purge" or not body.get("client_id" if action != "messages" else "id"):
                raise BusError(403, "approval_used")
            return False
        if duplicate:
            return False
        if row["binding"] != binding:
            if action == "purge":
                raise BusError(403, "human_only")
            raise BusError(409, "review_changed")
        c.execute("UPDATE approvals SET used=1 WHERE token=?", (key,))
        return True

    def _thread_purge(self, host: str, d: dict) -> tuple[int, dict]:
        if d.get("by", "dashboard-human") != "dashboard-human":
            raise BusError(403, "human_only")
        return 200, self._purge_threads(d.get("threads"), stale=d.get("stale", False),
                                      min_age_hours=d.get("min_age_hours", 12), dry_run=d.get("dry_run", True),
                                      protect=d.get("protect"), host=host, approval=d)

    def _store_deferred(self, c, host, primary, kind, bindings):
        for mid, binding in bindings.items():
            c.execute("UPDATE messages SET spawn_deferred=1, deferred_group=?, deferred_binding=? WHERE id=?",
                      (primary, json.dumps({"spawn_kind": kind, **binding}), mid))
            self._change(c, [host], "message", mid)

    def _detach_deferred(self, c, member):
        if not member["spawn_deferred"]:
            return
        primary = member["deferred_group"] or member["id"]
        thread = member["thread"]
        scope = _jl(self._thread_row(c, thread)["continue_scope"], {})
        if primary in scope:
            del scope[primary]
            c.execute("UPDATE threads SET continue_scope=? WHERE thread=?", (json.dumps(scope) if scope else None, thread))
        c.execute("UPDATE messages SET spawn_deferred=0,deferred_group=NULL,deferred_binding=NULL WHERE id=?",
                  (member["id"],))
        if primary == member["id"]:
            for row in c.execute("SELECT * FROM messages WHERE deferred_group=? ORDER BY rowid", (primary,)).fetchall():
                kind = _jl(row["deferred_binding"], {}).get("spawn_kind")
                if row["kind"] in SPAWNABLE.get(kind, ()):
                    c.execute("UPDATE messages SET deferred_group=id WHERE id=?", (row["id"],))
                else:
                    c.execute("UPDATE messages SET spawn_deferred=0,deferred_group=NULL,deferred_binding=NULL WHERE id=?",
                              (row["id"],))
                self._change(c, [row["to_host"]], "message", row["id"])

    def _detached_for_groups(self, c: sqlite3.Connection, thread: str, groups: dict[str, dict]) -> dict[str, dict]:
        """Authoritative non-group message state on `thread`, independent of read_at and prunable changes."""
        active_ids = {mid for g in groups.values() for mid in (g.get("bindings") or {})}
        out: dict[str, dict] = {}
        for row in c.execute("SELECT * FROM messages WHERE thread=? ORDER BY created_at, rowid", (thread,)):
            if row["id"] in active_ids:
                continue
            if not row["spawn_deferred"] or row["deferred_group"] not in groups:
                out[row["id"]] = self._render_message(row)
        return out

    def _deferred_groups(self, c, thread, primary=None):
        groups = {}
        for row in c.execute("SELECT * FROM messages WHERE thread=? AND spawn_deferred=1 "
                             "AND (? IS NULL OR COALESCE(deferred_group,id)=?) ORDER BY created_at,rowid",
                             (thread, primary, primary)):
            binding = self._spawn_binding(row)
            stored = _jl(row["deferred_binding"], {})
            if row["deferred_group"] is None:
                kind = "worker" if row["kind"] == "request" else "checker"
            else:
                kind = stored.pop("spawn_kind", None)
                if stored != binding:
                    raise BusError(409, "review_changed")
            group = groups.setdefault(row["deferred_group"] or row["id"], {"spawn_kind": kind, "bindings": {}})
            group["bindings"][row["id"]] = binding
        return groups

    def _thread_review(self, c, t, host, action, d):
        thread = t["thread"]
        plan = {"target": thread, "closed_at": t["closed_at"], "project": t["project"],
                "thread_id": thread, "thread_exists": True}
        if action == "resolve-opening":
            claim = _match(d.get("claim_id"), ID_RE, "claim_id")
            _enum(d.get("outcome"), ("opened", "not_opened"), "outcome")
            session = _addr(d.get("session_address"), "session_address")[0]
            row = c.execute("SELECT * FROM thread_sessions WHERE claim_id=? AND session=? AND thread=? "
                            "AND host=? AND state='pending' AND opening=1", (claim, session, thread, host)).fetchone()
            if not row:
                raise BusError(409, "opening_mismatch")
            plan.update(session=session, claim_id=claim, bindings=_jl(row["bindings"], {}), outcome=d["outcome"])
        if action == "continue":
            rows = c.execute("SELECT id, revision, to_addr, route_version, body_rev, text_sha FROM messages "
                             "WHERE thread=? AND spawn_deferred=1 ORDER BY created_at, rowid", (thread,)).fetchall()
            plan.update(deferred=[r["id"] for r in rows], routes=[dict(r) for r in rows],
                        groups=self._deferred_groups(c, thread), generation=t["continues"])
        if action == "close":
            plan["pending"] = [tuple(r) for r in c.execute(
                "SELECT claim_id, session FROM thread_sessions WHERE thread=? AND state='pending' ORDER BY claim_id",
                (thread,))]
        if action != "reopen":
            return plan
        who = f"{host}/dashboard-human"
        text = _str(d, "text", 64000, single_line=False)
        note = _str(d, "note", 4000, single_line=False)
        summary = self._thread_summary(c, t, host)
        if not summary["recipient_gone"]:
            return {"target": None}
        gone = summary["gone_session"]
        plan.update(target="host:" + gone.split("/", 1)[0], gone=gone, subject=t["subject"], refs={},
                    history=[tuple(r) for r in c.execute(
                        "SELECT id, revision, body_rev FROM messages WHERE thread=? ORDER BY rowid", (thread,))])
        if not text or not text.strip():
            original = c.execute("SELECT * FROM messages WHERE thread=? AND kind='request' "
                                 "ORDER BY created_at, rowid LIMIT 1", (thread,)).fetchone()
            recent = c.execute("SELECT * FROM messages WHERE thread=? AND kclass!='peer' AND (id, revision) != (?, ?) "
                               "ORDER BY updated_at DESC, rowid DESC LIMIT 3",
                               (thread, original["id"] if original else "", original["revision"] if original else 0))
            parts = [_MAIL["reopenRequest"].format(sender=original["from_addr"], id=original["id"],
                     revision=original["revision"], text=original["text"][:1500])] if original else []
            parts += [_MAIL["reopenLetter"].format(kind=m["kind"], sender=m["from_addr"], recipient=m["to_addr"],
                      updated_at=m["updated_at"], id=m["id"], revision=m["revision"], text=m["text"][:600])
                      for m in reversed(recent.fetchall())]
            counterpart = self._live_counterpart(c, t, {gone, who})
            if counterpart:
                parts.append(_MAIL["liveCounterpart"].format(counterpart=counterpart))
            plan["refs"]["untrusted_recap"] = parts
            text = _MAIL["reopened"].format(who=who, gone=gone)
        plan["text"] = note + "\n\n" + text if note else text
        return plan

    def _thread_human(self, host: str, d: dict, action: str) -> tuple[int, dict]:
        thread = _match(d.get("thread"), THREAD_RE, "thread")
        who = f"{host}/dashboard-human"
        client_id = _match(d.get("client_id"), ID_RE, "client_id", required=False)
        action_key = f"action:{host}:{client_id}" if client_id else None
        with self._tx() as c:
            t = self._thread_row(c, thread)
            if host not in (t["from_host"], t["to_host"]):
                raise BusError(403, "not_party")
            prior = c.execute("SELECT thread, data FROM events WHERE id=?", (f"sys:{action_key}",)).fetchone() \
                if action == "continue" and action_key else None
            plan = None if prior else self._thread_review(c, t, host, action, d)
            fresh = self._consume(c, host, action, d, plan, duplicate=prior is not None)
            now = self.clock()
            if action == "close":
                if not fresh and t["closed_at"] is None:
                    raise BusError(403, "approval_used")
                if t["closed_at"] is None:
                    c.execute("UPDATE threads SET closed_at=?, closed_by=?, updated_at=? WHERE thread=?",
                              (now, who, now, thread))
                    c.execute("UPDATE thread_sessions SET state='released', active=NULL, reason='closed' "
                              "WHERE thread=? AND state='pending' AND opening=0", (thread,))
                    self._system_event(c, f"closed:{thread}", thread, "closed", f"thread closed by {who}", {"by": who})
                t = c.execute("SELECT * FROM threads WHERE thread=?", (thread,)).fetchone()
                return 200, {"thread": self._thread_summary(c, t, host)}
            if prior:
                data = _jl(prior["data"], {})
                if (prior["thread"] != thread or data.get("reason") != action or
                        data.get("request_hash") not in (None, self._request_hash(host, action, d))):
                    raise BusError(409, "id_conflict")
                return 200, {"thread": self._thread_summary(c, t, host), "duplicate": True}
            if t["closed_at"] is not None:
                return 409, {"error": "closed"}
            if not fresh:
                raise BusError(403, "approval_used")
            budget = max(t["spawn_budget"], t["spawns_total"]) + 1
            c.execute("UPDATE threads SET continue_scope=?, needs_human=0, waiting_human=0, "
                      "continued_at=?, continued_by=?, continues=continues+1, updated_at=? WHERE thread=?",
                      (json.dumps(plan["groups"]), now, who, now, thread))
            deferred = plan["deferred"]
            detached = self._detached_for_groups(c, thread, plan["groups"])
            self._system_event(c, action_key or f"continue:{thread}:{t['continues'] + 1}", thread, "continue",
                               f"Continue by {who}: spawn budget {budget}",
                               {"by": who, "deferred": deferred, "groups": plan["groups"], "detached": detached,
                                "generation": t["continues"] + 1, "spawn_budget": budget,
                                "request_hash": self._request_hash(host, action, d)})
            t = c.execute("SELECT * FROM threads WHERE thread=?", (thread,)).fetchone()
            return 200, {"thread": self._thread_summary(c, t, host), "deferred": deferred}

    def _thread_reopen(self, host: str, d: dict) -> tuple[int, dict]:
        thread = _match(d.get("thread"), THREAD_RE, "thread")
        who = f"{host}/dashboard-human"
        client_id = _match(d.get("client_id"), ID_RE, "client_id", required=False)
        action_key = f"reopen:{host}:{client_id or uuid.uuid4().hex}"
        with self._tx() as c:
            t = self._thread_row(c, thread)
            if host not in (t["from_host"], t["to_host"]):
                raise BusError(403, "not_party")
            plan = self._thread_review(c, t, host, "reopen", d)
            previous = c.execute("SELECT * FROM events WHERE id=?", (f"sys:{action_key}",)).fetchone()
            fresh = self._consume(c, host, "reopen", d, plan, duplicate=previous is not None)
            if previous is not None:
                if previous["thread"] != thread:
                    raise BusError(409, "id_conflict")
                data = _jl(previous["data"], {})
                if data.get("request_hash") != self._request_hash(host, "reopen", d):
                    raise BusError(409, "id_conflict")
                mid = data["letter_id"]
                m = c.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
                return 200, {"thread": self._thread_summary(c, t, host), "id": mid,
                             "letter": self._render_message(m), "duplicate": True}
            if t["closed_at"] is not None:
                return 409, {"error": "closed"}
            if not fresh:
                raise BusError(403, "approval_used")
            if not plan["target"]:
                raise BusError(409, "recipient_live")
            gone = plan["gone"]
            target_host = plan["target"][5:]
            now = self.clock()
            budget = max(t["spawn_budget"], t["spawns_total"]) + 1
            c.execute("UPDATE threads SET needs_human=0, waiting_human=0, "
                      "continued_at=?, continued_by=?, continues=continues+1, updated_at=? WHERE thread=?",
                      (now, who, now, thread))
            # Human authorization resets hop; each action needs a new claimable id even for identical text.
            mid = uuid.uuid4().hex
            self._deposit(c, cid=mid, thread=thread, th=t, project=t["project"], from_addr=who,
                          from_host=host, from_role="human", to_addr=plan["target"], to_host=target_host,
                          kind="request", subject=t["subject"], text=plan["text"], refs=plan["refs"], hop=0, spawn_kind=None,
                          now=now, coalesce=False)
            m = c.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
            c.execute("UPDATE messages SET reopen_scope=? WHERE id=?", (self._reopen_scope(m), mid))
            self._system_event(c, action_key, thread, "reopen", f"Reopen by {who}: spawn budget {budget}",
                               {"by": who, "gone_session": gone, "letter_id": mid, "spawn_budget": budget,
                                "request_hash": self._request_hash(host, "reopen", d)})
            t = self._thread_row(c, thread)
            m = c.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
            return 200, {"thread": self._thread_summary(c, t, host), "id": mid, "letter": self._render_message(m)}

    def _thread_continue(self, host: str, d: dict) -> tuple[int, dict]:
        return self._thread_human(host, d, "continue")

    def _thread_close(self, host: str, d: dict) -> tuple[int, dict]:
        return self._thread_human(host, d, "close")

    # ------------------------------------------------------------ poll / catchup / status
    def _touch_presence(self, host: str) -> None:
        with self._tx() as c:
            now = self.clock()
            c.execute("INSERT INTO presence(host, last_poll_at, first_seen_at) VALUES (?,?,?) "
                      "ON CONFLICT(host) DO UPDATE SET last_poll_at=excluded.last_poll_at", (host, now, now))
            if now - self._last_prune > 3600:
                self._last_prune = now
                c.execute("DELETE FROM changes WHERE kind!='withdrawal' AND ts < ? AND seq < (SELECT MAX(seq) FROM changes)",
                          (now - self.cfg["changes_keep_days"] * 86400,))
                self._release_expired(c)

    def _collect(self, host: str, since: int, limit: int) -> Optional[dict]:
        with self._ro() as c:
            top = c.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0]
            reset = since > top
            if reset:
                since = 0
            rows = c.execute("SELECT seq, kind, ref FROM changes WHERE host=? AND seq>? ORDER BY seq LIMIT ?",
                             (host, since, limit)).fetchall()
            if not rows:
                return {"messages": [], "receipts": [], "events": [], "cursor": top if reset else since,
                        "reset": reset, "more": False} if reset else None
            withdrawals = {}
            msgs: dict[str, dict] = {}
            recs: dict[str, dict] = {}
            evs: dict[str, tuple[int, dict]] = {}
            purged: list[str] = []
            purged_messages: list[str] = []
            for r in rows:
                if r["kind"] in ("message", "withdrawal"):
                    m = c.execute("SELECT * FROM messages WHERE id=?", (r["ref"],)).fetchone()
                    if m is not None and m["to_host"] == host:
                        msgs.pop(m["id"], None)
                        msgs[m["id"]] = self._render_message(m)
                    elif m is not None:
                        withdrawals[m["id"]] = m["route_version"]
                elif r["kind"] == "receipt":
                    mid, rcp = _jl(r["ref"], [None, None])
                    x = c.execute("SELECT * FROM receipts WHERE message_id=? AND recipient=?", (mid, rcp)).fetchone()
                    if x is not None and x["from_host"] == host:
                        recs.pop(r["ref"], None)
                        recs[r["ref"]] = self._render_receipt(c, x)
                elif r["kind"] == "thread_purged":
                    purged.append(r["ref"])
                elif r["kind"] == "message_purged":
                    purged_messages.append(r["ref"])
                elif r["kind"] == "event":
                    e = c.execute("SELECT * FROM events WHERE id=?", (r["ref"],)).fetchone()
                    if e is None:
                        continue
                    ev = self._render_event(c, e, for_host=host)
                    if e["event"] != "system" and not ev["subscribers"]:
                        continue
                    key = e["id"] if e["event"] == "system" else "peer:" + e["session_address"]
                    evs.pop(key, None)  # peer events collapse to the latest per peer
                    evs[key] = (r["seq"], ev)
            return {"withdrawals": withdrawals, "messages": list(msgs.values()), "receipts": list(recs.values()),
                    "events": [v for _, v in sorted(evs.values(), key=lambda x: x[0])],
                    "purged_threads": purged, "purged_messages": purged_messages,
                    "cursor": rows[-1]["seq"], "reset": reset, "more": len(rows) >= limit}

    def _poll(self, host: str, q: dict) -> tuple[int, dict]:
        since = _qint(q, "since", 0, 0, 2 ** 62)
        timeout = _qfloat(q, "timeout", 0.0, 0.0, float(self.cfg["poll_max_timeout"]))
        limit = _qint(q, "limit", 500, 1, 2000)
        self._touch_presence(host)
        deadline = time.monotonic() + timeout
        while True:
            with self._cond:
                gen = self._gen
            out = self._collect(host, since, limit)
            if out is not None:
                if (out["messages"] or out["receipts"] or out["events"] or out.get("purged_threads")
                        or out.get("purged_messages") or out.get("withdrawals") or out["reset"] or out["more"]):
                    return 200, out
                since = out["cursor"]  # every change in the batch was filtered out: keep waiting past it
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._touch_presence(host)
                return 200, {"messages": [], "receipts": [], "events": [], "cursor": since, "reset": False,
                             "more": False}
            with self._cond:  # Condition.wait releases the lock; no DB handle is held here
                if self._gen == gen:
                    self._cond.wait(min(remaining, 1.0))  # 1 s slices also catch other-process writers

    def _catchup(self, host: str, q: dict) -> tuple[int, dict]:
        """Durable snapshot pagination. No `page`: freeze the host's whole coalesced inbox (ordering, message
        bodies, the changes cursor) into `catchup_pages` and return page 0. `page=<token>`: return that frozen
        page. Tokens are bound to the calling host and expire after `catchup_ttl`; later posts, reads and
        coalesced updates never shift or rewrite a snapshot (they arrive through poll from the frozen cursor)."""
        qh = _match(q.get("host"), HOST_RE, "host", required=False)
        if qh and qh != host:
            raise BusError(403, "host_mismatch")
        token = _match(q.get("page"), re.compile(r"^[A-Za-z0-9_-]{8,64}$"), "page", required=False)
        self._touch_presence(host)
        if token:
            with self._ro() as c:
                r = c.execute("SELECT * FROM catchup_pages WHERE token=?", (token,)).fetchone()
                if r is None:
                    raise BusError(404, "unknown_page")
                if r["host"] != host:
                    raise BusError(403, "not_page_host")
                if r["expires_at"] <= self.clock():
                    raise BusError(410, "page_expired")
                return 200, self._catchup_body(r)
        limit = _qint(q, "limit", 200, 1, 500)
        with self._tx() as c:
            now = self.clock()
            c.execute("DELETE FROM catchup_pages WHERE expires_at <= ?", (now,))
            cursor = c.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0]
            rows = c.execute("SELECT * FROM messages WHERE to_host=? AND read_at IS NULL "
                             "ORDER BY created_at, rowid", (host,)).fetchall()
            groups = {}
            for m in rows:
                groups.setdefault((m["thread"], m["to_addr"]), []).append(self._render_message(m))
            items = []
            for (th, _), msgs in groups.items():
                t = c.execute("SELECT * FROM threads WHERE thread=?", (th,)).fetchone()
                if t is None:
                    continue
                s = self._thread_summary(c, t, host)
                if t["continue_scope"] and t["closed_at"] is None:
                    cgroups = _jl(t["continue_scope"], {})
                    s["continue"] = {"generation": t["continues"], "groups": cgroups,
                                     "detached": self._detached_for_groups(c, th, cgroups)}
                is_open = t["closed_at"] is None and t["status"] in OPEN_STATUSES
                items.append(((0 if is_open else 1, t["created_at"], th), {"thread": s, "messages": msgs}))
            items.sort(key=lambda x: x[0])
            chunks = [[v for _, v in items[i:i + limit]] for i in range(0, len(items), limit)] or [[]]
            snapshot = secrets.token_urlsafe(12)
            tokens = [secrets.token_urlsafe(18) for _ in chunks]
            for i, chunk in enumerate(chunks):
                c.execute("INSERT INTO catchup_pages(token, snapshot, host, idx, payload, next_token, cursor, total, "
                          "created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (tokens[i], snapshot, host, i, json.dumps(chunk), tokens[i + 1] if i + 1 < len(tokens) else None,
                           cursor, len(items), now, now + self.cfg["catchup_ttl"]))
            first = c.execute("SELECT * FROM catchup_pages WHERE token=?", (tokens[0],)).fetchone()
            return 200, self._catchup_body(first)

    def _catchup_body(self, r: sqlite3.Row) -> dict:
        # Notices outlive the prunable change log. Old clients ignore these additive keys.
        c = self._conn()
        purged = [x[0] for x in c.execute(
            "SELECT thread FROM purged_thread_hosts WHERE host=? ORDER BY thread", (r["host"],))]
        messages = [x[0] for x in c.execute(
            "SELECT id FROM purged_peer_messages WHERE from_host=? OR to_host=? ORDER BY id", (r["host"], r["host"]))]
        withdrawals = dict(c.execute("SELECT m.id,m.route_version FROM changes ch JOIN messages m ON m.id=ch.ref "
                                     "WHERE ch.host=? AND ch.kind='withdrawal' AND m.to_host!=?", (r["host"], r["host"])))
        grants = []
        for grant in c.execute("SELECT t.thread,t.continues,g.key,g.value FROM threads t,json_each(t.continue_scope) g "
                               "JOIN messages m ON m.id=g.key AND m.thread=t.thread WHERE t.closed_at IS NULL "
                               "AND m.to_host=? AND m.spawn_deferred=1", (r["host"],)):
            group = json.loads(grant[3])
            groups = {grant[2]: group}
            grants.append({"generation": grant[1], "groups": groups,
                           "detached": self._detached_for_groups(c, grant[0], groups)})
        return {"active_grants": grants, "withdrawals": withdrawals, "purged_threads": purged, "purged_messages": messages,
                "threads": _jl(r["payload"], []), "cursor": r["cursor"], "snapshot": r["snapshot"], "page": r["token"],
                "page_index": r["idx"], "total_threads": r["total"], "next_page": r["next_token"],
                "expires_at": r["expires_at"]}

    def _status(self, host: str, q: dict) -> tuple[int, dict]:
        with self._ro() as c:
            counts = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                      for t in ("sessions", "threads", "messages", "events", "thread_sessions")}
            presence = {r["host"]: r["last_poll_at"] for r in c.execute("SELECT host, last_poll_at FROM presence")}
            cursor = c.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0]
            version = c.execute("PRAGMA user_version").fetchone()[0]
        return 200, {"is_post_office": True, "host": host, "hosts": sorted(self._known_hosts()),
                     "schema_version": version, "cursor": cursor, "counts": counts, "presence": presence,
                     "limits": {k: self.cfg[k] for k in ("max_hop", "max_spawns_per_thread", "max_spawns_per_hour",
                                                          "claim_ttl", "poll_max_timeout")}}
