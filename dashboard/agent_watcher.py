"""Agent mail watcher: live delivery, spawn rules, receipts, peer events, CLI hook files, pipeline re-prompt.

Binding contracts: plans/agent-bus-contract{,-spawn,-live,-coalesce,-paths}.md; the merged description is
docs/agent-bus.md. Constructed lazily by agent_bus.Runtime as `Watcher(client, chat, events_db, pipelines_dir)`
and started with `.start()`; `.stop()` and `.status()` are implemented as well.

Threads (daemon, started only when the bus is ON):
- `agent-bus-watcher`: the ONE writer: every decision and every side effect. It first takes an exclusive
  `flock(<bus root>/watcher.lock)` and holds it for its whole life; until the lock is gained the watcher is
  passive (no poll thread, no svc_chat sink, no delivery or spool work, `status()["lock"] == "waiting"`; only the
  ledger file is opened by the constructor), so a second
  watcher in this process or in another one never polls or delivers. The lock is released by this thread only
  after its last step, i.e. after the writer ended. Then it consumes the poll results, the svc_chat stream events
  (svc_chat puts them on this watcher's local queue, see svc_chat._bus_emit), the CLI hook spool and
  the pipeline snapshots; flushes the per-session delivery queue.
- `agent-bus-watcher-poll` (started by the writer once it holds the lock): HTTP reads only. Catch-up
  (`GET po/catchup`, a snapshot walked by opaque `next_page` tokens, never by offsets) on start and after every
  reconnect, then the long-poll (`GET po/poll`). Results go to an in-memory queue; this thread never touches
  SQLite or svc_chat.

Delivery ledger (`deliveries`, keyed letter id + body revision + route version): a revision is reserved BEFORE it is handed to a chat
(`handle_post_send`/`handle_post_steer`) or published into a CLI cache file, so a crash between the hand-over and
the bookkeeping can never inject the same id/revision again. At-most-once is deliberate: after a crash the
reservation stays (`state reserved`, letter state `unconfirmed`) because the outcome is unknowable; a refused
hand-over (any non-200 answer, which svc_chat only gives before it touched the process) releases it, an exception
whose outcome is unknown keeps it. A CLI revision that a hook claimed (renamed the file to `.taken`) is never
published again unless that exact claim was released before an output attempt; an unclaimed publication
can still be reclaimed.
Such ambiguous outcomes are posted to the sender as receipt `held` with reason `handover_outcome_unknown` /
`hook_claim_unacknowledged` (a later stream acknowledgement still upgrades it to delivered/read).

Acknowledgements are revision-aware: every hand-over records the {letter id: revision} it actually showed (the
item's `revs`, carried by `injections.revs` / `cli_batches.revs` / the claimed `.taken` file), and every
delivered/read receipt names that revision. The PO ignores an acknowledgement of a revision whose body was replaced
since (`body_rev`), so a stale read of revision 1 can never mark the replacement revision 2 read. A coalesced
status or peer letter whose body changed after it was delivered is routed again: separate latest-wins
pending slots per thread+sender keep authored progress intact alongside automatic peer state. Both share the
per-sender rate gate and may ride together in one batch, never a burst.

Durability: the local ledger `~/.santawork/agent-bus/watcher.db` (SQLite WAL, BEGIN IMMEDIATE). Every letter
is recorded (exclusive INSERT) before anything is done with it, so two watchers sharing a home, or a restarted
dashboard, never route one letter twice. A spawn is claimed locally first (`spawns.letter_id` primary key, with a
pre-generated session id and a pre-generated outbox id for the PO claim), then at the PO (`spawn-claim`, durable
through the outbox); only the PO's 200 answer to OUR outbox row is ours. After a restart a granted claim whose
session already sits in the chat registry is reported opened, never spawned twice. Immediately before opening, the watcher
revalidates the grant and its complete batch directly at the PO; normal writes use the durable FIFO outbox.
"""
from __future__ import annotations

import collections
import errno
import fcntl
import hashlib
import json
import logging
import os
import queue
import random
import re
import sqlite3
import sys
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from agent_bus_store import BusError
from chat_registry import registry_owners, validate_registry
from boss_policy import load_prompts
try:
    import svc_goals
except Exception:  # pragma: no cover - optional if dashboard dir not on path
    svc_goals = None  # type: ignore[assignment]

_PROMPTS = load_prompts()
log = logging.getLogger("santaclaude.agent_bus.watcher")

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$")
THREAD_RE = re.compile(r"^letter:[A-Za-z0-9._-]{1,100}$")
TAKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}\.[A-Za-z0-9_-]{1,64}\.taken$")

SPAWN_WORKER = frozenset({"request"})
SPAWN_CHECKER = frozenset({"done", "blocked", "failed", "question"})
NEW_BOSS_KINDS = frozenset({"request", "question", "answer", "blocked", "failed", "directive"})
# The PO stores authored status and automatic peer state in separate letters. Each class has its own
# latest-wins pending item per thread+sender; a `failed` event is the informational kind `stopped`.
PEER_KINDS = frozenset({"turn_started", "turn_ended", "waiting_on_user", "stopped", "session_ended"})
STATUS_KINDS = frozenset({"progress", "note"})
COALESCED_KINDS = STATUS_KINDS | PEER_KINDS
SPOOL_EVENTS = frozenset({"turn_started", "turn_ended", "waiting_on_user", "stopped", "failed", "session_ended"})
TERMINAL_PIPELINE = frozenset({"completed", "failed", "cancelled"})
# Item kinds. letter/digest/pipeline: wake an idle session and are steered into a busy one (including started).
# status (progress/note, one pending per thread+sender, latest wins, rated per peer): wakes an idle session,
# waits for the end of a busy turn. Automatic peer state has a separate quiet slot. alert (a refused/held receipt the
# sender can act on): wakes, steered in. receipt (delivered, or held only because the target is busy): never
# wakes; rides along with the next delivery into that session.
STEER_KINDS = frozenset({"letter", "digest", "pipeline", "alert", "receipt"})
# Item kinds: `status` = real progress/note mail (wakes); `peer` = a peer-event note (turn_started/
# turn_ended/waiting_on_user/stopped/session_ended letters the PO makes from peer events). A peer note NEVER wakes a
# session on its own: it waits (one pending slot per thread+peer, latest wins) and rides along with the next real
# wake. Waking on it made two chats ping-pong forever (each woken turn ends with new peer events: E2E S4).
WAKE_KINDS = frozenset({"letter", "digest", "pipeline", "status", "alert"})
LETTER_CAUSE = frozenset({"letter", "digest", "pipeline"})
RATED_KINDS = frozenset({"status", "peer"})    # at most one per peer per peer_note_interval (contract-live §4)
PEER_CAUSE_KINDS = frozenset({"status", "peer"})  # a turn caused only by these is a note turn (echo break)
STATUS_ITEMS = frozenset({"status", "peer"})   # separate pending slots per class+thread+sender
# Hook events of a registered dashboard chat that its svc_chat stream already supplies (turn_started/turn_ended/
# stopped/failed); its end is its removal from the chat registry (_scan_registry). Every chat turn is its own
# `claude -p` subprocess, so the hooks fire Stop + SessionEnd per TURN: forwarding them ended a live chat.
CHAT_STREAM_EVENTS = frozenset({"turn_started", "turn_ended", "stopped", "failed", "session_ended"})
RECAP_MAX = 400
OPEN_THREAD_STATUSES = frozenset({"requested", "started", "in_progress", "blocked"})  # = agent_bus_store.OPEN_STATUSES
TRANSCRIPT_TAIL_MAX = 256 * 1024
CLI_BUSY_S = 120.0
CLI_ALIVE_S = 1800.0
TOOLS_LINE = _PROMPTS["mailToolsLine"]
# Authority of letter text (2026-11-01): letter:2ce87796 showed a relayed "operator approved" being read as the human's
# own approval, so a mail-opened peer session pushed main. Letter text is data from another agent; anything
# outward-facing or destructive needs the human's approval given directly in the receiving session.
# Kept verbatim for client.json `cross_host_autoland: false`.
_MAIL = _PROMPTS["watcher"]
LEGACY_MAIL_AUTHORITY_LINE = _MAIL["legacyAuthority"]
MAIL_AUTHORITY_LINE = _MAIL["mailAuthority"]
# Spawn models: ALWAYS sourced from `mode_routes.pinned.default_boss` card in config/santawork.json
# (all providers allowed, no prov != 'a' filter). If default_boss is unset, falls back to default_job/first pinned
# card before ever consulting DEFAULT_SPAWN_MODELS. Any model sent inside a mail payload is ignored.
DEFAULT_SPAWN_MODELS = ("cx/gpt-6.3-astra[1m]", "cc/claude-fable-5-2", "cx/gpt-6.2-astra[1m]", "cx/gpt-6-astra[1m]", "mm/mimo-v2.6-pro")
PINNED_RECENT_FAILURE_TTL_MS = 10 * 60_000
CLAUDE_CLI_DENIED = (
    re.compile(r"^claude-", re.I),
    re.compile(r"^cc/claude-", re.I),
    re.compile(r"^anthropic/", re.I),
    re.compile(r"^vercel/anthropic/", re.I),
)
API_ERROR_RE = re.compile(r"^\s*API Error\b|credit balance is too low|model_not_found|billing_error", re.I)
SYS_PREFIX = "sys-"  # id prefix of letters the watcher itself sends (e.g. "unknown project"): never spawn

_SINK_LOCK = threading.Lock()  # guards the read-modify-write of a chat module's _bus_sinks tuple

DELIVERIES = """CREATE TABLE IF NOT EXISTS deliveries (letter_id TEXT NOT NULL, revision INTEGER NOT NULL, target TEXT,
    via TEXT, state TEXT NOT NULL, token TEXT, created_at REAL, updated_at REAL,
    route_version INTEGER NOT NULL DEFAULT 1, delivery_recipient TEXT, reply_counterparty TEXT,
    PRIMARY KEY (letter_id, revision, route_version))"""

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)",
    """CREATE TABLE IF NOT EXISTS letters (id TEXT PRIMARY KEY, thread TEXT, kind TEXT, from_addr TEXT,
        to_addr TEXT, revision INTEGER, state TEXT NOT NULL, reason TEXT, target TEXT, data TEXT,
        created_at REAL, updated_at REAL)""",
    "CREATE INDEX IF NOT EXISTS letters_state ON letters(state)",
    """CREATE TABLE IF NOT EXISTS spawns (letter_id TEXT PRIMARY KEY, thread TEXT NOT NULL, spawn_kind TEXT NOT NULL,
        session_id TEXT NOT NULL, claim_rid TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0, claim_id TEXT,
        hop INTEGER, state TEXT NOT NULL, reason TEXT, letter_ids TEXT, digest TEXT, owner TEXT, lease REAL,
        retry_at REAL, models TEXT, model_try INTEGER, token TEXT, prompt TEXT, created_at REAL, updated_at REAL)""",
    "CREATE INDEX IF NOT EXISTS spawns_thread ON spawns(thread)",
    """CREATE TABLE IF NOT EXISTS verifications (assignment_id TEXT PRIMARY KEY, expected_token TEXT NOT NULL,
        generation INTEGER NOT NULL DEFAULT 0, thread TEXT NOT NULL, sender TEXT NOT NULL, chat_sid TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending', answer TEXT)""",
    """CREATE TABLE IF NOT EXISTS items (n INTEGER PRIMARY KEY AUTOINCREMENT, target TEXT NOT NULL, key TEXT NOT NULL,
        kind TEXT NOT NULL, peer TEXT, text TEXT NOT NULL, letter_ids TEXT NOT NULL DEFAULT '[]',
        state TEXT NOT NULL, token TEXT, owner TEXT, lease REAL, created_at REAL, updated_at REAL)""",
    "CREATE INDEX IF NOT EXISTS items_target ON items(target, state)",
    "CREATE INDEX IF NOT EXISTS items_wake ON items(key) WHERE kind='pipeline'",
    "CREATE INDEX IF NOT EXISTS items_wake_token ON items(token) WHERE kind='pipeline'",
    """CREATE TABLE IF NOT EXISTS injections (token TEXT PRIMARY KEY, sid TEXT, cause TEXT, peers TEXT,
        letter_ids TEXT, created_at REAL)""",
    "CREATE TABLE IF NOT EXISTS once (key TEXT PRIMARY KEY, at REAL)",
    "CREATE TABLE IF NOT EXISTS peer_rate (target TEXT, peer TEXT, last_at REAL, PRIMARY KEY (target, peer))",
    """CREATE TABLE IF NOT EXISTS pipelines (id TEXT PRIMARY KEY, status TEXT, chat_sid TEXT, first_seen REAL,
        notified INTEGER NOT NULL DEFAULT 0)""",
    "CREATE TABLE IF NOT EXISTS spool_files (name TEXT PRIMARY KEY, off INTEGER NOT NULL, renamed_at REAL)",
    "CREATE TABLE IF NOT EXISTS spool_seen (id TEXT PRIMARY KEY, at REAL)",
    "CREATE TABLE IF NOT EXISTS lifecycle_epoch (sid TEXT PRIMARY KEY, epoch INTEGER NOT NULL)",
    """CREATE TABLE IF NOT EXISTS lifecycle_proc (sid TEXT NOT NULL, proc INTEGER NOT NULL,
        epoch INTEGER NOT NULL, PRIMARY KEY(sid, proc))""",
    """CREATE TABLE IF NOT EXISTS cli_batches (batch TEXT PRIMARY KEY, sid TEXT, letter_ids TEXT, peers TEXT,
        cause TEXT, state TEXT, at REAL)""",
    "CREATE TABLE IF NOT EXISTS cli_ended (sid TEXT PRIMARY KEY, at REAL)",
    "CREATE TABLE IF NOT EXISTS sent_letters (id TEXT PRIMARY KEY, from_addr TEXT, to_addr TEXT, kind TEXT, thread TEXT)",
    # Durable delivery ledger, keyed (letter id, body revision, route version), written BEFORE the letter is handed to a chat or to the
    # CLI delivery cache. state: reserved (handed to a chat, or about to be: outcome unknown after a crash, never
    # sent again), published (in the CLI cache file of `target`, not yet claimed by a hook; it may be published
    # again), claimed (fenced until acknowledged or explicitly released), sent (confirmed: chat accepted the input / the
    # hook acknowledged it in the spool; final). A row is deleted only when the hand-over is known not to have
    # happened (a refused steer/send).
    DELIVERIES,
    """CREATE VIEW IF NOT EXISTS current_deliveries AS SELECT d.* FROM deliveries d JOIN letters l ON l.id=d.letter_id
        WHERE d.route_version=COALESCE(json_extract(l.data,'$.route_version'),1)
        AND (d.delivery_recipient IS NULL OR d.delivery_recipient=l.to_addr)
        AND (d.reply_counterparty IS NULL OR d.reply_counterparty=l.from_addr)
        AND l.state NOT IN ('purged','withdrawn')""",
    "CREATE INDEX IF NOT EXISTS deliveries_state ON deliveries(state)",
    "CREATE INDEX IF NOT EXISTS deliveries_token ON deliveries(token)",
    "CREATE INDEX IF NOT EXISTS letters_state ON letters(state)",
    "CREATE TABLE IF NOT EXISTS handoff_releases (token TEXT PRIMARY KEY, target TEXT NOT NULL, bindings TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS chat_receipts (key TEXT PRIMARY KEY, body TEXT NOT NULL)",
    # Threads the PO purged (poll `purged_threads`). Permanent, like the PO's replay barrier: a letter, digest, spawn
    # or receipt of one of these is never routed, opened or posted again by this host.
    "CREATE TABLE IF NOT EXISTS purged (thread TEXT PRIMARY KEY, at REAL)",
    "CREATE TABLE IF NOT EXISTS purged_messages (id TEXT PRIMARY KEY)",
)
# Local letter states a purge ends (anything still waiting to be routed, delivered or spawned).
PURGE_OPEN_LETTERS = ("new", "digest", "retry", "pending", "spawning", "deferred", "unconfirmed", "injected", "withdrawn")
# Local spawn states a purge ends: nothing is claimed, opened or reported for a purged thread any more.
PURGE_OPEN_SPAWNS = ("claiming", "granted", "spawned", "deferred", "not_started", "unconfirmed")


def _j(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def _jl(s: Optional[str], default: Any) -> Any:
    try:
        return json.loads(s) if s else default
    except ValueError:
        return default


def _h(*parts: Any) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:32]


def _assistant_text(message: Any) -> str:
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content
                         if isinstance(b, dict) and b.get("type") == "text").strip()
    return ""


def _completed(message: dict) -> bool:
    reasons = [message[k] for k in ("stopReason", "stop_reason", "finish_reason", "finishReason")
               if k in message]
    return (bool(reasons) and all(r in ("stop", "end_turn") for r in reasons)
            and not any(message.get(k) for k in ("tool_calls", "toolCalls", "tool_use", "error", "errors", "errorMessage",
                                                  "is_error", "aborted", "partial", "intermediate", "parent_tool_use_id"))
            and not any(isinstance(b, dict) and b.get("type") in ("tool_use", "toolCall", "tool_call", "server_tool_use")
                        for b in message.get("content") or []))


def _short(addr: str) -> str:
    return addr.split("/", 1)[1] if "/" in addr else addr


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return True  # unknown runner: never declared dead on a guess
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _lifecycle_alive(pid: Any) -> bool:
    """Only a definite missing POSIX process releases open lifecycle work."""
    if not isinstance(pid, int) or isinstance(pid, bool) or not 1 < pid < 2**31 or os.name != "posix":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class _Ledger:
    """watcher.db: one connection per thread, BEGIN IMMEDIATE transactions (shared by watchers on one home)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists():
            os.close(os.open(str(path), os.O_CREAT | os.O_WRONLY, 0o600))
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._lock = threading.Lock()
        self.conn().execute("PRAGMA journal_mode=WAL")
        with self.tx() as c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(deliveries)")}
            if cols and "route_version" not in cols:
                c.execute("ALTER TABLE deliveries RENAME TO legacy_deliveries")
                c.execute(DELIVERIES)
                c.execute("INSERT INTO deliveries SELECT d.*,1,CASE WHEN json_extract(l.data,'$.refs.redirected_from') "
                          "IS NULL OR l.to_addr LIKE 'host:%' OR d.target=substr(l.to_addr,instr(l.to_addr,'/')+1) "
                          "THEN l.to_addr ELSE json_extract(l.data,'$.refs.redirected_from') END,l.from_addr "
                          "FROM legacy_deliveries d JOIN letters l ON l.id=d.letter_id")
                c.execute("DROP TABLE legacy_deliveries")
            for s in SCHEMA:
                c.execute(s)
            c.execute("INSERT OR IGNORE INTO kv(k,v) VALUES ('handoff_id',?)", (uuid.uuid4().hex,))
            cols = {r[1] for r in c.execute("PRAGMA table_info(spawns)")}
            for col, typ in (("models", "TEXT"), ("model_try", "INTEGER"), ("token", "TEXT"), ("prompt", "TEXT"), ("bindings", "TEXT"),
                             ("project_binding", "TEXT"), ("fallback_error", "TEXT"), ("approved_generation", "INTEGER NOT NULL DEFAULT 0"),
                             ("denied_generation", "INTEGER NOT NULL DEFAULT 0")):
                if col not in cols:  # ledgers created by the first version of this file
                    c.execute(f"ALTER TABLE spawns ADD COLUMN {col} {typ}")
            if "wake_key" not in {r[1] for r in c.execute("PRAGMA table_info(pipelines)")}:
                c.execute("ALTER TABLE pipelines ADD COLUMN wake_key TEXT")
                c.execute("UPDATE items SET state='dropped' WHERE kind='pipeline' AND state='pending'")
            icols = {r[1] for r in c.execute("PRAGMA table_info(items)")}
            for col, typ in (("revs", "TEXT"), ("hold", "INTEGER NOT NULL DEFAULT 0")):
                if col not in icols:  # revs: {letter id: revision} of the item; hold: every revision already final
                    c.execute(f"ALTER TABLE items ADD COLUMN {col} {typ}")
            for table in ("injections", "cli_batches"):  # revs: {letter id: revision} the hand-over really showed
                if "revs" not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN revs TEXT")
            # Old peer items used the status key (and sometimes inherited its wake eligibility). Move surviving
            # peer bodies out before new authored mail arrives. Already claimed hand-overs stay immutable.
            for it in c.execute("SELECT n, key, letter_ids FROM items WHERE state='pending' "
                                "AND kind IN ('status','peer') AND key LIKE 'status:%'").fetchall():
                ids = _jl(it["letter_ids"], [])
                kinds = [c.execute("SELECT kind FROM letters WHERE id=?", (lid,)).fetchone() for lid in ids]
                if kinds and all(r is not None and r["kind"] in PEER_KINDS for r in kinds):
                    c.execute("UPDATE items SET key=?, kind='peer' WHERE n=?",
                              ("peer:" + it["key"][len("status:"):], it["n"]))

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(str(self.path), timeout=15, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA busy_timeout=15000")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.c = c
            with self._lock:
                self._conns.append(c)
        return c

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")

    def q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        return self.conn().execute(sql, args).fetchall()

    def one(self, sql: str, args: tuple = ()) -> Optional[sqlite3.Row]:
        return self.conn().execute(sql, args).fetchone()

    def once(self, key: str) -> bool:
        """True exactly once per key, across watchers and restarts."""
        with self.tx() as c:
            return c.execute("INSERT OR IGNORE INTO once(key, at) VALUES (?,?)", (key, time.time())).rowcount == 1

    def close_thread(self) -> None:
        """Close the calling thread's connection (for short-lived callers such as HTTP request threads)."""
        c = getattr(self._local, "c", None)
        if c is None:
            return
        self._local.c = None
        with self._lock:
            if c in self._conns:
                self._conns.remove(c)
        try:
            c.close()
        except sqlite3.Error as exc:
            log.warning("agent bus watcher: ledger close failed: %s", exc)

    def kv_get(self, k: str) -> Optional[str]:
        r = self.one("SELECT v FROM kv WHERE k=?", (k,))
        return r["v"] if r else None

    def kv_set(self, k: str, v: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?,?)", (k, v))

    def close(self) -> None:
        with self._lock:
            conns, self._conns = self._conns, []
        for c in conns:
            try:
                c.close()
            except sqlite3.Error as exc:
                log.warning("agent bus watcher: ledger close failed: %s", exc)
        self._local = threading.local()


class _ChatEvents(collections.deque):
    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()

    def append(self, event):
        with self.lock:
            super().append(event)


