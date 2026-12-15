"""Authority store: SQLite (WAL) holds policy, approval state and audit.

Design rule that the whole security model rests on:
  SQLite is the AUTHORITY. Qdrant/mem0 is only a retrieval INDEX.
  Every read path (search/get/list/export) re-validates each candidate row
  against SQLite before it is returned, so a stale, failed or malicious index
  write can never surface a pending, rejected, superseded or deleted memory.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional

from .gate import schema as gate_schema
from .paths import SERVICE_ROOT

DB_PATH = os.environ.get("WM_DB_PATH", str(SERVICE_ROOT / "var/authority.db"))

_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS hosts (
    host_id           TEXT PRIMARY KEY,
    tailscale_ip      TEXT,
    key_salt          TEXT NOT NULL,
    key_hash          TEXT NOT NULL,
    allowed_projects  TEXT NOT NULL DEFAULT '[]',   -- JSON list; '["*"]' never allowed
    can_admin         INTEGER NOT NULL DEFAULT 0,   -- admin is NOT grantable by a host
    created_at        REAL NOT NULL,
    revoked_at        REAL
);

CREATE TABLE IF NOT EXISTS run_tokens (
    token_id     TEXT PRIMARY KEY,
    token_salt   TEXT NOT NULL,
    token_hash   TEXT NOT NULL,
    host_id      TEXT NOT NULL,
    project      TEXT NOT NULL,
    role         TEXT NOT NULL,
    run_id       TEXT NOT NULL,
    permissions  TEXT NOT NULL,                     -- JSON list subset of read/propose
    issued_at    REAL NOT NULL,
    expires_at   REAL NOT NULL,
    revoked_at   REAL
);
CREATE INDEX IF NOT EXISTS idx_run_tokens_host ON run_tokens(host_id);

CREATE TABLE IF NOT EXISTS memories (
    mem_id        TEXT PRIMARY KEY,
    scope         TEXT NOT NULL,                    -- 'shared' | 'project'
    project       TEXT,                             -- NULL iff scope='shared'
    kind          TEXT NOT NULL,                    -- preference | fact | decision
    text          TEXT NOT NULL,
    status        TEXT NOT NULL,                    -- pending|approved|rejected|superseded|deleted
    revision      INTEGER NOT NULL DEFAULT 1,
    lineage_id    TEXT NOT NULL,                    -- stable across revisions
    superseded_by TEXT,
    source_host   TEXT,
    source_role   TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    approved_by   TEXT,
    approved_at   REAL,
    vector_id     TEXT,                             -- Qdrant point id, if indexed
    indexed       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mem_status ON memories(status);
CREATE INDEX IF NOT EXISTS idx_mem_project ON memories(project, status);
CREATE INDEX IF NOT EXISTS idx_mem_lineage ON memories(lineage_id);

CREATE TABLE IF NOT EXISTS audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    actor_host  TEXT,
    actor_role  TEXT,
    actor_kind  TEXT,                               -- host|run|admin|anon
    project     TEXT,
    action      TEXT NOT NULL,
    target      TEXT,
    ok          INTEGER NOT NULL,
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);

CREATE TABLE IF NOT EXISTS admin_keys (
    key_id     TEXT PRIMARY KEY,
    key_salt   TEXT NOT NULL,
    key_hash   TEXT NOT NULL,
    label      TEXT,
    created_at REAL NOT NULL,
    revoked_at REAL
);

-- Interactive chat principals: long-lived machine credentials for chat
-- sessions. They are deliberately NOT hosts (no minting, no enrollment)
-- and NOT run tokens (no project binding, no TTL tied to a worker run):
-- a chat key grants shared-scope read + shared-scope proposal only.
CREATE TABLE IF NOT EXISTS chat_keys (
    key_id     TEXT PRIMARY KEY,
    key_salt   TEXT NOT NULL,
    key_hash   TEXT NOT NULL,
    label      TEXT,
    host_id    TEXT,                                -- owning member host, for audit
    created_at REAL NOT NULL,
    revoked_at REAL
);
CREATE INDEX IF NOT EXISTS idx_chat_keys_host ON chat_keys(host_id);
"""


def connect() -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is None:
            os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
            _conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30.0)
            _conn.row_factory = sqlite3.Row
            _conn.execute("PRAGMA journal_mode=WAL")
            _conn.execute("PRAGMA synchronous=FULL")
            _conn.execute("PRAGMA foreign_keys=ON")
            _conn.executescript(SCHEMA + gate_schema.SQL)
            gate_schema.migrate(_conn)
            _conn.commit()
            with contextlib.suppress(OSError):
                os.chmod(DB_PATH, 0o600)
        return _conn


@contextlib.contextmanager
def tx():
    """One locked, atomic transaction.

    Check-and-write MUST happen inside a single tx(); two sequential helper
    calls race even under the process lock because they are separate
    transactions (see python-fastapi-backend pitfall #2).
    """
    conn = connect()
    with _lock:
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def query_all(sql: str, args: Iterable = ()) -> List[sqlite3.Row]:
    conn = connect()
    with _lock:
        return conn.execute(sql, tuple(args)).fetchall()


def query_one(sql: str, args: Iterable = ()) -> Optional[sqlite3.Row]:
    rows = query_all(sql, args)
    return rows[0] if rows else None


# ---------------------------------------------------------------- credentials

def hash_secret(secret: str, salt: str) -> str:
    """PBKDF2 so a stolen DB does not immediately yield usable tokens."""
    return hashlib.pbkdf2_hmac(
        "sha256", secret.encode("utf-8"), salt.encode("utf-8"), 120_000
    ).hex()


def verify_secret(secret: str, salt: str, expected_hash: str) -> bool:
    """Constant-time credential check.

    `==` on the hex digest leaks a byte-wise timing signal; compare_digest does
    not. Always use this instead of comparing hash_secret() output directly.
    """
    return hmac.compare_digest(hash_secret(secret, salt), expected_hash or "")


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def audit(
    action: str,
    ok: bool,
    actor_host: Optional[str] = None,
    actor_role: Optional[str] = None,
    actor_kind: str = "anon",
    project: Optional[str] = None,
    target: Optional[str] = None,
    detail: Optional[Dict[str, Any]] = None,
) -> None:
    """Structured audit. Never store secrets: callers pass IDs, never tokens."""
    payload = json.dumps(detail, ensure_ascii=False)[:2000] if detail else None
    conn = connect()
    with _lock:
        conn.execute(
            "INSERT INTO audit (ts, actor_host, actor_role, actor_kind, project,"
            " action, target, ok, detail) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                time.time(),
                actor_host,
                actor_role,
                actor_kind,
                project,
                action,
                target,
                1 if ok else 0,
                payload,
            ),
        )
        conn.commit()