class Watcher:
    """The mail watcher of one dashboard process (see the module docstring)."""

    def __init__(self, client: Any, chat: Any, events_db: Optional[str | os.PathLike],
                 pipelines_dir: Optional[str | os.PathLike], *, poll_timeout: float = 25.0, tick: float = 0.2,
                 peer_note_interval: float = 60.0, spool_grace: float = 10.0, taken_stale: float = 60.0,
                 lease_s: float = 120.0, claim_retry: float = 30.0, pipeline_scan: float = 2.0,
                 runner_gone_grace: float = 30.0, retry_after: float = 30.0, catchup_page: int = 200,
                 spool_retain: float = 86400.0, stall_watchdog_s: Optional[float] = None,
                 stall_watchdog_max_nudges: int = 3) -> None:
        self.catchup_page, self.spool_retain = catchup_page, spool_retain
        self.client, self.chat = client, chat
        self.host: str = client.host
        self.root = Path(client.root)
        self.home = self.root.parent.parent
        self.events_db = Path(events_db) if events_db else None
        self.pipelines_dir = Path(pipelines_dir) if pipelines_dir else None
        self.accept_requests = bool(client.config.get("accept_requests", True))
        self.poll_timeout, self.tick = poll_timeout, tick
        self.peer_note_interval, self.spool_grace, self.taken_stale = peer_note_interval, spool_grace, taken_stale
        self.lease_s, self.claim_retry, self.retry_after = lease_s, claim_retry, retry_after
        self.pipeline_scan, self.runner_gone_grace = pipeline_scan, runner_gone_grace
        self._health_window = max(10, 3 * pipeline_scan)
        if stall_watchdog_s is None:
            try:
                stall_watchdog_s = float(os.environ.get("SANTA_STALL_WATCHDOG_S", "900.0") or 900.0)
            except ValueError:
                stall_watchdog_s = 900.0
        self.stall_watchdog_s = float(stall_watchdog_s)
        self.stall_watchdog_max_nudges = int(stall_watchdog_max_nudges)
        self._watchdog_epoch: dict[str, int] = {}
        self._watchdog_count: dict[str, int] = {}
        self._watchdog_tokens: set[str] = set()
        self.owner = uuid.uuid4().hex
        self.db = _Ledger(self.root / "watcher.db")
        self._handoff_id = self.db.kv_get("handoff_id")
        self.deliver_dir = self.root / "deliver"
        self.spool = self.root / "spool.jsonl"
        self._spool_files: Optional[dict[str, tuple[int, Optional[float]]]] = None
        self._spool_partials: set[str] = set()
        self._pipelines_notified: Optional[set[str]] = None
        self._wake_files: set[Path] = set()
        self._wake_lock = threading.Lock()
        self._delivery_ready = False
        cfg = {**self._raw_config(), **{k: v for k, v in client.config.items() if v is not None}}
        wanted = cfg.get("spawn_models")
        self.spawn_models: tuple[str, ...] = tuple(x for x in wanted if isinstance(x, str) and x.strip()) \
            if isinstance(wanted, list) and wanted else DEFAULT_SPAWN_MODELS
        self.spawn_effort: str = cfg.get("spawn_effort") if cfg.get("spawn_effort") in (
            "low", "medium", "high", "xhigh", "max") else "high"
        self.cross_host_autoland: bool = cfg.get("cross_host_autoland", True) is True
        self._rng: Callable[[], float] = random.random

        self._events = _ChatEvents()
        self._inq: queue.Queue = queue.Queue()                   # poll / catch-up results
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._procs: dict[int | str, dict] = {}                         # live chat processes seen in the stream
        self._windows: dict[str, list[list[Optional[float]]]] = {}  # chat sid -> turn [start, end] wall times
        self._wait_idle: set[str] = set()                         # busy chats whose steer was refused
        self._reg_cache: tuple[Optional[float], dict] = (None, {})
        self._reg_known: Optional[set[str]] = None
        self._aliases = {}
        self._cli_cache: dict[str, tuple[float, Optional[str]]] = {}
        self._names: dict[str, tuple[float, str, str]] = {}
        self._pipe_seen: dict[str, tuple[float, float]] = {}     # file -> (mtime, last read monotonic)
        self._taken_seen: dict[str, float] = {}                  # deliver/*.taken -> first seen (monotonic)
        self._last: dict[str, float] = {}
        self._fresh = True       # decided by the ledger's saved cursor once the lock is held (_activate)
        self._cursor = 0
        self._need_catchup = True
        self._st: dict[str, Any] = {"last_poll": None, "online": None, "opened_total": 0, "delivered_total": 0,
                                    "reprompts_total": 0, "last_error": None, "catchups": 0, "spool_lines": 0,
                                    "last_error_at": None, "last_error_where": None,
                                    "lock": None, "unconfirmed_total": 0, "models_error": None}
        self._started = False
        self._sink_on = False

    # ------------------------------------------------------------------ lifecycle
    def _raw_config(self) -> dict:
        try:
            raw = json.loads((self.root / "client.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in raw.items() if k not in ("key", "mail_key")} if isinstance(raw, dict) else {}

    def start(self) -> "Watcher":
        if self._started:
            return self
        self._started = True
        self._st["lock"] = "waiting"
        t = threading.Thread(target=self._run_worker, name="agent-bus-watcher", daemon=True)
        self._writer = t
        t.start()
        self._threads.append(t)
        return self

    def _acquire_lock(self) -> Optional[int]:
        """Block (polling) until we hold the exclusive flock; None when stopped first. A second watcher of the same
        bus root, in this process or another one, waits here: it polls nothing and has no chat sink."""
        fd = os.open(str(self.root / "watcher.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                        raise
                if self._stop.wait(0.2):
                    os.close(fd)
                    return None
        except BaseException:
            os.close(fd)
            raise
        try:  # diagnostics only
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode())
        except OSError:
            pass
        return fd

    def _activate(self) -> None:
        """Everything that makes this watcher live; runs only on the worker thread that holds the lock."""
        self._disconnect()
        saved = self.db.kv_get("cursor")
        self._fresh = saved is None
        self._cursor = int(saved or 0)
        with self.db.tx() as c:  # rows a previous incarnation claimed and never finished
            c.execute("UPDATE items SET state='awaiting' WHERE state='claimed' AND kind='pipeline' AND token IS NOT NULL")
            c.execute("UPDATE items SET state='pending', owner=NULL WHERE state='claimed' AND "
                      "(lease<? OR owner IS NULL)", (time.time(),))
        if self.chat is not None and hasattr(self.chat, "_bus_sinks") and not self._stop.is_set():
            with _SINK_LOCK:
                self.chat._bus_sinks = tuple(self.chat._bus_sinks) + (self._events,)
            self.chat._watcher_ready = self.ready
            self.chat._restore_binding = self._verify_chat_binding
            self._sink_on = True
        if svc_goals is not None and self.home == Path.home():
            svc_goals.set_watcher_hooks(active=True, wake_cb=self._enqueue_goal_wake)
        if not self.db.kv_get("body_scoped_items"):
            self._upgrade_mail_items()
            self.db.kv_set("body_scoped_items", "1")
        self._repair_letters()
        self._scan_pipelines()
        self._resume_interrupted_on_start()
        t = threading.Thread(target=self._run_poll, name="agent-bus-watcher-poll", daemon=True)
        self._threads.append(t)
        t.start()

    def _restore_deferred(self):
        for row in self.db.q("SELECT * FROM spawns WHERE state='deferred' AND project_binding IS NULL"):
            lid = row["letter_id"]
            ids = _jl(row["letter_ids"], [])
            bindings = _jl(row["bindings"], {})
            docs = self._letter_docs(ids) if isinstance(ids, list) and all(isinstance(i, str) for i in ids) else []
            primary = next((m for m in docs if isinstance(m, dict) and m.get("id") == lid), None)
            if (not primary or row["token"] or row["claim_id"] or row["prompt"] or row["reason"] not in ("thread_cap", "rate_limit")
                    or len(docs) != len(ids) or any(not isinstance(m, dict) or m.get("id") not in ids
                                                   or m.get("thread") != row["thread"] for m in docs)
                    or {m["id"]: self._binding(m) for m in docs} != bindings
                    or self.db.one("SELECT 1 FROM letters l LEFT JOIN deliveries d ON l.id=d.letter_id WHERE "
                                   "l.id IN (SELECT value FROM json_each(?)) AND (l.state!='deferred' OR d.letter_id IS NOT NULL)",
                                   (row["letter_ids"],))):
                self._err("legacy_deferred_recovery_required", ValueError(f"restore recipient ledger for {lid}"))
                continue
            if not self.client.mail_ready():
                return
            project = self._project_dir(primary.get("project"))
            binding = project and self.client.project_binding(project)
            if not binding:
                self._err("legacy_deferred_recovery_required", ValueError(f"restore project for {lid}"))
                continue
            code, result = self.client.request("POST", "spawn-claim", {**self._claim_body(row), "restore_deferred": True})
            if code != 200 or not result.get("restored"):
                self._err("legacy_deferred_recovery_required", ValueError(f"check recipient ledger and route for {lid}"))
                continue
            self._spawn_update(lid, project_binding=_j(binding), denied_generation=result["generation"], approved_generation=0)

    def _verify_chat_binding(self, sid: str, chat: dict[str, Any]) -> Optional[list[str]]:
        if not isinstance(chat, dict) or chat.get("origin") != "mail":
            return None
        role = chat.get("spawn_kind")
        if role not in ("worker", "checker"):
            return None
        stable_id = chat.get("mail_sid") or chat.get("session_id") or sid
        claim_id = chat.get("claim_id")
        thread = chat.get("thread")
        if not isinstance(stable_id, str) or not stable_id or not isinstance(claim_id, str) or not claim_id:
            return None
        if not isinstance(thread, str) or not thread:
            return None
        if role == "checker" and chat.get("checker_agent_id") not in (None, stable_id):
            return None
        rows = self.db.q("SELECT * FROM spawns WHERE state IN ('spawned','opened') AND claim_id=? "
                         "AND spawn_kind=? AND session_id=? AND thread=?",
                         (claim_id, role, stable_id, thread))
        for r in rows:
            expected = self._launch_binding(r)
            legacy_raw = None
            if expected is None and r["project_binding"] is None:
                # Pre-M8 watcher.db rows lack spawns.project_binding: verify from the primary letter and live roots.
                docs = self._letter_docs([r["letter_id"]])
                primary = next((m for m in docs if isinstance(m, dict) and m.get("id") == r["letter_id"]), None)
                proj_name = primary.get("project") if isinstance(primary, dict) else None
                if (isinstance(primary, dict) and primary.get("thread") == thread
                        and isinstance(proj_name, str) and proj_name):
                    project = self._project_dir(proj_name)
                    if project and chat.get("project") in (None, proj_name, project.name):
                        raw = self.client.project_binding(project)
                        if isinstance(raw, list) and len(raw) == 2:
                            legacy_raw = raw
                            expected = [*raw, "checker" if role == "checker" else "project"]
            if expected and chat.get("cwd") == expected[0] and self._current_binding(expected):
                if legacy_raw is not None:
                    self._spawn_update(r["letter_id"], project_binding=_j(legacy_raw))
                if self.chat is not None and hasattr(self.chat, "restore_mail_binding"):
                    if self.chat.restore_mail_binding(sid, expected):
                        self._invalidate_registry()
                return expected
        return None

    def _restore_open_bindings(self) -> None:
        if self.chat is None or not hasattr(self.chat, "restore_mail_binding"):
            return
        try:
            reg = self._registry()
        except (OSError, ValueError):
            return
        for sid, chat in list(reg.items()):
            if not isinstance(chat, dict) or chat.get("origin") != "mail":
                continue
            if chat.get("spawn_kind") not in ("worker", "checker") or chat.get("project_binding") is not None:
                continue
            if self._verify_chat_binding(sid, chat) is None:
                self._err("legacy_binding_recovery_required", ValueError(f"verify project binding for {sid}"))

    def _repair_letters(self):
        if hasattr(self.client, "sync_key_gen"):
            self.client.sync_key_gen()
        self._flush_releases()
        self._restore_deferred()
        self._restore_open_bindings()
        for row in self.db.q("SELECT id, state FROM letters WHERE state IN ('new','digest','pending','spawning') "
                             "AND (state!='spawning' OR EXISTS (SELECT 1 FROM current_deliveries d WHERE d.letter_id=letters.id "
                             "AND d.revision=COALESCE(json_extract(letters.data,'$.body_rev'),letters.revision)) "
                             "OR NOT EXISTS (SELECT 1 FROM spawns s,json_each(s.letter_ids) j "
                             "WHERE j.value=letters.id AND s.state IN ('claiming','granted','spawned'))) "
                             "AND NOT EXISTS (SELECT 1 FROM items i, json_each(i.letter_ids) j WHERE i.state IN "
                             "('claimed','pending') AND j.value=letters.id)"):
            revs = self._revs([row["id"]])
            fresh = self._reconcile(revs.items())
            if fresh:
                if row["state"] == "pending":
                    self._unconfirmed(list(fresh), "missing_delivery_item", fresh)
                else:
                    self._set_letters(list(fresh), "retry")

    def _letter_docs(self, ids) -> list[dict]:
        return [_jl(r["data"], {}) for r in self.db.q(
            f"SELECT data FROM letters WHERE id IN ({','.join('?' * len(ids))}) ORDER BY rowid", tuple(ids))]

    def _upgrade_mail_items(self) -> None:
        with self.db.tx() as c:
            c.execute("INSERT OR IGNORE INTO deliveries(letter_id,revision,target,via,state,token,created_at,updated_at,route_version,delivery_recipient,reply_counterparty) "
                      "SELECT l.id,json_extract(l.data,'$.body_rev'),d.target,d.via,d.state,d.token,d.created_at,d.updated_at, "
                      "d.route_version,d.delivery_recipient,d.reply_counterparty "
                      "FROM letters l JOIN deliveries d ON d.letter_id=l.id "
                      "WHERE d.revision>json_extract(l.data,'$.body_rev') AND d.revision<=l.revision "
                      "ORDER BY d.state='published',d.state='reserved',d.revision DESC")
        for item in self.db.q("SELECT * FROM items WHERE state='pending' AND kind IN ('letter','status','peer','digest')"):
            ids = _jl(item["letter_ids"], [])
            if not ids:
                continue
            msgs = self._letter_docs(ids)
            if not msgs:
                continue
            if item["kind"] == "digest" and len({(m.get("thread"), m.get("to")) for m in msgs}) != 1:
                with self.db.tx() as c:
                    self._retract_item(c, item, None)
                continue
            if item["kind"] == "digest":
                text, shown = self._digest(msgs[0]["thread"], msgs, item["target"], include_footer=False, authority=False)
            else:
                text, shown = self._letter_block(msgs[-1]), msgs[-1:]
            revs = self._shown_revs(shown)
            with self.db.tx() as c:
                if revs != _jl(item["revs"], {}):
                    self._reclaim_cache(c, item["target"])
                c.execute("UPDATE items SET text=?, letter_ids=?, revs=? WHERE n=? AND state='pending'",
                          (text, _j(list(revs)), _j(revs), item["n"]))

    def ready(self) -> bool:
        return bool(self.pipelines_dir and self._sink_on and not self._stop.is_set() and self._delivery_ready
                    and time.monotonic() - self._last.get("healthy", float('-inf')) < self._health_window)

    def _surrender_wakes(self, files=None) -> None:
        if not self._wake_files:
            return
        try:
            live = getattr(self.chat, "_bus_live_tokens", set)()
        except OSError:
            live = None
        while True:
            self._drain_chat_events()
            with self._events.lock:
                if not self._events:
                    return self._surrender_settled(files, live)

    def _surrender_settled(self, files, live):
        with self._wake_lock:
            owned = self._wake_files.copy() if files is None else self._wake_files.intersection(files)
            for f in owned:
                try:
                    with _report_lock(f):
                        claim = _sidecar(f, '.wake')
                        if claim.get('watcher') == self.owner:
                            item = self.db.one("SELECT state,token FROM items WHERE key=? ORDER BY n DESC LIMIT 1",
                                               (claim.get('token'),))
                            if item and item['state'] == 'confirmed':
                                if not self._report_confirmed(f, claim) and self._wake_matches_current(f, claim):
                                    continue
                            elif (item and item['state'] in ('awaiting', 'claimed') and item['token']
                                  and (live is None or isinstance(live, set) and item['token'] in live)
                                  and claim.get('expires_at', 0) > time.time() * 1000):
                                continue
                            f.with_suffix('.wake').unlink(missing_ok=True)
                    self._wake_files.discard(f)
                except (OSError, ValueError) as exc:
                    self._err('pipeline surrender', exc)

    def _drain_chat_events(self):
        while True:
            with self._events.lock:
                if not self._events:
                    break
                ev = self._events.popleft()
            try:
                self._on_chat_event(ev)
            except sqlite3.Error:
                with self._events.lock:
                    self._events.appendleft(ev)
                raise
            except Exception as exc:  # noqa: BLE001 - one odd stream event must not stop the rest
                self._err("chat event", exc)

    def _disconnect(self) -> None:
        self._need_catchup = True
        self._delivery_ready = False
        if self._started and threading.current_thread() is not self._writer:
            self._inq.put(("disconnect", None))
        elif self._wake_files:
            try:
                self._surrender_wakes()
            except (OSError, ValueError, sqlite3.Error) as exc:
                self._err("wake settlement", exc)

    def _unregister_sink(self) -> None:
        if svc_goals is not None and self.home == Path.home():
            svc_goals.set_watcher_hooks(active=False)
        if self.chat is not None and hasattr(self.chat, "_bus_sinks"):
            with _SINK_LOCK:
                self.chat._bus_sinks = tuple(q for q in self.chat._bus_sinks if q is not self._events)
                if getattr(self.chat, "_watcher_ready", None) == self.ready:
                    self.chat._watcher_ready = lambda: False
                if getattr(self.chat, "_restore_binding", None) == self._verify_chat_binding:
                    self.chat._restore_binding = None
        self._sink_on = False
        self._disconnect()

    def _goals_db_path(self) -> Path:
        if svc_goals is not None and self.home == Path.home() and os.environ.get(svc_goals.GOALS_DB_ENV):
            return svc_goals.default_db_path()
        return Path(os.environ.get("SANTAWORK_HOME") or (self.home / ".santawork")) / "goals.db"

    def _enqueue_goal_wake(self, sid: str, key: str, text: str) -> bool:
        if self._stop.is_set() or not self._started:
            return False
        self._inq.put(("goal_wake", (sid, key, text)))
        return True

    def _deactivate(self, fd: int, active: bool) -> None:
        """Last thing the writer does: hand its in-flight rows over, drop the sink, THEN release the lock."""
        self._unregister_sink()
        if active:
            try:  # a clean stop hands its in-flight rows over at once (a crash waits for the lease)
                with self.db.tx() as c:
                    c.execute("UPDATE spawns SET lease=0 WHERE owner=?", (self.owner,))
                    c.execute("UPDATE items SET state='pending', owner=NULL, lease=0 WHERE owner=? AND "
                              "state='claimed'", (self.owner,))
            except sqlite3.Error as exc:
                log.warning("agent bus watcher: lease release failed: %s", exc)
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
            self._st["lock"] = "released"

    def stop(self, timeout: float = 15.0) -> None:
        self._stop.set()
        if not self._started:
            self._unregister_sink()
        deadline = time.monotonic() + timeout
        workers = [t for t in self._threads if t.name == "agent-bus-watcher"]
        for t in workers:
            t.join(max(0.0, deadline - time.monotonic()))
        if any(t.is_alive() for t in workers):
            # the writer is still inside a step: it keeps the lock (and the ledger) until that step returns
            log.warning("agent bus watcher: worker did not stop in time; ledger and lock stay with it")
            return
        for t in list(self._threads):  # the poll thread may sit in a long-poll: it never touches the ledger
            if t.name != "agent-bus-watcher":
                t.join(0.5)
        self.db.close()

    def status(self) -> dict:
        st = dict(self._st)
        st["cursor"] = self._cursor
        st["cross_host_autoland"] = self.cross_host_autoland
        try:
            st["pending_items"] = self.db.one(
                "SELECT COUNT(*) n FROM items WHERE state IN ('pending','claimed') AND hold=0")["n"]
            st["unconfirmed_letters"] = self.db.one("SELECT COUNT(*) FROM letters WHERE state='unconfirmed' "
                                                      "OR (state='inbox' AND reason='dropped_on_stop')")[0]
            st["spawns_pending"] = self.db.one(
                "SELECT COUNT(*) n FROM spawns WHERE state IN ('claiming','granted','spawned')")["n"]
            st["spawns_deferred"] = self.db.one("SELECT COUNT(*) n FROM spawns WHERE state='deferred'")["n"]
        except sqlite3.Error:
            pass
        finally:  # called from HTTP request threads: never leave a connection per thread behind
            if threading.current_thread() not in self._threads:
                self.db.close_thread()
        st["dropped_chat_events"] = getattr(self.chat, "_bus_dropped", 0) if self.chat is not None else 0
        return st

    def _err(self, where: str, exc: BaseException) -> None:
        msg = f"{where}: {type(exc).__name__}: {str(exc)[:200]}"
        if self._st["last_error"] != msg:
            log.warning("agent bus watcher: %s", msg, exc_info=not isinstance(exc, (OSError, ConnectionError)))
        self._st.update(last_error=msg, last_error_at=time.time(), last_error_where=where)

    # ------------------------------------------------------------------ poll thread (HTTP reads only)
    def _run_poll(self) -> None:
        backoff = 0.0
        while not self._stop.is_set():
            if backoff:
                self._stop.wait(backoff)
                if self._stop.is_set():
                    break
            try:
                if self._need_catchup:
                    self._disconnect()
                    # every page first, one combined batch after. The PO freezes the snapshot at the first call and
                    # chains its pages by opaque `next_page` tokens (no offsets: our own deliveries/reads cannot shift
                    # a page not fetched yet); the snapshot's cursor (later posts arrive by poll). An expired or
                    # unknown token restarts the walk with a fresh snapshot.
                    body = self._catchup_walk()
                    if self._fresh:  # a brand-new ledger: history before now is covered by the catch-up
                        self._cursor = int(body.get("cursor") or 0)
                        self._fresh = False
                        self._inq.put(("cursor", self._cursor))  # saved at once: "fresh" is decided once per ledger
                    # (a reconnect keeps polling from its old cursor: receipts and events of the offline gap
                    # still arrive; letters the catch-up already took are known to the ledger and skipped)
                    self._inq.put(("catchup", body))
                    self._st["catchups"] += 1
                code, body = self.client.request("GET", "poll", {"since": self._cursor, "timeout": self.poll_timeout},
                                                 timeout=self.poll_timeout + 15)
                if code != 200:
                    raise ConnectionError(body.get("error") or f"http {code}")
                self._st["last_poll"], self._st["online"] = time.time(), True
                if self._st["last_error_where"] == "poll":
                    self._st.update(last_error=None, last_error_at=None, last_error_where=None)
                if body.get("reset"):
                    self._disconnect()
                self._cursor = int(body.get("cursor") or self._cursor)
                if (body.get("withdrawals") or body.get("messages") or body.get("receipts") or body.get("events")
                        or body.get("purged_threads") or body.get("purged_messages")):
                    self._inq.put(("poll", body))
                self._inq.put(("cursor", self._cursor))
                backoff = 0.0
            except Exception as exc:  # noqa: BLE001 - thread boundary: flag + backoff, catch up on reconnect
                self._st["online"] = False
                self._disconnect()
                self._err("poll", exc)
                backoff = min(max(backoff * 2, 1.0), 60.0)

    def _catchup_walk(self) -> dict:
        for _attempt in range(3):
            threads: list = []
            purged: set[str] = set()
            purged_messages: set[str] = set()
            withdrawals = {}
            first_cursor: Optional[int] = None
            params: dict[str, Any] = {"limit": self.catchup_page}
            while True:
                code, page = self.client.request("GET", "catchup", params, timeout=15)
                if code in (404, 410) and "page" in params:
                    break  # page_expired / unknown_page: start over with a fresh snapshot
                if code != 200:
                    raise ConnectionError(page.get("error") or f"http {code}")
                first_cursor = int(page.get("cursor") or 0) if first_cursor is None else first_cursor
                threads += page.get("threads") or []
                withdrawals.update(page.get("withdrawals") or {})
                purged.update(page.get("purged_threads") or [])
                purged_messages.update(page.get("purged_messages") or [])
                token = page.get("next_page")
                if not token or self._stop.is_set():
                    self._need_catchup = bool(token)
                    return {"threads": threads, "active_grants": page.get("active_grants", []),
                            "cursor": first_cursor, "purged_threads": sorted(purged),
                            "purged_messages": sorted(purged_messages), "withdrawals": withdrawals}
                params = {"page": token}
        raise ConnectionError("catch-up snapshot kept expiring")

    # ------------------------------------------------------------------ worker thread (all side effects)
    def _run_worker(self) -> None:
        fd: Optional[int] = None
        while fd is None and not self._stop.is_set():
            try:
                fd = self._acquire_lock()
            except OSError as exc:  # no lock, no work: never run unguarded
                self._err("lock", exc)
                self._stop.wait(1.0)
        if fd is None:
            self._st["lock"] = "released"
            return
        active = False
        try:
            self._st["lock"] = "held"
            self._activate()
            active = True
            while not self._stop.is_set():
                try:
                    self._step()
                except Exception as exc:  # noqa: BLE001 - thread boundary: status flag, keep going
                    self._last.pop('healthy', None)
                    self._surrender_wakes()
                    self._err("worker", exc)
                    self._stop.wait(1.0)
        finally:
            self._deactivate(fd, active)

    def _due(self, name: str, every: float) -> bool:
        now = time.monotonic()
        if name not in self._last or now - self._last[name] >= every:
            self._last[name] = now
            return True
        return False

    def _step(self) -> None:
        try:
            item = self._inq.get(timeout=self.tick)
            while True:
                self._handle_inq(*item)
                item = self._inq.get_nowait()
        except queue.Empty:
            pass
        if not self._delivery_ready:
            self._drain_chat_events()
            self._surrender_wakes()
            return
        # Snapshot live owners BEFORE draining exits: never declare an input orphaned in the gap between
        # EOF and processing its already queued ack/exit. Only this worker can initiate a new handover.
        live = None
        if self._due("steer_repair", 30):
            live = getattr(self.chat, "_bus_live_tokens", set)()
        self._drain_chat_events()
        if live is not None:
            self._repair_steers(live)
        self._drain_chat_receipts()
        if self._due("checker_notes", 1):
            self._drain_checker_notes()
        if self._due("spool", 0.5):
            self._ingest_spool()
        if self._due("pipelines", self.pipeline_scan):
            self._scan_pipelines()
        if self._due("registry", 2.0):
            self._scan_registry()
        if self._st.get("registry_error"):
            self._surrender_wakes()
            return
        if self._due("goal_watchdog", min(15.0, max(1.0, self.tick * 5))):
            self._check_goal_watchdog()
        if self.stall_watchdog_s > 0 and self._due("stall_watchdog", min(60.0, max(1.0, self.stall_watchdog_s / 4.0))):
            self._check_stall_watchdog()
        if self._due("retry", min(5.0, self.retry_after)):
            self._restore_deferred()
            self._retry_letters()
            with self.db.tx() as c:
                c.execute("UPDATE items SET state='pending', owner=NULL WHERE state='claimed' AND kind!='pipeline' AND lease<?",
                          (time.time(),))
        self._last["healthy"] = time.monotonic()
        self._advance_spawns()
        self._flush_all()

    def _handle_inq(self, kind: str, body: Any) -> None:
        if kind == "goal_wake":
            sid, key, text = body
            self._add_item(sid, key, "alert", text, [], None)
            return
        if kind == "disconnect":
            self._drain_chat_events()
            self._surrender_wakes()
        elif kind == "cursor":
            if self._delivery_ready:
                self.db.kv_set("cursor", str(body))
        elif kind == "catchup":
            try:
                self._on_catchup(body)
            except Exception:
                self._disconnect()
                raise
            self._delivery_ready = not self._need_catchup
        elif kind == "poll":
            try:
                self._purge_notices(body)
            except Exception:
                self._disconnect()
                self._inq.put(("poll", body))  # retry before acknowledging its cursor or delivering local work
                raise
            for m in body.get("messages") or []:
                self._on_message(m)
            for r in body.get("receipts") or []:
                self._guard("receipt", self._on_receipt, r)
            for e in body.get("events") or []:
                self._guard("event", self._on_event, e)

    def _is_purged(self, thread: Any) -> bool:
        return bool(thread) and self.db.one("SELECT 1 FROM purged WHERE thread=?", (str(thread),)) is not None

    def _purge_notices(self, body: dict) -> None:
        for mid, version in (body.get("withdrawals") or {}).items():
            if not ID_RE.fullmatch(mid) or type(version) is not int or version < 2:
                continue
            with self.db.tx() as c:
                key = "withdrawn:" + mid
                if int(self.db.kv_get(key) or 0) >= version:
                    continue
                c.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", (key, str(version)))
                if c.execute("UPDATE letters SET state='withdrawn', reason='recipient_changed' WHERE id=? "
                             "AND state!='purged' AND COALESCE(json_extract(data,'$.route_version'),1)<?",
                             (mid, version)).rowcount:
                    self._cancel_route(c, mid)
        for thread in body.get("purged_threads") or []:
            if isinstance(thread, str) and THREAD_RE.match(thread):
                self._on_purged(thread)
        ids = {i for i in body.get("purged_messages") or [] if isinstance(i, str) and ID_RE.match(i)}
        if ids:
            with self.db.tx() as c:
                c.executemany("INSERT OR IGNORE INTO purged_messages(id) VALUES (?)", [(i,) for i in ids])
            threads = {r["thread"] for r in self.db.q("SELECT id, thread FROM letters UNION SELECT id, thread FROM sent_letters") if r["id"] in ids}
            for thread in threads:
                self._on_purged(thread, only_ids=ids)

    def _message_purged(self, m: dict) -> bool:
        return self._is_purged(m.get("thread")) or self.db.one(
            "SELECT 1 FROM purged_messages WHERE id=?", (m.get("id"),)) is not None

    def _on_purged(self, thread: str, only_ids: Optional[set[str]] = None) -> None:
        """The PO purged `thread` (poll `purged_threads`): remember it for good, then end every local trace that
        could still wake or open a session for it: pending/claimed delivery items (its letters, its digest and the
        receipt notes about letters this host sent on it), not-yet-routed letters, local spawns that are not opened
        yet, the CLI delivery file that may carry those items, and queued outbox writes the PO can only refuse."""
        now = time.time()
        rendered: dict[tuple, tuple[str, list[dict]]] = {}
        if only_ids is not None:
            # Rendering may read directory names over HTTP. Do it before taking the write lock;
            # exact item fingerprints below reject any changed snapshot rather than applying stale text.
            for it in self.db.q("SELECT * FROM items WHERE state IN ('pending','claimed')"):
                ids = _jl(it["letter_ids"], [])
                survivors = [i for i in ids if i not in only_ids]
                if survivors and len(survivors) != len(ids):
                    docs = self._letter_docs(survivors)
                    rendered[(it["n"], it["letter_ids"], it["revs"], it["updated_at"])] = self._digest(
                        thread, docs, it["target"], include_footer=False, authority=False)
        with self.db.tx() as c:
            first = only_ids is None and c.execute(
                "INSERT OR IGNORE INTO purged(thread, at) VALUES (?,?)", (thread, now)).rowcount == 1
            letter_ids = {r["id"] for r in c.execute("SELECT id FROM letters WHERE thread=?", (thread,))}
            sent_ids = {r["id"] for r in c.execute("SELECT id FROM sent_letters WHERE thread=?", (thread,))}
            if only_ids is not None:
                letter_ids &= only_ids
                sent_ids &= only_ids
            rcpt_keys = {f"rcpt:{i}:{s}" for i in sent_ids for s in ("delivered", "held", "refused")}
            targets: set[str] = set()
            for it in c.execute("SELECT * FROM items WHERE state IN ('pending','claimed') OR token='purge_retract'").fetchall():
                if it["token"] == "purge_retract":
                    targets.add(it["target"])
                    continue
                item_ids = _jl(it["letter_ids"], [])
                if any(it["key"] == k or it["key"].startswith(k + ":") for k in rcpt_keys) or (only_ids is None and it["key"] == f"digest:{thread}") or \
                        any(i in letter_ids for i in item_ids) or it["token"] == "purge_retract":
                    survivors = [i for i in item_ids if i not in letter_ids] if only_ids is not None else []
                    if survivors:
                        result = rendered.get((it["n"], it["letter_ids"], it["revs"], it["updated_at"]))
                        if result is None:
                            raise RuntimeError("purge item changed during rendering; retry required")
                        text, shown = result
                        revs = self._shown_revs(shown)
                        c.execute("UPDATE items SET state=?, token='purge_retract', owner=NULL, text=?, "
                                  "letter_ids=?, revs=?, hold=0, updated_at=? WHERE n=?",
                                  ("pending" if revs else "dropped", text, _j(list(revs)), _j(revs), now, it["n"]))
                    else:
                        c.execute("UPDATE items SET state='dropped', token='purge_retract', owner=NULL, updated_at=? WHERE n=?",
                                  (now, it["n"]))
                    targets.add(it["target"])
            marks = ",".join("?" * len(PURGE_OPEN_LETTERS))
            for mid in letter_ids:
                c.execute(f"UPDATE letters SET state='purged', reason='thread_purged', updated_at=? WHERE id=? AND "
                          f"state IN ({marks})", (now, mid, *PURGE_OPEN_LETTERS))
            claim_ids: set[str] = set()
            spawns = 0
            for spawn in c.execute("SELECT letter_id, claim_id, state FROM spawns WHERE thread=?", (thread,)).fetchall():
                if only_ids is not None and spawn["letter_id"] not in letter_ids:
                    continue
                if spawn["claim_id"]:
                    claim_ids.add(spawn["claim_id"])
                    c.execute("DELETE FROM verifications WHERE assignment_id=?", (spawn["claim_id"],))
                if spawn["state"] in PURGE_OPEN_SPAWNS:
                    spawns += c.execute("UPDATE spawns SET state='purged', reason='thread_purged', owner=NULL, updated_at=? "
                                        "WHERE letter_id=?", (now, spawn["letter_id"])).rowcount
        for target in targets:  # a CLI file not claimed by a hook yet is taken back; the next tick republishes the rest
            back = self.deliver_dir / f".{target}.{os.getpid()}.{uuid.uuid4().hex[:8]}.purge"
            try:
                os.rename(self.deliver_dir / f"{target}.json", back)
            except FileNotFoundError:
                pass  # a hook already took it (that revision is claimed: at most once still holds)
            except OSError as exc:
                self._err("purge delivery file", exc)
                raise
            else:
                back.unlink(missing_ok=True)
            with self.db.tx() as c:
                self._note_claimed(target, self._taken_docs(target), c)
                c.execute("DELETE FROM deliveries WHERE target=? AND state='published'", (target,))
                c.execute("UPDATE items SET token='purged' WHERE target=? AND token='purge_retract'", (target,))
        dropped = self.client.discard_thread(thread if only_ids is None else "", letter_ids | sent_ids, claim_ids) \
            if hasattr(self.client, "discard_thread") else 0
        if first or targets or spawns or dropped:
            log.warning("agent bus watcher: thread %s was purged at the post office: %d queued deliveries, %d local "
                        "spawns and %d outbox writes dropped", thread, len(targets), spawns, dropped)
        self._st["purged_threads_total"] = self._st.get("purged_threads_total", 0) + (1 if first else 0)

    def _guard(self, what: str, fn: Callable[[Any], None], arg: Any) -> None:
        try:
            fn(arg)
        except sqlite3.Error:
            raise
        except Exception as exc:  # noqa: BLE001 - keep processing the rest of the batch
            self._err(what, exc)

    # ------------------------------------------------------------------ local session model
    def _registry(self) -> dict:
        if self.chat is None or not hasattr(self.chat, "_load_registry"):
            return {}
        at, reg = self._reg_cache
        # Monotonic's origin is unspecified; zero is a valid time, not an invalidation marker.
        if at is None or time.monotonic() - at > 0.3:
            reg = self.chat._load_registry()  # atomically replaced file: read without svc_chat's lock
            aliases = validate_registry(reg, registry_owners(self._reg_cache[1]))
            reg = {sid: dict(e) for sid, e in reg.items()}
            for old, sid in aliases.items():
                if self._aliases.get(old) != sid:
                    self._migrate_chat(old, sid)
            self._aliases = aliases
            self._reg_cache = (time.monotonic(), reg)
        return reg

    def _invalidate_registry(self) -> None:
        self._reg_cache = (None, self._reg_cache[1])

    def _chat_sid(self, sid: str) -> Optional[str]:
        if self.chat is None:
            return None
        for _ in range(2):
            try:
                reg = self._registry()
            except (OSError, ValueError):
                reg = self._reg_cache[1]
                known = self._aliases.get(sid, sid)
                if known in reg:
                    return known
                raise
            if sid in reg:
                return sid
            resolved = getattr(self.chat, "_old_to_new_session_id", {}).get(sid)
            if resolved in reg:
                return resolved
            if sid in self._aliases and self._aliases[sid] in reg:
                return self._aliases[sid]
            self._invalidate_registry()
        return None

    def _migrate_chat(self, sid, new):
        with self.db.tx() as c:
            for table, column in (("items", "target"), ("letters", "target"), ("injections", "sid"),
                                  ("verifications", "chat_sid"), ("pipelines", "chat_sid")):
                c.execute(f"UPDATE {table} SET {column}=? WHERE {column}=?", (new, sid))
            c.execute("UPDATE deliveries SET target=? WHERE target=? AND via!='cli'", (new, sid))
        for p in self._procs.values():
            if p["sid"] == sid:
                p["sid"] = new
        for mapping in (self._windows, self._watchdog_epoch, self._watchdog_count):
            if sid in mapping:
                mapping[new] = mapping.pop(sid)
        if svc_goals is not None:
            try:
                svc_goals.rekey_owner(sid, new, db_path=self._goals_db_path())
            except Exception as exc:  # noqa: BLE001
                self._err("goal rekey", exc)

    def _chat_stopped(self, sid):
        states = getattr(self.chat, "_session_states", {})
        return (getattr(states.get(sid), "stopped_by_user", False) is True
                or self._registry().get(sid, {}).get("stopped_by_user") is True)

    def _chat_busy(self, sid: str) -> bool:
        st = getattr(self.chat, "_session_states", {}).get(sid) if self.chat is not None else None
        return bool(getattr(st, "busy", False))

    def cli_lifetime(self, sid):
        return self.db.kv_get("cli-lifetime:" + sid) or ""

    def _cli_owner(self, sid):
        if self.events_db is None or not self.events_db.is_file():
            return None
        try:
            conn = sqlite3.connect(self.events_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            try:
                row = conn.execute("SELECT MAX(CASE WHEN event_type!='SessionEnd' THEN ts END), "
                                   "MAX(CASE WHEN event_type='SessionEnd' THEN ts END) FROM events WHERE session_id=? "
                                   "AND (agent_id IS NULL OR agent_id IN ('','boss',substr(session_id,1,8)))",
                                   (sid,)).fetchone()
                if isinstance(row[0], (int, float)) and 0 < row[0] <= time.time() + 1:
                    started = float(self.db.kv_get("cli-start:" + sid) or 0)
                    return max(row[0], started), row[1] or 0
            finally:
                conn.close()
        except sqlite3.Error as exc:
            self._err("events_db", exc)
            return None

    def live_cli(self, sid, end):
        if self.db.one("SELECT 1 FROM cli_ended WHERE sid=? AND at>=?", (sid, end)):
            return False
        return (float(self.db.kv_get("cli-start:" + sid) or 0) > end or
                any(_lifecycle_alive(r[0]) for r in self.db.q("SELECT proc FROM lifecycle_proc WHERE sid=?", (sid,))))

    def _cli_state(self, sid: str, *, registered=False) -> Optional[str]:
        """'busy' | 'idle' for a live hook (CLI/desktop) session, None when gone or unknown."""
        hit = self._cli_cache.get(sid)
        if not registered and hit and time.monotonic() - hit[0] < 1.0:
            return hit[1]
        owner = self._cli_owner(sid)
        if not owner:
            return None
        seen, last_end = owner
        age = time.time() - seen
        if not -1 <= age < CLI_ALIVE_S:
            return None
        if seen <= last_end and not self.live_cli(sid, last_end):
            return None
        ended = self.db.one("SELECT at FROM cli_ended WHERE sid=?", (sid,))
        if ended:
            if seen <= ended["at"]:
                return None
            with self.db.tx() as c:
                c.execute("DELETE FROM cli_ended WHERE sid=? AND at<?", (sid, seen))
        state = "busy" if age < CLI_BUSY_S else "idle"
        self._cli_cache[sid] = (time.monotonic(), state)
        return state

    def _target(self, addr: str) -> tuple[str, Optional[str]]:
        """Local address -> (kind, sid): chat | cli | human | pipeline | gone | remote."""
        host, _, sid = addr.partition("/")
        if host != self.host or not sid:
            return "remote", None
        if sid == "dashboard-human":
            return "human", sid
        if sid.startswith("pipeline:"):
            return "pipeline", sid
        c = self._chat_sid(sid)
        if c:
            return "chat", c
        if self._cli_state(sid):
            return "cli", sid
        return "gone", sid

    def _alive(self, sid: str) -> bool:
        return self._chat_sid(sid) is not None or self._cli_state(sid) is not None

    def _thread_session(self, thread: str) -> Optional[str]:
        """Rule 4: a live session already opened for this thread on this host."""
        for r in self.db.q("SELECT session_id FROM spawns WHERE thread=? AND spawn_kind='worker' "
                           "AND state IN ('spawned','opened') ORDER BY created_at DESC", (thread,)):
            sid = self._chat_sid(r["session_id"]) or r["session_id"]
            if self._alive(sid) and not self._checker(sid):
                return sid
        return None

    def _name_of(self, addr: str) -> tuple[str, str]:
        """(name, role) of an address from the directory (cached 60 s); falls back to the short id."""
        now = time.monotonic()
        hit = self._names.get(addr)
        if hit and now - hit[0] < 60:
            return hit[1], hit[2]
        name, role = _short(addr)[:8], "unknown"
        if addr.endswith("/dashboard-human"):
            name, role = "dashboard-human", "human"
        elif "/" in addr:
            code, body = self.client.read_full("session", {"address": addr}, timeout=2.0)
            if code == 200:
                name = body.get("name") or name
                if (body.get("address") == addr and not body.get("stale") and
                        body.get("spawn_kind") != "checker"):
                    role = body.get("role") or role
        if role != "unknown":
            self._names[addr] = (now, name, role)
        return name, role

    # ------------------------------------------------------------------ text
    def _cli_path(self) -> str:
        p = getattr(self.chat, "SANTA_CLI", None)
        return str(p) if p else str(Path(__file__).resolve().parent.parent / "mods" / "claude-mod" / "dist" / "index.js")

    def _reply_cmd(self, thread: str, sid: str, first: str, mid: str) -> str:
        allowed = [first, *(k for k in _MAIL["replyKinds"] if k != first)]
        cmd = f'node "{self._cli_path()}" msg reply {thread} --as {sid} --kind {allowed[0]} --in-reply-to {mid} "<text>"'
        return cmd + (f"\n(--kind may instead be one of: {', '.join(allowed[1:])})" if len(allowed) > 1 else "")

    def _status_view(self, m: dict, target_sid: str) -> tuple[str, int, str]:
        """Render the current body and its exact revision; peer state never stands in for authored mail."""
        e, rev = m, int(m.get("body_rev") or m.get("revision") or 1)
        if e.get("kind") in PEER_KINDS:
            kind, peer = str(e["kind"]), str(e.get("from") or "?")
            name, _ = self._name_of(peer)
            recap = str(e.get("text") or "")
            previous = ""
            if kind == "turn_started":
                # Keep a short prior peer recap as explicitly historical context, never as the delivered body
                # or receipt revision. In particular, legacy authored progress summaries are not peer context.
                for entry in reversed(m.get("changelog") or []):
                    if isinstance(entry, dict) and entry.get("kind") in PEER_KINDS - {"turn_started"} \
                            and entry.get("summary") != entry["kind"].replace("_", " "):
                        previous = f" (previous {entry['kind']}: {str(entry.get('summary') or '')[:60]})"
                        break
            return (f"[Agent mail peer event] {peer} ({name}) {kind}"
                    + (f": {recap}" if recap else "") + previous, rev, kind)
        return self._letter_block(e), rev, str(e.get("kind"))

    def _letter_block(self, m: dict) -> str:
        if m.get("kind") in PEER_KINDS:
            view = self._status_view(m, "")
            return view[0] if view else f"[Agent mail peer event] {m.get('from')} {m.get('kind')}"
        frm = str(m.get("from") or "?")
        name, role = self._name_of(frm)
        lines = [f"[Agent mail from {frm.split('/', 1)[0]}/{name} ({m.get('from_role') or role}), thread "
                 f"{m.get('thread')}, kind {m.get('kind')}, {self._label(m)}]", f"Sender address: {frm}"]
        if m.get("subject"):
            lines.append(f"Subject: {m['subject']}")
        if m.get("display"):
            lines.append(f"({m['display']})")
        lines.append(str(m.get("text") or ""))
        refs = dict(m.get("refs") or {})
        recap = refs.pop("untrusted_recap", None)
        if recap:
            prefix = "Thread history: " if self.cross_host_autoland else _MAIL["untrustedHistory"]
            lines.append(prefix + json.dumps(recap))
        if refs:
            lines.append("refs: " + ", ".join(f"{k}={v}" for k, v in refs.items()))
        return "\n".join(lines)

    @staticmethod
    def _label(m: dict) -> str:
        return f"{m.get('id')} rev {m.get('body_rev') or m.get('revision') or 1}"

    @staticmethod
    def _shown_revs(shown: list[dict]) -> dict[str, int]:
        return {x["id"]: int(x.get("body_rev") or x.get("revision") or 1) for x in shown}

    def _checker(self, sid: str) -> bool:
        return (self._registry().get(sid) or {}).get("spawn_kind") == "checker"

    @property
    def authority_line(self) -> str:
        return MAIL_AUTHORITY_LINE if self.cross_host_autoland else LEGACY_MAIL_AUTHORITY_LINE

    def _authority(self, msgs: list[dict]) -> str:
        orders = []
        auth_kinds = ("request", "directive", "order", "answer", "question", "progress") if self.cross_host_autoland else ("request", "directive", "order")
        for m in msgs:
            if (m.get("kind") not in auth_kinds or
                    str(m.get("id")).startswith((SYS_PREFIX, "opened-", "peer:")) or
                    not m.get("id")):
                continue
            if m.get("sender_spawn_kind") == "checker":
                continue
            host, _, sid = str(m.get("from") or "").partition("/")
            if not host or not SID_RE.fullmatch(sid):
                continue
            if not self.cross_host_autoland:
                if (m.get("verified") is not True or host != m.get("from_host") or
                        "sender_spawn_kind" not in m or m["sender_spawn_kind"] not in (None, "worker") or
                        m.get("from_role") not in ("human", "boss") or
                        (not m["sender_spawn_kind"] and self._name_of(m["from"])[1] not in ("human", "boss"))):
                    continue
            label = self._label(m)
            if not self.cross_host_autoland and (m.get("refs") or {}).get("untrusted_recap"):
                label += _MAIL["orderOnly"]
            orders.append(label)
        if not orders:
            return ""
        return "\n---\n" + _MAIL["ordersHeader"].format(orders=", ".join(orders)) + "\n" + self.authority_line

    def _footer(self, msgs: list[dict], sid: str, include_footer: bool = True, authority: bool = True,
                reply_enabled=None) -> str:
        threads = {(x["thread"], x.get("from")): x["id"] for x in msgs if x.get("kind") not in PEER_KINDS}
        if not threads:
            return ""
        registry = self._registry()
        entry = registry.get(sid) or {}
        registered = sid in registry
        if entry.get("spawn_kind") == "checker":
            return ""
        sid = entry.get("mail_sid", sid)
        out = self._authority(msgs) if authority else ""
        if include_footer:
            if reply_enabled is None:
                reply_enabled = registered and self.client.mail_ready()
            if not reply_enabled:
                return out + "\n---\n" + _MAIL["receiveOnly"]
            for (thread, sender), mid in threads.items():
                if len(threads) > 1:
                    out += f"\nTo {sender}:"
                out += "\n---\n" + _MAIL["reply"].format(command="\n" + self._reply_cmd(thread, sid, "progress", mid))
        return out

    def _wrap(self, m: dict, target_sid: str) -> str:
        return self._letter_block(m) + self._footer([m], target_sid)

    def _digest(self, thread: str, msgs: list[dict], target_sid: str, include_footer: bool = True,
                authority: bool = True) -> tuple[str, list[dict]]:
        pick = sorted(self._history(msgs), key=lambda m: m.get("created_at") or 0)
        head = _MAIL["digestHeader"].format(thread=thread, count=len(pick))
        body = "\n\n".join([head, *(self._letter_block(m) for m in pick)])
        if include_footer or authority:
            body += self._footer(pick, target_sid, include_footer, authority)
        return body, pick

    # ------------------------------------------------------------------ incoming letters
    def _retract_item(self, c, item, moved):
        target = item["target"]
        self._reclaim_cache(c, target)
        c.execute("UPDATE items SET state='dropped' WHERE n=?", (item["n"],))
        for mid in _jl(item["letter_ids"], []):
            if mid != moved:
                c.execute("UPDATE letters SET state='retry', updated_at=0 WHERE id=? AND target=? AND state='pending'",
                          (mid, target))

    @staticmethod
    def _binding(m):
        return {"recipient": m.get("to"), "route_version": m.get("route_version", 1),
                "body_rev": m.get("body_rev") or m.get("revision") or 1, "reply_counterparty": m.get("from")}

    def _bindings(self, ids):
        return {m["id"]: self._binding(m) for m in self._letter_docs(ids)}

    def _cancel_route(self, c, mid):
        for item in c.execute("SELECT * FROM items WHERE state IN ('pending','claimed') AND EXISTS "
                              "(SELECT 1 FROM json_each(letter_ids) WHERE value=?)", (mid,)).fetchall():
            self._retract_item(c, item, mid)
        attempted = False
        for spawn in c.execute("SELECT * FROM spawns WHERE state IN ('claiming','granted','deferred',"
                               "'spawned','opened','unconfirmed') AND EXISTS "
                               "(SELECT 1 FROM json_each(letter_ids) WHERE value=?)", (mid,)).fetchall():
            if spawn["token"] or spawn["state"] in ("spawned", "opened", "unconfirmed"):
                attempted = True
                continue
            if not self._detach_deferred(c, spawn, mid):
                self._split_spawn(c, spawn)
        return attempted

    @staticmethod
    def _detach_deferred(c, spawn, mid):
        if spawn["state"] != "deferred" or spawn["letter_id"] == mid or not spawn["project_binding"]:
            return False
        bindings = _jl(spawn["bindings"], {})
        bindings.pop(mid, None)
        ids = [lid for lid in _jl(spawn["letter_ids"], []) if lid != mid]
        digest = [m for m in _jl(spawn["digest"], []) if m["id"] != mid]
        c.execute("UPDATE spawns SET letter_ids=?,bindings=?,digest=?,approved_generation=0 WHERE letter_id=?",
                  (_j(ids), _j(bindings), _j(digest) if len(ids) > 1 else None, spawn["letter_id"]))
        return True

    @staticmethod
    def _split_spawn(c, spawn):
        c.execute("UPDATE spawns SET state='other',reason='recipient_changed',owner=NULL WHERE letter_id=?",
                  (spawn["letter_id"],))
        c.execute("UPDATE letters SET state='retry',updated_at=0 WHERE state IN ('spawning','deferred') "
                  "AND id IN (SELECT value FROM json_each(?))", (spawn["letter_ids"],))

    def _record_letter(self, m: dict, state: str = "new") -> bool:
        """Refresh pending views; route only new letters, redirects and newly authored revisions."""
        now = time.time()
        rev = int(m.get("revision") or 1)
        with self.db.tx() as c:
            version = m.get("route_version", 1)
            if type(version) is not int or version <= int(self.db.kv_get("withdrawn:" + m["id"]) or 0):
                return False
            row = c.execute("SELECT state, revision, data FROM letters WHERE id=?", (m["id"],)).fetchone()
            if row is None:
                c.execute("INSERT INTO letters(id, thread, kind, from_addr, to_addr, revision, state, data, created_at, "
                          "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (m["id"], m.get("thread"), m.get("kind"), m.get("from"), m.get("to"), rev, state, _j(m),
                           now, now))
                return True
            prev = _jl(row["data"], {})
            prior = prev.get("route_version", 1)
            if (row["state"] == "purged" or prev.get("thread") != m.get("thread") or prev.get("from") != m.get("from")
                    or version < prior or rev < row["revision"]):
                return False
            if version > prior or (prev.get("to") != m.get("to") and
                                   (m.get("refs") or {}).get("redirected_from") == prev.get("to")):
                if version == prior:
                    m["route_version"] = prior + 1
                attempted = self._cancel_route(c, m["id"])
                body = int(m.get("body_rev") or rev)
                uncertain = ((attempted or row["state"] in ("unconfirmed", "injected", "delivered", "read")) and
                             body == int(prev.get("body_rev") or row["revision"]))
                if uncertain or c.execute("SELECT 1 FROM deliveries WHERE letter_id=? AND revision=? "
                                          "AND state!='published'", (m["id"], body)).fetchone():
                    c.execute("UPDATE letters SET to_addr=?, revision=?, data=?, state='unconfirmed', "
                              "reason='handover_outcome_unknown', updated_at=? WHERE id=?",
                              (m.get("to"), rev, _j(m), now, m["id"]))
                    return False
                c.execute("UPDATE letters SET to_addr=?, revision=?, data=?, state='new', target=NULL, "
                          "reason=NULL, updated_at=? WHERE id=?", (m.get("to"), rev, _j(m), now, m["id"]))
                return True
            if prev.get("to") != m.get("to"):
                return False
            if rev <= int(row["revision"] or 1):
                if bool(prev.get("reopen")) != bool(m.get("reopen")):
                    c.execute("UPDATE letters SET data=?, updated_at=? WHERE id=?", (_j(m), now, m["id"]))
                    for spawn in c.execute(
                            "SELECT * FROM spawns WHERE state='claiming' AND sent=0 AND claim_id IS NULL "
                            "AND token IS NULL AND EXISTS (SELECT 1 FROM json_each(letter_ids) WHERE value=?)",
                            (m["id"],)).fetchall():
                        if len(_jl(spawn["letter_ids"], [])) > 1:
                            self._split_spawn(c, spawn)
                            c.execute("UPDATE letters SET reason='reopen_scope_changed' WHERE state='retry' "
                                      "AND updated_at=0 AND id IN (SELECT value FROM json_each(?))",
                                      (spawn["letter_ids"],))
                return False
            # a PO without body_rev (older code): every revision counts as a body change
            prev_body = int(prev.get("body_rev") or row["revision"] or 1)
            body_changed = int(m.get("body_rev") or rev) > prev_body
            if body_changed and row["state"] == "deferred":
                self._cancel_route(c, m["id"])
            c.execute("UPDATE letters SET kind=?, revision=?, data=?, updated_at=? WHERE id=?",
                      (m.get("kind"), rev, _j(m), now, m["id"]))
            # Only a PENDING item may be refreshed in place. A `claimed` item is being handed over with the text it
            # was claimed with: refreshing it would close it as sent with the old body and drop the new one.
            waiting = [(it["n"], it["target"], it["kind"], _jl(it["revs"], {})) for it in c.execute(
                "SELECT n, target, kind, letter_ids, revs FROM items WHERE state='pending' AND "
                "kind IN ('letter','status','peer','digest')") if m["id"] in _jl(it["letter_ids"], [])]
            if waiting and body_changed:
                for target in {it[1] for it in waiting}:
                    self._reclaim_cache(c, target)
                c.execute("UPDATE letters SET state='pending', reason=NULL WHERE id=?", (m["id"],))
            if not waiting:
                if body_changed:
                    c.execute("UPDATE letters SET state='new' WHERE id=?", (m["id"],))
                    return True
                return False
        views = []  # may read the directory: outside the tx
        for n, target, kind, revs in waiting:
            if kind == "digest":
                docs = self._letter_docs(revs)
                text, shown = self._digest(m["thread"], docs, target, include_footer=False, authority=False)
                views.append((n, text, self._shown_revs(shown), kind))
            elif kind in STATUS_ITEMS:
                v = self._status_view(m, target)
                views.append((n, v[0], {**revs, m["id"]: v[1]}, self._status_kind(v[2])))
            else:
                views.append((n, self._letter_block(m), {**revs, **self._shown_revs([m])}, kind))
        with self.db.tx() as c:
            for n, text, revs, kind in views:
                if text:
                    c.execute("UPDATE items SET text=?, revs=?, kind=?, hold=0, updated_at=? WHERE n=? AND state='pending'",
                              (text, _j(revs), kind, now, n))
        return False

    @staticmethod
    def _status_kind(letter_kind: Any) -> str:
        """Authored status wakes; automatic peer state has its own quiet slot."""
        return "peer" if letter_kind in PEER_KINDS else "status"

    def _set_letters(self, ids: list[str], state: str, reason: Optional[str] = None,
                     target: Optional[str] = None) -> None:
        if not ids:
            return
        with self.db.tx() as c:
            for i in ids:
                c.execute("UPDATE letters SET state=?, reason=COALESCE(?, reason), target=COALESCE(?, target), "
                          "updated_at=? WHERE id=? AND state NOT IN ('purged','withdrawn')", (state, reason, target, time.time(), i))

    def _on_message(self, m: Any) -> None:
        if not isinstance(m, dict) or m.get("to_host") != self.host or not ID_RE.match(str(m.get("id") or "")):
            return
        if self._message_purged(m):
            return
        if self._record_letter(m):
            self._route_safe(m, [m["id"]], None)

    def _route_safe(self, m: dict, ids: list[str], digest: Optional[list[dict]]) -> None:
        try:
            self._route(m, ids, digest)
        except sqlite3.Error:
            raise
        except Exception as exc:  # noqa: BLE001 - parked for the retry sweep, never lost
            self._err(f"route {m.get('id')}", exc)
            self._set_letters(ids, "retry", type(exc).__name__)

    def _pending_release_ids(self) -> set[str]:
        return {r[0] for r in self.db.q("SELECT j.key FROM handoff_releases h,json_each(h.bindings) j")}

    def _opening_outbox_pending(self, thread: str, target: str) -> bool:
        if not thread or not target or not hasattr(self.client, "outbox_rows"):
            return False
        rows = self.db.q("SELECT claim_id FROM spawns WHERE thread=? AND session_id=? AND spawn_kind='worker' "
                         "AND state IN ('spawned','opened') AND claim_id IS NOT NULL", (thread, target))
        if not rows:
            return False
        subs = {f"spawn-claim/{r['claim_id']}/opened" for r in rows}
        try:
            outbox = self.client.outbox_rows()
        except Exception:
            return False
        return isinstance(outbox, list) and any(isinstance(x, dict) and x.get("sub") in subs for x in outbox)

    def _retry_letters(self, *, include_pending_open: bool = True) -> None:
        blocked = self._pending_release_ids()
        now = time.time()
        for r in self.db.q("SELECT id, reason, data, updated_at FROM letters WHERE state='retry' "
                           "AND (updated_at<? OR reason='worker_not_open_pending')",
                           (now - self.retry_after,)):
            if r["id"] in blocked:
                continue
            doc = _jl(r["data"], {})
            if r["reason"] == "worker_not_open_pending":
                if not include_pending_open:
                    continue
                live = self._thread_session(doc.get("thread"))
                if live:
                    entry = self._registry().get(live) or {}
                    target = entry.get("mail_sid", live)
                    if (self._opening_outbox_pending(doc.get("thread") or "", target)
                            and now - float(r["updated_at"] or 0) < self.claim_retry):
                        continue
            with self.db.tx() as c:
                if not c.execute("UPDATE letters SET state='new', reason=NULL, updated_at=? WHERE id=? AND state='retry'",
                                 (now, r["id"])).rowcount:
                    continue
            self._route_safe(doc, [r["id"]], None)

    def _destination(self, m):
        to = str(m.get("to") or "")
        if to == f"host:{self.host}":
            kind, sid = "gone", None
        else:
            kind, sid = self._target(to)
        if kind in ("chat", "cli") and not self._checker(sid):
            return kind, sid
        if kind in ("human", "pipeline", "remote"):
            return "inbox", None
        if str(m.get("id")).startswith(SYS_PREFIX) or m.get("sender_spawn_kind") == "checker":
            return "inbox", None
        if m.get("reopen"):
            return "worker", None
        live = self._thread_session(m.get("thread"))
        if live:
            return "worker", live
        if m.get("kind") in SPAWN_CHECKER and not self._new_boss(m):
            return "checker", None
        return "worker", None

    def _route(self, m: dict, ids: list[str], digest: Optional[list[dict]]) -> None:
        if self._is_purged(m.get("thread")):
            return self._set_letters(ids, "purged", "thread_purged")
        kind, sid = self._destination(m)
        if sid:
            return self._deliver(sid, m, ids, digest)
        if kind == "inbox":
            return self._set_letters(ids, "inbox")
        self._spawn_or_inbox(m, ids, digest)

    @staticmethod
    def _new_boss(m: dict) -> bool:
        """A PO-tagged actionable letter redirected to `host:<me>` because no live recipient was left.
        It opens an ordinary worker (the PO re-checks every limit)."""
        return (str(m.get("to") or "").startswith("host:") and m.get("kind") in NEW_BOSS_KINDS
                and bool((m.get("refs") or {}).get("new_boss")))

    def _spawn_or_inbox(self, m: dict, ids: list[str], digest: Optional[list[dict]]) -> None:
        if str(m.get("id") or "").startswith(SYS_PREFIX):
            return self._set_letters(ids, "inbox")  # a watcher's automatic reply never spawns
        if m.get("kind") in SPAWN_WORKER:
            return self._spawn(m, "worker", ids, digest)
        if self._new_boss(m):  # before the checker rule: a question/blocked here opens a worker, never a checker
            if not self.accept_requests:
                return self._set_letters(ids, "inbox", "requests_disabled")  # a reply stays readable, not refused
            return self._spawn(m, "worker", ids, digest)
        if m.get("kind") in SPAWN_CHECKER and m.get("sender_spawn_kind") != "checker":
            return self._spawn(m, "checker", ids, digest)
        self._set_letters(ids, "inbox")  # started/progress/answer/note (and checker letters) never spawn

    def _revs(self, ids: list[str]) -> dict[str, int]:
        """{letter id: revision} as the ledger last saw it (the revision a delivery of these ids carries)."""
        if not ids:
            return {}
        rows = self.db.q(f"SELECT id, COALESCE(json_extract(data,'$.body_rev'),revision) revision FROM letters WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))
        return {r["id"]: int(r["revision"] or 1) for r in rows}

    def _deliver(self, sid: str, m: dict, ids: list[str], digest: Optional[list[dict]]) -> None:
        if self._message_purged(m):
            return self._set_letters(ids, "purged", "thread_purged")
        if digest and all(d.get("kind") in PEER_KINDS for d in digest):
            # a catch-up of peer events only is no reason to wake anyone: each waits in its own peer slot
            for d in digest:
                self._deliver(sid, d, [d["id"]], None)
            return
        if digest:
            text, shown = self._digest(m["thread"], digest, sid, include_footer=False, authority=False)
            revs = self._shown_revs(shown)
            if revs:
                self._add_item(sid, f"digest:{m['thread']}:{_h(*revs.items())}", "digest", text, list(revs), None, revs=revs)
        elif m.get("kind") in COALESCED_KINDS:  # independent latest-status and latest-peer slots
            view = self._status_view(m, sid)
            item_kind = self._status_kind(view[2])
            self._add_item(sid, f"{item_kind}:{m.get('thread')}:{m.get('from')}", item_kind,
                           view[0], ids, str(m.get("from")), replace=True, revs={m["id"]: view[1]})
        else:
            self._add_item(sid, "letter:" + m["id"], "letter", self._letter_block(m), ids, None,
                           revs=self._shown_revs([m]))
        self._set_letters(ids, "pending", target=sid)

    def _add_item(self, target: str, key: str, kind: str, text: str, letter_ids: list[str],
                  peer: Optional[str], replace: bool = False, revs: Optional[dict] = None,
                  once: Optional[str] = None, tx: Optional[sqlite3.Connection] = None) -> None:
        now = time.time()
        if not key.startswith("watchdog:") and kind in WAKE_KINDS:
            self._watchdog_epoch[target] = self._watchdog_epoch.get(target, 0) + 1
            self._watchdog_count[target] = 0
        revs = {**self._revs(letter_ids), **(revs or {})}
        with (nullcontext(tx) if tx is not None else self.db.tx()) as c:
            if once and not c.execute("INSERT OR IGNORE INTO once(key, at) VALUES (?,?)", (once, now)).rowcount:
                return
            if replace:
                old = c.execute("SELECT * FROM items WHERE target=? AND key=? AND "
                                "state='pending'", (target, key)).fetchone()
                if old is not None:
                    for lid, rev in self._pairs(old):
                        if revs.get(lid) != rev:
                            self._reclaim_cache(c, target)
                            if not self._reconcile([(lid, rev)], tx=c):
                                continue
                            c.execute("UPDATE letters SET state='superseded', updated_at=? WHERE id=? AND state='pending' "
                                      "AND COALESCE(json_extract(data,'$.body_rev'),revision)=?", (now, lid, rev))
                    c.execute("UPDATE items SET kind=?, text=?, letter_ids=?, revs=?, hold=0, updated_at=? WHERE n=?",
                              (kind, text, _j(letter_ids), _j(revs), now, old["n"]))
                    return
            elif c.execute("SELECT 1 FROM items WHERE target=? AND key=? AND state IN ('pending','claimed')",
                           (target, key)).fetchone():
                return
            c.execute("INSERT INTO items(target, key, kind, peer, text, letter_ids, revs, state, created_at, updated_at) "
                      "VALUES (?,?,?,?,?,?,?,'pending',?,?)", (target, key, kind, peer, text, _j(letter_ids),
                                                              _j(revs), now, now))

    def _receipt(self, letter_id: str, state: str, reason: Optional[str] = None,
                 revision: Optional[int] = None) -> None:
        with self.db.tx() as c:
            r = c.execute("SELECT data FROM letters WHERE id=? AND state NOT IN ('purged','withdrawn')", (letter_id,)).fetchone()
            if not r:
                return
            binding = self._binding(_jl(r["data"], {}))
            if revision is not None and binding["body_rev"] != revision:
                return
            self._queue_receipt(c, letter_id, binding, state, reason)
        self._drain_chat_receipts()

    def _receipts(self, ids: list[str], state: str, revs: Optional[dict] = None,
                  reason: Optional[str] = None) -> None:
        for i in ids:
            self._receipt(i, state, reason, revision=(revs or {}).get(i))

    def _observed(self, ids: list[str], sid: Optional[str] = None) -> dict[str, int]:
        """Resolve a legacy read only when one delivered revision could have been observed."""
        out: dict[str, int] = {}
        for i in ids:
            q = "SELECT MIN(revision) r FROM deliveries WHERE letter_id=? AND via='cli' AND state='sent'"
            r = self.db.one(q + (" AND target=?" if sid else "") + " HAVING COUNT(*)=1", (i, sid) if sid else (i,))
            if r is not None and r["r"]:
                out[i] = int(r["r"])
        return out

    def _reply_failed(self, m: dict, text: str, reason: str) -> None:
        """Automatic watcher reply (id prefix `sys-`): informs the sender, never causes a spawn anywhere."""
        if not self.client.mail_ready():
            return
        self.client.enqueue("messages", self.client.session_message({
            "id": f"{SYS_PREFIX}{reason}-{m['id']}"[:128], "from": f"{self.host}/watcher", "to": m.get("from"),
            "kind": "failed", "thread": m.get("thread"), "subject": f"{reason}: {m.get('subject') or ''}"[:120],
            "text": text}))

    # ------------------------------------------------------------------ catch-up
    def _on_catchup(self, body: dict) -> None:
        """One digest per compatible recipient, in the PO's order (oldest open request first); letters this ledger already
        knows are skipped, so a reconnect never re-delivers and never wakes a session twice for one thread."""
        self._purge_notices(body)
        self._flush_releases()
        self._restore_deferred()
        for entry in body.get("threads") or []:
            msgs = [m for m in entry.get("messages") or [] if isinstance(m, dict) and m.get("to_host") == self.host
                    and ID_RE.match(str(m.get("id") or "")) and not self._message_purged(m)]
            fresh = sorted((m for m in msgs if self._record_letter(m, state="digest")),
                           key=lambda m: (m.get("created_at") or 0))
            self._route_groups(fresh)
            split_docs = []
            with self.db.tx() as c:
                for row in c.execute("SELECT id, data FROM letters WHERE state='retry' "
                                     "AND reason='reopen_scope_changed' AND updated_at=0 "
                                     "ORDER BY created_at, rowid").fetchall():
                    if c.execute("UPDATE letters SET state='digest', reason=NULL, updated_at=? WHERE id=? "
                                 "AND state='retry' AND reason='reopen_scope_changed' AND updated_at=0",
                                 (time.time(), row["id"])).rowcount:
                        split_docs.append(_jl(row["data"], {}))
            if split_docs:
                self._route_groups(split_docs)
            self._apply_continue((entry.get("thread") or {}).get("continue") or {})
        for grant in body.get("active_grants", []):
            self._apply_continue(grant)

    def _route_groups(self, fresh):
        groups = {}
        for m in fresh:
            try:
                route = self._destination(m)
            except (OSError, ValueError) as exc:
                self._set_letters([m["id"]], "retry", type(exc).__name__)
                continue
            key = (m["thread"], m.get("to"), route, m.get("from") if route[0] == "checker" else None,
                   m["id"] if m.get("reopen") else None)
            groups.setdefault(key, []).append(m)
        for group in groups.values():
            primary = next((m for m in group if m.get("kind") == "request" or self._new_boss(m)), group[-1])
            self._route_safe(primary, [m["id"] for m in group], group if len(group) > 1 else None)

    # ------------------------------------------------------------------ spawns (local claim, PO claim, then open)
    def _project_dir(self, name: Any) -> Optional[Path]:
        return self.client.project_dir(name)

    def _work_dir(self, project: Path) -> Path:
        return self.client.project_work_dir(project)

    def _bound_project(self, r, m) -> Optional[Path]:
        project = self._project_dir(m.get("project"))
        binding = _jl(r["project_binding"], None)
        if project and binding and self.client.project_binding(project) == binding:
            return project
        return None

    def _launch_binding(self, r):
        binding = _jl(r["project_binding"], None)
        if isinstance(binding, list) and len(binding) == 2:
            host_dir = str(Path(os.path.realpath(self.root.parent / "chat" / "no-project")))
            is_no_project = binding[0] == host_dir and binding[1] == host_dir
            mode = "checker" if r["spawn_kind"] == "checker" else ("no_project" if is_no_project else "project")
            return [*binding, mode]

    def _current_binding(self, binding):
        if not isinstance(binding, list) or len(binding) != 3 or not all(isinstance(x, str) for x in binding):
            return False
        if binding[2] == "no_project":
            host_dir = Path(os.path.realpath(self.root.parent / "chat" / "no-project"))
            return binding[0] == str(host_dir) and binding[1] == str(host_dir)
        project = self._project_dir(Path(binding[0]).name)
        return bool(project and self.client.project_binding(project) == binding[:2])

    def _refuse(self, ids: list[str], reason: str) -> None:
        self._set_letters(ids, "refused", reason)
        for i in ids:
            self._receipt(i, "refused", reason)

    def _spawn(self, m: dict, spawn_kind: str, ids: list[str], digest: Optional[list[dict]]) -> None:
        if self._message_purged(m):
            return self._set_letters(ids, "purged", "thread_purged")
        if self._pending_release_ids().intersection(ids):
            with self.db.tx() as c:
                c.executemany("UPDATE letters SET state='retry', reason='handoff_release_pending', updated_at=0 "
                              "WHERE id=? AND state NOT IN ('purged','withdrawn')", [(i,) for i in ids])
            return
        if not self.client.mail_ready():
            return self._set_letters(ids, "retry", "authenticated_mail_disabled")
        if spawn_kind == "worker" and not self.accept_requests:
            return self._refuse(ids, "requests_disabled")
        project = self._project_dir(m.get("project"))
        if project is None:
            if not self.client.current_project_roots():
                return self._set_letters(ids, "retry", "project_binding_changed")
            self._refuse(ids, "project_unknown")
            if m.get("kind") == "request" or self._new_boss(m):
                self._reply_failed(m, f"unknown project {m.get('project')!r} on host {self.host}: no such directory "
                                      "directly under its projects root; nothing was opened.", "project_unknown")
            return
        binding = self.client.project_binding(project)
        if not binding:
            return self._set_letters(ids, "retry", "project_binding_changed")
        now = time.time()
        with self.db.tx() as c:
            bindings = _j(self._bindings(ids))
            c.execute("DELETE FROM spawns WHERE letter_id=? AND state IN ('other','denied','deferred') "
                      "AND (reason='recipient_changed' OR bindings IS NOT ?)", (m["id"], bindings))
            if not c.execute("INSERT OR IGNORE INTO spawns(letter_id,thread,spawn_kind,session_id,claim_rid,state,"
                             "letter_ids,digest,owner,lease,created_at,updated_at,bindings,project_binding) "
                             "VALUES (?,?,?,?,?,'claiming',?,?,?,?,?,?,?,?)",
                             (m["id"], m.get("thread"), spawn_kind, str(uuid.uuid4()), uuid.uuid4().hex, _j(ids),
                              _j(digest) if digest else None, self.owner, now + self.lease_s, now, now,
                              bindings, _j(binding))).rowcount:
                c.executemany("UPDATE letters SET state='unconfirmed',reason='handover_outcome_unknown' "
                              "WHERE id=? AND state IN ('new','digest')", [(i,) for i in ids])
                return
            for i in ids:
                c.execute("UPDATE letters SET state='spawning', updated_at=? WHERE id=?", (now, i))

    def _advance_spawns(self) -> None:
        unresolved = self.db.q("SELECT * FROM spawns WHERE claim_id IS NOT NULL AND state IN ('unconfirmed','not_started')")
        if unresolved:
            registry = self._registry()
        for row in unresolved:
            sid = row["session_id"]
            registered = self._aliases.get(sid, sid)
            if registered in registry:
                entry = registry[registered]
                if entry.get("claim_id") != row["claim_id"] or entry.get("mail_sid", registered) != sid:
                    continue
                self._spawn_update(row["letter_id"], state="spawned", owner=self.owner, retry_at=None)
            elif row["state"] == "not_started":
                self._report_non_open(row)
        now = time.time()
        for r in self.db.q("SELECT * FROM spawns WHERE (state IN ('claiming','granted','spawned') OR "
                           "(state='opened' AND fallback_error IS NOT NULL AND model_try=0)) AND "
                           "(owner=? OR lease<?) AND COALESCE(retry_at,0)<=? ORDER BY created_at",
                           (self.owner, now, now)):
            with self.db.tx() as c:  # renew our lease, or take over an expired one atomically
                if not c.execute("UPDATE spawns SET owner=?, lease=? WHERE letter_id=? AND (owner=? OR lease<?)",
                                 (self.owner, time.time() + self.lease_s, r["letter_id"], self.owner,
                                  time.time())).rowcount:
                    continue
            try:
                self._step_spawn(r["letter_id"])
            except sqlite3.Error:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad spawn must not stop the others
                self._err(f"spawn {r['letter_id']}", exc)

    def _report_non_open(self, row):
        self.client.enqueue(f"spawn-claim/{row['claim_id']}/failed", {"reason": "spawn_failed",
                                                                     "session_address": f"{self.host}/{row['session_id']}"})
        self._refuse(_jl(row["letter_ids"], []), "spawn_failed")
        self._spawn_update(row["letter_id"], state="failed")

    def _spawn_update(self, letter_id: str, **cols: Any) -> None:
        sets = ", ".join(f"{k}=?" for k in cols)
        with self.db.tx() as c:
            c.execute(f"UPDATE spawns SET {sets}, updated_at=? WHERE letter_id=?", (*cols.values(), time.time(),
                                                                                   letter_id))

    def _claim_body(self, r: sqlite3.Row, message=None) -> dict:
        # session_address reserves the pre-generated session at the PO, so letters it sends before `opened` is
        # reported already carry its hop / spawn kind (no hop-0 window)
        bindings = _jl(r["bindings"], {})
        local = {"name": message.get("project"), "binding": _jl(r["project_binding"], None)} if message else None
        return {**({"_local_project": local} if local else {}), "thread": r["thread"], "letter_id": r["letter_id"], "spawn_kind": r["spawn_kind"],
                "bindings": bindings, **bindings[r["letter_id"]],
                "client_id": r["claim_rid"], "session_address": f"{self.host}/{r['session_id']}"}

    def _invalidate_spawn(self, r):
        if r["claim_id"]:
            self.client.enqueue(f"spawn-claim/{r['claim_id']}/failed", {"reason": "recipient_changed",
                                                                         "session_address": f"{self.host}/{r['session_id']}"})
        with self.db.tx() as c:
            self._split_spawn(c, r)

    def _recover_claim(self, r, ids):
        lid = r["letter_id"]
        code, body = self.client.request("POST", "spawn-claim", {**self._claim_body(r), "reconcile": True})
        if not code or code >= 500:
            return self._spawn_update(lid, retry_at=time.time() + self.claim_retry)
        state = body.get("claim_state")
        if code == 200 and body.get("session") == f"{self.host}/{r['session_id']}":
            if state in ("opened", "ended"):
                self._spawn_update(lid, state="opened", claim_id=body["claim_id"], hop=body["hop"])
                return self._unconfirmed(ids, "handover_outcome_unknown", self._revs(ids))
            if state == "pending" and body.get("opening"):
                self._spawn_update(lid, state="unconfirmed", claim_id=body["claim_id"], hop=body["hop"],
                                   reason="handover_outcome_unknown")
                return self._unconfirmed(ids, "handover_outcome_unknown", self._revs(ids))
            if state == "pending":
                self._spawn_update(lid, state="granted", claim_id=body["claim_id"], hop=body["hop"])
                return self._step_spawn(lid)
        if (r["token"] or body.get("opening") or self._chat_sid(r["session_id"]) or
                self.db.one("SELECT 1 FROM deliveries WHERE target=?", (r["session_id"],))):
            self._spawn_update(lid, state="unconfirmed", reason="handover_outcome_unknown")
            return self._unconfirmed(ids, "handover_outcome_unknown", self._revs(ids))
        if body.get("reason") == "no_claim" or state == "released":
            self._spawn_update(lid, sent=0, claim_rid=uuid.uuid4().hex, session_id=str(uuid.uuid4()))
            return self._step_spawn(lid)
        return self._invalidate_spawn(r)

    def _step_spawn(self, letter_id: str) -> None:
        if not self.client.mail_ready():
            return self._spawn_update(letter_id, reason="authenticated_mail_disabled", retry_at=time.time() + self.claim_retry)
        r = self.db.one("SELECT * FROM spawns WHERE letter_id=?", (letter_id,))
        lr = self.db.one("SELECT data FROM letters WHERE id=?", (letter_id,))
        if r is None or lr is None:
            return
        if self._is_purged(r["thread"]):  # a purge that raced this pass: never claim, open or report it
            if r["state"] in PURGE_OPEN_SPAWNS:
                self._spawn_update(letter_id, state="purged", reason="thread_purged", owner=None)
            return
        if r["state"] == "opened" and r["fallback_error"] is not None:
            sid = self._chat_sid(r["session_id"])
            if not sid or self._chat_stopped(sid):
                return self._spawn_update(letter_id, fallback_error=None, reason="fallback_cancelled")
            self._spawn_update(letter_id, retry_at=time.time() + self.claim_retry)
            if not self._chat_busy(sid) and not self._model_fallback(sid, r["token"], r["fallback_error"]):
                self._spawn_update(letter_id, fallback_error=None, reason="fallback_unavailable")
            return
        try:
            self._advance_claim(r, _jl(lr["data"], {}))
        finally:
            if r["state"] == "claiming" and not self.db.one(
                    "SELECT 1 FROM spawns WHERE claim_rid=? AND state='claiming'", (r["claim_rid"],)):
                self.client.ack_claim(r["claim_rid"])

    def _advance_claim(self, r, m):
        letter_id = r["letter_id"]
        ids = _jl(r["letter_ids"], [letter_id])
        digest = _jl(r["digest"], None)
        if r["state"] in ("claiming", "granted") and not r["token"]:
            self._invalidate_registry()
            docs = self._letter_docs(ids)
            if ({x["id"]: self._binding(x) for x in docs} != _jl(r["bindings"], {}) or len(docs) != len(ids)
                    or any(self._message_purged(x) or x.get("to") != m.get("to") for x in docs)):
                return self._invalidate_spawn(r)
            kind, live = self._destination(m)
            if live or kind != r["spawn_kind"]:
                if r["sent"] and not r["claim_id"]:
                    result = self.client.result(r["claim_rid"])
                    if not result:
                        if self.client.pending(r["claim_rid"]):
                            return
                        return self._recover_claim(r, ids)
                    if result[0] == 200 and result[1].get("granted"):
                        self._spawn_update(letter_id, state="granted", claim_id=result[1]["claim_id"])
                        return self._step_spawn(letter_id)
                self._invalidate_spawn(r)
                return self._route_groups(docs)
            if digest:
                digest = docs
        if r["state"] == "claiming":
            res = self.client.result(r["claim_rid"])  # the answer to OUR outbox row, nothing else
            if res is None:
                if r["sent"]:
                    if self.client.pending(r["claim_rid"]):
                        return
                    return self._recover_claim(r, ids)
                if not self._spawn_models_now():
                    return self._spawn_update(letter_id, reason="no_model", retry_at=time.time() + self.claim_retry)
                if not self._bound_project(r, m):
                    return self._spawn_update(letter_id, reason="project_binding_changed", retry_at=time.time() + self.claim_retry)
                self.client.enqueue("spawn-claim", self._claim_body(r, m))
                self._spawn_update(letter_id, sent=1, reason=None, retry_at=None)
                return
            code, body = res
            if code == 200 and body.get("granted"):
                self._spawn_update(letter_id, state="granted", claim_id=body["claim_id"], hop=body.get("hop"))
                return self._step_spawn(letter_id)
            reason = str(body.get("reason") or body.get("error") or f"http_{code}")
            if code == 409 and reason == "purged":  # the PO's replay barrier: terminal, the poll note may lag
                return self._on_purged(r["thread"])
            if reason == "project_binding_changed":
                return self._spawn_update(letter_id, sent=0, claim_rid=uuid.uuid4().hex, reason=reason,
                                          retry_at=time.time() + self.claim_retry)
            if reason == "handoff_reserved":
                self._spawn_update(letter_id, state="unconfirmed", reason=reason)
                return self._unconfirmed(ids, "handover_outcome_unknown", self._revs(ids))
            if reason in ("stale_route", "not_recipient"):
                return self._invalidate_spawn(r)
            if code == 409 and reason == "review_changed" and len(ids) > 1 and not r["claim_id"] and not r["token"]:
                reopen_ids = body.get("reopen_ids")
                if isinstance(reopen_ids, list) and reopen_ids and set(reopen_ids) <= set(ids):
                    with self.db.tx() as c:
                        for rid in reopen_ids:
                            lrow = c.execute("SELECT data FROM letters WHERE id=?", (rid,)).fetchone()
                            if lrow:
                                doc = _jl(lrow["data"], {})
                                doc["reopen"] = True
                                c.execute("UPDATE letters SET data=?, updated_at=? WHERE id=?", (_j(doc), time.time(), rid))
                        self._split_spawn(c, r)
                    docs = self._letter_docs(ids)
                    with self.db.tx() as c:
                        c.executemany("UPDATE letters SET state='new', updated_at=? WHERE id=? AND state='retry'",
                                      [(time.time(), mid) for mid in ids])
                    return self._route_groups(docs)
            other = body.get("session")
            if code == 409 and reason in ("active_exists", "already_spawned"):
                own = f"{self.host}/{r['session_id']}"
                if other == own and body.get("claim_id"):
                    return self._recover_claim(r, ids)
                self._invalidate_registry()
                _, live = self._destination(m)
                if live:
                    self._spawn_update(letter_id, state="other", reason=reason)
                    return self._route_groups(self._letter_docs(ids))
                if (not m.get("reopen") and body.get("spawn_kind", "worker") == "worker"
                        and body.get("claim_state") == "opened"
                        and isinstance(other, str) and other.split("/", 1)[0] == self.host and self._alive(_short(other))
                        and not self._checker(self._chat_sid(_short(other)) or _short(other))):
                    self._spawn_update(letter_id, state="other", reason=reason, claim_id=body.get("claim_id"))
                    return self._deliver(self._chat_sid(_short(other)) or _short(other), m, ids, digest)
                if reason == "active_exists" or body.get("claim_state") == "pending":
                    # another claimant's claim is still pending (or its session is not live yet): never our
                    # success, never parked in the inbox. Claim again later: once it opens we deliver to it, if it
                    # expires the PO releases it after claim_ttl and our claim can be granted.
                    self._spawn_update(letter_id, claim_rid=uuid.uuid4().hex, sent=0, reason=reason,
                                       retry_at=time.time() + self.claim_retry)
                    return
                self._spawn_update(letter_id, state="other", reason=reason, claim_id=body.get("claim_id"))
                return self._set_letters(ids, "inbox", reason)
            if code == 409 and reason in ("thread_cap", "rate_limit"):
                if body.get("fallback_to"):
                    self._invalidate_spawn(r)
                    return self._set_letters([letter_id], "inbox", reason)
                with self.db.tx() as c:
                    c.execute("UPDATE spawns SET state='deferred',reason=?,denied_generation=? WHERE letter_id=?",
                              (reason, body.get("generation", 0), letter_id))
                    c.executemany("UPDATE letters SET state='deferred',reason=? WHERE id=? AND state='spawning'",
                                  [(reason, mid) for mid in ids])
                    if self._resume_group(c, letter_id):
                        return
                for i in ids:
                    self._receipt(i, "held", reason)
                return
            token = re.sub(r"[^a-z0-9_:-]", "_", reason.lower())[:60] or "refused"
            self._spawn_update(letter_id, state="denied", reason=token)
            if code == 409:
                return self._refuse(ids, token)
            return self._set_letters(ids, "inbox", token)
        if r["state"] == "granted":
            sid = r["session_id"]
            registered = self._chat_sid(sid)
            if registered and self._registry()[registered].get("claim_id") != r["claim_id"]:
                self._spawn_update(letter_id, state="unconfirmed", reason="session_mismatch")
                return self._unconfirmed(ids, "handover_outcome_unknown", self._revs(ids))
            if not registered and r["token"]:
                self._spawn_update(letter_id, state="unconfirmed", reason="handover_outcome_unknown")
                return self._unconfirmed(ids, "handover_outcome_unknown", self._revs(ids))
            if not registered:
                ok, err = self._open_session(r, m, ids, digest)
                if not ok and err == "stale_route":
                    return self._invalidate_spawn(r)
                if not ok and err == "reconcile":
                    return
                if not ok and err in ("no_model", "project_binding_changed"):
                    return self._spawn_update(letter_id, reason=err, retry_at=time.time() + self.claim_retry)
                if not ok and err == "handover_outcome_unknown":
                    # Never release/retry an ambiguous spawn; the human must inspect its registry/process
                    # outcome before sending a new letter. Crash recovery with an existing registry skips open.
                    return self._spawn_update(letter_id, state="unconfirmed", reason=err)
                if not ok:
                    return self._report_non_open(self.db.one("SELECT * FROM spawns WHERE letter_id=?", (letter_id,)))
                self._st["opened_total"] += 1
            else:
                self._reconcile(self._revs(ids).items())
                with self.db.tx() as c:
                    c.executemany("UPDATE letters SET state='unconfirmed',reason='handover_outcome_unknown' "
                                  "WHERE id=? AND state='spawning'", [(mid,) for mid in ids])
            self._spawn_update(letter_id, state="spawned")
            r = self.db.one("SELECT * FROM spawns WHERE letter_id=?", (letter_id,))
        if r["state"] == "spawned":
            addr = f"{self.host}/{r['session_id']}"
            self.client.enqueue(f"spawn-claim/{r['claim_id']}/opened", {"session_address": addr})
            if r["spawn_kind"] == "worker":  # the sender sees the new session at once (a checker sends one letter)
                self.client.enqueue("messages", self.client.session_message({"id": f"opened-{r['claim_id']}", "from": addr, "to": m.get("from"),
                                                 "kind": "progress", "thread": r["thread"],
                                                 "text": f"opened session {addr}"}))
            self._spawn_update(letter_id, state="opened")

    def _pool_config_path(self) -> Path:
        cfg_path = getattr(self.chat, "CONFIG_PATH", None)
        if isinstance(cfg_path, (str, bytes, os.PathLike)):
            return Path(cfg_path)
        return Path(__file__).resolve().parent.parent / "config" / "santawork.json"

    def _read_pool_cfg(self) -> dict:
        try:
            data = json.loads(self._pool_config_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _effective_chat_cli(self, cfg: Optional[dict] = None) -> str:
        """Boss / mail-spawned sessions run ONLY on pi/maki (default maki); worker-only CLIs never boss here."""
        data = cfg if isinstance(cfg, dict) else self._read_pool_cfg()
        policy = data.get("engine_policy") if isinstance(data, dict) else None
        cli = policy.get("default_cli") if isinstance(policy, dict) else None
        if cli not in ("pi", "maki"):
            cli = "maki"
        if self.chat is not None and hasattr(self.chat, "_cli_bin") and not self.chat._cli_bin(cli):
            other = "pi" if cli == "maki" else "maki"
            return other if self.chat._cli_bin(other) else cli
        return cli

    @staticmethod
    def _model_forbidden(model: str, cli: str = "maki") -> bool:
        if cli in ("pi", "maki"):
            return False
        if model.lower().startswith("ccd/"):
            return False
        base = model.rsplit("/", 1)[-1].lower()
        return base.startswith("claude-") or any(rx.search(model) for rx in CLAUDE_CLI_DENIED)

    @staticmethod
    def _model_tiers(model: str) -> tuple[str, str, str]:
        """(exact, without provider prefix, without provider prefix and trailing [..] suffix)."""
        base = model.rsplit("/", 1)[-1]
        return model, base, re.sub(r"\[[^\]]*\]$", "", base)

    @staticmethod
    def _pinned_card_labels(cards: list) -> list[str]:
        """Unique card labels matching server.py `_card_labels` and ModelRouter card labels."""
        used: set[str] = set()
        out: list[str] = []
        for idx, card in enumerate(cards):
            title = str(card.get("title") or "").strip() if isinstance(card, dict) else ""
            if not title and isinstance(card, dict):
                names = card.get("names") if isinstance(card.get("names"), list) else []
                first = names[0] if names else None
                title = str(first.get("name") if isinstance(first, dict) else (first or "")).strip()
            base = title or f"card {idx + 1}"
            label = base
            if label in used:
                n = 2
                while f"{base} ({n})" in used:
                    n += 1
                label = f"{base} ({n})"
            used.add(label)
            out.append(label)
        return out

    def _default_boss_card_models(self, cfg: dict) -> tuple[Optional[str], list[str]]:
        """Read `mode_routes.pinned.default_boss` card models (gateway `a` and custom providers pass, including
        prov != 'a'; worker-only native CLIs are skipped: Swarm pool workers, never a Boss `--model`).
        Returns (None, []) when `default_boss` is unset; (card_label, models) when configured."""
        routes = cfg.get("mode_routes") if isinstance(cfg, dict) else None
        pinned = routes.get("pinned") if isinstance(routes, dict) else None
        if not isinstance(pinned, dict):
            return None, []
        boss = pinned.get("default_boss")
        if not isinstance(boss, str) or not boss.strip():
            return None, []
        boss = boss.strip()
        raw_cards = pinned.get("cards")
        cards: list[dict] = []
        if isinstance(raw_cards, list):
            cards = [c for c in raw_cards if isinstance(c, dict)]
        elif isinstance(pinned.get("jobs"), dict):
            cards = [{"title": str(j), "names": [{"name": str(j)}],
                      "models": m if isinstance(m, list) else []} for j, m in pinned["jobs"].items()]
        labels = self._pinned_card_labels(cards)
        card = next((c for c, lbl in zip(cards, labels) if lbl == boss), None)
        if card is None:
            return boss, []
        models: list[str] = []
        for entry in card.get("models") if isinstance(card.get("models"), list) else []:
            if not isinstance(entry, dict):
                continue
            prov = str(entry.get("provider") or "a").strip()
            if prov in ("agy", "muse", "claude", "codex"):  # provider_gateway.NATIVE_PROVIDERS: Swarm pool only
                continue
            mid = str(entry.get("model") or "").strip()
            if not mid:
                continue
            # Preserve non-'a' provider prefix when not already prefixed so prov != 'a' entries pass cleanly.
            cand = mid if (prov == "a" or "/" in mid) else f"{prov}/{mid}"
            if cand not in models:
                models.append(cand)
        return boss, models

    def _active_cooldowns(self, now: Optional[float] = None) -> set[str]:
        """Active `provider/model` keys in ~/.santawork/model-cooldowns.json (shared with ModelRouter)."""
        ts = time.time() if now is None else now
        try:
            data = json.loads((Path(os.environ.get("SANTAWORK_HOME") or (self.home / ".santawork")) / "model-cooldowns.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, dict):
            return set()
        active: set[str] = set()
        for key, entry in models.items():
            if not isinstance(entry, dict):
                continue
            try:
                until = float(entry["until"])
            except (KeyError, TypeError, ValueError):
                continue
            if until > ts:
                active.add(str(key))
        return active

    @staticmethod
    def _pinned_failure_ttl_ms(cfg: Optional[dict] = None) -> float:
        policy = cfg.get("engine_policy") if isinstance(cfg, dict) else None
        mins = policy.get("pinned_failure_avoid_minutes") if isinstance(policy, dict) else None
        if isinstance(mins, (int, float)) and not isinstance(mins, bool) and mins > 0:
            return float(mins) * 60_000.0
        return float(PINNED_RECENT_FAILURE_TTL_MS)

    def _pinned_failure_path(self) -> Path:
        return Path(os.environ.get("SANTAWORK_HOME") or (self.home / ".santawork")) / "pinned-recent-failures.json"

    def _recent_pinned_failures(self, cfg: Optional[dict] = None, now_ms: Optional[float] = None) -> dict[str, float]:
        """Active recent failures in ~/.santawork/pinned-recent-failures.json (shared with ModelRouter)."""
        now = (time.time() * 1000.0) if now_ms is None else float(now_ms)
        ttl = self._pinned_failure_ttl_ms(cfg)
        try:
            raw = json.loads(self._pinned_failure_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict) or raw.get("v") != 1 or not isinstance(raw.get("models"), dict):
            return {}
        out: dict[str, float] = {}
        for k, v in raw["models"].items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and (now - float(v)) < ttl:
                out[str(k)] = float(v)
        return out

    def _write_pinned_failures(self, models: dict[str, float], ttl_ms: float, now_ms: float) -> None:
        active = {k: v for k, v in models.items() if (now_ms - v) < ttl_ms}
        path = self._pinned_failure_path()
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps({"v": 1, "models": active}), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _record_pinned_failure(self, model_id: str, now_ms: Optional[float] = None) -> None:
        if not model_id:
            return
        cfg = self._read_pool_cfg()
        now = (time.time() * 1000.0) if now_ms is None else float(now_ms)
        models = self._recent_pinned_failures(cfg, now)
        key = model_id if model_id.startswith("a/") else f"a/{model_id}"
        models[key] = now
        self._write_pinned_failures(models, self._pinned_failure_ttl_ms(cfg), now)

    def _clear_pinned_failure(self, model_id: str, now_ms: Optional[float] = None) -> None:
        if not model_id:
            return
        cfg = self._read_pool_cfg()
        now = (time.time() * 1000.0) if now_ms is None else float(now_ms)
        models = self._recent_pinned_failures(cfg, now)
        key = model_id if model_id.startswith("a/") else f"a/{model_id}"
        if key not in models:
            return
        del models[key]
        self._write_pinned_failures(models, self._pinned_failure_ttl_ms(cfg), now)

    def _pick_pinned_order(self, candidates: list[tuple[str, str]], recent: dict[str, float]) -> list[str]:
        """Same selection algorithm as ModelRouter.pickPinnedCandidate: uniform random draw preferring models
        without recent failures; when all failed recently, avoid the latest failure(s) if possible."""
        if len(candidates) <= 1:
            return [m for m, _ in candidates]
        remaining = list(candidates)
        ordered: list[str] = []

        def fail_ts(pair: tuple[str, str]) -> Optional[float]:
            live_id, raw_id = pair
            ts_list = [recent.get(k) for k in (f"a/{live_id}", live_id, f"a/{raw_id}", raw_id) if recent.get(k) is not None]
            return max(ts_list) if ts_list else None

        while remaining:
            if len(remaining) == 1:
                ordered.append(remaining.pop(0)[0])
                break
            fresh = [p for p in remaining if fail_ts(p) is None]
            pool = fresh
            if not pool:
                max_ts = max(fail_ts(p) or float("-inf") for p in remaining)
                without_latest = [p for p in remaining if (fail_ts(p) or float("-inf")) < max_ts]
                pool = without_latest or remaining
            idx = min(len(pool) - 1, int(max(0.0, self._rng()) * len(pool)))
            chosen = pool[idx]
            ordered.append(chosen[0])
            remaining.remove(chosen)
        return ordered

    def _live_models(self, refresh: bool = False, cli: Optional[str] = None) -> list[str]:
        """The chat catalogue's ids right now (empty when unreadable), excluding models forbidden by active CLI."""
        if self.chat is None or not hasattr(self.chat, "handle_get_models"):
            return []
        active_cli = cli if cli is not None else self._effective_chat_cli()
        try:
            _, res = self.chat.handle_get_models({"refresh": ["1"]} if refresh else {})
        except Exception as exc:  # noqa: BLE001 - an unreadable catalogue means "no live model", flagged in status
            self._err("models", exc)
            self._st["models_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
            return []
        self._st["models_error"] = res.get("error")
        return [i for i in (x.get("id") for x in res.get("models") or [] if isinstance(x, dict))
                if isinstance(i, str) and i and not self._model_forbidden(i, active_cli)]

    def _resolve_models_with_raw(self, wanted: tuple[str, ...], live: list[str],
                                 cli: str = "maki") -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for want in wanted:
            if self._model_forbidden(want, cli):
                continue  # never on Claude CLI, even when configured
            w_tiers = self._model_tiers(want)
            explicit_ccd = want.lower().startswith("ccd/")
            candidates = [i for i in live if not i.lower().startswith("ccd/") or explicit_ccd]
            hit = None
            for tier in range(3):  # exact, then basename (provider stripped), then basename without the [..] suffix
                hit = next((i for i in candidates if self._model_tiers(i)[tier] == w_tiers[tier]), None)
                if hit:
                    break
            if hit and hit not in seen:
                seen.add(hit)
                out.append((hit, want))
        return out

    def _resolve_models(self, wanted: tuple[str, ...], live: list[str], cli: str = "maki") -> list[str]:
        return [hit for hit, _ in self._resolve_models_with_raw(wanted, live, cli=cli)]

    def _spawn_models_now(self, refresh: bool = False) -> list[str]:
        """Exact catalogue ids to spawn with. When `mode_routes.pinned.default_boss` is configured in
        config/santawork.json, resolves that pinned card's gateway models against the live chat catalogue
        and selects using the pinned-card algorithm (cooldown exclusion + recent-failure avoidance + uniform
        random draw). Otherwise falls back to `client.json` `spawn_models` / `DEFAULT_SPAWN_MODELS`."""
        cfg = self._read_pool_cfg()
        cli = self._effective_chat_cli(cfg)
        live = self._live_models(refresh, cli=cli)
        boss_card, card_models = self._default_boss_card_models(cfg)
        if boss_card is not None:
            self._st["default_boss_card"] = boss_card
            pairs = self._resolve_models_with_raw(tuple(card_models), live, cli=cli)
            if pairs:
                benched = self._active_cooldowns()
                unbenched = [
                    p for p in pairs
                    if not ({f"a/{p[0]}", p[0], f"a/{p[1]}", p[1]} & benched)
                ]
                eligible = unbenched if unbenched else pairs
                recent = self._recent_pinned_failures(cfg)
                out = self._pick_pinned_order(eligible, recent)
            else:
                out = []
            self._st["spawn_models_resolved"] = bool(out)
            if not out:
                log.warning("agent bus watcher: default_boss pinned card %r has no live eligible chat model", boss_card)
            return out
        self._st["default_boss_card"] = None
        # Even when default_boss is unset, prefer pinned default_job / first pinned card before legacy fallbacks.
        pinned = (cfg.get("mode_routes") or {}).get("pinned") if isinstance(cfg, dict) else None
        if isinstance(pinned, dict) and isinstance(pinned.get("cards"), list) and pinned["cards"]:
            fallback_models: list[str] = []
            for card in pinned["cards"]:
                if not isinstance(card, dict):
                    continue
                for entry in card.get("models") if isinstance(card.get("models"), list) else []:
                    if not isinstance(entry, dict):
                        continue
                    prov = str(entry.get("provider") or "a").strip()
                    if prov in ("agy", "muse", "claude", "codex"):  # provider_gateway.NATIVE_PROVIDERS: Swarm pool only
                        continue
                    mid = str(entry.get("model") or "").strip()
                    if not mid:
                        continue
                    cand = mid if (prov == "a" or "/" in mid) else f"{prov}/{mid}"
                    if cand not in fallback_models:
                        fallback_models.append(cand)
            pairs = self._resolve_models_with_raw(tuple(fallback_models), live, cli=cli)
            if pairs:
                out = self._pick_pinned_order(pairs, self._recent_pinned_failures(cfg))
                self._st["spawn_models_resolved"] = True
                return out
        out = self._resolve_models(self.spawn_models, live, cli=cli)
        if not out and self.spawn_models != DEFAULT_SPAWN_MODELS:
            out = self._resolve_models(DEFAULT_SPAWN_MODELS, live, cli=cli)
        self._st["spawn_models_resolved"] = bool(out)
        if not out:
            log.warning("agent bus watcher: chat catalogue lists none of %s / %s: no spawn model",
                        self.spawn_models, DEFAULT_SPAWN_MODELS)
        return out

    @staticmethod
    def _history(msgs: list[dict], exclude=()) -> list[dict]:
        seen = {(x["id"], x.get("body_rev") or x.get("revision") or 1) for x in exclude}
        unique = []
        for x in msgs:
            key = (x["id"], x.get("body_rev") or x.get("revision") or 1)
            if key not in seen:
                seen.add(key)
                unique.append(x)
        return unique

    def _new_boss_context(self, m: dict, thread: str, shown: Optional[list[dict]] = None) -> str:
        """Thread context for a new boss, shaped like the PO's reopen digest: the original request and the last
        three authored letters before this one. An unreadable thread degrades to a note, never blocks the spawn."""
        gone = (m.get("refs") or {}).get("redirected_from") or "?"
        head = _MAIL["takeoverHeader"].format(kind=m.get("kind"), thread=thread, gone=gone, host=self.host, sender=m.get("from"))
        code, view = self.client.read_full("thread", {"thread": thread}, timeout=5.0)
        msgs = [x for x in (view.get("messages") or [] if code == 200 else [])
                if isinstance(x, dict) and x.get("kind") not in PEER_KINDS
                and (x.get("to_host") != self.host or x.get("to") in (m.get("to"), gone))]
        if not msgs:
            return head + "\n" + _MAIL["historyUnavailable"].format(thread=thread)
        original = next((x for x in msgs if x.get("kind") == "request"), None)
        history = self._history(msgs, shown or [m])
        recent = [x for x in history if x is not original][-3:]
        lines = [head]
        if original in history:
            lines += [_MAIL["originalRequest"].format(sender=original.get("from"), label=self._label(original)),
                      str(original.get("text") or "")[:1500]]
        if recent:
            lines.append(_MAIL["recentLetters"])
            lines += [_MAIL["historyLetter"].format(kind=x.get("kind"), label=self._label(x), sender=x.get("from"),
                      recipient=x.get("to"), text=str(x.get("text") or "")[:600]) for x in recent]
        return "\n".join(lines)

    def _open_session(self, r: sqlite3.Row, m: dict, ids: list[str],
                      digest: Optional[list[dict]]) -> tuple[bool, Optional[str]]:
        if self.chat is None or not hasattr(self.chat, "handle_post_send"):
            return False, "no_chat"
        sid, thread, frm = r["session_id"], r["thread"], str(m.get("from") or "")
        models = self._spawn_models_now()
        if not models:
            return False, "no_model"
        proj = self._bound_project(r, m)
        if not proj:
            return False, "project_binding_changed"
        work = Path(json.loads(r["project_binding"])[1])
        candidates = [x for x in (digest or [m]) if x["id"] in ids and x.get("thread") == thread
                      and not self._message_purged(x)]
        fresh = self._reconcile(self._shown_revs(candidates).items())
        prior = [x for x in candidates if x["id"] not in fresh]
        if not fresh:
            return False, "handover_outcome_unknown"
        if digest:
            digest = [x for x in candidates if x["id"] in fresh]
            if m["id"] not in fresh:
                m = digest[0]
                frm = str(m.get("from") or "")
        ids = list(fresh)

        if r["spawn_kind"] == "worker":
            if digest:
                body, shown = self._digest(thread, digest, sid, include_footer=False, authority=False)
            else:
                body, shown = self._letter_block(m), [m]
            if self._new_boss(m):
                body = self._new_boss_context(m, thread, shown + prior) + "\n\n" + body
            writers = {x.get("from"): x["id"] for x in shown if x.get("kind") not in PEER_KINDS}
            writers[frm] = m["id"]
            prompt = "\n".join([
                body, "---",
                _MAIL["workerHeader"].format(host=self.host, project=proj.name, cwd=proj, sid=sid, sender=frm, thread=thread),
                _MAIL["workPaths"].format(work=work), _MAIL["workerLifecycle"],
                "\n".join((f"To {sender}: " if len(writers) > 1 else "") +
                          _MAIL["reply"].format(command="\n" + self._reply_cmd(thread, sid, "started", mid))
                          for sender, mid in writers.items())
                + self._authority(shown)])
            title = f"✉ {frm.split('/', 1)[0]}: {m.get('subject') or str(m.get('text') or '')[:60]}"
        else:
            code, view = self.client.read_full("thread", {"thread": thread}, timeout=5.0)
            shown = [x for x in (digest or [m]) if not self._message_purged(x)]
            history = (view.get("messages") if code == 200 else None) or []
            history = [x for x in history if x.get("to_host") != self.host or x.get("to") == m.get("to")]
            hist = sorted(self._history(history + shown, prior), key=lambda x: x.get("created_at") or 0)
            lines = [_MAIL["checkerHeader"].format(thread=thread, recipient=m.get("to"), host=self.host,
                                                   project=proj.name, cwd=proj, sid=sid)]
            for x in hist:
                refs = x.get("refs") or {}
                lines.append(f"- {x.get('kind')} {x.get('from')} -> {x.get('to')} ({self._label(x)})"
                             + (f" [{x['subject']}]" if x.get("subject") else "")
                             + (f" ({x['display']})" if x.get("display") else "")
                             + "\n  " + str(x.get("text") or "")
                             + ("\n  refs: " + ", ".join(f"{k}={v}" for k, v in refs.items()) if refs else ""))

            prompt = "\n".join(lines)
            title = f"✉ check {frm.split('/', 1)[0]}: {m.get('subject') or thread}"
        revs = self._shown_revs([x for x in shown if x["id"] in ids])
        self._set_letters([i for i in ids if i not in revs], "retry")
        ids = list(revs)
        token = uuid.uuid4().hex
        launch_binding = self._launch_binding(r)
        bus = {"project_binding": launch_binding, "session_id": sid, "title": title[:120], "token": token, "origin": "mail", "parent": frm,
               "hop": r["hop"], "spawn_kind": r["spawn_kind"], "claim_id": r["claim_id"], "thread": thread,
               "letter_id": r["letter_id"]}
        body = {"cwd": str(proj), "prompt": prompt, "model": models[0], "effort": self.spawn_effort}
        if launch_binding and len(launch_binding) == 3 and launch_binding[2] == "no_project":
            body["no_project"] = True
        if r["spawn_kind"] == "checker":
            body["permission_mode"] = "plan"
            bus["checker_agent_id"] = sid
        if r["claim_id"]:
            self._invalidate_registry()
            kind, live = self._destination(m)
            if live or kind != r["spawn_kind"] or self._bindings(ids) != _jl(r["bindings"], {}):
                return False, "stale_route"
            code, validated = self.client.request("POST", "spawn-claim", {**self._claim_body(r, m), "open_claim": r["claim_id"]})
            if code == 409 and validated.get("reason") == "project_binding_changed":
                return False, "project_binding_changed"
            if not code or code >= 500:
                self._spawn_update(r["letter_id"], retry_at=time.time() + self.claim_retry)
                return False, "reconcile"
            if code != 200 or not validated.get("granted") or validated.get("claim_id") != r["claim_id"]:
                return False, "stale_route"
            if self._bound_project(r, m) != proj:
                return False, "project_binding_changed"
        with self.db.tx() as c:
            if any(c.execute("SELECT 1 FROM current_deliveries WHERE letter_id=? AND revision=?", key).fetchone()
                   for key in revs.items()):
                return False, "reconcile"
            now = time.time()
            for i, rev in revs.items():
                self._reserve_delivery(c, i, rev, sid, "spawn", token, now)
                c.execute("UPDATE letters SET target=? WHERE id=?", (sid, i))
            if r["spawn_kind"] == "checker":
                c.execute("INSERT OR IGNORE INTO verifications(assignment_id, expected_token, thread, sender, chat_sid) "
                          "VALUES (?,?,?,?,?)", (r["claim_id"], token, thread, frm, sid))
            c.execute("UPDATE spawns SET models=?, model_try=0, token=?, prompt=?, letter_ids=? WHERE letter_id=?",
                      (_j(models), token, prompt, _j(ids), r["letter_id"]))
        self._record_injection(token, sid, "letter", [], ids, revs)
        try:
            code, res = self.chat.handle_post_send(body, _bus=bus)
        except Exception as exc:  # noqa: BLE001 - reservation stays: process start may already have happened
            self._unconfirmed(ids, "handover_outcome_unknown", revs, token)
            self._err("spawn handover", exc)
            return False, "handover_outcome_unknown"
        self._invalidate_registry()
        if code != 200:
            if code == 409 and res.get("message") == "project_binding_changed":
                with self.db.tx() as c:
                    c.execute("DELETE FROM deliveries WHERE token=? AND state='reserved'", (token,))
                    c.execute("DELETE FROM injections WHERE token=?", (token,))
                    c.execute("DELETE FROM verifications WHERE expected_token=?", (token,))
                    c.execute("UPDATE letters SET target=NULL WHERE target=? AND state='spawning'", (sid,))
                    c.execute("UPDATE spawns SET token=NULL, prompt=NULL WHERE token=?", (token,))
                return False, "project_binding_changed"
            with self.db.tx() as c:
                c.execute("UPDATE spawns SET state='not_started', reason=? WHERE token=?", (f"send {code}", token))
                c.execute("DELETE FROM deliveries WHERE token=? AND state='reserved'", (token,))
            return False, f"send {code}: {res.get('message')}"
        self._ledger_sent(sid, token, revs)
        return True, None

    def _model_fallback(self, sid: str, token: Optional[str], error: str) -> bool:
        """The first turn of a spawned session ended with an API error before any assistant output: retry ONCE on
        the next spawn model (same session, same prompt) and record a `model_fallback` system event on the thread.
        Returns True when the retry was sent or held (the failed turn then makes no peer note)."""
        if not token or self._started and not self._delivery_ready:
            return False
        r = self.db.one("SELECT * FROM spawns WHERE token=? AND model_try=0 AND state IN ('opened','spawned')", (token,))
        if (r is None or self._chat_sid(r["session_id"]) != sid or self._is_purged(r["thread"])
                or r["bindings"] and _jl(r["bindings"], {}) != self._bindings(_jl(r["letter_ids"], []))
                or self.db.one("SELECT 1 FROM deliveries d JOIN letters l ON l.id=d.letter_id WHERE d.token=? "
                               "AND l.state IN ('unconfirmed','purged','withdrawn')", (token,))):
            return False
        agent = r["session_id"]
        binding = self._launch_binding(r)
        if not binding or self._chat_stopped(sid):
            return False

        models = _jl(r["models"], [])
        if not models:
            return False
        frm = models[0]
        if self._default_boss_card_models(self._read_pool_cfg())[0] is not None:
            self._record_pinned_failure(frm)
        # The catalogue is read again (forced refresh): the second model recorded at spawn time may be gone. The
        # retry goes to the first live model that is not the one that just failed; none -> no retry.
        later = [x for x in self._spawn_models_now(refresh=True) if x != frm]
        if not self._current_binding(binding):
            with self.db.tx() as c:
                c.execute("UPDATE spawns SET reason='project_binding_changed',fallback_error=?,retry_at=? "
                          "WHERE token=? AND model_try=0", (error[:400], time.time() + self.claim_retry, token))
            return True
        if not later:
            return False
        to = later[0]
        with self.db.tx() as c:  # once, recorded before the retry is sent
            if not c.execute("UPDATE spawns SET model_try=1,fallback_error=NULL,reason=NULL WHERE letter_id=? AND model_try=0 AND token=?",
                             (r["letter_id"], token)).rowcount:
                return False
        new_token = uuid.uuid4().hex
        ids = _jl(r["letter_ids"], [])
        old = self._injection(token)  # the same prompt: the same revisions
        self._record_injection(new_token, sid, "letter", [], ids, _jl(old["revs"], None) if old is not None else None)
        with self.db.tx() as c:
            self._checker_retry(c, sid, token, new_token)
            c.execute("UPDATE spawns SET token=? WHERE letter_id=?", (new_token, r["letter_id"]))
            c.execute("UPDATE deliveries SET token=? WHERE token=? AND via='spawn'", (new_token, token))
        prompt = (f"[Agent mail: the first attempt on model {frm} failed with an API error before any output; "
                  f"this is the retry on {to}]\n\n" + (r["prompt"] or ""))
        body = {"session_id": sid, "prompt": prompt, "model": to, "effort": self.spawn_effort}
        if r["spawn_kind"] == "checker":
            body["permission_mode"] = "plan"
        try:
            code, res = self.chat.handle_post_send(body, _bus={"token": new_token, "spawn_kind": r["spawn_kind"],
                                                               "project_binding": binding})
        except Exception:
            self._settle_chat(new_token, "held", "chat_input_unacknowledged", sid)
            raise
        if code == 409 and res.get("message") == "project_binding_changed":
            with self.db.tx() as c:
                c.execute("DELETE FROM injections WHERE token=?", (new_token,))
                c.execute("UPDATE spawns SET token=?,model_try=0,reason='project_binding_changed',fallback_error=?,retry_at=? "
                          "WHERE token=?", (token, error[:400], time.time() + self.claim_retry, new_token))
                c.execute("UPDATE deliveries SET token=? WHERE token=? AND via='spawn'", (token, new_token))
                c.execute("UPDATE verifications SET expected_token=?,generation=generation-1 WHERE expected_token=?",
                          (token, new_token))
            return True
        if code != 200:
            self._settle_chat(new_token, "held", "chat_input_unacknowledged", sid)
            self._err(f"model fallback {sid}", RuntimeError(f"send {code}: {res.get('message')}"))
            return False
        self._invalidate_registry()
        self.client.enqueue("events", {
            "id": f"fallback-{r['claim_id'] or r['letter_id']}"[:128], "event": "system", "reason": "model_fallback",
            "thread": r["thread"], "session_address": f"{self.host}/{agent}",
            "recap": f"spawned session {self.host}/{agent}: {frm} failed before any output ({error[:120]}); retrying "
                     f"once on {to}",
            "data": {"from_model": frm, "to_model": to, "error": error[:400], "session": f"{self.host}/{agent}"}},
            ckey=f"sys:fallback:{r['letter_id']}")
        self._st["model_fallbacks"] = self._st.get("model_fallbacks", 0) + 1
        return True

    def _on_system_event(self, e: dict) -> None:
        data = e.get("data") or {}
        if data.get("reason") == "continue":
            self._apply_continue(data)

    def _authoritative_detached(self, mid: str, thread: str, expected: dict,
                                detached: Mapping[str, Any]) -> tuple[bool, Optional[dict], bool]:
        """Prove from authoritative PO state (not unread absence) that `mid` left the deferred group.
        Returns (detached_ok, po_message_or_none, purged)."""
        if self._message_purged({"id": mid, "thread": thread}):
            return True, None, True
        pm = detached.get(mid) if isinstance(detached, Mapping) else None
        if not (isinstance(pm, dict) and pm.get("id") == mid and pm.get("thread") == thread):
            res = self.client.request("GET", "messages", {"id": mid}, timeout=5.0)
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], int) and isinstance(res[1], dict):
                code, body = res
                if code == 404 and body.get("error") == "unknown_letter" and not self._is_purged(thread):
                    return True, None, True
                if code == 200 and isinstance(body.get("message"), dict):
                    pm = body["message"]
                else:
                    return False, None, False
            else:
                return False, None, False
        if pm.get("id") != mid or pm.get("thread") != thread:
            return False, None, False
        if pm.get("to_host") != self.host:
            return True, pm, False
        if not pm.get("spawn_deferred") and self._binding(pm) != expected:
            return True, pm, False
        return False, None, False

    def _reconcile_deferred_group(self, r: sqlite3.Row, group: dict, detached: Mapping[str, Any]) -> None:
        if r["token"] or r["claim_id"] or not r["project_binding"]:
            return
        if r["state"] != "deferred" and not (r["state"] == "claiming" and not r["sent"]):
            return
        if group.get("spawn_kind") != r["spawn_kind"]:
            return
        local_b = _jl(r["bindings"], {})
        grant_b = group.get("bindings") if isinstance(group.get("bindings"), dict) else {}
        if not grant_b or r["letter_id"] not in grant_b or not (set(grant_b) < set(local_b)):
            return
        if any(local_b.get(k) != v for k, v in grant_b.items()):
            return
        extra = sorted(set(local_b) - set(grant_b))
        verified: list[tuple[str, Optional[dict], bool]] = []
        for mid in extra:
            if mid == r["letter_id"]:
                return
            lrow = self.db.one("SELECT state FROM letters WHERE id=?", (mid,))
            if lrow is not None and lrow["state"] in ("injected", "delivered", "unconfirmed"):
                return
            if self.db.one("SELECT 1 FROM deliveries WHERE letter_id=? AND revision=? AND state!='published'",
                           (mid, local_b[mid]["body_rev"])):
                return
            ok, pm, purged = self._authoritative_detached(mid, r["thread"], local_b[mid], detached)
            if not ok:
                return
            verified.append((mid, pm, purged))
        now = time.time()
        with self.db.tx() as c:
            cur = c.execute("SELECT * FROM spawns WHERE letter_id=? AND state=? AND token IS NULL AND claim_id IS NULL",
                            (r["letter_id"], r["state"])).fetchone()
            if cur is None or _jl(cur["bindings"], {}) != local_b:
                return
            for mid, _, _ in verified:
                if c.execute("SELECT 1 FROM deliveries WHERE letter_id=? AND revision=? AND state!='published'",
                             (mid, local_b[mid]["body_rev"])).fetchone():
                    return
                lrow = c.execute("SELECT state FROM letters WHERE id=?", (mid,)).fetchone()
                if lrow is not None and lrow["state"] in ("injected", "delivered", "unconfirmed"):
                    return
            for mid, pm, purged in verified:
                if not self._detach_deferred(c, cur, mid):
                    return
                cur = c.execute("SELECT * FROM spawns WHERE letter_id=?", (r["letter_id"],)).fetchone()
                if purged:
                    c.execute("UPDATE letters SET state='purged', reason='message_purged', updated_at=? WHERE id=?",
                              (now, mid))
                elif pm is not None and pm.get("to_host") != self.host:
                    c.execute("UPDATE letters SET state='withdrawn', reason='recipient_changed', updated_at=? WHERE id=?",
                              (now, mid))
                elif pm is not None:
                    rev = int(pm.get("revision") or 1)
                    next_state = "read" if pm.get("read_at") is not None else "new"
                    c.execute("UPDATE letters SET kind=?, to_addr=?, revision=?, data=?, state=?, reason=NULL, "
                              "updated_at=? WHERE id=?",
                              (pm.get("kind"), pm.get("to"), rev, _j(pm), next_state, now, mid))

    def _apply_continue(self, data):
        detached = data.get("detached") if isinstance(data.get("detached"), Mapping) else {}
        for lid, group in data.get("groups", {}).items():
            cur = self.db.one("SELECT * FROM spawns WHERE letter_id=? AND state IN ('claiming','deferred')", (lid,))
            if cur is not None and cur["project_binding"] and isinstance(group, dict):
                if group != {"spawn_kind": cur["spawn_kind"], "bindings": _jl(cur["bindings"], {})}:
                    self._reconcile_deferred_group(cur, group, detached)
            with self.db.tx() as c:
                r = c.execute("SELECT * FROM spawns WHERE letter_id=? AND state IN ('claiming','deferred')", (lid,)).fetchone()
                if not r or not r["project_binding"] or group != {"spawn_kind": r["spawn_kind"], "bindings": _jl(r["bindings"], {})}:
                    continue
                c.execute("UPDATE spawns SET approved_generation=MAX(approved_generation,?) WHERE letter_id=?",
                          (data.get("generation", 1), lid))
                self._resume_group(c, lid)

    def _resume_group(self, c, lid):
        now = time.time()
        if c.execute("UPDATE spawns SET state='claiming', claim_rid=?, sent=0, owner=?, lease=?, reason=NULL, "
                     "retry_at=NULL, updated_at=? WHERE letter_id=? AND state='deferred' "
                     "AND approved_generation>denied_generation",
                     (uuid.uuid4().hex, self.owner, now + self.lease_s, now, lid)).rowcount:
            c.execute("UPDATE letters SET state='spawning', reason=NULL, updated_at=? WHERE state='deferred' "
                      "AND id IN (SELECT value FROM spawns,json_each(letter_ids) WHERE letter_id=?)", (now, lid))
            return True
        return False

    # ------------------------------------------------------------------ receipts (incoming)
    def _sent_letter(self, mid: str) -> Optional[sqlite3.Row]:
        r = self.db.one("SELECT * FROM sent_letters WHERE id=?", (mid,))
        if r is not None:
            return r
        code, body = self.client.read_full("messages", {"id": mid}, timeout=3.0)
        msg = body.get("message") if code == 200 else None
        if not isinstance(msg, dict):
            return None
        with self.db.tx() as c:
            c.execute("INSERT OR IGNORE INTO sent_letters(id, from_addr, to_addr, kind, thread) VALUES (?,?,?,?,?)",
                      (mid, msg.get("from"), msg.get("to"), msg.get("kind"), msg.get("thread")))
        return self.db.one("SELECT * FROM sent_letters WHERE id=?", (mid,))

    def _on_receipt(self, r: dict) -> None:
        state = r.get("state")
        if state not in ("delivered", "held", "refused") or not ID_RE.match(str(r.get("id") or "")):
            return  # queued/accepted/read: UI and CLI only
        sent = self._sent_letter(r["id"])
        if sent is None or not sent["from_addr"] or self._is_purged(sent["thread"]):
            return
        tkind, sid = self._target(sent["from_addr"])
        if tkind not in ("chat", "cli"):
            return
        key = f"{r['id']}:{state}:{r.get('route_version', 1)}:{r.get('revision') or 1}:{r.get('reason') or ''}"
        text = (f"[Agent mail receipt] your {sent['kind']} letter {r['id'][:12]} (thread {sent['thread']}) to "
                f"{r.get('recipient')}: {state}" + (f" ({r['reason']})" if r.get("reason") else "")
                + (f", session {r['opened_session']}" if r.get("opened_session") else ""))
        quiet = state == "delivered" or r.get("reason") == "busy_queued"
        self._add_item(sid, f"rcpt:{key}", "receipt" if quiet else "alert", text, [], None, once=f"rn:{key}")

    def _on_event(self, e: dict) -> None:
        """Poll events are PO policy notices (`system`: Continue). Peer events are not events here any more: the PO
        turns them into peer letters (peer -> subscriber) that arrive like any other letter."""
        if e.get("event") == "system":
            self._on_system_event(e)

    # ------------------------------------------------------------------ delivery queue (chat + CLI)
    def _record_injection(self, token: str, sid: str, cause: str, peers: list[str], letter_ids: list[str],
                          revs: Optional[dict] = None) -> None:
        """`revs`: {letter id: revision} this input really shows; its delivered/read receipts name exactly these."""
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO injections(token, sid, cause, peers, letter_ids, revs, created_at) "
                      "VALUES (?,?,?,?,?,?,?)", (token, sid, cause, _j(sorted(set(peers))), _j(letter_ids),
                                                 _j(revs if revs is not None else self._revs(letter_ids)), time.time()))

    def _unconfirmed(self, ids, reason, revs, token=None):
        changed = 0
        with self.db.tx() as c:
            for lid in dict.fromkeys(ids):
                row = c.execute("SELECT * FROM current_deliveries WHERE letter_id=? AND revision=? AND token=?",
                                (lid, revs.get(lid), token)).fetchone() if token else None
                if token and not row:
                    continue
                if c.execute("UPDATE letters SET state='unconfirmed',reason=?,updated_at=? WHERE id=? "
                             "AND state IN ('pending','retry','new','digest','spawning','injected') "
                             "AND COALESCE(json_extract(data,'$.body_rev'),revision)=? "
                             "AND thread NOT IN (SELECT thread FROM purged) AND id NOT IN (SELECT id FROM purged_messages)",
                             (reason, time.time(), lid, revs.get(lid))).rowcount:
                    binding = self._delivery_binding(row) if row else self._bindings([lid])[lid]
                    self._queue_receipt(c, lid, binding, "held", reason)
                    changed += 1
        if changed:
            self._st["unconfirmed_total"] += changed
            self._drain_chat_receipts()

    def _flush_all(self) -> None:
        self._flush_releases()
        for r in self.db.q("SELECT DISTINCT target FROM items WHERE state='pending'"):
            try:
                tkind, sid = self._target(f"{self.host}/{r['target']}")
                if tkind == "chat":
                    self._flush_chat(sid)
                elif tkind == "cli":
                    self._flush_cli(sid)
                else:
                    self._drop_items(r["target"], tkind)
            except sqlite3.Error:
                raise
            except Exception as exc:  # noqa: BLE001
                self._err(f"deliver {r['target']}", exc)
        self._cli_housekeeping()

    def _drop_items(self, target: str, why: str) -> None:
        """The target went away before delivery: notes are dropped; letters are routed again under the spawn
        rules (a request opens a worker, a reply a checker; status kinds stay in the inbox)."""
        rows = [r for r in self._pending(target, hold=True) if r["kind"] != "pipeline"]
        if not rows:
            return
        if self.db.one("SELECT 1 FROM handoff_releases h,json_each(h.bindings) j WHERE j.key IN "
                       "(SELECT key FROM json_each(?))", (_j(self._batch_revs(rows)),)):
            return
        with self.db.tx() as c:
            self._reclaim_cache(c, target)
            fresh = self._reconcile(self._batch_revs(rows).items(), tx=c)
            for it in rows:
                c.execute("UPDATE items SET state='dropped', updated_at=? WHERE n=? AND state='pending'", (time.time(), it["n"]))
            c.executemany("UPDATE letters SET state='retry',updated_at=0 WHERE id=? AND state='pending'", [(i,) for i in fresh])
        self._drain_chat_receipts()
        self._flush_releases()
        still_pending = self._pending_release_ids()
        ready_fresh = [mid for mid in fresh if mid not in still_pending]
        if not ready_fresh:
            return
        if why in ("gone", "human", "checker"):
            self._route_groups(self._letter_docs(ready_fresh))
        else:
            self._set_letters(ready_fresh, "inbox", f"target_{why}")

    @staticmethod
    def _pairs(it: sqlite3.Row) -> list[tuple[str, int]]:
        """The (letter id, revision) keys an item delivers (receipts, alerts and pipeline notes have none)."""
        revs = _jl(it["revs"], {})
        return [(i, int(revs.get(i) or 1)) for i in _jl(it["letter_ids"], [])]

    def _reclaim_cache(self, c, sid, *, release: bool = True):
        if not isinstance(sid, str) or not SID_RE.fullmatch(sid):
            raise ValueError("invalid CLI cache owner")
        (self.deliver_dir / f"{sid}.json").unlink(missing_ok=True)
        self._note_claimed(sid, self._taken_docs(sid), c)
        if not release:
            return
        by_token: dict[str, dict[str, dict]] = {}
        for row in c.execute("SELECT * FROM deliveries WHERE target=? AND state='published'", (sid,)).fetchall():
            tok = row["token"] or _h(self._handoff_id, sid)
            by_token.setdefault(tok, {})[row["letter_id"]] = self._delivery_binding(row)
        for tok, bindings in by_token.items():
            c.execute("INSERT OR IGNORE INTO handoff_releases VALUES (?,?,?)", (tok, sid, _j(bindings)))
        c.execute("DELETE FROM deliveries WHERE target=? AND state='published'", (sid,))

    @staticmethod
    def _reserve_delivery(c, lid, rev, target, via, token, now):
        c.execute("INSERT INTO deliveries(letter_id,revision,target,via,state,token,created_at,updated_at,"
                  "route_version,delivery_recipient,reply_counterparty) "
                  "SELECT id,?,?,?,?,?,?,?,COALESCE(json_extract(data,'$.route_version'),1),to_addr,from_addr "
                  "FROM letters WHERE id=? AND state NOT IN ('purged','withdrawn') "
                  "ON CONFLICT(letter_id,revision,route_version) DO UPDATE SET target=excluded.target,"
                  "token=excluded.token,updated_at=excluded.updated_at "
                  "WHERE deliveries.state='published' AND excluded.state='published'",
                  (rev, target, via, "published" if via == "cli" else "reserved", token, now, now, lid))

    @staticmethod
    def _delivery_binding(row):
        return {"recipient": row["delivery_recipient"], "route_version": row["route_version"],
                "body_rev": row["revision"], "reply_counterparty": row["reply_counterparty"]}

    def _reconcile(self, pairs, publishing=None, tx=None):
        fresh = {}
        held = False
        with (nullcontext(tx) if tx is not None else self.db.tx()) as c:
            for lid, rev in pairs:
                key = lid, rev
                row = c.execute("SELECT * FROM current_deliveries WHERE letter_id=? AND revision=?", key).fetchone()
                if row and row["state"] == "published" and row["target"] != publishing:
                    self._reclaim_cache(c, row["target"])
                    row = c.execute("SELECT * FROM current_deliveries WHERE letter_id=? AND revision=?", key).fetchone()
                if not row or row["state"] == "published":
                    fresh[lid] = rev
                    continue
                state = row["state"]
                if state == "claimed" and row["token"] and self._claim_active(row["token"]):
                    continue
                reason = {"reserved": "handover_outcome_unknown", "claimed": "hook_claim_unacknowledged"}.get(state)
                if c.execute("UPDATE letters SET state=?, reason=?, target=COALESCE(?,target), updated_at=? WHERE id=? "
                             "AND COALESCE(json_extract(data,'$.body_rev'),revision)=? AND state IN "
                             "('new','digest','retry','pending','spawning')",
                             ("unconfirmed" if reason else "injected", reason, row["target"], time.time(), *key)).rowcount and reason:
                    held = True
                    binding = self._delivery_binding(row)
                    if not binding["recipient"]:
                        binding = self._bindings([lid])[lid]
                    self._queue_receipt(c, lid, binding, "held", reason)
                    self._st["unconfirmed_total"] += 1
        if held and tx is None:
            self._drain_chat_receipts()
        return fresh

    def _fresh_digest(self, item: sqlite3.Row, publishing=None) -> sqlite3.Row:
        pairs = self._pairs(item)
        if not pairs:
            return item
        fresh = self._reconcile(pairs, publishing)
        if not fresh or len(fresh) == len(pairs):
            return item
        docs = self._letter_docs(fresh)
        text, shown = self._digest(docs[0]["thread"], docs, item["target"], include_footer=False, authority=False)
        revs = self._shown_revs(shown)
        with self.db.tx() as c:
            c.execute("UPDATE items SET text=?, letter_ids=?, revs=?, hold=0, updated_at=? "
                      "WHERE n=? AND state='pending' AND revs=?", (text, _j(list(revs)), _j(revs), time.time(),
                                                                item["n"], item["revs"]))
            return c.execute("SELECT * FROM items WHERE n=?", (item["n"],)).fetchone()

    def _claim_items(self, rows: list[sqlite3.Row], token: str, target: str, via: str) -> list[sqlite3.Row]:
        """Claim pending rows AND reserve every (letter id, revision) they carry in the delivery ledger, in one
        transaction, excluding sent and ambiguous revisions from the rendered body and reservation."""
        got: list[sqlite3.Row] = []
        rows = [self._fresh_digest(r) for r in rows]
        now = time.time()
        with self.db.tx() as c:
            for r in rows:
                if not c.execute("UPDATE items SET state='claimed', owner=?, lease=?, token=? WHERE n=? AND state='pending' "
                                 "AND target=? AND revs=? AND updated_at=?",
                                 (self.owner, now + self.lease_s, token, r["n"], target, r["revs"], r["updated_at"])).rowcount:
                    continue
                pairs = self._pairs(r)
                duplicates = [key for key in pairs if c.execute(
                    "SELECT 1 FROM current_deliveries WHERE letter_id=? AND revision=?", key).fetchone()]
                if duplicates:
                    if len(duplicates) < len(pairs):
                        c.execute("UPDATE items SET state='pending', owner=NULL WHERE n=?", (r["n"],))
                    else:
                        c.execute("UPDATE items SET state='sent', token='suppressed', updated_at=? WHERE n=?",
                                  (now, r["n"]))
                    continue
                for key in pairs:
                    self._reserve_delivery(c, *key, target, via, token, now)
                got.append(r)
        return got

    def _flush_releases(self):
        for row in self.db.q("SELECT * FROM handoff_releases"):
            try:
                released = self.client.handoff(row["target"], json.loads(row["bindings"]), row["token"], release=True)
            except (OSError, BusError) as exc:
                self._err("handoff release", exc)
                continue
            if released:
                with self.db.tx() as c:
                    c.execute("DELETE FROM handoff_releases WHERE token=?", (row["token"],))

    def _release(self, items: list[sqlite3.Row], token: str, reservation=None) -> None:
        """The hand-over is known not to have happened: give the claim AND the reservation back."""
        with self.db.tx() as c:
            if reservation:
                target, bindings = reservation
                c.execute("INSERT OR IGNORE INTO handoff_releases VALUES (?,?,?)", (token, target, _j(bindings)))
            c.execute("DELETE FROM deliveries WHERE token=? AND state='reserved'", (token,))
            for it in items:
                c.execute("UPDATE items SET state='pending', owner=NULL, token=NULL WHERE n=? AND owner=? AND state='claimed'",
                          (it["n"], self.owner))
        if reservation:
            self._flush_releases()
        if self.pipelines_dir and self._wake_files:
            self._surrender_wakes(self.pipelines_dir / (it['key'].split(':')[1] + '.json')
                                  for it in items if it['kind'] == 'pipeline')

    def _unknown_outcome(self, items: list[sqlite3.Row], token: str, ids: list[str], exc: BaseException) -> None:
        """The hand-over raised: the input may or may not have reached the session. At most once: the reservation
        stays, the rows are closed, the letters say `unconfirmed` (an ack from the stream still upgrades them)."""
        now = time.time()
        with self.db.tx() as c:
            for it in items:
                if it["kind"] == "pipeline":
                    c.execute("UPDATE items SET state='awaiting' WHERE n=?", (it["n"],))
                else:
                    c.execute("UPDATE items SET state='sent', token=?, updated_at=? WHERE n=?",
                              ("unconfirmed:" + token, now, it["n"]))
        self._unconfirmed(ids, "handover_outcome_unknown", self._batch_revs(items), token)
        self._err("handover", exc)

    def _ledger_sent(self, target, token, revs):
        now = time.time()
        with self.db.tx() as c:
            for i, rev in revs.items():
                c.execute("UPDATE deliveries SET state='sent',updated_at=? WHERE token=? AND letter_id=? AND revision=?",
                          (now, token, i, rev))
                c.execute("UPDATE letters SET state='injected', target=?, updated_at=? WHERE id=? AND state='spawning' "
                          "AND COALESCE(json_extract(data,'$.body_rev'),revision)=? AND EXISTS "
                          "(SELECT 1 FROM current_deliveries WHERE letter_id=? AND token=?)", (target, now, i, rev, i, token))

    def _ledger_ack(self, token: Optional[str]) -> None:
        """The stream acknowledged the input of this token: whatever the bookkeeping said, it was delivered."""
        if token:
            with self.db.tx() as c:
                c.execute("UPDATE deliveries SET state='sent', updated_at=? WHERE token=? AND state='reserved'",
                          (time.time(), token))

    def _mark_sent(self, items: list[sqlite3.Row], token: str) -> None:
        now = time.time()
        with self.db.tx() as c:
            for it in items:
                c.execute("UPDATE items SET state=?, token=?, updated_at=? WHERE n=?",
                          ("awaiting" if it["kind"] == "pipeline" else "sent", token, now, it["n"]))
                for key in self._pairs(it):
                    if not token.startswith("cli-"):
                        c.execute("UPDATE deliveries SET state='sent',updated_at=? WHERE token=? AND letter_id=? AND revision=?",
                                  (now, token, *key))
                        c.execute("UPDATE letters SET state='injected',updated_at=? WHERE id=? AND state='pending' "
                                  "AND COALESCE(json_extract(data,'$.body_rev'),revision)=? AND EXISTS "
                                  "(SELECT 1 FROM current_deliveries WHERE letter_id=? AND token=?)", (now, *key, key[0], token))
                if it["kind"] in RATED_KINDS and it["peer"]:
                    c.execute("INSERT OR REPLACE INTO peer_rate(target, peer, last_at) VALUES (?,?,?)",
                              (it["target"], it["peer"], now))
            c.execute("DELETE FROM items WHERE state IN ('sent','dropped') AND updated_at<?", (now - 7 * 86400,))

    def _rate_ok(self, target: str, it: sqlite3.Row) -> bool:
        if it["kind"] not in RATED_KINDS or not it["peer"]:
            return True
        r = self.db.one("SELECT last_at FROM peer_rate WHERE target=? AND peer=?", (target, it["peer"]))
        return r is None or time.time() - r["last_at"] >= self.peer_note_interval

    @staticmethod
    def _batch_meta(items: list[sqlite3.Row]) -> tuple[str, list[str], list[str]]:
        cause = "letter" if any(i["kind"] in LETTER_CAUSE for i in items) else "note"
        peers = sorted({i["peer"] for i in items if i["kind"] in PEER_CAUSE_KINDS and i["peer"]})
        ids: list[str] = []
        for i in items:
            ids += [x for x in _jl(i["letter_ids"], []) if x not in ids]
        return cause, peers, ids

    @classmethod
    def _batch_revs(cls, items: list[sqlite3.Row]) -> dict[str, int]:
        """{letter id: revision} the batch shows (the newest when two items of one batch carry one letter)."""
        out: dict[str, int] = {}
        for it in items:
            for i, rev in cls._pairs(it):
                out[i] = max(rev, out.get(i, 0))
        return out

    def _batch_texts(self, sid: str, items: list[sqlite3.Row], *, standalone=False) -> tuple[list[str], str]:
        reply = ""
        texts = [r["text"] for r in items]
        ids = self._batch_revs(items)
        if ids:
            msgs = self._letter_docs(ids)
            for m in msgs:
                m["revision"] = ids[m["id"]]
            texts[-1] += self._footer(msgs, sid, include_footer=not standalone)
            if standalone:
                reply = self._footer(msgs, sid, authority=False, reply_enabled=True)
        return texts, reply

    def _pending(self, target: str, hold: bool = False) -> list[sqlite3.Row]:
        return self.db.q("SELECT * FROM items WHERE target=? AND state='pending'" + ("" if hold else " AND hold=0")
                         + " ORDER BY n", (target,))

    def _handoff(self, sid, revs, *, release=False, token=None):
        if not revs:
            return True
        bindings = self._bindings(revs)
        if {mid: b["body_rev"] for mid, b in bindings.items()} != revs:
            return False
        entry = self._registry().get(sid) or {}
        target = entry.get("mail_sid", sid)
        aliases = [a for a in entry.get("aliases", ()) if isinstance(a, str) and SID_RE.fullmatch(a)]
        rekey = None
        if target != sid and target in aliases:
            known_aliases = {f"{self.host}/{name}" for name in (sid, *aliases) if name != target}
            if any(b["recipient"] in known_aliases for b in bindings.values()):
                rekey = dict(session_id=sid, mail_sid=target, aliases=aliases)
        try:
            return self.client.handoff(target, bindings, token or _h(self._handoff_id, target),
                                       release=release, **({"rekey": rekey} if rekey else {}))
        except BusError as exc:
            mid = exc.extra.get("letter_id")
            if exc.code != 409 or mid not in bindings or release:
                raise
            lrow = self.db.one("SELECT thread FROM letters WHERE id=?", (mid,))
            pending_open = (
                exc.error == "worker_not_open"
                and exc.extra.get("opening_pending") is True
                and lrow is not None
                and self.db.one("SELECT 1 FROM spawns WHERE thread=? AND session_id=? AND spawn_kind='worker' "
                                "AND state IN ('spawned','opened')", (lrow["thread"], target)) is not None
            )
            with self.db.tx() as c:
                self._cancel_route(c, mid)
                if exc.error == "reopen_requires_spawn":
                    row = c.execute("SELECT data FROM letters WHERE id=?", (mid,)).fetchone()
                    if row:
                        doc = _jl(row["data"], {})
                        doc["reopen"] = True
                        c.execute("UPDATE letters SET data=?, state='retry', reason='reopen_requires_spawn', "
                                  "updated_at=0 WHERE id=?", (_j(doc), mid))
                elif pending_open:
                    c.execute("UPDATE letters SET state='retry',reason='worker_not_open_pending',updated_at=? "
                              "WHERE id=? AND state='pending'", (time.time(), mid))
                else:
                    c.execute("UPDATE letters SET state='inbox',reason=? WHERE id=? AND state='pending'", (exc.error, mid))
            self._st["last_handover_refusal"] = exc.error
            return False

    def _hand_over(self, sid: str, rows: list[sqlite3.Row], steer: bool) -> str:
        """Reserve in the ledger, then hand the batch to the chat. Returns sent | none | refused | unknown."""
        if self._checker(sid) and any(self._pairs(r) for r in rows):
            self._drop_items(sid, "checker")
            return "none"
        entry = self._registry().get(sid) or {}
        binding = entry.get("project_binding")
        spawn = self.db.one("SELECT * FROM spawns WHERE session_id=? AND state IN ('opened','spawned')",
                            (entry.get("mail_sid", sid),))
        if spawn:
            binding = self._launch_binding(spawn)
            if not binding or spawn["fallback_error"] is not None:
                return "none"
        if binding is not None and not self._current_binding(binding):
            self._st["last_handover_refusal"] = "project_binding_changed"
            return "none"
        blocked = {r[0] for r in self.db.q("SELECT j.key FROM handoff_releases h,json_each(h.bindings) j")}
        rows = [r for r in rows if not blocked.intersection(_jl(r["letter_ids"], []))
                and (r["kind"] != "pipeline" or self._wake_current(r))]
        if not rows:
            return "none"
        token = uuid.uuid4().hex
        items = self._claim_items(rows, token, sid, "steer" if steer else "send")
        waking = [i for i in items if i["kind"] in WAKE_KINDS]
        if (steer and not any(i["kind"] != "receipt" for i in items)) or (not steer and not waking):
            self._release(items, token)  # only quiet items survived the ledger: nothing to hand over
            return "none"
        cause, peers, ids = self._batch_meta(items)
        reservation = None
        try:
            body = {"session_id": sid, "prompt": "\n\n".join(self._batch_texts(sid, items)[0])}
            if self._checker(sid):
                body["permission_mode"] = "plan"
            elif not steer and entry.get("origin") == "mail":
                # Enforce pinned default_boss card on existing mail Boss sessions too: if a session was spawned
                # earlier with a model no longer in default_boss (e.g. cx/gpt-6.1-terra[1m]), immediately migrate it.
                boss_models = self._spawn_models_now()
                cur_model = str(entry.get("model") or "").strip()
                if boss_models and (not cur_model or cur_model not in boss_models):
                    body["model"] = boss_models[0]
                    body["effort"] = self.spawn_effort
            revs = self._batch_revs(items)
            if revs:
                reservation = entry.get("mail_sid", sid), self._bindings(revs)
            if not self._handoff(sid, revs, token=token):
                self._release(items, token, reservation)
                self._retry_letters(include_pending_open=False)
                return "none"
            self._record_injection(token, sid, cause, peers, ids, revs)
        except BaseException:
            self._release(items, token, reservation)  # nothing was handed over yet
            raise
        fn = self.chat.handle_post_steer if steer else self.chat.handle_post_send
        # Quiet items ride along without resetting the nudge budget.
        if waking and all(str(i["key"] or "").startswith(("watchdog:", "goal_watchdog:")) for i in waking):
            self._watchdog_tokens.add(token)
        try:
            bus = {"token": token}
            if binding is not None:
                bus["project_binding"] = binding
            if any(i["kind"] == "pipeline" for i in items):
                if not self.ready():
                    self._release(items, token, reservation)
                    return 'none'
                bus["pipeline"] = True
            code, res = fn(body, _bus=bus)
        except Exception as exc:  # noqa: BLE001 - outcome unknown: at most once, see _unknown_outcome
            self._unknown_outcome(items, token, ids, exc)
            return "unknown"
        if code == 200:
            self._mark_sent(items, token)
            return "sent"
        # svc_chat answers every non-200 BEFORE it touches the process (busy, no running turn, bad request, spawn
        # failure): no side effect is guaranteed, so the reservation is released and the rows go back to pending.
        self._watchdog_tokens.discard(token)
        self._release(items, token, reservation)
        self._st["last_handover_refusal"] = f"{'steer' if steer else 'send'} {code}: {res.get('message')}"
        if not steer and code != 409:  # 409 = it just became busy; anything else is worth a status line
            self._err(f"inject {sid}", RuntimeError(f"send {code}: {res.get('message')}"))
        return "refused"

    def _flush_chat(self, sid: str) -> None:
        if self._checker(sid):
            with self.db.tx() as c:
                c.execute("UPDATE items SET state='dropped' WHERE target=? AND state='pending' AND "
                          "(key LIKE 'watchdog:%' OR key LIKE 'restart_recovery:%' OR kind='pipeline')", (sid,))
        if self._chat_busy(sid):
            if sid in self._wait_idle:
                return
            rows = [r for r in self._pending(sid) if r["kind"] in STEER_KINDS]
            if not any(r["kind"] != "receipt" for r in rows):
                return
            if self._hand_over(sid, rows, steer=True) == "refused":
                # the running turn no longer takes input: inject when it ends
                self._wait_idle.add(sid)
                for r in rows:
                    self._receipts(_jl(r["letter_ids"], []), "held", _jl(r["revs"], {}), "busy_queued")
            return
        self._wait_idle.discard(sid)
        rows = [r for r in self._pending(sid) if self._rate_ok(sid, r)]
        if not any(r["kind"] in WAKE_KINDS for r in rows):
            return  # receipts alone never wake a session
        self._hand_over(sid, rows, steer=False)

    # ------------------------------------------------------------------ CLI sessions: hook files
    def _taken_docs(self, sid: str) -> list[tuple[Path, dict]]:
        out: list[tuple[Path, dict]] = []
        for p in sorted(self.deliver_dir.glob(f"{sid}.*.taken")):
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
                raise ValueError("unreadable CLI claim")
            if doc.get("session_id") != sid:
                continue
            out.append((p, doc))
        return out

    @staticmethod
    def _doc_pairs(doc: dict) -> list[tuple[str, int]]:
        out = []
        for i in doc.get("items") or []:
            if isinstance(i, dict):
                revs = i.get("revs") if isinstance(i.get("revs"), dict) else {}
                out += [(str(x), int(revs.get(x) or 1)) for x in i.get("letter_ids") or []]
        return out

    def _note_claimed(self, sid: str, taken: list[tuple[Path, dict]], tx=None) -> None:
        if not taken:
            return
        with (nullcontext(tx) if tx is not None else self.db.tx()) as c:
            for path, doc in taken:
                if not isinstance(doc.get("bindings", {}), dict):
                    raise ValueError("invalid CLI bindings")
                for lid, rev in self._doc_pairs(doc):
                    binding = doc.get("bindings", {}).get(lid)
                    row = c.execute("SELECT * FROM current_deliveries WHERE letter_id=? AND revision=? "
                                    "AND target=? AND via='cli' AND state='published'", (lid, rev, sid)).fetchone()
                    if not row or (binding != self._delivery_binding(row) if binding is not None else row["route_version"] != 1):
                        continue
                    c.execute("UPDATE deliveries SET state='claimed',token=?,updated_at=? WHERE letter_id=? "
                              "AND revision=? AND route_version=?", (path.name, time.time(), lid, rev, row["route_version"]))

    def _claim_active(self, name):
        if not TAKEN_RE.fullmatch(name):
            return False
        if (self.deliver_dir / (name + ".released")).exists():
            return True
        now = time.monotonic()
        first = self._taken_seen.setdefault(name, now)
        owner = re.fullmatch(r"([0-9]{1,10})_[a-f0-9-]{36}", name.rsplit(".", 2)[-2])
        return now - first <= self.taken_stale or bool(owner and _lifecycle_alive(int(owner[1])))

    def _cli_claims(self, sid, name):
        return self.db.q("SELECT d.* FROM current_deliveries d JOIN letters l ON l.id=d.letter_id AND l.target=d.target "
                         "WHERE d.target=? AND d.via='cli' AND d.token=? AND d.state IN ('claimed','sent') "
                         "AND d.revision=COALESCE(json_extract(l.data,'$.body_rev'),l.revision) "
                         "AND l.state NOT IN ('superseded','read','refused') AND l.thread NOT IN (SELECT thread FROM purged) "
                         "AND l.id NOT IN (SELECT id FROM purged_messages)", (sid, name))

    def _released_claims(self) -> None:
        released = set()
        for path in self.deliver_dir.glob("*.taken.released"):
            name = path.stem
            if not TAKEN_RE.fullmatch(name):
                continue
            sid = name.rsplit(".", 2)[0]
            doc = _jl(path.read_text(encoding="utf-8"), {})
            if not isinstance(doc, dict) or doc.get("session_id") != sid:
                continue
            old_handoff = doc.get("handoff_token") if isinstance(doc.get("handoff_token"), str) else None
            released_bindings: dict[str, dict] = {}
            with self.db.tx() as c:
                self._note_claimed(sid, [(path.with_suffix(""), doc)], c)
                for row in self._cli_claims(sid, name):
                    lid, rev = row["letter_id"], row["revision"]
                    if row["state"] != "claimed":
                        continue
                    released_bindings[lid] = self._delivery_binding(row)
                    c.execute("DELETE FROM deliveries WHERE letter_id=? AND revision=? AND token=?", (lid, rev, name))
                    if c.execute("UPDATE letters SET state=CASE WHEN EXISTS (SELECT 1 FROM items, json_each(items.letter_ids) "
                                 "WHERE items.target=? AND items.state='pending' AND value=?) THEN 'pending' ELSE 'retry' END, "
                                 "reason=NULL,updated_at=0 WHERE id=? AND state IN ('pending','unconfirmed','retry')",
                                 (sid, lid, lid)).rowcount:
                        self._queue_receipt(c, lid, self._delivery_binding(row), "released", None)
                if old_handoff and released_bindings:
                    c.execute("INSERT OR IGNORE INTO handoff_releases VALUES (?,?,?)",
                              (old_handoff, sid, _j(released_bindings)))
            path.unlink(missing_ok=True)
            released.add(sid)
        if released:
            self._drain_chat_receipts()
            self._flush_releases()
        for sid in released:
            self._flush_cli(sid)

    def _blocked(self, sid: str, pairs: list[tuple[str, int]]) -> bool:
        """True when the ledger says one of these revisions must not be published again: claimed by a hook, sent
        or reserved by a chat hand-over. (A `published` row, whoever's, is still unclaimed and may be published.)"""
        for key in pairs:
            r = self.db.one("SELECT state, target FROM current_deliveries WHERE letter_id=? AND revision=?", key)
            if r is not None and r["state"] != "published":
                return True
        return False

    def _standalone(self, sid):
        return (SID_RE.fullmatch(sid) and sid not in ("anonymous", "dashboard-human", "watcher", "main")
                and not sid.startswith("pipeline:") and not self._chat_sid(sid) and self.events_db is not None
                and self._cli_state(sid, registered=True)
                and not self.db.one("SELECT 1 FROM spawns WHERE session_id=?", (sid,)))

    def can_reply(self, sid, thread, to):
        return bool(self._standalone(sid) and self.db.one(
            "SELECT 1 FROM current_deliveries d JOIN letters l ON l.id=d.letter_id WHERE d.via='cli' AND d.target=? "
            "AND l.thread=? AND l.from_addr=? AND l.to_addr=? "
            "AND d.state IN ('published','claimed','sent','read')", (sid, thread, to, f"{self.host}/{sid}")))

    def _flush_cli(self, sid: str) -> None:
        state = self._cli_state(sid)
        if state is None:
            return
        taken = self._taken_docs(sid) if self.deliver_dir.is_dir() else []
        self._note_claimed(sid, taken)
        in_flight = {str(i.get("id")) for _, d in taken for i in d.get("items") or [] if isinstance(i, dict)}
        blocked_rel = self._pending_release_ids()
        rows = []
        for r in self._pending(sid, hold=True):
            if r["kind"] == "pipeline":
                continue
            if blocked_rel.intersection(_jl(r["letter_ids"], [])):
                continue
            r = self._fresh_digest(r, sid)
            pairs = self._pairs(r)
            if pairs:
                blocked = self._blocked(sid, pairs)
                if bool(r["hold"]) != blocked:
                    with self.db.tx() as c:
                        c.execute("UPDATE items SET hold=? WHERE n=?", (1 if blocked else 0, r["n"]))
                if blocked:
                    continue
            if not pairs and r["key"] in in_flight:
                continue  # a hook holds a file with this item: wait for its acknowledgement (or the stale sweep)
            if self._rate_ok(sid, r):
                rows.append(r)
        if not rows:
            return
        texts, reply = self._batch_texts(sid, rows, standalone=True)
        token = ""
        key_gen = ""
        lifetime = self.cli_lifetime(sid)
        path = self.deliver_dir / f"{sid}.json"
        if reply and self._standalone(sid) and self.client.mail_ready():
            token = self.client.session_token(sid, standalone=True, lifetime=lifetime)
            kg = self.client.mail_key_gen() if hasattr(self.client, "mail_key_gen") else ""
            key_gen = kg if isinstance(kg, str) else ""
            if not path.with_suffix(".lifetime").exists():
                self.deliver_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                with self.db.tx() as c:
                    if lifetime != self.cli_lifetime(sid) or c.execute("SELECT 1 FROM cli_ended WHERE sid=?", (sid,)).fetchone():
                        return
                    _write_sidecar(path, ".lifetime", lifetime)
            if key_gen and hasattr(self.client, "sync_key_gen"):
                self.deliver_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                self.client.sync_key_gen()
        items = [{"id": r["key"], "kind": r["kind"], "text": text, "letter_ids": _jl(r["letter_ids"], []),
                  "revs": _jl(r["revs"], {}), "peer": r["peer"], "wake": r["kind"] in WAKE_KINDS}
                 for r, text in zip(rows, texts)]
        bindings = self._bindings(self._batch_revs(rows))
        footer = {"authenticated": reply if token else "", "receive_only": "\n---\n" + _MAIL["receiveOnly"] if reply else "",
                  "lifetime": lifetime, **({"key_gen": key_gen} if token and key_gen else {})}
        try:
            cached = _jl(path.read_text(encoding="utf-8"), {})
            old = cached.get("items") or []
        except OSError:
            old = None
        if old is None:
            # A hook may rename the cache after our first .taken scan but before read_text. With no cache
            # left to reclaim, recheck claims before publishing into the empty slot. Only this writer can
            # publish a new source file, so no further hook claim is possible until we publish it ourselves.
            claimed = self._taken_docs(sid)
            self._note_claimed(sid, claimed)
            if any(self._blocked(sid, self._pairs(r)) for r in rows):
                return
        if old is not None and cached.get("bindings") == bindings and cached.get("reply_token") == token and \
                cached.get("reply_footer") == footer and \
                [(i.get("id"), i.get("text"), i.get("revs")) for i in old] == \
                [(i["id"], i["text"], i["revs"]) for i in items]:
            return
        self.deliver_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        nonce = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
        if old is not None:
            # Take the old file back before replacing it. Losing this rename means the hook renamed it to
            # `.taken` first: its items are in flight, so rebuild from the taken set on the next tick.
            back = self.deliver_dir / f".{sid}.{nonce}.reclaim"
            try:
                os.rename(path, back)
            except FileNotFoundError:
                self._note_claimed(sid, self._taken_docs(sid))
                return
            back.unlink(missing_ok=True)
            with self.db.tx() as c:
                self._reclaim_cache(c, sid)
            self._flush_releases()
            if self._pending_release_ids().intersection(self._batch_revs(rows)) or any(
                    self._blocked(sid, self._pairs(r)) for r in rows):
                return
        batch_revs = self._batch_revs(rows)
        cli_token = uuid.uuid4().hex
        if old is None:
            existing_pub = self.db.q("SELECT * FROM deliveries WHERE target=? AND state='published'", (sid,))
            if existing_pub:
                pub_toks = {r["token"] for r in existing_pub}
                pub_revs = {r["letter_id"]: int(r["revision"]) for r in existing_pub}
                if len(pub_toks) == 1 and next(iter(pub_toks)) and pub_revs == batch_revs:
                    cli_token = next(iter(pub_toks))
                else:
                    with self.db.tx() as c:
                        self._reclaim_cache(c, sid)
                    self._flush_releases()
                    if self._pending_release_ids().intersection(batch_revs) or any(
                            self._blocked(sid, self._pairs(r)) for r in rows):
                        return
        if not self._handoff(sid, batch_revs, token=cli_token):
            return
        # Reserve BEFORE publication: a crash after this point leaves `published` rows (no hook has them), which
        # the next tick publishes again; a revision a hook claimed is `claimed` and is never published again.
        now = time.time()
        with self.db.tx() as c:
            for r in rows:
                for key in self._pairs(r):
                    self._reserve_delivery(c, *key, sid, "cli", cli_token, now)
        tmp = self.deliver_dir / f".{sid}.{nonce}.tmp"
        fd = os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_j({"v": 1, "managed": True, "session_id": sid, "bindings": bindings, "updated_at": time.time(), "items": items,
                        "handoff_token": cli_token, "reply_token": token, "reply_footer": footer}))
        try:
            os.link(tmp, path)  # publish only into an empty slot: never over a file another writer just made
        except FileExistsError:
            with self.db.tx() as c:
                if bindings:
                    c.execute("INSERT OR IGNORE INTO handoff_releases VALUES (?,?,?)", (cli_token, sid, _j(bindings)))
                c.execute("DELETE FROM deliveries WHERE token=? AND state='published'", (cli_token,))
            self._flush_releases()
            return
        finally:
            tmp.unlink(missing_ok=True)
        reason = "idle_cli_session" if state == "idle" else "busy_queued"
        for r in rows:
            self._receipts(_jl(r["letter_ids"], []), "held", _jl(r["revs"], {}), reason)

    def _cli_housekeeping(self) -> None:
        """Fence stale claims as unconfirmed. Rename preserves mtime, so use the first sighting."""
        if not self.deliver_dir.is_dir() or not self._due("taken", 1.0):
            return
        names = set()
        for p in self.deliver_dir.glob("*.taken"):
            if not TAKEN_RE.fullmatch(p.name):
                continue
            names.add(p.name)
            if self._claim_active(p.name):
                continue
            sid = p.name.rsplit(".", 2)[0]
            try:
                self._ingest_spool()
                if not p.exists():
                    continue
                doc = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(doc, dict) or doc.get("session_id") != sid or not isinstance(doc.get("items"), list):
                    raise ValueError("unreadable CLI claim")
                self._note_claimed(sid, [(p, doc)])
                revs = {r["letter_id"]: r["revision"] for r in self._cli_claims(sid, p.name)}
                self._unconfirmed(list(revs), "hook_claim_unacknowledged", revs, p.name)
                self._close_claim_items(sid, doc, revs, "stale:" + p.name)
                p.unlink()
                log.warning("agent bus watcher: abandoned CLI claim %s", p.name)
            except (ValueError, OSError) as exc:
                self._err("CLI claim", exc)
        for n in set(self._taken_seen) - names:
            if not self._cli_claims(n.rsplit(".", 2)[0], n):
                del self._taken_seen[n]

    def _close_claim_items(self, sid, doc, revs, token):
        keys = {i["id"] for i in doc["items"]}
        rows = [r for r in self._pending(sid, hold=True) if r["key"] in keys
                and all(revs.get(i) == rev for i, rev in self._pairs(r))]
        if token.startswith("cli-"):
            self._mark_sent(rows, token)
        else:
            with self.db.tx() as c:
                c.executemany("UPDATE items SET state='sent',token=?,updated_at=? WHERE n=?",
                              [(token, time.time(), r["n"]) for r in rows])
        return rows

    # ------------------------------------------------------------------ spool ingest
    def _ingest_spool(self) -> None:
        self._released_claims()
        abandoned = [name for name in self._taken_seen if not self._claim_active(name)]
        now = time.time()
        if self._spool_files is None:
            self._spool_files = {r["name"]: (r["off"], r["renamed_at"]) for r in self.db.q(
                "SELECT name, off, renamed_at FROM spool_files ORDER BY rowid")}
        tracked = self._spool_files
        disk_files = {}
        with os.scandir(self.root) as entries:
            for entry in entries:
                if not (entry.name.startswith("spool.") and entry.name.endswith(".ingest", 6)):
                    continue
                try:
                    disk_files[entry.name] = entry.stat().st_size
                except FileNotFoundError:
                    continue
        new_names = sorted(disk_files.keys() - tracked.keys())
        if new_names:
            with self.db.tx() as c:
                c.executemany("INSERT OR IGNORE INTO spool_files(name, off, renamed_at) VALUES (?,0,?)",
                              ((name, now) for name in new_names))
            tracked.update((name, (0, now)) for name in new_names)
        try:
            size = self.spool.stat().st_size
            if size > 0:
                name = f"spool.{time.time_ns()}.{uuid.uuid4().hex[:6]}.ingest"
                with self.db.tx() as c:  # registered first: a crash right after the rename loses nothing
                    c.execute("INSERT OR IGNORE INTO spool_files(name, off, renamed_at) VALUES (?,0,?)", (name, now))
                tracked[name] = (0, now)
                os.rename(self.spool, self.root / name)  # late writers with an open fd append to this inode
                disk_files[name] = size
        except FileNotFoundError:
            pass
        # The dict retains rowid order, even when wall-clock filenames go backwards.
        for name, (off, renamed_at) in list(tracked.items()):
            expired = now - (renamed_at or now) > self.spool_retain
            size = disk_files.get(name)
            if size is not None and size <= off and not expired:
                continue
            if size is None:
                self._forget_spool(name)
                continue
            p = self.root / name
            try:
                with open(p, "rb") as f:
                    f.seek(off)
                    data = f.read()
            except FileNotFoundError:
                self._forget_spool(name)
                continue
            end = data.rfind(b"\n")
            if end >= 0:
                for raw in data[:end].split(b"\n"):
                    self._spool_line(raw)
                off += end + 1
                with self.db.tx() as c:
                    c.execute("UPDATE spool_files SET off=MAX(off, ?) WHERE name=?", (off, name))
                tracked[name] = (off, renamed_at)
                data = data[end + 1:]
            if not expired:
                continue
            if data:
                if name not in self._spool_partials:
                    if self.db.once(f"spool-partial:{name}"):
                        log.warning("agent bus watcher: %s ends with %d bytes of an incomplete line; file kept", name,
                                    len(data))
                    self._spool_partials.add(name)
                continue
            try:
                p.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                self._err("spool", exc)
                continue
            self._forget_spool(name, prune_before=now - 7 * 86400)

        for name in abandoned:
            sid = name.rsplit(".", 2)[0]
            revs = {r["letter_id"]: r["revision"] for r in self._cli_claims(sid, name)}
            if revs:
                self._unconfirmed(list(revs), "hook_claim_unacknowledged", revs, name)
            self._taken_seen.pop(name, None)

    def _forget_spool(self, name: str, *, prune_before: Optional[float] = None) -> None:
        with self.db.tx() as c:
            c.execute("DELETE FROM spool_files WHERE name=?", (name,))
            if prune_before is not None:
                c.execute("DELETE FROM spool_seen WHERE at<?", (prune_before,))
        if self._spool_files is not None:
            del self._spool_files[name]
        self._spool_partials.discard(name)

    @staticmethod
    def _raw_hook_event(rec: dict) -> Optional[str]:
        event = rec.get("hook_event_name")
        if event == "Stop":
            return "turn_ended"
        if event == "UserPromptSubmit":
            return "turn_started"
        if event == "Notification":
            return "waiting_on_user"
        if event == "SessionEnd":
            return "session_ended"
        return None

    @staticmethod
    def _transcript_recap(transcript_path: Any) -> str:
        if not isinstance(transcript_path, str) or not transcript_path:
            return ""
        from v2.serve_v2 import _agent_log_lines, rollout_output, rollout_prompts
        if Path(transcript_path).name.startswith(('rollout-', 'model-io-')):
            # A single model_io record can exceed the entire legacy tail budget.
            goal = outcome = ''
            try:
                with open(transcript_path, 'rb') as stream:
                    for line in _agent_log_lines(stream):
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        if not goal:
                            goal = next(reversed(list(rollout_prompts(rec))), '')
                        if not outcome:
                            payload = rec.get('payload')
                            if (rec.get('type') == 'event_msg' and isinstance(payload, dict)
                                    and payload.get('type') == 'task_complete'):
                                text = payload.get('last_agent_message')
                                outcome = text if isinstance(text, str) else ''
                            else:
                                outcome = next((text for kind, text, _ in rollout_output(rec)
                                                if kind == 'assistant' and isinstance(text, str) and text.strip()), '')
                        if goal and outcome:
                            break
            except OSError:
                return ''
            return ' - '.join(s for s in (' '.join(goal.split())[:RECAP_MAX // 2],
                                          ' '.join(outcome.split())) if s)[:RECAP_MAX]
        try:
            with open(transcript_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                length = min(f.tell(), TRANSCRIPT_TAIL_MAX)
                f.seek(-length, os.SEEK_END)
                tail = f.read(length).decode("utf-8", "replace")
        except OSError:
            return ""
        latest = ""
        for line in tail.splitlines():
            if not line.startswith("{"):
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            if message.get("t") == "msg":  # Maki v3: {"t":"msg","d":{"role":...,"content":[...]}}
                d = message.get("d")
                if not (isinstance(d, dict) and d.get("role") == "assistant"):
                    continue
                message = {"role": "assistant", "content": d.get("content")}
            body = message.get("message")
            content = body.get("content") if isinstance(body, dict) else message.get("content") if isinstance(message, dict) else None
            role = message.get("type") == "assistant" or message.get("role") == "assistant" or \
                isinstance(body, dict) and body.get("role") == "assistant"
            if not role:
                if message.get("type") == "PLANNER_RESPONSE":
                    text = message.get("content")
                    if isinstance(text, str) and text.strip():
                        latest = text
                continue
            if isinstance(content, str):
                latest = content
            elif isinstance(content, list):
                latest = "\n".join(str(p.get("text") or "") for p in content
                                   if isinstance(p, dict) and p.get("type") == "text")
        return " ".join(latest.split())[:RECAP_MAX]

    def _spool_line(self, raw: bytes) -> None:
        raw = raw.strip()
        if not raw:
            return
        try:
            rec = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            log.warning("agent bus watcher: malformed spool line skipped")
            return
        if not isinstance(rec, dict):
            return
        typ = rec.get("type")
        raw_event = self._raw_hook_event(rec)
        if raw_event:
            typ = raw_event
            rec = dict(rec)
            rec["type"] = typ
            rec["recap"] = self._transcript_recap(rec.get("transcript_path")) if typ == "turn_ended" else ""
        sid = str(rec.get("session_id") or "")
        rid = str(rec.get("id") or _h(raw))
        if not SID_RE.match(sid):
            return
        if self.db.one("SELECT 1 FROM spool_seen WHERE id=?", (rid,)):
            return
        self._spool_act(rid, sid, typ, rec)  # every action is idempotent: a crash before the mark below repeats it
        with self.db.tx() as c:
            c.execute("INSERT OR IGNORE INTO spool_seen(id, at) VALUES (?,?)", (rid, time.time()))
        self._st["spool_lines"] += 1
        self._cli_cache.pop(sid, None)

    def _epoch(self, sid: str, end_id: Optional[str] = None,
               proc: Optional[int] = None) -> int | tuple[int, Optional[int]]:
        """Read the clock; an end reserves (epoch, open_from) without changing outbox ordering."""
        with self.db.tx() as c:
            key = f"epoch-end:{sid}:{end_id}" if end_id else None
            prior = c.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone() if key else None
            if prior is not None:
                epoch, _, opened = prior["v"].partition(":")
                return int(epoch), int(opened) if opened else None
            if not isinstance(proc, int) or isinstance(proc, bool) or not 1 < proc < 2**31:
                proc = None
            now = int(time.time() * 1000)
            row = c.execute("SELECT epoch FROM lifecycle_epoch WHERE sid=?", (sid,)).fetchone()
            epoch = int(row["epoch"]) if row else now
            open_from = None
            if key:
                if proc is not None:
                    c.execute("DELETE FROM lifecycle_proc WHERE sid=? AND proc=?", (sid, proc))
                for other in c.execute("SELECT proc, epoch FROM lifecycle_proc WHERE sid=?", (sid,)).fetchall():
                    if _lifecycle_alive(other["proc"]):
                        open_from = min(open_from if open_from is not None else epoch, int(other["epoch"]))
                    else:
                        c.execute("DELETE FROM lifecycle_proc WHERE sid=? AND proc=?", (sid, other["proc"]))
            elif proc is not None:
                c.execute("INSERT INTO lifecycle_proc(sid, proc, epoch) VALUES (?,?,?) "
                          "ON CONFLICT(sid, proc) DO UPDATE SET epoch=excluded.epoch", (sid, proc, epoch))
            c.execute("INSERT INTO lifecycle_epoch(sid, epoch) VALUES (?,?) "
                      "ON CONFLICT(sid) DO UPDATE SET epoch=excluded.epoch",
                      (sid, max(epoch + 1, now) if key else epoch))
            if key:
                # A crash after enqueue but before spool_seen must not close a resumed epoch on replay.
                reserved = str(epoch) if open_from is None else f"{epoch}:{open_from}"
                c.execute("INSERT INTO kv(k, v) VALUES (?,?)", (key, reserved))
                return epoch, open_from
            return epoch

    def _settle_cli(self, sid, ids, state, revs, token=None):
        with self.db.tx() as c:
            for mid in dict.fromkeys(ids):
                row = c.execute("SELECT * FROM current_deliveries WHERE letter_id=? AND revision=? AND target=? "
                                "AND via='cli' AND state='sent' AND token=COALESCE(?,token) "
                                "AND (route_version=1 OR ? IS NOT NULL)", (mid, revs.get(mid), sid, token, token)).fetchone()
                if row and c.execute("UPDATE letters SET state=?,reason=NULL,updated_at=? WHERE id=? AND target=? "
                                     "AND state IN ('pending','unconfirmed','injected','delivered') AND state!=? "
                                     "AND COALESCE(json_extract(data,'$.body_rev'),revision)=? "
                                     "AND thread NOT IN (SELECT thread FROM purged) AND id NOT IN (SELECT id FROM purged_messages)",
                                     (state, time.time(), mid, sid, state, revs[mid])).rowcount:
                    self._queue_receipt(c, mid, self._delivery_binding(row), state, None)

    def _spool_act(self, rid: str, sid: str, typ: Any, rec: dict) -> None:
        if typ == "delivered":
            fname = rec.get("file")
            if not isinstance(fname, str) or not TAKEN_RE.fullmatch(fname) or fname.rsplit(".", 2)[0] != sid:
                return
            path = self.deliver_dir / fname
            try:
                claim = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(claim, dict) or claim.get("session_id") != sid or not isinstance(claim.get("items"), list):
                    return
                if not all(isinstance(i, dict) and i.get("id") for i in claim["items"]):
                    return
            except FileNotFoundError:
                if not self.db.one("SELECT 1 FROM cli_batches WHERE batch=?", ("cli-" + rid,)):
                    log.warning("Ignoring acknowledgement without an active CLI claim: %s", fname)
                return
            except (ValueError, KeyError, TypeError) as exc:
                self._err("delivery acknowledgement", exc)
                return
            token = "cli-" + rid
            self._note_claimed(sid, [(path, claim)])
            revs = {r["letter_id"]: r["revision"] for name in (fname, token) for r in self._cli_claims(sid, name)}
            rows = self._close_claim_items(sid, claim, revs, token)
            if not revs and not rows:
                path.unlink(missing_ok=True)
                return
            cause, peers, _ = self._batch_meta(rows) if rows else ("letter", [], [])
            ids = list(revs)
            with self.db.tx() as c:
                c.execute("UPDATE deliveries SET state='sent',token=? WHERE token=? AND target=? AND state='claimed'",
                          (token, fname, sid))
                c.execute("INSERT OR IGNORE INTO cli_batches(batch, sid, letter_ids, peers, cause, state, at, revs) "
                          "VALUES (?,?,?,?,?,'delivered',?,?)", (token, sid, _j(ids), _j(peers), cause, time.time(), _j(revs)))
            self._settle_cli(sid, ids, "delivered", revs, token)
            self._st["delivered_total"] += len(ids)
            path.unlink(missing_ok=True)
            self._drain_chat_receipts()
            return
        if typ == "read":
            ids = [str(k) for k in rec.get("letters") or [] if ID_RE.match(str(k))]
            given = rec.get("revs") if isinstance(rec.get("revs"), dict) else {}
            revs = {**self._observed(ids, sid), **{i: int(v) for i, v in given.items()
                                                    if i in ids and isinstance(v, int) and v > 0}}
            self._settle_cli(sid, ids, "read", revs)
            self._drain_chat_receipts()
            return
        if typ not in SPOOL_EVENTS:
            return
        if typ in CHAT_STREAM_EVENTS and (self._chat_sid(sid) or sid in (self._reg_known or ())
                                          or self.db.one("SELECT 1 FROM once WHERE key=?", (f"end:{sid}",))):
            # A dashboard chat (registered, or just removed and already ended by _scan_registry): its turn events
            # come from the svc_chat stream and its end from the registry. The hooks of its per-turn `claude -p`
            # subprocess fire Stop + SessionEnd every turn; forwarding them reported a live chat as ended.
            return
        santa = rec.get("santa")
        tagged = isinstance(santa, dict) and isinstance(santa.get("v"), (int, float)) and santa["v"] >= 2
        stamp = santa.get("ts") if tagged else None
        at = stamp / 1000 if type(stamp) in (int, float) and 0 < stamp < 1e14 else rec.get("ts")
        if type(at) not in (int, float) or not 0 < at <= time.time() + 1:
            at = None
        open_from = None
        if typ == "turn_started" and tagged and at:
            owner = self._cli_owner(sid)
            if owner:
                ended = self.db.one("SELECT at FROM cli_ended WHERE sid=?", (sid,))
                if at <= owner[1] or ended and at <= ended["at"]:
                    return
                key = "cli-start:" + sid
                if at > float(self.db.kv_get(key) or 0):
                    self.db.kv_set(key, str(at))
                self._cli_state(sid, registered=True)
        if typ == "session_ended":
            at = at or time.time()
            owner = self._cli_owner(sid)
            if owner and owner[0] > max(at, owner[1]):
                return
            if tagged:
                epoch, open_from = self._epoch(sid, rid, santa.get("ppid"))
            if open_from is None:
                with self.db.tx() as c:
                    (self.deliver_dir / f"{sid}.lifetime").unlink(missing_ok=True)
                    self._reclaim_cache(c, sid, release=False)
                    c.execute("INSERT INTO cli_ended(sid,at) VALUES (?,?) ON CONFLICT(sid) DO UPDATE SET at=MAX(at,excluded.at)",
                              (sid, at))
                    c.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", ("cli-lifetime:" + sid, uuid.uuid4().hex))
                try:
                    (self.root / "sessions" / f"{sid}.reply").unlink(missing_ok=True)
                except NotADirectoryError:
                    pass
        suppress = None
        if typ in ("turn_ended", "stopped", "failed", "session_ended") and open_from is None:
            batches = self.db.q("SELECT * FROM cli_batches WHERE sid=? AND state='delivered'", (sid,))
            causes, peers = set(), set()
            for b in batches:
                causes.add(b["cause"])
                peers |= set(_jl(b["peers"], []))
                ids = _jl(b["letter_ids"], [])
                self._settle_cli(sid, ids, "read", _jl(b["revs"], None) or self._observed(ids, sid), b["batch"])
            with self.db.tx() as c:
                c.execute("UPDATE cli_batches SET state='read' WHERE sid=? AND state='delivered'", (sid,))
            if batches:
                self._drain_chat_receipts()
            if batches and causes == {"note"} and typ != "session_ended":
                if len(peers) != 1:
                    typ = None  # a note-only turn caused by several peers: no turn note to anyone (echo break)
                else:
                    suppress = next(iter(peers))
        if typ:
            body: dict[str, Any] = {"id": "sp-" + rid[:120], "session_address": f"{self.host}/{sid}", "event": typ}
            if rec.get("recap"):
                body["recap"] = str(rec["recap"])[:RECAP_MAX]
            if suppress:
                body["suppress_peer"] = suppress
            if tagged:
                if typ != "session_ended":
                    epoch = self._epoch(sid, proc=santa.get("ppid"))
                if typ != "session_ended" or santa.get("orphan") is not True:
                    body["epoch"] = epoch
                    if typ == "session_ended" and open_from is not None:
                        body["open_from"] = open_from
            phase = "start" if typ == "turn_started" else "end"
            self.client.enqueue("events", body, ckey="\x1f".join(("evt", body["session_address"],
                                                                  suppress or "", phase)))

    # ------------------------------------------------------------------ chat stream events (from svc_chat)
    def _injection(self, token: Optional[str]) -> Optional[sqlite3.Row]:
        return self.db.one("SELECT * FROM injections WHERE token=?", (token,)) if token else None

    def _inj_revs(self, inj: sqlite3.Row) -> dict[str, int]:
        """The revisions an injected input showed; an injection recorded by older code (no revs) falls back to the
        ledger's sent/reserved revision under that token, never to the letter's current revision."""
        revs = _jl(inj["revs"], None)
        if isinstance(revs, dict):
            return {str(k): int(v) for k, v in revs.items() if isinstance(v, int)}
        rows = self.db.q("SELECT letter_id, MAX(revision) r FROM deliveries WHERE token=? GROUP BY letter_id",
                         (inj["token"],))
        return {r["letter_id"]: int(r["r"]) for r in rows}

    def _settle_chat(self, token: Optional[str], state: str, reason: Optional[str] = None, sid=None) -> None:
        """Settle only the attempted body on its original route. 'sent' fences reissue, NOT confirmation.
        The receipt intent commits with the state; enqueue to the separate outbox is replayable."""
        if not token:
            return
        with self.db.tx() as c:
            wake = c.execute("SELECT key FROM items WHERE kind='pipeline' AND token=? AND state IN ('awaiting','claimed') "
                             "AND target=COALESCE(?,target)", (token, sid)).fetchall()
            if wake:
                next_state = ("stopped" if reason == "dropped_on_stop" else "pending") if state == "held" else "confirmed"
                c.execute("UPDATE items SET state=?,owner=NULL,token=NULL WHERE kind='pipeline' AND token=? "
                          "AND state IN ('awaiting','claimed') AND target=COALESCE(?,target)", (next_state, token, sid))
            rows = c.execute("SELECT l.id,l.state AS local_state,d.*,l.target AS local_target,"
                             "COALESCE(json_extract(l.data,'$.route_version'),1) AS current_route "
                             "FROM deliveries d JOIN letters l ON l.id=d.letter_id "
                             "WHERE d.token=? AND d.target=COALESCE(?,d.target) AND d.via!='cli' "
                             "AND d.revision=COALESCE(json_extract(l.data,'$.body_rev'),l.revision) "
                             "AND l.thread NOT IN (SELECT thread FROM purged) AND l.id NOT IN (SELECT id FROM purged_messages)",
                             (token, sid)).fetchall()
            for r in rows:
                if r["current_route"] != r["route_version"]:
                    if state in ("delivered", "read") and r["local_state"] != "withdrawn":
                        self._queue_receipt(c, r["id"], self._delivery_binding(r), state, reason)
                    continue
                if r["local_target"] != r["target"] or not r["delivery_recipient"]:
                    continue
                if state == 'held' and r['local_state'] not in ('injected', 'pending', 'spawning'):
                    continue
                if r['local_state'] not in ('pending', 'spawning', 'injected', 'unconfirmed', 'delivered'):
                    continue
                local = ('unconfirmed' if reason == 'chat_input_unacknowledged' else 'inbox') if state == 'held' else state
                if local == r['local_state']:
                    continue
                now = time.time()
                c.execute("UPDATE letters SET state=?, reason=?, updated_at=? WHERE id=?", (local, reason, now, r['id']))
                self._queue_receipt(c, r["id"], self._delivery_binding(r), state, reason)
                if local == 'unconfirmed':
                    self._st['unconfirmed_total'] += 1
                elif local == 'delivered':
                    self._st['delivered_total'] += 1

        if wake and self.pipelines_dir:
            for item in wake:
                self._pipe_seen.pop(item["key"].split(":")[1] + ".json", None)
                if next_state == "confirmed":
                    self._finish_wake(item["key"])

    def _effective_pipeline_status(self, f: Path, snap: dict, *, stale: Optional[bool] = None) -> tuple[str, bool]:
        status = str(snap.get("status") or "")
        if status in TERMINAL_PIPELINE or status.startswith("failed"):
            return status, True
        if stale is None:
            stale = time.time() - f.stat().st_mtime > self.runner_gone_grace
        if stale and not _pid_alive(snap.get("runner_pid")):
            return "failed (runner gone)", True
        return status, False

    def _wake_matches_current(self, f: Path, claim: dict) -> bool:
        try:
            snap = json.loads(f.read_text(encoding="utf-8"))
            owner, gen = claim["owner_sid"], claim["terminalGen"]
            status, terminal = self._effective_pipeline_status(f, snap)
            return bool(terminal and claim.get("token") == f"pipeline:{f.stem}:{_h(owner, gen)}"
                        and snap.get("chat_sid", owner) == owner and _terminal_gen(snap, status) == gen)
        except (OSError, ValueError, KeyError):
            return False

    def _finish_wake(self, key):
        f = self.pipelines_dir / (key.split(":")[1] + ".json")
        try:
            with self._wake_lock, _report_lock(f):
                claim = _sidecar(f, '.wake')
                if claim.get('token') == key:
                    if self._report_confirmed(f, claim) or not self._wake_matches_current(f, claim):
                        f.with_suffix('.wake').unlink(missing_ok=True)
                        self._wake_files.discard(f)
        except (OSError, ValueError) as exc:
            self._err('pipeline report', exc)

    def _report_confirmed(self, f: Path, claim: dict) -> bool:
        snap = json.loads(f.read_text(encoding="utf-8"))
        owner, gen = claim['owner_sid'], claim['terminalGen']
        status, terminal = self._effective_pipeline_status(f, snap)
        if (terminal and claim['token'] == f"pipeline:{f.stem}:{_h(owner, gen)}"
                and snap.get('chat_sid', owner) == owner and _terminal_gen(snap, status) == gen):
            _write_sidecar(f, '.reported', dict(owner_sid=owner, terminalGen=gen, reported_at=int(time.time() * 1000)))
            return True
        return False

    @staticmethod
    def _queue_receipt(c, lid, binding, state, reason):
        rev = binding["body_rev"]
        key = f"rc:{lid}:{state}:{reason or ''}:r{rev}:v{binding['route_version']}:{binding['recipient']}"
        body = dict(id=lid, revision=rev, state=state, client_id=_h(key), **binding)
        if reason:
            body["reason"] = reason
        if c.execute("INSERT OR IGNORE INTO once(key, at) VALUES (?,?)", (key, time.time())).rowcount:
            c.execute("INSERT INTO chat_receipts(key, body) VALUES (?,?)", (key, _j(body)))

    def _drain_chat_receipts(self) -> None:
        for r in self.db.q("SELECT key, body FROM chat_receipts ORDER BY rowid LIMIT 256"):
            body = json.loads(r['body'])
            if self.db.one("SELECT 1 FROM letters WHERE id=? AND thread NOT IN (SELECT thread FROM purged) "
                           "AND id NOT IN (SELECT id FROM purged_messages)", (body['id'],)):
                self.client.enqueue('receipts', body, ckey=r['key'])
            with self.db.tx() as c:
                c.execute("DELETE FROM chat_receipts WHERE key=?", (r['key'],))

    def _repair_steers(self, live: set[str]) -> None:
        for row in self.db.q("SELECT DISTINCT token FROM items WHERE kind='pipeline' AND state IN ('awaiting','claimed')"):
            if row["token"] not in live:
                self._settle_chat(row["token"], "held", "chat_input_unacknowledged")
        rows = self.db.q("SELECT DISTINCT d.token FROM letters l JOIN current_deliveries d ON d.letter_id=l.id "
                         "AND d.target=l.target WHERE l.state IN ('injected','pending') AND d.via IN ('steer','send','spawn') "
                         "AND d.state='sent' AND d.revision BETWEEN COALESCE(json_extract(l.data,'$.body_rev'), "
                         "l.revision) AND l.revision AND l.thread NOT IN (SELECT thread FROM purged) "
                         "AND l.id NOT IN (SELECT id FROM purged_messages) "
                         "AND NOT EXISTS (SELECT 1 FROM spawns s WHERE s.token=d.token AND s.fallback_error IS NOT NULL) "
                         "AND d.token NOT IN (SELECT value FROM json_each(?)) LIMIT 128", (_j(sorted(live)),))
        for r in rows:
            self._settle_chat(r['token'], 'held', 'chat_input_unacknowledged')

    def _proc(self, pid: int | str, sid: str, t: Optional[float]) -> dict:
        return self._procs.setdefault(pid, {"sid": sid, "inputs": {}, "acked": 0, "read": 0, "text": "", "t0": t})

    @staticmethod
    def _checker_retry(c, sid, previous, token):
        c.execute("UPDATE verifications SET expected_token=?, generation=generation+1, state='pending' "
                  "WHERE chat_sid=? AND expected_token=? AND state IN ('pending','error','invalid')",
                  (token, sid, previous))

    def _checker_reply(self, sid, token, text, error):
        entry = self._registry().get(sid) or {}
        if not isinstance(token, str) or not token or entry.get("spawn_kind") != "checker" or entry.get("origin") != "mail":
            return
        agent = entry.get("checker_agent_id") or entry.get("mail_sid") or sid
        reply = _jl(text, None) if text and len(text) <= 8000 else None
        valid = (isinstance(reply, dict) and set(reply) == {"verdict", "evidence"} and reply["verdict"] in
                 ("verified", "contradicted", "unverified") and isinstance(reply["evidence"], str)
                 and bool(reply["evidence"].strip()))
        state = "error" if error else "ready" if valid else "invalid"
        with self.db.tx() as c:
            c.execute("UPDATE verifications SET state=?, answer=? WHERE assignment_id=? AND expected_token=? "
                      "AND chat_sid=? AND thread=? AND sender=? AND state='pending' AND EXISTS "
                      "(SELECT 1 FROM spawns s WHERE s.claim_id=assignment_id AND s.letter_id=? AND s.session_id=? "
                      "AND s.spawn_kind='checker' AND s.state='opened' AND s.thread=verifications.thread "
                      "AND s.thread NOT IN (SELECT thread FROM purged) AND s.letter_id NOT IN (SELECT id FROM purged_messages))",
                      (state, text if state == "ready" else None, entry.get("claim_id"), token, sid, entry.get("thread"),
                       entry.get("parent"), entry.get("letter_id"), agent))
        if state == "ready" and (not self._started or self._delivery_ready):
            self._drain_checker_notes()

    def _drain_checker_notes(self):
        if not self.db.one("SELECT 1 FROM verifications WHERE state='ready'"):
            return
        ready = None
        with self.db.tx() as c:
            for row in c.execute("SELECT v.*, s.session_id FROM verifications v JOIN spawns s ON s.claim_id=v.assignment_id "
                                 "WHERE v.state='ready' AND s.state='opened' AND s.thread NOT IN (SELECT thread FROM purged) "
                                 "AND s.letter_id NOT IN (SELECT id FROM purged_messages)").fetchall():
                rid = "check-" + row["assignment_id"]
                if self.client.pending(rid):
                    continue
                result = self.client.result(rid)
                if result is None:
                    if ready is None:
                        ready = self.client.mail_ready()
                    if ready:
                        body = {"id": rid, "kind": "note", "thread": row["thread"], "from": f"{self.host}/{row['session_id']}",
                                "to": row["sender"], "text": row["answer"]}
                        self.client.enqueue("messages", self.client.session_message(body))
                elif result[0] == 200 and result[1].get("id") == rid and result[1].get("thread") == row["thread"]:
                    c.execute("UPDATE verifications SET state='sent', answer=NULL WHERE assignment_id=?", (row["assignment_id"],))
                else:
                    c.execute("UPDATE verifications SET state='refused' WHERE assignment_id=?", (row["assignment_id"],))

    def _on_chat_event(self, ev: dict) -> None:
        kind, sid, pid = ev.get("kind"), str(ev.get("sid") or ""), ev.get("pid")
        if kind == "rekey":
            new = str(ev.get("new") or "")
            if SID_RE.fullmatch(new):
                self._invalidate_registry()
                self._migrate_chat(sid, new)
                self._aliases[sid] = new
            return
        sid = self._aliases.get(sid, sid)
        if kind == "write_failed":
            for tok in ev.get("tokens") or []:
                self._settle_chat(tok, "held", "chat_input_unacknowledged")
            return
        if kind == "dropped":
            # Stop (or a follow-up that could not start) dropped inputs svc_chat had accepted as queued: they never
            # reached any process. Back to the inbox, never re-injected automatically (the human stopped the chat).
            for tok in [t for t in (ev.get("tokens") or []) if t]:
                self._settle_chat(tok, 'held', ev.get('reason') or 'dropped', sid)
            return
        if kind == "retry_failed":
            # A failed auto-resume has no new process ID.
            self._chat_event(sid, "failed", str(ev.get("error") or "auto-resume failed")[:RECAP_MAX], None,
                             {"t0": ev.get("t")})
            return
        if not isinstance(pid, int):
            return
        pid = ev.get("turn_id") or pid  # older emitters have only a pid
        if kind == "input":
            seq = int(ev.get("seq") or 1)
            p = self._proc(pid, sid, ev.get("t"))
            # One stdin message may carry several merged inputs (a follow-up turn): every token is correlated with
            # that message's single replay ack. Older events carry only `token`.
            # None entries are human inputs (they count as cause "human" at exit, never as an injection).
            toks = ev.get("tokens")
            frame = list(toks) if isinstance(toks, list) and toks else [ev.get("token")]
            if seq == 1:
                p["verification_input"] = frame[0] if len(frame) == 1 and not p["inputs"] else None
            p["inputs"][seq] = frame
            if seq == 1:
                p["t0"] = ev.get("t")
                input_tokens = [t for t in p["inputs"][1] if t]
                if input_tokens and all(t in self._watchdog_tokens for t in input_tokens):
                    # Our own nudge is not fresh work: preserve its budget and deduplication epoch.
                    self._watchdog_tokens.difference_update(input_tokens)
                else:
                    self._watchdog_epoch[p["sid"]] = self._watchdog_epoch.get(p["sid"], 0) + 1
                    self._watchdog_count[p["sid"]] = 0
                win = self._windows.setdefault(p["sid"], [])
                win.append([float(ev.get("t") or time.time()), None])
                del win[:-50]
                self._chat_event(p["sid"], "turn_started", None, None, p)
            return
        known_turn = pid in self._procs
        p = self._proc(pid, sid, ev.get("t"))
        if kind == "ack":
            acked = int(ev.get("acked") or 0)
            if ev.get("tokens"):
                if acked in p["inputs"] and p["inputs"][acked] != ev["tokens"]:
                    p["inputs"][acked] = [None]
                else:
                    p["inputs"][acked] = ev["tokens"]
                    if not known_turn and acked == 1 and len(ev["tokens"]) == 1:
                        p["verification_input"] = ev["tokens"][0]
            for seq in range(p["acked"] + 1, acked + 1):
                for tok in p["inputs"].get(seq, []):
                    self._ledger_ack(tok)
                    self._settle_chat(tok, 'delivered', sid=sid)
            if acked > p["acked"]:
                p.pop("answer", None)
                p["acked"] = acked
        elif kind == "result":
            # API error (billing / 404 / 5xx) before any real assistant output: is_error even with exit code 0
            if (known_turn and sid == p["sid"] and ev.get("acked") == p["acked"] == 1
                    and p.get("verification_input") and p["inputs"] == {1: [p["verification_input"]]} and self._checker(sid)):
                raw_cli = self._registry()[sid].get("cli")
                cli = "pi" if raw_cli == "pi" else "maki"
                final = ev.get("is_error") is False and ev.get("subtype") in (None, "success") and _completed(ev)
                text = ev.get("result")
                if cli == "pi":
                    final = final and ev.get("pi_settled") is True and bool(p.get("answer"))
                    text = ev.get("result", p.get("answer"))
                    final = final and text == p.get("answer")
                else:
                    final = final and cli == "maki" and p.get("answer") != ""
                self._checker_reply(sid, p["inputs"][1][0], text if isinstance(text, str) else "", not final)
            p.pop("answer", None)
            if ev.get("is_error") and not p.get("real_output"):
                p["api_error"] = p.get("text") or "is_error result"
        elif kind == "assistant_start":
            p.pop("answer", None)
        elif kind == "assistant":
            text = _assistant_text(ev.get("message"))
            if sid == p["sid"] and ev.get("acked") == p["acked"] == 1:
                p["answer"] = text if text and _completed(ev["message"]) and not ev.get("parent_tool_use_id") else ""
            if text:
                p["text"] = text
                if API_ERROR_RE.search(text):
                    return  # an API error message is not the model reading the letter
                p["real_output"] = True
                if not p.get("pinned_failure_cleared") and self._default_boss_card_models(self._read_pool_cfg())[0] is not None:
                    chat_model = (self._registry().get(p["sid"]) or {}).get("model")
                    if isinstance(chat_model, str) and chat_model:
                        self._clear_pinned_failure(chat_model)
                    p["pinned_failure_cleared"] = True
            upto = min(int(ev.get("acked") or 0), p["acked"])  # inputs acknowledged BEFORE this assistant event
            for seq in range(p["read"] + 1, upto + 1):
                for tok in p["inputs"].get(seq, []):
                    self._settle_chat(tok, 'read', sid=sid)
            p["read"] = max(p["read"], upto)
        elif kind == "exit":
            p['inputs'].update(ev.get('mail_inputs') or {})
            acked = max(p['acked'], ev.get('acked') or 0)
            read, message = ev.get('last_mail_assistant') or (0, None)
            if API_ERROR_RE.search(_assistant_text(message)):
                read = 0
            missing = []
            for seq, tokens in p['inputs'].items():
                for tok in tokens:
                    if seq > acked:
                        missing.append(tok)
                    elif seq in (ev.get('mail_inputs') or {}):
                        self._settle_chat(tok, 'delivered', sid=sid)  # repair a missed input/ack event, never retry
                        if seq <= read:
                            self._settle_chat(tok, 'read', sid=sid)
            def settle_missing():
                reason = 'dropped_on_stop' if ev.get('stopped') else 'chat_input_unacknowledged'
                for tok in missing:
                    if not self.db.one("SELECT 1 FROM spawns WHERE token=? AND fallback_error IS NOT NULL", (tok,)):
                        self._settle_chat(tok, 'held', reason, sid)

            self._procs.pop(pid, None)
            if known_turn and ev.get("stopped"):
                with self.db.tx() as c:
                    stopped = c.execute("UPDATE items SET state='stopped' WHERE target=? AND state='pending' AND kind='pipeline'", (sid,))
                if stopped.rowcount:
                    self._scan_pipelines()
            if not known_turn:
                tokens = p["inputs"].get(1, [])
                if (not ev.get("stopped") and not ev.get("retrying") and ev.get("code") not in (0, None)
                        and not message and len(p["inputs"]) == len(tokens) == 1):
                    self._model_fallback(sid, tokens[0], str(ev.get("error") or "exit " + str(ev["code"])))
                settle_missing()
                return
            self._wait_idle.discard(p["sid"])
            for w in self._windows.get(p["sid"], [])[-1:]:
                if w[1] is None:
                    w[1] = float(ev.get("t") or time.time())
            if ev.get("retrying"):
                tokens = p["inputs"].get(1, [])
                if (len(p["inputs"]) == len(tokens) == 1 and tokens[0] == p.get("verification_input")
                        and tokens[0] and ev.get("retry_token") and self._checker(sid)):
                    with self.db.tx() as c:
                        self._checker_retry(c, sid, tokens[0], ev["retry_token"])
                settle_missing()
                return
            exit_error = ev.get("error") or (ev.get("stop_reason") if ev.get("stop_reason") in ("error", "aborted") else None)
            failed = ev.get("code") not in (0, None) or bool(exit_error) or bool(ev.get("transient_error"))
            name = "stopped" if ev.get("stopped") else "failed" if failed else "turn_ended"
            if (not ev.get("stopped") and not p.get("real_output") and (p.get("api_error") or name == "failed")
                    and (not self._checker(sid) or p["inputs"] == {1: [p.get("verification_input")]})):
                if self._model_fallback(p["sid"], next(iter(p["inputs"].get(1, [])), None),
                                        str(p.get("api_error") or exit_error or "exit " + str(ev.get("code")))):
                    settle_missing()
                    return  # retried on the next model: the failed attempt makes no peer note
                if self._default_boss_card_models(self._read_pool_cfg())[0] is not None:
                    chat_model = (self._registry().get(p["sid"]) or {}).get("model")
                    if isinstance(chat_model, str) and chat_model:
                        self._record_pinned_failure(chat_model)
            settle_missing()
            causes: set[str] = set()
            peers: set[str] = set()
            for tok in [t for toks in p["inputs"].values() for t in toks]:
                inj = self._injection(tok)
                causes.add(inj["cause"] if inj is not None else "human")
                if inj is not None:
                    peers |= set(_jl(inj["peers"], []))
            suppress = None
            if p["inputs"] and causes == {"note"}:
                if len(peers) != 1:
                    return  # a note-only turn caused by several peers: no turn note to anyone (echo break)
                suppress = next(iter(peers))
            self._chat_event(p["sid"], name, p["text"][:RECAP_MAX] or None, suppress, p)

    def _chat_event(self, sid: str, event: str, recap: Optional[str], suppress: Optional[str], p: dict) -> None:
        entry = self._registry().get(sid) or {}
        sid = entry.get("mail_sid", sid)
        body: dict[str, Any] = {"id": "ce-" + _h(sid, p.get("t0"), event), "session_address": f"{self.host}/{sid}",
                                "event": event}
        if event == "session_ended":
            body["epoch"], open_from = self._epoch(sid, body["id"])
            if open_from is not None:
                body["open_from"] = open_from
        else:
            body["epoch"] = self._epoch(sid)
        if recap:
            body["recap"] = recap
        if suppress:
            body["suppress_peer"] = suppress
        if isinstance(entry.get("thread"), str) and THREAD_RE.match(entry["thread"]):
            body["thread"] = entry["thread"]
        # turn_started gets its own collapse key: a pending turn_ended in the outbox is never replaced by it
        phase = "start" if event == "turn_started" else "end"
        self.client.enqueue("events", body, ckey="\x1f".join(("evt", body["session_address"], suppress or "", phase)))

    def _scan_registry(self) -> None:
        """A chat session deleted from the registry -> session_ended (once per epoch)."""
        if self.chat is None:
            return
        self._invalidate_registry()
        try:
            now_ids = {entry.get("mail_sid", sid) for sid, entry in self._registry().items()}
        except (OSError, ValueError) as exc:
            self._st["registry_error"] = str(exc) or type(exc).__name__
            self._last.pop("healthy", None)
            self._surrender_wakes()
            self._err("chat registry", exc)
            return
        self._st.pop("registry_error", None)
        if self._reg_known is not None:
            for sid in self._reg_known - now_ids - self._aliases.keys():
                epoch = self._epoch(sid)
                if self.db.once(f"end:{sid}:{epoch}"):
                    self.db.once(f"end:{sid}")  # retain suppression of this chat's per-turn spool hooks
                    closed, open_from = self._epoch(sid, f"registry:{epoch}")
                    body = {"id": "ce-" + _h(sid, "session_ended", epoch),
                            "session_address": f"{self.host}/{sid}", "event": "session_ended", "epoch": closed}
                    if open_from is not None:
                        body["open_from"] = open_from
                    self.client.enqueue("events", body)
        self._reg_known = now_ids

    # ------------------------------------------------------------------ pipeline-completion re-prompt
    def _pipeline_chat(self, snap: dict, first_seen: float) -> Optional[str]:
        """The chat session that launched a pipeline: the snapshot's session_id when it is a chat session, else
        the only chat whose cwd matches and whose turn was running when the pipeline first appeared."""
        sid = snap.get("chat_sid") or snap.get("session_id") or snap.get("sessionId")
        if isinstance(sid, str):
            current = self._chat_sid(sid)
            if current:
                return current
        cwd = snap.get("cwd")
        if not isinstance(cwd, str):
            return None
        real = os.path.realpath(cwd)
        cands = []
        for csid, e in self._registry().items():
            if not (isinstance(e, dict) and isinstance(e.get("cwd"), str) and os.path.realpath(e["cwd"]) == real):
                continue
            for start, end in self._windows.get(csid, []):
                if start - 1 <= first_seen <= (end + self.pipeline_scan + 3 if end is not None else float("inf")):
                    cands.append(csid)
                    break
        return cands[0] if len(cands) == 1 else None

    def _scan_pipelines(self) -> None:
        if self.pipelines_dir is None or self.chat is None:
            return
        if self._pipelines_notified is None:
            for item in self.db.q("SELECT key FROM items WHERE state='confirmed' AND kind='pipeline'"):
                self._finish_wake(item['key'])
        try:
            entries = os.scandir(self.pipelines_dir)
        except (FileNotFoundError, NotADirectoryError):
            return
        with entries:
            if self._pipelines_notified is None:
                self._pipelines_notified = {r["id"] for r in self.db.q("SELECT id FROM pipelines WHERE notified=1")}
            for entry in entries:
                name = entry.name
                if not name.endswith(".json") or name.endswith((".cancel.json", ".relay.json")):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                stale = time.time() - st.st_mtime > self.runner_gone_grace
                seen = self._pipe_seen.get(name)
                if seen and seen[0] == st.st_mtime_ns and (name[:-5] in self._pipelines_notified or not stale
                                                         or time.monotonic() - seen[1] < self.runner_gone_grace):
                    continue
                f = Path(entry.path)
                try:
                    snap = json.loads(f.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(snap, dict):
                    try:
                        if not self._pipeline_snapshot(f, snap, stale) or f in self._wake_files:
                            self._pipe_seen.pop(name, None)
                            continue
                    except (OSError, ValueError) as exc:
                        self._pipe_seen.pop(name, None)
                        self._err("pipeline report", exc)
                        continue
                    self._pipe_seen[name] = (st.st_mtime_ns, time.monotonic())
        if not self.ready():
            self._surrender_wakes()

    def _pipeline_snapshot(self, f: Path, snap: dict, stale: bool) -> bool:
        pid = str(snap.get("pipelineId") or f.stem)
        if not ID_RE.fullmatch(pid) or pid != f.stem or ":" in pid:
            return False
        status, terminal = self._effective_pipeline_status(f, snap, stale=stale)
        row = self.db.one("SELECT * FROM pipelines WHERE id=?", (pid,))
        now = time.time()
        owner = snap.get("chat_sid") or (row and row["chat_sid"])
        if owner:
            if not isinstance(owner, str) or not SID_RE.fullmatch(owner):
                return False
            chat_sid = self._chat_sid(owner)
            if not chat_sid:
                return False
        else:
            chat_sid = self._pipeline_chat(snap, row["first_seen"] if row else now) if not terminal or row and not row["notified"] else None
        entry = self._registry().get(chat_sid) if terminal and chat_sid else None
        if terminal and chat_sid and entry is None:
            return False
        wake = entry is not None and entry.get("spawn_kind") != "checker"
        stopped = wake and self._chat_stopped(chat_sid)
        if wake:
            owner = snap.get("chat_sid") or entry.get("mail_sid", chat_sid)
            gen = _terminal_gen(snap, status)
            key = f"pipeline:{pid}:{_h(owner, gen)}"
        else:
            key = None
        if not wake and f in self._wake_files:
            self._surrender_wakes([f])
        with self._wake_lock, _report_lock(f) if wake else nullcontext():
            if wake and json.loads(f.read_text()) != snap:
                return False
            notified = bool(terminal and not chat_sid)
            with self.db.tx() as c:
                if row and row["wake_key"] and row["wake_key"] != key:
                    c.execute("UPDATE items SET state='dropped' WHERE key=? AND state IN ('pending','claimed','awaiting')",
                              (row["wake_key"],))
                if wake:
                    item = c.execute("SELECT n,state FROM items WHERE kind='pipeline' AND key=? ORDER BY n DESC LIMIT 1",
                                     (key,)).fetchone() if row and row['wake_key'] == key else None
                    state = item["state"] if item else None
                    claim = _sidecar(f, ".wake")
                    report = _sidecar(f, ".reported")
                    def matches(doc):
                        return doc.get("owner_sid") == owner and doc.get("terminalGen") == gen
                    notified = bool(matches(report) and report.get("reported_at"))
                    if not notified and matches(claim) and claim.get('publisher') == 'cli' and _pid_alive(claim.get('pid')):
                        return False
                    if not notified and state in ("confirmed", "sent"):
                        _write_sidecar(f, ".reported", dict(owner_sid=owner, terminalGen=gen, reported_at=int(now * 1000)))
                        notified = True
                    if stopped and not notified and state not in ("awaiting", "claimed"):
                        if item:
                            c.execute("UPDATE items SET state='stopped' WHERE n=?", (item["n"],))
                        state = "stopped"
                    if notified or state == "stopped":
                        if matches(claim) and claim.get("token") == key:
                            f.with_suffix(".wake").unlink(missing_ok=True)
                        self._wake_files.discard(f)
                        if notified:
                            c.execute("UPDATE items SET state='sent' WHERE kind='pipeline' AND key=?", (key,))
                    else:
                        if state not in ("pending", "claimed", "awaiting"):
                            ptext = _pipeline_text(pid, status, snap)
                            if svc_goals is not None:
                                try:
                                    aliases = tuple(x for x in (entry.get("mail_sid"), *(entry.get("aliases") or [])) if isinstance(x, str))
                                    goal = svc_goals.record_pipeline_event(
                                        chat_sid, pid, status, aliases=aliases,
                                        cwd=snap.get("cwd") or entry.get("cwd"),
                                        db_path=self._goals_db_path(),
                                    )
                                    if goal is not None:
                                        ptext = ptext + "\n" + svc_goals.format_progress_block(goal)
                                except Exception as exc:  # noqa: BLE001
                                    self._err("goal pipeline progress", exc)
                            self._add_item(chat_sid, key, "pipeline", ptext, [], None, tx=c)
                            self._st["reprompts_total"] += 1
                        if self.ready() and chat_sid not in self._wait_idle:
                            self._reserve_wake(f, owner, gen, key, claim)
                c.execute("INSERT INTO pipelines(id,status,chat_sid,first_seen,notified,wake_key) VALUES (?,?,?,?,?,?) "
                          "ON CONFLICT(id) DO UPDATE SET status=excluded.status, chat_sid=COALESCE(excluded.chat_sid,pipelines.chat_sid), "
                          "notified=excluded.notified, wake_key=excluded.wake_key", (pid, status, chat_sid, now, int(notified), key))
        if not terminal and chat_sid and row is None:
            self._watchdog_count[chat_sid] = 0
            if svc_goals is not None:
                try:
                    svc_goals.record_pipeline_event(
                        chat_sid, pid, status or "running",
                        cwd=snap.get("cwd"), db_path=self._goals_db_path(),
                    )
                except Exception as exc:  # noqa: BLE001
                    self._err("goal pipeline start", exc)
        if self._pipelines_notified is not None:
            if notified:
                self._pipelines_notified.add(pid)
            else:
                self._pipelines_notified.discard(pid)
        return not wake or notified or state == 'stopped' or f in self._wake_files

    def _reserve_wake(self, f, owner, gen, key, claim):
        now = int(time.time() * 1000)
        if (claim.get('watcher') != self.owner or claim.get('token') != key or claim.get('expires_at', 0) <= now
                or now - claim.get('ready_at', 0) >= self.pipeline_scan * 1000):
            remaining = self._health_window - (time.monotonic() - self._last['healthy'])
            _write_sidecar(f, '.wake', dict(owner_sid=owner, terminalGen=gen, pid=os.getpid(), token=key,
                                           watcher=self.owner, ready_at=now, expires_at=now + int(remaining * 1000)))
        self._wake_files.add(f)

    def _wake_current(self, item):
        if not self.ready():
            return False
        pid = item["key"].split(":")[1]
        f = self.pipelines_dir / (pid + ".json")
        try:
            snap = json.loads(f.read_text())
            if not self._pipeline_snapshot(f, snap, time.time() - f.stat().st_mtime > self.runner_gone_grace):
                return False
            claim = _sidecar(f, '.wake')
            if (not self.ready() or claim.get('watcher') != self.owner or claim.get('token') != item['key']
                    or claim.get('expires_at', 0) <= time.time() * 1000):
                return False
        except (OSError, ValueError) as exc:
            self._err("pipeline reservation", exc)
            return False
        return bool(self.db.one("SELECT 1 FROM pipelines WHERE id=? AND wake_key=? AND notified=0 AND chat_sid=?",
                                (pid, item["key"], item["target"]))) and not self._chat_stopped(item["target"])

    def _has_waking_item(self, sid: str) -> bool:
        """An unheld waking item is queued (or being handed over) for `sid`. Quiet peer/receipt items wait
        indefinitely for the next wake and held items wait for the human: neither will ever wake the session."""
        marks = ",".join("?" for _ in WAKE_KINDS)
        return bool(self.db.q(
            f"SELECT 1 FROM items WHERE target=? AND state IN ('pending','claimed','awaiting') AND hold=0 AND kind IN ({marks})"
            " LIMIT 1", (sid, *sorted(WAKE_KINDS))))

    def _has_active_pipeline(self, sid: str) -> bool:
        return bool(self.db.q(
            "SELECT id FROM pipelines WHERE chat_sid=? AND status NOT IN ('completed','cancelled') "
            "AND status NOT LIKE 'failed%'", (sid,)))

    def _resume_interrupted_on_start(self) -> None:
        if self.chat is None or not hasattr(self.chat, "list_interrupted_on_restart"):
            return
        try:
            interrupted = self.chat.list_interrupted_on_restart() or []
        except Exception as exc:  # noqa: BLE001
            self._err("restart recovery", exc)
            return
        for raw_sid in interrupted:
            sid = str(raw_sid or "").strip()
            if not sid or self._checker(sid) or self._chat_busy(sid) or self._chat_stopped(sid):
                continue
            if self._has_waking_item(sid) or self._has_active_pipeline(sid):
                continue  # real work will wake it, or a detached pipeline is still running and will re-prompt it
            text = (
                "[SantaClaude Restart Recovery] This chat session was interrupted by a dashboard restart. "
                f"{_PROMPTS['recovery']}"
            )
            key = f"restart_recovery:{sid}:{self.owner}"
            self._add_item(sid, key, "alert", text, [], None, once=key)

    def _read_open_view(self, what: str, params: dict) -> Optional[dict]:
        """A fresh PO view, or None when the PO is unreachable, refuses, or serves a stale cache (fail closed)."""
        try:
            if what == "thread":
                params = {**params, "exclude_peer": "1"}
            code, view = self.client.read_full(what, params, timeout=2.0, cache=False)
        except Exception:  # noqa: BLE001
            return None
        if code != 200 or not isinstance(view, dict) or view.get("stale"):
            return None
        return view

    def _coordinator_stalled_thread(self, sid: str, threads: list[dict]) -> Optional[str]:
        """An open thread this coordinator (no mail thread of its own) opened whose latest non-peer message is a
        peer's reply it never answered. A thread whose latest word is the coordinator's own request is a legitimate
        wait on a busy child boss, never a stall."""
        my_addr = f"{self.host}/{sid}"
        for t in threads:
            if not isinstance(t, dict) or t.get("from") != my_addr or t.get("status") not in OPEN_THREAD_STATUSES:
                continue
            tid = t.get("thread")
            if not isinstance(tid, str) or not THREAD_RE.match(tid):
                continue
            view = self._read_open_view("thread", {"thread": tid})
            if view is None:
                continue
            th = view.get("thread") or {}
            if not isinstance(th, dict) or th.get("status") not in OPEN_THREAD_STATUSES:
                continue
            msgs = [m for m in (view.get("messages") or []) if isinstance(m, dict) and m.get("kind") not in PEER_KINDS]
            if msgs and msgs[-1].get("from") and msgs[-1].get("from") != my_addr and msgs[-1].get("kind") != "started":
                return tid
        return None

    def _check_goal_watchdog(self) -> None:
        if svc_goals is None or self.chat is None:
            return
        try:
            reg = self._registry()
        except (OSError, ValueError):
            return

        def _last_ts(sid: str) -> Optional[float]:
            entry = reg.get(sid)
            last_ts: Optional[float] = None
            raw_upd = entry.get("updated") if isinstance(entry, dict) else None
            if isinstance(raw_upd, (int, float)):
                last_ts = float(raw_upd)
            for _, end in self._windows.get(sid, []):
                if isinstance(end, (int, float)) and (last_ts is None or float(end) > last_ts):
                    last_ts = float(end)
            return last_ts

        try:
            due = svc_goals.evaluate_goal_nudges(
                time.time(),
                is_busy=self._chat_busy,
                is_stopped=self._chat_stopped,
                is_checker=self._checker,
                has_active_pipeline=self._has_active_pipeline,
                has_waking_item=self._has_waking_item,
                session_last_ts=_last_ts,
                session_exists=lambda sid: isinstance(reg.get(sid), dict),
                db_path=self._goals_db_path(),
            )
        except Exception as exc:  # noqa: BLE001
            self._err("goal watchdog", exc)
            return
        for item in due:
            self._add_item(item["session_id"], item["key"], "alert", item["text"], [], None)

    def _check_stall_watchdog(self) -> None:
        if self.stall_watchdog_s <= 0 or self.chat is None:
            return
        now = time.time()
        reg = self._registry()
        can_read = hasattr(self.client, "read_full")
        open_threads: Optional[list[dict]] = None  # fetched lazily, once per sweep, only for coordinators
        for sid, entry in list(reg.items()):
            if not isinstance(entry, dict) or entry.get("spawn_kind") == "checker":
                continue
            thread = entry.get("thread")
            if not isinstance(thread, str) or not THREAD_RE.match(thread):
                thread = None
            if entry.get("done") or entry.get("failed") or entry.get("closed") or entry.get("recipient_gone"):
                continue
            if self._chat_busy(sid) or self._chat_stopped(sid):
                continue
            if svc_goals is not None:
                try:
                    ag = svc_goals.active_goal_for_session(sid, db_path=self._goals_db_path())
                    if ag is not None and ag.get("status") == "active" and ag.get("auto_continue"):
                        continue  # goal watchdog already manages this session; avoid dual-watchdog collision
                except Exception:
                    pass
            last_ts: Optional[float] = None
            raw_upd = entry.get("updated")
            if isinstance(raw_upd, (int, float)):
                last_ts = float(raw_upd)
            for _, end in self._windows.get(sid, []):
                if isinstance(end, (int, float)) and (last_ts is None or float(end) > last_ts):
                    last_ts = float(end)
            if last_ts is None or (now - last_ts) < self.stall_watchdog_s:
                continue
            if self._has_active_pipeline(sid) or self._has_waking_item(sid):
                continue
            count = self._watchdog_count.get(sid, 0)
            if count >= self.stall_watchdog_max_nudges:
                continue
            if thread is None:
                # A coordinator started by the human (no mail thread) can still own open outgoing threads.
                if not can_read:
                    continue
                if open_threads is None:
                    body = self._read_open_view("threads", {"host": self.host, "limit": 100})
                    raw = (body or {}).get("threads")
                    open_threads = [t for t in raw if isinstance(t, dict)] if isinstance(raw, list) else []
                thread = self._coordinator_stalled_thread(entry.get("mail_sid", sid), open_threads)
                if thread is None:
                    continue
            elif can_read:
                view = self._read_open_view("thread", {"thread": thread})
                if view is None:
                    continue  # PO unreachable/stale: never nudge blindly, retry on the next sweep
                th = view.get("thread") or {}
                if isinstance(th, dict) and th.get("status") in ("done", "failed", "closed", "recipient_gone"):
                    continue
                msgs = [m for m in (view.get("messages") or []) if isinstance(m, dict)]
                my_addr = f"{self.host}/{entry.get('mail_sid', sid)}"
                outgoing = [m for m in msgs if m.get("kind") not in PEER_KINDS and
                            (m.get("from") == my_addr or str(m.get("from") or "").endswith("/" + sid))]
                if outgoing and outgoing[-1].get("kind") in ("done", "failed", "blocked"):
                    continue
            epoch = self._watchdog_epoch.get(sid, 0)
            count += 1
            self._watchdog_count[sid] = count
            text = (
                f"[SantaClaude Stall Watchdog #{count}] Session {sid} has been idle for "
                f"{int(now - last_ts)}s with an active non-terminal thread ({thread}) and no running pipeline. "
                f"{_PROMPTS['recovery']} Audit your track backlog: either launch the next pipeline immediately, "
                "reply `done` if all work is complete, or reply `blocked` with the exact unmet dependency."
            )
            self._add_item(sid, f"watchdog:{sid}:{epoch}:{count}", "alert", text, [], None)


def _terminal_gen(snap, status):
    outcomes = [[t.get("id"), t.get("status"), len(t.get("attempts") or []), t.get("headSha"), t.get("finalResult")]
                for t in snap.get("tasks") or [] if isinstance(t, dict)]
    generation = [status, outcomes]
    if snap.get('terminalSeq'):
        generation.append(snap['terminalSeq'])
    return hashlib.sha256(_j(generation).encode("utf-8", "backslashreplace")).hexdigest()


def _sidecar(f, suffix):
    try:
        doc = json.loads(f.with_suffix(suffix).read_text())
        if not isinstance(doc, dict):
            raise ValueError("invalid pipeline sidecar")
        return doc
    except FileNotFoundError:
        return {}


def _write_sidecar(f, suffix, data):
    tmp = f.with_suffix("." + uuid.uuid4().hex + ".tmp")
    try:
        tmp.write_text(_j(data))
        tmp.replace(f.with_suffix(suffix))
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def _report_lock(f):
    lock = f.with_suffix(".lock")
    token = uuid.uuid4().hex
    stage = f.with_suffix("." + token + ".lock")
    stage.mkdir(mode=0o700)
    try:
        (stage / "owner.json").write_text(_j(dict(pid=os.getpid(), token=token)))
        try:
            stage.rename(lock)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            owner = json.loads((lock / "owner.json").read_text())
            if not _pid_alive(owner.get("pid")) and re.fullmatch("[a-f0-9-]+", owner.get("token", "")):
                lock.rename(f.with_suffix(".lock.dead-" + owner["token"]))
            raise
        try:
            yield
        finally:
            lock.rename(stage)
    finally:
        (stage / "owner.json").unlink(missing_ok=True)
        stage.rmdir()


def _pipeline_text(pid: str, status: str, snap: dict) -> str:
    tasks = [t for t in snap.get("tasks") or [] if isinstance(t, dict)]
    lines = [_MAIL["completionHeader"].format(pid=pid, status=status, name=snap.get("name") or pid, count=len(tasks))]
    for t in tasks[:20]:
        tail = [str(x).strip() for x in (t.get("live_log") or []) if str(x).strip()]
        lines.append(f"  {t.get('id')}  {str(t.get('status') or '').upper()}  {t.get('model') or '-'}"
                     + (f" — {tail[-1][:160]}" if tail and t.get("status") != "completed" else ""))
    lines.append(_MAIL["completion"].format(verification=_PROMPTS["verification"]))
    return "\n".join(lines)
