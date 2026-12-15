"""SantaClaude Project Goal & Auto-Continue Engine (0% -> 100%).

Provides a deterministic SQLite WAL ledger of project goals and acyclic milestone DAGs,
HTTP service handlers (`/api/svc/goals/*`), compact progress snapshots injected on
pipeline completion, and a Goal Auto-Continue Watchdog (with grace period and circuit
breaker) that keeps Boss sessions moving toward 100% completion even without an Agent Mail
thread or a human at the keyboard.

Importing this module has zero side effects: it never opens ~/.santawork/goals.db or
starts background threads on import.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from svc_common import ServiceError  # noqa: E402

try:
    from boss_policy import load_prompts as _load_prompts
except Exception:  # pragma: no cover - fallback if scripts not on path
    _load_prompts = None  # type: ignore[assignment]

log = logging.getLogger("santaclaude.goals")

GOALS_DB_ENV = "SANTA_GOALS_DB"
GOAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MILESTONE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
PIPELINE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$")

GOAL_STATUSES = frozenset({"active", "paused", "blocked", "done", "cancelled"})
OPEN_GOAL_STATUSES = frozenset({"active", "paused", "blocked"})
MILESTONE_STATUSES = frozenset({"pending", "in_progress", "verified", "done", "blocked", "skipped"})
DONE_MILESTONE_STATUSES = frozenset({"done", "verified"})
SATISFIED_DEP_STATUSES = frozenset({"done", "verified", "skipped"})
MILESTONE_KINDS = frozenset({"work", "verify", "review", "deploy"})
TERMINAL_PIPELINE_STATUSES = frozenset({"completed", "failed", "cancelled"})

DEFAULT_GRACE_S = 90
MIN_GRACE_S = 30
MAX_GRACE_S = 3600
DEFAULT_MAX_NUDGES = 5
MIN_MAX_NUDGES = 1
MAX_MAX_NUDGES = 20
MAX_EVENTS_PER_GOAL = 200
MAX_MILESTONES_PER_GOAL = 100

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS goals (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        project TEXT NOT NULL,
        cwd TEXT NOT NULL,
        owner_chat_sid TEXT,
        status TEXT NOT NULL,
        blocked_reason TEXT,
        auto_continue INTEGER NOT NULL DEFAULT 1,
        grace_seconds INTEGER NOT NULL DEFAULT 90,
        max_nudges INTEGER NOT NULL DEFAULT 5,
        nudges_sent INTEGER NOT NULL DEFAULT 0,
        last_progress_at REAL NOT NULL,
        last_nudge_at REAL,
        require_review INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        completed_at REAL
    )""",
    "CREATE INDEX IF NOT EXISTS goals_status_idx ON goals(status)",
    "CREATE INDEX IF NOT EXISTS goals_owner_idx ON goals(owner_chat_sid, status)",
    "CREATE INDEX IF NOT EXISTS goals_cwd_idx ON goals(cwd, status)",
    """CREATE TABLE IF NOT EXISTS milestones (
        goal_id TEXT NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
        id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        title TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'work',
        status TEXT NOT NULL DEFAULT 'pending',
        depends_on TEXT NOT NULL DEFAULT '[]',
        acceptance TEXT NOT NULL DEFAULT '',
        evidence TEXT NOT NULL DEFAULT '',
        pipeline_ids TEXT NOT NULL DEFAULT '[]',
        blocked_reason TEXT,
        updated_at REAL NOT NULL,
        PRIMARY KEY (goal_id, id)
    )""",
    "CREATE INDEX IF NOT EXISTS milestones_goal_seq_idx ON milestones(goal_id, seq)",
    """CREATE TABLE IF NOT EXISTS goal_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        goal_id TEXT NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
        ts REAL NOT NULL,
        kind TEXT NOT NULL,
        actor TEXT NOT NULL DEFAULT 'system',
        detail TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS goal_events_goal_idx ON goal_events(goal_id, id)",
)

_MIGRATIONS_V2: tuple[tuple[str, str, str], ...] = (
    ("goals", "mail_thread", "TEXT NOT NULL DEFAULT ''"),
    ("milestones", "scope", "TEXT NOT NULL DEFAULT '[]'"),
    ("milestones", "verify_cmd", "TEXT NOT NULL DEFAULT ''"),
    ("milestones", "weight", "INTEGER NOT NULL DEFAULT 1"),
    ("milestones", "target_host", "TEXT NOT NULL DEFAULT ''"),
)

_RUNTIME_LOCK = threading.Lock()
_RUNTIME_CHAT: Any = None
_RUNTIME_PIPELINES_DIR: Path | None = None
_WATCHER_ACTIVE: bool = False
_WAKE_CALLBACK: Callable[[str, str, str], bool] | None = None
_STANDALONE_STOP = threading.Event()
_STANDALONE_THREAD: threading.Thread | None = None
_DB_INIT_DONE: set[str] = set()
_DB_INIT_LOCK = threading.Lock()


def _goal_prompts() -> dict[str, str]:
    defaults = {
        "watchdogHeader": "[SantaClaude Goal Auto-Continue #{n}/{max_nudges}] Project goal '{title}' ({goal_id}) is {percent}% complete ({completed}/{total}) and idle for {idle_s}s with no running pipeline.",
        "watchdogAction": "Review the next unblocked milestone(s) below and immediately launch ALL of them in parallel whenever possible (concurrent tasks with non-overlapping scope, or concurrent pipelines) when scopes and runtime resources do not contend; if they would contend on a shared resource, spin up isolated per-task test resources (ephemeral ports, separate DB/schema/SQLite files, dedicated containers, simulators/emulators, temp dirs) so they still run in parallel, clean them up afterward, and serialize only truly exclusive non-isolatable resources. Update milestone status with `goal milestone <goalId> <milestoneId> --status done --evidence \"...\"`. Stop only after `goal complete <goalId>` reaches 100% or `goal block <goalId> --reason \"...\"` for a genuine blocker.",
        "progressAction": "Update completed milestone evidence via `goal milestone {goal_id} <M#> --status done --evidence \"...\"`, then launch ALL unblocked milestones in parallel whenever possible when scopes/resources do not contend; on shared-resource contention, spin up isolated per-task test resources (ephemeral ports, separate DB/SQLite, containers, simulators/emulators, temp dirs) to stay parallel, clean them up afterward, and serialize only non-isolatable exclusive resources. Close with `goal complete {goal_id}` at 100% or `goal block {goal_id} --reason \"...\"` on a real blocker.",
    }
    if _load_prompts is not None:
        try:
            loaded = _load_prompts()
            sec = loaded.get("goal") if isinstance(loaded, dict) else None
            if isinstance(sec, dict):
                for k, v in sec.items():
                    if isinstance(v, str) and v.strip():
                        defaults[k] = v
        except Exception:  # pragma: no cover - defensive fallback
            pass
    return defaults


def default_db_path(home: Path | str | None = None) -> Path:
    if home is not None:
        return Path(home) / ".santawork" / "goals.db"
    env_path = os.environ.get(GOALS_DB_ENV, "").strip()
    if env_path:
        return Path(os.path.expanduser(env_path))
    return Path(os.environ.get("SANTAWORK_HOME") or (Path.home() / ".santawork")) / "goals.db"


def _resolve_db(db_path: Path | str | None = None, *, home: Path | str | None = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    return default_db_path(home)


def _min_grace() -> int:
    return 1 if os.environ.get("SANTA_GOAL_ALLOW_FAST_GRACE") == "1" else MIN_GRACE_S


def _validate_grace(value: Any) -> int:
    if value is None or value == "":
        env_v = os.environ.get("SANTA_GOAL_WATCHDOG_S", "").strip()
        if env_v:
            try:
                value = int(env_v)
            except ValueError:
                value = DEFAULT_GRACE_S
        else:
            value = DEFAULT_GRACE_S
    if isinstance(value, bool):
        raise ServiceError(400, f"grace_seconds must be an integer, got {value!r}")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ServiceError(400, f"grace_seconds must be an integer, got {value!r}")
    lo = _min_grace()
    if n < lo or n > MAX_GRACE_S:
        raise ServiceError(400, f"grace_seconds must be between {lo} and {MAX_GRACE_S}")
    return n


def _validate_max_nudges(value: Any) -> int:
    if value is None or value == "":
        return DEFAULT_MAX_NUDGES
    if isinstance(value, bool):
        raise ServiceError(400, f"max_nudges must be an integer, got {value!r}")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ServiceError(400, f"max_nudges must be an integer, got {value!r}")
    if n < MIN_MAX_NUDGES or n > MAX_MAX_NUDGES:
        raise ServiceError(400, f"max_nudges must be between {MIN_MAX_NUDGES} and {MAX_MAX_NUDGES}")
    return n


def _validate_weight(value: Any) -> int:
    if value is None or value == "":
        return 1
    if isinstance(value, bool):
        raise ServiceError(400, f"weight must be an integer, got {value!r}")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ServiceError(400, f"weight must be an integer, got {value!r}")
    if n < 1 or n > 100:
        raise ServiceError(400, f"weight must be between 1 and 100, got {n}")
    return n


def _normalize_scope(raw: Any) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        items = [s.strip() for s in raw.split(",") if s.strip()]
    elif isinstance(raw, list):
        if not all(isinstance(s, str) for s in raw):
            raise ServiceError(400, "scope must be a list of strings")
        items = [s.strip() for s in raw if s.strip()]
    else:
        raise ServiceError(400, "scope must be a list of strings")
    return list(dict.fromkeys(s[:240] for s in items))[:50]


def _ensure_db(path: Path) -> None:
    key = str(path)
    if key in _DB_INIT_DONE and path.exists() and path.stat().st_size > 0:
        return
    with _DB_INIT_LOCK:
        if key in _DB_INIT_DONE and path.exists() and path.stat().st_size > 0:
            return
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        conn = sqlite3.connect(str(path), timeout=15.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            for stmt in SCHEMA:
                conn.execute(stmt)
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
            if ver < 2:
                for table, col, ddl in _MIGRATIONS_V2:
                    existing_cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                    if col not in existing_cols:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                conn.execute("PRAGMA user_version=2")
            conn.commit()
        finally:
            conn.close()
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _DB_INIT_DONE.add(key)


@contextmanager
def _connect(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    if write or path.exists():
        _ensure_db(path)
    conn = sqlite3.connect(str(path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if write and conn.in_transaction:
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _jl(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _j(val: Any) -> str:
    return json.dumps(val, separators=(",", ":"), ensure_ascii=False)


def _validate_dag(milestones: list[dict[str, Any]]) -> None:
    """Validate unique milestone IDs, valid depends_on references, and strictly acyclic DAG."""
    by_id: dict[str, list[str]] = {}
    for m in milestones:
        mid = m["id"]
        if mid in by_id:
            raise ServiceError(400, f"duplicate milestone id: {mid!r}")
        deps = m.get("depends_on") or []
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            raise ServiceError(400, f"milestone {mid!r} depends_on must be a list of strings")
        by_id[mid] = list(dict.fromkeys(deps))
    for mid, deps in by_id.items():
        for dep in deps:
            if dep == mid:
                raise ServiceError(400, f"milestone {mid!r} cannot depend on itself")
            if dep not in by_id:
                raise ServiceError(400, f"milestone {mid!r} depends on unknown milestone {dep!r}")
    # 3-color DFS cycle detection: 0=unvisited, 1=visiting, 2=done
    state: dict[str, int] = {mid: 0 for mid in by_id}

    def visit(node: str, trail: list[str]) -> None:
        state[node] = 1
        for dep in by_id[node]:
            st = state[dep]
            if st == 1:
                cycle = " -> ".join([*trail[trail.index(dep):], dep])
                raise ServiceError(400, f"milestone dependency cycle detected: {cycle}")
            if st == 0:
                visit(dep, [*trail, dep])
        state[node] = 2

    for mid in by_id:
        if state[mid] == 0:
            visit(mid, [mid])


def compute_progress(goal: dict[str, Any], milestones: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministically compute completion percentage, unblocked frontier, and 100% gate readiness."""
    ordered = sorted(milestones, key=lambda m: (int(m.get("seq", 0)), str(m.get("id", ""))))
    status_by_id = {m["id"]: m["status"] for m in ordered}
    non_skipped = [m for m in ordered if m["status"] != "skipped"]
    total = len(non_skipped)
    done_ids = [m["id"] for m in non_skipped if m["status"] in DONE_MILESTONE_STATUSES]
    in_progress_ids = [m["id"] for m in non_skipped if m["status"] == "in_progress"]
    blocked_ids = [m["id"] for m in non_skipped if m["status"] == "blocked"]
    remaining_ids = [m["id"] for m in non_skipped if m["status"] not in DONE_MILESTONE_STATUSES]
    completed = len(done_ids)
    total_weight = sum(max(1, int(m.get("weight") or 1)) for m in non_skipped)
    done_weight = sum(max(1, int(m.get("weight") or 1)) for m in non_skipped if m["status"] in DONE_MILESTONE_STATUSES)
    if total == 0 or total_weight == 0:
        percent = 0
    elif completed == total:
        percent = 100
    else:
        percent = min(99, int(round(100.0 * done_weight / total_weight)))

    unblocked: list[dict[str, Any]] = []
    for m in ordered:
        if m["status"] != "pending":
            continue
        deps = m.get("depends_on") or []
        if all(status_by_id.get(dep) in SATISFIED_DEP_STATUSES for dep in deps):
            unblocked.append({
                "id": m["id"],
                "title": m["title"],
                "kind": m.get("kind", "work"),
                "acceptance": m.get("acceptance", ""),
                "verify_cmd": m.get("verify_cmd", ""),
                "scope": m.get("scope", []),
                "target_host": m.get("target_host", ""),
            })

    quality_warnings: list[str] = []
    no_acc = [m["id"] for m in non_skipped if not str(m.get("acceptance") or "").strip()]
    if no_acc:
        quality_warnings.append(f"milestones missing acceptance criteria: {', '.join(no_acc[:8])}")
    no_ev = [m["id"] for m in non_skipped if m["status"] in DONE_MILESTONE_STATUSES and not str(m.get("evidence") or "").strip()]
    if no_ev:
        quality_warnings.append(f"done milestones missing evidence: {', '.join(no_ev[:8])}")
    oversized = [f"{m['id']}({len(m.get('pipeline_ids') or [])})" for m in non_skipped if len(m.get("pipeline_ids") or []) >= 6]
    if oversized:
        quality_warnings.append(f"coarse milestones with many pipelines (consider splitting): {', '.join(oversized[:5])}")

    require_review = bool(goal.get("require_review"))
    review_satisfied = (not require_review) or any(
        m.get("kind") == "review" and m["status"] in DONE_MILESTONE_STATUSES
        for m in non_skipped
    )
    can_complete = bool(total > 0 and completed == total and review_satisfied)
    return {
        "total": total,
        "completed": completed,
        "total_weight": total_weight,
        "completed_weight": done_weight,
        "percent": percent,
        "done": done_ids,
        "in_progress": in_progress_ids,
        "blocked": blocked_ids,
        "remaining": remaining_ids,
        "unblocked": unblocked,
        "unblocked_ids": [u["id"] for u in unblocked],
        "require_review": require_review,
        "review_satisfied": review_satisfied,
        "can_complete": can_complete,
        "quality_warnings": quality_warnings,
    }


def _row_to_milestone(row: sqlite3.Row) -> dict[str, Any]:
    keys = set(row.keys())
    return {
        "id": row["id"],
        "seq": int(row["seq"]),
        "title": row["title"],
        "kind": row["kind"],
        "status": row["status"],
        "depends_on": _jl(row["depends_on"], []),
        "acceptance": row["acceptance"] or "",
        "evidence": row["evidence"] or "",
        "pipeline_ids": _jl(row["pipeline_ids"], []),
        "blocked_reason": row["blocked_reason"],
        "scope": _jl(row["scope"], []) if "scope" in keys else [],
        "verify_cmd": (row["verify_cmd"] or "") if "verify_cmd" in keys else "",
        "weight": max(1, int(row["weight"] or 1)) if "weight" in keys else 1,
        "target_host": (row["target_host"] or "") if "target_host" in keys else "",
        "updated_at": float(row["updated_at"]),
    }


def _row_to_goal(row: sqlite3.Row, milestones: list[dict[str, Any]]) -> dict[str, Any]:
    keys = set(row.keys())
    g: dict[str, Any] = {
        "id": row["id"],
        "title": row["title"],
        "description": row["description"] or "",
        "project": row["project"],
        "cwd": row["cwd"],
        "owner_chat_sid": row["owner_chat_sid"],
        "mail_thread": (row["mail_thread"] or "") if "mail_thread" in keys else "",
        "status": row["status"],
        "blocked_reason": row["blocked_reason"],
        "auto_continue": bool(row["auto_continue"]),
        "grace_seconds": int(row["grace_seconds"]),
        "max_nudges": int(row["max_nudges"]),
        "nudges_sent": int(row["nudges_sent"]),
        "last_progress_at": float(row["last_progress_at"]),
        "last_nudge_at": float(row["last_nudge_at"]) if row["last_nudge_at"] is not None else None,
        "require_review": bool(row["require_review"]),
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
        "completed_at": float(row["completed_at"]) if row["completed_at"] is not None else None,
        "milestones": milestones,
    }
    g["progress"] = compute_progress(g, milestones)
    return g


def _load_goal_tx(conn: sqlite3.Connection, goal_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM goals WHERE id=?", (goal_id,)).fetchone()
    if row is None:
        return None
    ms_rows = conn.execute(
        "SELECT * FROM milestones WHERE goal_id=? ORDER BY seq ASC, id ASC",
        (goal_id,),
    ).fetchall()
    return _row_to_goal(row, [_row_to_milestone(r) for r in ms_rows])


def _append_event_tx(conn: sqlite3.Connection, goal_id: str, kind: str, actor: str, detail: str, now: float) -> None:
    conn.execute(
        "INSERT INTO goal_events(goal_id, ts, kind, actor, detail) VALUES (?,?,?,?,?)",
        (goal_id, now, kind, str(actor or "system")[:64], str(detail or "")[:1000]),
    )
    conn.execute(
        "DELETE FROM goal_events WHERE goal_id=? AND id NOT IN "
        "(SELECT id FROM goal_events WHERE goal_id=? ORDER BY id DESC LIMIT ?)",
        (goal_id, goal_id, MAX_EVENTS_PER_GOAL),
    )


def _normalize_milestones(raw_list: Any, now: float) -> list[dict[str, Any]]:
    if not isinstance(raw_list, list) or not raw_list:
        raise ServiceError(400, "milestones must be a non-empty list")
    if len(raw_list) > MAX_MILESTONES_PER_GOAL:
        raise ServiceError(400, f"at most {MAX_MILESTONES_PER_GOAL} milestones per goal")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_list):
        if not isinstance(item, dict):
            raise ServiceError(400, f"milestone at index {idx} must be an object")
        mid = str(item.get("id") or f"M{idx + 1}").strip()
        if not MILESTONE_ID_RE.fullmatch(mid):
            raise ServiceError(400, f"invalid milestone id: {mid!r}")
        title = str(item.get("title") or "").strip()
        if not title:
            raise ServiceError(400, f"milestone {mid!r} requires a non-empty title")
        kind = str(item.get("kind") or "work").strip().lower()
        if kind not in MILESTONE_KINDS:
            raise ServiceError(400, f"invalid milestone kind {kind!r} (expected: {', '.join(sorted(MILESTONE_KINDS))})")
        status = str(item.get("status") or "pending").strip().lower()
        if status not in MILESTONE_STATUSES:
            raise ServiceError(400, f"invalid milestone status {status!r}")
        deps = item.get("depends_on")
        if deps is None:
            deps = item.get("dependsOn") or []
        if isinstance(deps, str):
            deps = [d.strip() for d in deps.split(",") if d.strip()]
        if not isinstance(deps, list) or not all(isinstance(d, str) and d.strip() for d in deps):
            raise ServiceError(400, f"milestone {mid!r} depends_on must be a list of milestone IDs")
        deps = list(dict.fromkeys(d.strip() for d in deps))
        seq = item.get("seq")
        seq_int = int(seq) if isinstance(seq, int) and not isinstance(seq, bool) else (idx + 1)
        weight_int = _validate_weight(item.get("weight"))
        scope_list = _normalize_scope(item.get("scope"))
        verify_cmd = str(item.get("verify_cmd") or item.get("verifyCmd") or "").strip()[:1000]
        target_host = str(item.get("target_host") or item.get("targetHost") or "").strip()[:64]
        out.append({
            "id": mid,
            "seq": seq_int,
            "title": title[:240],
            "kind": kind,
            "status": status,
            "depends_on": deps,
            "acceptance": str(item.get("acceptance") or "").strip()[:2000],
            "evidence": str(item.get("evidence") or "").strip()[:4000],
            "pipeline_ids": [],
            "blocked_reason": str(item.get("blocked_reason") or "").strip()[:400] or None,
            "scope": scope_list,
            "verify_cmd": verify_cmd,
            "weight": weight_int,
            "target_host": target_host,
            "updated_at": now,
        })
    _validate_dag(out)
    return out


def create_goal(data: dict[str, Any], *, actor: str = "boss", db_path: Path | str | None = None) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ServiceError(400, "request body must be a JSON object")
    title = str(data.get("title") or "").strip()
    if not title:
        raise ServiceError(400, "title is required")
    raw_cwd = str(data.get("cwd") or "").strip()
    if not raw_cwd:
        raise ServiceError(400, "cwd is required")
    cwd = os.path.realpath(os.path.expanduser(raw_cwd))
    project = str(data.get("project") or Path(cwd).name or "project").strip()[:128]
    raw_id = str(data.get("id") or "").strip()
    goal_id = raw_id or f"goal_{secrets.token_hex(6)}"
    if not GOAL_ID_RE.fullmatch(goal_id):
        raise ServiceError(400, f"invalid goal id: {goal_id!r}")
    owner = data.get("owner_chat_sid")
    if owner is not None:
        owner = str(owner).strip() or None
        if owner is not None and not SID_RE.fullmatch(owner):
            raise ServiceError(400, f"invalid owner_chat_sid: {owner!r}")
    auto_continue = 1 if data.get("auto_continue", True) else 0
    require_review = 1 if data.get("require_review", False) else 0
    grace_seconds = _validate_grace(data.get("grace_seconds"))
    max_nudges = _validate_max_nudges(data.get("max_nudges"))
    description = str(data.get("description") or "").strip()[:8000]
    mail_thread = str(data.get("mail_thread") or "").strip()[:128]
    now = time.time()
    milestones = _normalize_milestones(data.get("milestones"), now)
    if data.get("strict"):
        missing_acc = [m["id"] for m in milestones if not m["acceptance"]]
        if missing_acc:
            raise ServiceError(400, f"strict mode: milestones require acceptance criteria: {', '.join(missing_acc)}")
    path = _resolve_db(db_path)
    with _connect(path, write=True) as conn:
        if conn.execute("SELECT 1 FROM goals WHERE id=?", (goal_id,)).fetchone():
            raise ServiceError(409, f"goal {goal_id!r} already exists")
        conn.execute(
            """INSERT INTO goals(id, title, description, project, cwd, owner_chat_sid, mail_thread, status,
               blocked_reason, auto_continue, grace_seconds, max_nudges, nudges_sent,
               last_progress_at, last_nudge_at, require_review, created_at, updated_at, completed_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (goal_id, title[:240], description, project, cwd, owner, mail_thread, "active",
             None, auto_continue, grace_seconds, max_nudges, 0, now, None, require_review, now, now, None),
        )
        for m in milestones:
            conn.execute(
                """INSERT INTO milestones(goal_id, id, seq, title, kind, status, depends_on,
                   acceptance, evidence, pipeline_ids, blocked_reason, scope, verify_cmd, weight, target_host, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (goal_id, m["id"], m["seq"], m["title"], m["kind"], m["status"], _j(m["depends_on"]),
                 m["acceptance"], m["evidence"], _j(m["pipeline_ids"]), m["blocked_reason"],
                 _j(m["scope"]), m["verify_cmd"], m["weight"], m["target_host"], now),
            )
        _append_event_tx(conn, goal_id, "created", actor, f"{title[:160]} ({len(milestones)} milestones)", now)
        created = _load_goal_tx(conn, goal_id)
        assert created is not None
        return created


def update_goal(
    goal_id: str,
    patch: dict[str, Any],
    *,
    actor: str = "boss",
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Update editable goal metadata (title, description, project, cwd, require_review, mail_thread)."""
    gid = str(goal_id or "").strip()
    if not gid or not isinstance(patch, dict):
        raise ServiceError(400, "goal_id and patch object are required")
    path = _resolve_db(db_path)
    if not path.exists():
        raise ServiceError(404, f"goal not found: {gid}")
    now = time.time()
    with _connect(path, write=True) as conn:
        grow = conn.execute("SELECT * FROM goals WHERE id=?", (gid,)).fetchone()
        if grow is None:
            raise ServiceError(404, f"goal not found: {gid}")
        if grow["status"] in ("done", "cancelled"):
            raise ServiceError(409, f"goal {gid!r} is already {grow['status']}; reopen before editing")
        updates: list[str] = ["updated_at=?"]
        params: list[Any] = [now]
        changed: list[str] = []
        if "title" in patch and patch["title"] is not None:
            t = str(patch["title"]).strip()[:240]
            if not t:
                raise ServiceError(400, "goal title cannot be empty")
            updates.append("title=?"); params.append(t); changed.append("title")
        if "description" in patch and patch["description"] is not None:
            updates.append("description=?"); params.append(str(patch["description"]).strip()[:8000]); changed.append("description")
        if "project" in patch and patch["project"] is not None:
            p = str(patch["project"]).strip()[:128]
            if p:
                updates.append("project=?"); params.append(p); changed.append("project")
        if "cwd" in patch and patch["cwd"] is not None:
            raw_cwd = str(patch["cwd"]).strip()
            if raw_cwd:
                updates.append("cwd=?"); params.append(os.path.realpath(os.path.expanduser(raw_cwd))); changed.append("cwd")
        if "require_review" in patch and patch["require_review"] is not None:
            updates.append("require_review=?"); params.append(1 if patch["require_review"] else 0); changed.append("require_review")
        if "mail_thread" in patch and patch["mail_thread"] is not None:
            updates.append("mail_thread=?"); params.append(str(patch["mail_thread"]).strip()[:128]); changed.append("mail_thread")
        params.append(gid)
        conn.execute(f"UPDATE goals SET {', '.join(updates)} WHERE id=?", tuple(params))
        if changed:
            _append_event_tx(conn, gid, "goal_updated", actor, f"updated: {', '.join(changed)}", now)
        updated = _load_goal_tx(conn, gid)
        assert updated is not None
        return updated


def list_goals(
    *,
    status: str = "open",
    project: str | None = None,
    cwd: str | None = None,
    owner_chat_sid: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    path = _resolve_db(db_path)
    if not path.exists():
        return []
    clauses: list[str] = []
    params: list[Any] = []
    st = (status or "open").strip().lower()
    if st == "open":
        clauses.append("status IN ('active','paused','blocked')")
    elif st != "all":
        parts = [p.strip() for p in st.split(",") if p.strip()]
        bad = [p for p in parts if p not in GOAL_STATUSES]
        if bad:
            raise ServiceError(400, f"unknown status filter: {', '.join(bad)}")
        if parts:
            clauses.append(f"status IN ({','.join('?' * len(parts))})")
            params.extend(parts)
    if project:
        clauses.append("LOWER(project)=LOWER(?)")
        params.append(project.strip())
    if cwd:
        clauses.append("cwd=?")
        params.append(os.path.realpath(os.path.expanduser(cwd.strip())))
    if owner_chat_sid:
        clauses.append("owner_chat_sid=?")
        params.append(owner_chat_sid.strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with _connect(path, write=False) as conn:
        rows = conn.execute(
            f"SELECT * FROM goals {where} ORDER BY "
            "CASE status WHEN 'active' THEN 0 WHEN 'blocked' THEN 1 WHEN 'paused' THEN 2 WHEN 'done' THEN 3 ELSE 4 END, "
            "updated_at DESC LIMIT 200",
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            ms_rows = conn.execute(
                "SELECT * FROM milestones WHERE goal_id=? ORDER BY seq ASC, id ASC",
                (row["id"],),
            ).fetchall()
            out.append(_row_to_goal(row, [_row_to_milestone(r) for r in ms_rows]))
        return out


def get_goal(goal_id: str, *, include_events: bool = True, db_path: Path | str | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    gid = str(goal_id or "").strip()
    if not gid:
        raise ServiceError(400, "id is required")
    path = _resolve_db(db_path)
    if not path.exists():
        raise ServiceError(404, f"goal not found: {gid}")
    with _connect(path, write=False) as conn:
        goal = _load_goal_tx(conn, gid)
        if goal is None:
            raise ServiceError(404, f"goal not found: {gid}")
        events: list[dict[str, Any]] = []
        if include_events:
            ev_rows = conn.execute(
                "SELECT id, ts, kind, actor, detail FROM goal_events WHERE goal_id=? ORDER BY id DESC LIMIT 30",
                (gid,),
            ).fetchall()
            events = [dict(r) for r in reversed(ev_rows)]
        return goal, events


def active_goal_for_session(
    sid: str | None,
    *,
    aliases: tuple[str, ...] | list[str] = (),
    cwd: str | None = None,
    statuses: tuple[str, ...] = ("active", "blocked", "paused"),
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Find the highest-priority open goal owned by `sid` (or aliases), else a single unowned goal matching `cwd`."""
    path = _resolve_db(db_path)
    if not path.exists():
        return None
    sids = [s for s in dict.fromkeys([sid, *aliases]) if isinstance(s, str) and s.strip()]
    prio = "CASE status WHEN 'active' THEN 0 WHEN 'blocked' THEN 1 WHEN 'paused' THEN 2 ELSE 3 END"
    marks_st = ",".join("?" * len(statuses))
    with _connect(path, write=False) as conn:
        if sids:
            marks_s = ",".join("?" * len(sids))
            row = conn.execute(
                f"SELECT id FROM goals WHERE owner_chat_sid IN ({marks_s}) AND status IN ({marks_st}) "
                f"ORDER BY {prio}, updated_at DESC LIMIT 1",
                (*sids, *statuses),
            ).fetchone()
            if row is not None:
                return _load_goal_tx(conn, row["id"])
        if cwd:
            real_cwd = os.path.realpath(os.path.expanduser(cwd))
            # Prefer unowned goals first; if multiple open unowned goals exist in the same cwd,
            # pick the highest-priority most recently updated one instead of silently returning None.
            row = conn.execute(
                f"SELECT id FROM goals WHERE owner_chat_sid IS NULL AND cwd=? AND status IN ({marks_st}) "
                f"ORDER BY {prio}, updated_at DESC LIMIT 1",
                (real_cwd, *statuses),
            ).fetchone()
            if row is not None:
                return _load_goal_tx(conn, row["id"])
            # Fallback for non-owner CLI/IDE sessions in the same project cwd when no sid match was found
            if not sids:
                row2 = conn.execute(
                    f"SELECT id FROM goals WHERE cwd=? AND status IN ({marks_st}) "
                    f"ORDER BY {prio}, updated_at DESC LIMIT 1",
                    (real_cwd, *statuses),
                ).fetchone()
                if row2 is not None:
                    return _load_goal_tx(conn, row2["id"])
    return None


def update_milestone(
    goal_id: str,
    milestone_id: str,
    patch: dict[str, Any],
    *,
    actor: str = "boss",
    db_path: Path | str | None = None,
) -> tuple[dict[str, Any], bool]:
    gid = str(goal_id or "").strip()
    mid = str(milestone_id or "").strip()
    if not gid or not mid:
        raise ServiceError(400, "goal_id and milestone_id are required")
    path = _resolve_db(db_path)
    if not path.exists():
        raise ServiceError(404, f"goal not found: {gid}")
    now = time.time()
    with _connect(path, write=True) as conn:
        grow = conn.execute("SELECT * FROM goals WHERE id=?", (gid,)).fetchone()
        if grow is None:
            raise ServiceError(404, f"goal not found: {gid}")
        if grow["status"] in ("done", "cancelled"):
            raise ServiceError(409, f"goal {gid!r} is already {grow['status']}; cannot mutate milestones")
        mrow = conn.execute("SELECT * FROM milestones WHERE goal_id=? AND id=?", (gid, mid)).fetchone()
        if mrow is None:
            raise ServiceError(404, f"milestone {mid!r} not found in goal {gid!r}")

        new_status = patch.get("status")
        if new_status is not None:
            new_status = str(new_status).strip().lower()
            if new_status not in MILESTONE_STATUSES:
                raise ServiceError(400, f"invalid milestone status: {new_status!r}")
        else:
            # Auto-promote pending -> in_progress when linking a pipeline without explicit status
            new_status = "in_progress" if (patch.get("pipeline_id") and mrow["status"] == "pending") else mrow["status"]

        new_title = str(patch["title"]).strip()[:240] if patch.get("title") is not None else mrow["title"]
        if not new_title:
            raise ServiceError(400, "milestone title cannot be empty")
        new_acc = str(patch["acceptance"]).strip()[:2000] if patch.get("acceptance") is not None else mrow["acceptance"]
        new_ev = str(patch["evidence"]).strip()[:4000] if patch.get("evidence") is not None else mrow["evidence"]
        new_kind = str(patch["kind"]).strip().lower() if patch.get("kind") is not None else mrow["kind"]
        if new_kind not in MILESTONE_KINDS:
            raise ServiceError(400, f"invalid milestone kind: {new_kind!r}")
        new_seq = mrow["seq"]
        if patch.get("seq") is not None:
            if isinstance(patch["seq"], bool) or not isinstance(patch["seq"], int):
                raise ServiceError(400, "milestone seq must be an integer")
            new_seq = int(patch["seq"])
        existing_deps = _jl(mrow["depends_on"], [])
        if "depends_on" in patch or "dependsOn" in patch:
            raw_deps = patch["depends_on"] if "depends_on" in patch else patch["dependsOn"]
            if raw_deps is None:
                new_deps: list[str] = []
            elif isinstance(raw_deps, str):
                new_deps = [d.strip() for d in raw_deps.split(",") if d.strip()]
            elif isinstance(raw_deps, list) and all(isinstance(d, str) and d.strip() for d in raw_deps):
                new_deps = list(dict.fromkeys(d.strip() for d in raw_deps))
            else:
                raise ServiceError(400, "depends_on must be a list of milestone IDs")
        else:
            new_deps = existing_deps

        keys_m = set(mrow.keys())
        new_scope = _normalize_scope(patch["scope"]) if "scope" in patch else (_jl(mrow["scope"], []) if "scope" in keys_m else [])
        new_verify = str(patch["verify_cmd"]).strip()[:1000] if "verify_cmd" in patch and patch["verify_cmd"] is not None else (
            str(patch["verifyCmd"]).strip()[:1000] if "verifyCmd" in patch and patch["verifyCmd"] is not None else (mrow["verify_cmd"] if "verify_cmd" in keys_m else "")
        )
        new_weight = _validate_weight(patch["weight"]) if "weight" in patch and patch["weight"] is not None else (max(1, int(mrow["weight"] or 1)) if "weight" in keys_m else 1)
        new_host = str(patch["target_host"]).strip()[:64] if "target_host" in patch and patch["target_host"] is not None else (mrow["target_host"] if "target_host" in keys_m else "")

        # Validate DAG if depends_on changed, and enforce dependency satisfaction when marking done/verified (unless force=True)
        all_rows = conn.execute("SELECT id, status, depends_on FROM milestones WHERE goal_id=?", (gid,)).fetchall()
        if new_deps != existing_deps:
            cand = [{"id": r["id"], "depends_on": new_deps if r["id"] == mid else _jl(r["depends_on"], [])} for r in all_rows]
            _validate_dag(cand)
        if new_status in DONE_MILESTONE_STATUSES and not patch.get("force"):
            st_map = {r["id"]: r["status"] for r in all_rows}
            unsatisfied = [d for d in new_deps if st_map.get(d) not in SATISFIED_DEP_STATUSES]
            if unsatisfied:
                raise ServiceError(409, f"milestone {mid!r} cannot be marked {new_status} before dependencies finish: {', '.join(unsatisfied)}")
            if patch.get("strict") and not new_ev:
                raise ServiceError(400, f"strict mode: evidence is required when marking milestone {mid!r} {new_status}")

        new_reason = mrow["blocked_reason"]
        if "blocked_reason" in patch or "reason" in patch:
            raw_r = patch.get("blocked_reason") if "blocked_reason" in patch else patch.get("reason")
            new_reason = str(raw_r).strip()[:400] if raw_r else None
        if new_status == "blocked" and not new_reason:
            raise ServiceError(400, "blocked_reason (or reason) is required when marking a milestone blocked")
        if new_status != "blocked":
            new_reason = None

        pids: list[str] = list(_jl(mrow["pipeline_ids"], []))
        added_pid = False
        if patch.get("pipeline_id"):
            pid = str(patch["pipeline_id"]).strip()
            if not PIPELINE_ID_RE.fullmatch(pid):
                raise ServiceError(400, f"invalid pipeline_id: {pid!r}")
            if pid not in pids:
                pids.append(pid)
                added_pid = True

        conn.execute(
            """UPDATE milestones SET title=?, kind=?, seq=?, status=?, depends_on=?, acceptance=?, evidence=?,
               pipeline_ids=?, blocked_reason=?, scope=?, verify_cmd=?, weight=?, target_host=?, updated_at=?
               WHERE goal_id=? AND id=?""",
            (new_title, new_kind, new_seq, new_status, _j(new_deps), new_acc, new_ev,
             _j(pids), new_reason, _j(new_scope), new_verify, new_weight, new_host, now, gid, mid),
        )
        # Only reset consecutive watchdog nudges on real state transitions or new pipeline links
        # (prevents infinite in_progress -> in_progress evidence overwrites from defeating the circuit breaker).
        meaningful_progress = (new_status != mrow["status"]) or added_pid
        if meaningful_progress:
            conn.execute(
                "UPDATE goals SET nudges_sent=0, last_progress_at=?, updated_at=? WHERE id=?",
                (now, now, gid),
            )
        else:
            conn.execute("UPDATE goals SET updated_at=? WHERE id=?", (now, gid))
        detail = f"{mid}: {mrow['status']} -> {new_status}" + (f" ({new_ev[:160]})" if new_ev else "")
        _append_event_tx(conn, gid, "milestone_updated", actor, detail, now)
        updated = _load_goal_tx(conn, gid)
        assert updated is not None
        return updated, bool(updated["progress"]["can_complete"])


def add_milestone(
    goal_id: str,
    data: dict[str, Any],
    *,
    actor: str = "boss",
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    gid = str(goal_id or "").strip()
    if not gid or not isinstance(data, dict):
        raise ServiceError(400, "goal_id and milestone payload are required")
    path = _resolve_db(db_path)
    if not path.exists():
        raise ServiceError(404, f"goal not found: {gid}")
    now = time.time()
    with _connect(path, write=True) as conn:
        goal = _load_goal_tx(conn, gid)
        if goal is None:
            raise ServiceError(404, f"goal not found: {gid}")
        if goal["status"] in ("done", "cancelled"):
            raise ServiceError(409, f"goal {gid!r} is already {goal['status']}")
        existing = goal["milestones"]
        if len(existing) >= MAX_MILESTONES_PER_GOAL:
            raise ServiceError(400, f"at most {MAX_MILESTONES_PER_GOAL} milestones per goal")
        next_seq = max((m["seq"] for m in existing), default=0) + 1
        mid = str(data.get("id") or f"M{next_seq}").strip()
        if not MILESTONE_ID_RE.fullmatch(mid):
            raise ServiceError(400, f"invalid milestone id: {mid!r}")
        title = str(data.get("title") or "").strip()
        if not title:
            raise ServiceError(400, "milestone title is required")
        kind = str(data.get("kind") or "work").strip().lower()
        if kind not in MILESTONE_KINDS:
            raise ServiceError(400, f"invalid milestone kind: {kind!r}")
        deps = data.get("depends_on")
        if deps is None:
            deps = data.get("dependsOn") or []
        if isinstance(deps, str):
            deps = [d.strip() for d in deps.split(",") if d.strip()]
        if not isinstance(deps, list) or not all(isinstance(d, str) and d.strip() for d in deps):
            raise ServiceError(400, "depends_on must be a list of milestone IDs")
        deps = list(dict.fromkeys(d.strip() for d in deps))
        seq = int(data["seq"]) if isinstance(data.get("seq"), int) and not isinstance(data.get("seq"), bool) else next_seq
        weight_int = _validate_weight(data.get("weight"))
        scope_list = _normalize_scope(data.get("scope"))
        verify_cmd = str(data.get("verify_cmd") or data.get("verifyCmd") or "").strip()[:1000]
        target_host = str(data.get("target_host") or data.get("targetHost") or "").strip()[:64]
        candidate = {
            "id": mid,
            "seq": seq,
            "title": title[:240],
            "kind": kind,
            "status": "pending",
            "depends_on": deps,
            "acceptance": str(data.get("acceptance") or "").strip()[:2000],
            "evidence": "",
            "pipeline_ids": [],
            "blocked_reason": None,
            "scope": scope_list,
            "verify_cmd": verify_cmd,
            "weight": weight_int,
            "target_host": target_host,
            "updated_at": now,
        }
        _validate_dag([*existing, candidate])
        conn.execute(
            """INSERT INTO milestones(goal_id, id, seq, title, kind, status, depends_on,
               acceptance, evidence, pipeline_ids, blocked_reason, scope, verify_cmd, weight, target_host, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (gid, candidate["id"], candidate["seq"], candidate["title"], candidate["kind"],
             candidate["status"], _j(candidate["depends_on"]), candidate["acceptance"], "", "[]", None,
             _j(scope_list), verify_cmd, weight_int, target_host, now),
        )
        conn.execute(
            "UPDATE goals SET nudges_sent=0, last_progress_at=?, updated_at=? WHERE id=?",
            (now, now, gid),
        )
        _append_event_tx(conn, gid, "milestone_added", actor, f"added {mid}: {candidate['title']}", now)
        updated = _load_goal_tx(conn, gid)
        assert updated is not None
        return updated


def delete_milestone(
    goal_id: str,
    milestone_id: str,
    *,
    force: bool = False,
    actor: str = "boss",
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Delete a milestone cleanly; fails if it is the last milestone or depended on (unless force=True)."""
    gid = str(goal_id or "").strip()
    mid = str(milestone_id or "").strip()
    if not gid or not mid:
        raise ServiceError(400, "goal_id and milestone_id are required")
    path = _resolve_db(db_path)
    if not path.exists():
        raise ServiceError(404, f"goal not found: {gid}")
    now = time.time()
    with _connect(path, write=True) as conn:
        goal = _load_goal_tx(conn, gid)
        if goal is None:
            raise ServiceError(404, f"goal not found: {gid}")
        if goal["status"] in ("done", "cancelled"):
            raise ServiceError(409, f"goal {gid!r} is already {goal['status']}")
        existing = goal["milestones"]
        if not any(m["id"] == mid for m in existing):
            raise ServiceError(404, f"milestone {mid!r} not found in goal {gid!r}")
        if len(existing) <= 1:
            raise ServiceError(409, "cannot delete the only remaining milestone of a goal")
        dependents = [m for m in existing if mid in (m.get("depends_on") or [])]
        if dependents and not force:
            dep_ids = ", ".join(m["id"] for m in dependents)
            raise ServiceError(409, f"milestone {mid!r} is depended on by {dep_ids}; pass force=true to detach")
        for m in dependents:
            cleaned = [d for d in (m.get("depends_on") or []) if d != mid]
            conn.execute("UPDATE milestones SET depends_on=?, updated_at=? WHERE goal_id=? AND id=?",
                         (_j(cleaned), now, gid, m["id"]))
        conn.execute("DELETE FROM milestones WHERE goal_id=? AND id=?", (gid, mid))
        conn.execute("UPDATE goals SET updated_at=? WHERE id=?", (now, gid))
        _append_event_tx(conn, gid, "milestone_deleted", actor, f"deleted {mid}", now)
        updated = _load_goal_tx(conn, gid)
        assert updated is not None
        return updated


def link_pipeline(
    goal_id: str,
    pipeline_id: str,
    *,
    milestone_id: str | None = None,
    actor: str = "system",
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    gid = str(goal_id or "").strip()
    pid = str(pipeline_id or "").strip()
    if not gid or not pid or not PIPELINE_ID_RE.fullmatch(pid):
        raise ServiceError(400, "valid goal_id and pipeline_id are required")
    path = _resolve_db(db_path)
    if not path.exists():
        raise ServiceError(404, f"goal not found: {gid}")
    now = time.time()
    with _connect(path, write=True) as conn:
        goal = _load_goal_tx(conn, gid)
        if goal is None:
            raise ServiceError(404, f"goal not found: {gid}")
        if milestone_id:
            mid = str(milestone_id).strip()
            mrow = conn.execute("SELECT pipeline_ids, status FROM milestones WHERE goal_id=? AND id=?", (gid, mid)).fetchone()
            if mrow is None:
                raise ServiceError(404, f"milestone {mid!r} not found in goal {gid!r}")
            pids = list(_jl(mrow["pipeline_ids"], []))
            if pid not in pids:
                pids.append(pid)
            new_st = "in_progress" if mrow["status"] == "pending" else mrow["status"]
            conn.execute(
                "UPDATE milestones SET pipeline_ids=?, status=?, updated_at=? WHERE goal_id=? AND id=?",
                (_j(pids), new_st, now, gid, mid),
            )
        conn.execute(
            "UPDATE goals SET nudges_sent=0, last_progress_at=?, updated_at=? WHERE id=?",
            (now, now, gid),
        )
        _append_event_tx(
            conn, gid, "pipeline_linked", actor,
            f"pipeline {pid}" + (f" -> {milestone_id}" if milestone_id else ""), now,
        )
        updated = _load_goal_tx(conn, gid)
        assert updated is not None
        return updated


def update_goal_status(
    goal_id: str,
    action: str,
    *,
    reason: str | None = None,
    auto_continue: bool | None = None,
    owner_chat_sid: str | None = None,
    grace_seconds: int | None = None,
    max_nudges: int | None = None,
    actor: str = "boss",
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    gid = str(goal_id or "").strip()
    act = str(action or "").strip().lower()
    if not gid or not act:
        raise ServiceError(400, "goal_id and action are required")
    path = _resolve_db(db_path)
    if not path.exists():
        raise ServiceError(404, f"goal not found: {gid}")
    now = time.time()
    with _connect(path, write=True) as conn:
        goal = _load_goal_tx(conn, gid)
        if goal is None:
            raise ServiceError(404, f"goal not found: {gid}")
        if act == "pause":
            if goal["status"] in ("done", "cancelled"):
                raise ServiceError(409, f"cannot pause a {goal['status']} goal")
            conn.execute("UPDATE goals SET status='paused', updated_at=? WHERE id=?", (now, gid))
            _append_event_tx(conn, gid, "paused", actor, reason or "paused", now)
        elif act == "resume":
            if goal["status"] in ("done", "cancelled"):
                raise ServiceError(409, f"cannot resume a {goal['status']} goal")
            conn.execute(
                "UPDATE goals SET status='active', blocked_reason=NULL, nudges_sent=0, "
                "last_progress_at=?, updated_at=? WHERE id=?",
                (now, now, gid),
            )
            _append_event_tx(conn, gid, "resumed", actor, reason or "resumed", now)
        elif act == "block":
            if goal["status"] in ("done", "cancelled"):
                raise ServiceError(409, f"cannot block a {goal['status']} goal")
            clean_reason = str(reason or "").strip()[:500]
            if not clean_reason:
                raise ServiceError(400, "reason is required when blocking a goal")
            conn.execute(
                "UPDATE goals SET status='blocked', blocked_reason=?, updated_at=? WHERE id=?",
                (clean_reason, now, gid),
            )
            _append_event_tx(conn, gid, "blocked", actor, clean_reason, now)
        elif act in ("complete", "done"):
            if goal["status"] == "cancelled":
                raise ServiceError(409, "cannot complete a cancelled goal")
            prog = goal["progress"]
            if not prog["can_complete"]:
                missing = prog["remaining"]
                parts = []
                if missing:
                    parts.append(f"incomplete milestones: {', '.join(missing)}")
                if prog["total"] == 0:
                    parts.append("no active (non-skipped) milestones")
                if prog["require_review"] and not prog["review_satisfied"]:
                    parts.append("required review milestone (kind='review') is not done/verified")
                raise ServiceError(409, f"cannot complete goal ({prog['percent']}%): {'; '.join(parts)}")
            conn.execute(
                "UPDATE goals SET status='done', blocked_reason=NULL, completed_at=?, updated_at=? WHERE id=?",
                (now, now, gid),
            )
            _append_event_tx(conn, gid, "completed", actor, f"100% ({prog['completed']}/{prog['total']})", now)
        elif act == "reopen":
            if goal["status"] not in ("done", "cancelled"):
                raise ServiceError(409, f"cannot reopen a {goal['status']} goal (only done/cancelled)")
            conn.execute(
                "UPDATE goals SET status='active', blocked_reason=NULL, completed_at=NULL, nudges_sent=0, "
                "last_progress_at=?, updated_at=? WHERE id=?",
                (now, now, gid),
            )
            _append_event_tx(conn, gid, "reopened", actor, reason or "reopened", now)
        elif act == "cancel":
            conn.execute(
                "UPDATE goals SET status='cancelled', blocked_reason=?, updated_at=? WHERE id=?",
                (str(reason or "").strip()[:500] or None, now, gid),
            )
            _append_event_tx(conn, gid, "cancelled", actor, reason or "cancelled", now)
        elif act == "auto_continue":
            updates: list[str] = ["updated_at=?"]
            params: list[Any] = [now]
            if auto_continue is not None:
                updates.append("auto_continue=?")
                params.append(1 if auto_continue else 0)
            if grace_seconds is not None:
                updates.append("grace_seconds=?")
                params.append(_validate_grace(grace_seconds))
            if max_nudges is not None:
                updates.append("max_nudges=?")
                params.append(_validate_max_nudges(max_nudges))
            params.append(gid)
            conn.execute(f"UPDATE goals SET {', '.join(updates)} WHERE id=?", tuple(params))
            _append_event_tx(conn, gid, "config_updated", actor, f"auto_continue={auto_continue}", now)
        elif act == "reassign":
            new_owner = str(owner_chat_sid or "").strip() or None
            if new_owner is not None and not SID_RE.fullmatch(new_owner):
                raise ServiceError(400, f"invalid owner_chat_sid: {new_owner!r}")
            conn.execute(
                "UPDATE goals SET owner_chat_sid=?, nudges_sent=0, last_progress_at=?, updated_at=? WHERE id=?",
                (new_owner, now, now, gid),
            )
            _append_event_tx(conn, gid, "reassigned", actor, f"owner -> {new_owner or 'none'}", now)
        else:
            raise ServiceError(400, f"unknown action: {act!r}")
        updated = _load_goal_tx(conn, gid)
        assert updated is not None
        return updated


def delete_goal(goal_id: Any, *, db_path: Path | str | None = None) -> str:
    gid = goal_id.strip() if isinstance(goal_id, str) else ""
    if not GOAL_ID_RE.fullmatch(gid):
        raise ServiceError(400, "valid goal_id is required")
    path = _resolve_db(db_path)
    if not path.exists():
        raise ServiceError(404, f"goal not found: {gid}")
    with _connect(path, write=True) as conn:
        if conn.execute("DELETE FROM goals WHERE id=? AND status='paused'", (gid,)).rowcount != 1:
            row = conn.execute("SELECT status FROM goals WHERE id=?", (gid,)).fetchone()
            if row is None:
                raise ServiceError(404, f"goal not found: {gid}")
            raise ServiceError(409, f"only paused goals can be deleted (status: {row['status']})")
        conn.execute("DELETE FROM milestones WHERE goal_id=?", (gid,))
        conn.execute("DELETE FROM goal_events WHERE goal_id=?", (gid,))
    return gid


def rekey_owner(old_sid: str, new_sid: str, *, db_path: Path | str | None = None) -> int:
    """Follow svc_chat session rekeying so a goal never loses its Boss owner."""
    if not old_sid or not new_sid or old_sid == new_sid:
        return 0
    path = _resolve_db(db_path)
    if not path.exists():
        return 0
    now = time.time()
    with _connect(path, write=True) as conn:
        cur = conn.execute(
            "UPDATE goals SET owner_chat_sid=?, updated_at=? WHERE owner_chat_sid=?",
            (new_sid, now, old_sid),
        )
        return cur.rowcount


def note_session_activity(sid: str, *, db_path: Path | str | None = None) -> int:
    """Reset consecutive watchdog nudges when the human or session shows fresh activity."""
    if not sid:
        return 0
    path = _resolve_db(db_path)
    if not path.exists():
        return 0
    now = time.time()
    try:
        with _connect(path, write=True) as conn:
            cur = conn.execute(
                "UPDATE goals SET nudges_sent=0, last_progress_at=?, updated_at=? "
                "WHERE owner_chat_sid=? AND status='active'",
                (now, now, sid),
            )
            return cur.rowcount
    except sqlite3.Error as exc:
        log.warning("svc_goals.note_session_activity failed: %s", exc)
        return 0


def record_pipeline_event(
    sid: str,
    pid: str,
    status: str,
    *,
    aliases: tuple[str, ...] | list[str] = (),
    cwd: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Record a pipeline start/finish on the session's active goal and reset consecutive nudges."""
    path = _resolve_db(db_path)
    if not path.exists():
        return None
    goal = active_goal_for_session(sid, aliases=aliases, cwd=cwd, statuses=("active",), db_path=path)
    if goal is None:
        return None
    now = time.time()
    st_low = str(status or "").strip().lower()
    is_failure = st_low == "cancelled" or st_low.startswith("failed")
    try:
        with _connect(path, write=True) as conn:
            if is_failure:
                # Failed/cancelled pipelines log the event without resetting watchdog circuit-breaker nudges.
                conn.execute("UPDATE goals SET updated_at=? WHERE id=?", (now, goal["id"]))
            else:
                conn.execute(
                    "UPDATE goals SET nudges_sent=0, last_progress_at=?, updated_at=? WHERE id=?",
                    (now, now, goal["id"]),
                )
            _append_event_tx(conn, goal["id"], "pipeline_event", "watcher", f"{pid}: {status}", now)
            return _load_goal_tx(conn, goal["id"])
    except sqlite3.Error as exc:
        log.warning("svc_goals.record_pipeline_event failed: %s", exc)
        return goal


def format_progress_block(goal: dict[str, Any], *, max_chars: int = 3200) -> str:
    """Render a compact, bounded project progress snapshot for injection into Boss wake prompts."""
    prog = goal.get("progress") or compute_progress(goal, goal.get("milestones") or [])
    gid = goal["id"]
    lines = [
        f"[Project Goal Progress: {goal['title']} ({gid}) — {prog['percent']}% ({prog['completed']}/{prog['total']})]"
    ]
    desc = str(goal.get("description") or "").strip()
    if desc:
        lines.append("Description: " + (desc[:320] + "…" if len(desc) > 320 else desc))
    if prog["done"]:
        lines.append("Done: " + ", ".join(prog["done"][:15]) + (" ..." if len(prog["done"]) > 15 else ""))
    by_id = {m["id"]: m for m in (goal.get("milestones") or [])}
    if prog["in_progress"]:
        ip = [f"{mid} ({by_id[mid]['title'][:90]})" if mid in by_id else mid for mid in prog["in_progress"][:8]]
        lines.append("In progress: " + "; ".join(ip))
    if prog["blocked"]:
        bl = [
            f"{mid} ({by_id[mid].get('blocked_reason') or by_id[mid]['title'][:70]})"
            if mid in by_id else mid
            for mid in prog["blocked"][:6]
        ]
        lines.append("Blocked milestones: " + "; ".join(bl))
    if prog["unblocked"]:
        nxt = []
        for u in prog["unblocked"][:8]:
            acc = f" [accept: {u['acceptance'][:180]}]" if u.get("acceptance") else ""
            vcmd = f" [verify: {u['verify_cmd'][:100]}]" if u.get("verify_cmd") else ""
            nxt.append(f"{u['id']} ({u['title'][:100]}){acc}{vcmd}")
        lines.append("Next unblocked: " + "; ".join(nxt))
    elif prog["can_complete"]:
        lines.append(f"All milestones complete! Run `goal complete {gid}` to close at 100%.")
    action_tmpl = _goal_prompts()["progressAction"]
    lines.append("Action: " + action_tmpl.format(goal_id=gid))
    text = "\n".join(lines)
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"


def evaluate_goal_nudges(
    now: float,
    *,
    is_busy: Callable[[str], bool],
    is_stopped: Callable[[str], bool],
    is_checker: Callable[[str], bool],
    has_active_pipeline: Callable[[str], bool],
    has_waking_item: Callable[[str], bool],
    session_last_ts: Callable[[str], float | None],
    session_exists: Callable[[str], bool],
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Evaluate all active auto-continue goals and return due wake payloads.

    Enforces grace period, busy/human-stop/active-pipeline/waking-item safety checks,
    and trips the circuit breaker (status -> 'blocked') once `nudges_sent >= max_nudges`.
    """
    path = _resolve_db(db_path)
    if not path.exists():
        return []
    nudges: list[dict[str, Any]] = []
    prompts = _goal_prompts()
    with _connect(path, write=True) as conn:
        rows = conn.execute(
            "SELECT id FROM goals WHERE status='active' AND auto_continue=1 AND owner_chat_sid IS NOT NULL "
            "ORDER BY updated_at ASC"
        ).fetchall()
        for row in rows:
            goal = _load_goal_tx(conn, row["id"])
            if goal is None:
                continue
            sid = goal["owner_chat_sid"]
            if not sid or not session_exists(sid):
                continue
            if is_checker(sid) or is_busy(sid) or is_stopped(sid):
                continue
            if has_active_pipeline(sid) or has_waking_item(sid):
                continue
            ref_candidates = [goal["last_progress_at"]]
            if goal["last_nudge_at"] is not None:
                ref_candidates.append(goal["last_nudge_at"])
            sess_ts = session_last_ts(sid)
            if sess_ts is not None:
                ref_candidates.append(sess_ts)
            idle_s = now - max(ref_candidates)
            if idle_s < goal["grace_seconds"]:
                continue

            if goal["nudges_sent"] >= goal["max_nudges"]:
                reason = (
                    f"auto_continue_circuit_breaker: Boss idled {goal['max_nudges']} consecutive time(s) "
                    "without milestone or pipeline progress"
                )
                conn.execute(
                    "UPDATE goals SET status='blocked', blocked_reason=?, updated_at=? WHERE id=?",
                    (reason, now, goal["id"]),
                )
                _append_event_tx(conn, goal["id"], "circuit_break", "watchdog", reason, now)
                continue

            prog = goal["progress"]
            # If every remaining milestone is blocked (nothing unblocked, nothing in_progress, not ready to complete),
            # transition the goal itself to blocked instead of burning useless watchdog nudges.
            if not prog["can_complete"] and not prog["unblocked"] and not prog["in_progress"] and prog["blocked"]:
                reason = f"all_remaining_milestones_blocked: {', '.join(prog['blocked'][:8])}"
                conn.execute(
                    "UPDATE goals SET status='blocked', blocked_reason=?, updated_at=? WHERE id=?",
                    (reason, now, goal["id"]),
                )
                _append_event_tx(conn, goal["id"], "blocked", "watchdog", reason, now)
                continue

            nudge_num = goal["nudges_sent"] + 1
            conn.execute(
                "UPDATE goals SET nudges_sent=?, last_nudge_at=?, updated_at=? WHERE id=?",
                (nudge_num, now, now, goal["id"]),
            )
            _append_event_tx(
                conn, goal["id"], "nudge_sent", "watchdog",
                f"nudge #{nudge_num}/{goal['max_nudges']} after {int(idle_s)}s idle", now,
            )
            header = prompts["watchdogHeader"].format(
                n=nudge_num,
                max_nudges=goal["max_nudges"],
                title=goal["title"],
                goal_id=goal["id"],
                percent=prog["percent"],
                completed=prog["completed"],
                total=prog["total"],
                idle_s=int(idle_s),
            )
            text = "\n".join([
                header,
                prompts["watchdogAction"],
                format_progress_block(goal),
            ])
            nudges.append({
                "goal_id": goal["id"],
                "session_id": sid,
                "nudge_num": nudge_num,
                "max_nudges": goal["max_nudges"],
                "prev_last_nudge_at": goal["last_nudge_at"],
                "key": f"goal_watchdog:{goal['id']}:{int(goal['last_progress_at'])}:{nudge_num}",
                "text": text,
            })
    return nudges


# ------------------------------------------------------------------ runtime & standalone fallback

def configure_runtime(*, chat: Any = None, pipelines_dir: Path | str | None = None) -> None:
    global _RUNTIME_CHAT, _RUNTIME_PIPELINES_DIR
    with _RUNTIME_LOCK:
        if chat is not None:
            _RUNTIME_CHAT = chat
        if pipelines_dir is not None:
            _RUNTIME_PIPELINES_DIR = Path(pipelines_dir)


def set_watcher_hooks(*, active: bool, wake_cb: Callable[[str, str, str], bool] | None = None) -> None:
    global _WATCHER_ACTIVE, _WAKE_CALLBACK
    with _RUNTIME_LOCK:
        _WATCHER_ACTIVE = bool(active)
        _WAKE_CALLBACK = wake_cb if active else None


def is_watcher_active() -> bool:
    with _RUNTIME_LOCK:
        return _WATCHER_ACTIVE


def _standalone_has_active_pipeline(sid: str, pipelines_dir: Path | None, aliases: tuple[str, ...] = ()) -> bool:
    if pipelines_dir is None or not pipelines_dir.is_dir():
        return False
    owners = {s for s in (sid, *aliases) if isinstance(s, str) and s}
    now = time.time()
    try:
        for entry in os.scandir(pipelines_dir):
            name = entry.name
            if not name.endswith(".json") or name.endswith((".cancel.json", ".relay.json")):
                continue
            try:
                st = entry.stat()
                if now - st.st_mtime > 43200:  # ignore ancient snapshots (>12h)
                    continue
                snap = json.loads(Path(entry.path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(snap, dict):
                continue
            owner = snap.get("chat_sid") or snap.get("session_id") or snap.get("sessionId")
            if owner not in owners:
                continue
            status = str(snap.get("status") or "").lower()
            if status in TERMINAL_PIPELINE_STATUSES or status.startswith("failed"):
                continue
            pid = snap.get("runner_pid")
            if isinstance(pid, int) and pid > 1:
                try:
                    os.kill(pid, 0)
                    return True
                except ProcessLookupError:
                    continue
                except PermissionError:
                    return True
            if now - st.st_mtime < 120:
                return True
    except OSError:
        return False
    return False


def _deliver_direct(chat: Any, sid: str, text: str) -> tuple[bool, str]:
    if chat is None:
        return False, "chat runtime unavailable"
    st = getattr(chat, "_session_states", {}).get(sid)
    busy = bool(getattr(st, "busy", False))
    try:
        if busy and hasattr(chat, "handle_post_steer"):
            code, res = chat.handle_post_steer({"session_id": sid, "prompt": text})
        elif hasattr(chat, "handle_post_send"):
            code, res = chat.handle_post_send({"session_id": sid, "prompt": text})
        else:
            return False, "chat runtime lacks send handler"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    if 200 <= code < 300:
        return True, "delivered"
    return False, str((res or {}).get("message") or f"HTTP {code}")


def run_standalone_watchdog_once(
    now: float | None = None,
    *,
    chat: Any = None,
    pipelines_dir: Path | str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Single tick of the fallback Goal Watchdog when Agent Mail watcher is not active."""
    with _RUNTIME_LOCK:
        active_chat = chat if chat is not None else _RUNTIME_CHAT
        pdir = Path(pipelines_dir) if pipelines_dir is not None else _RUNTIME_PIPELINES_DIR
    if active_chat is None:
        return []
    ts = time.time() if now is None else now
    try:
        reg_raw = active_chat._load_registry() if hasattr(active_chat, "_load_registry") else {}
        sessions = reg_raw.get("sessions", reg_raw) if isinstance(reg_raw, dict) else {}
        if not isinstance(sessions, dict):
            sessions = {}
    except Exception:
        sessions = {}
    states = getattr(active_chat, "_session_states", {})

    def _exists(sid: str) -> bool:
        return sid in sessions

    def _is_checker(sid: str) -> bool:
        e = sessions.get(sid)
        return isinstance(e, dict) and e.get("spawn_kind") == "checker"

    def _is_busy(sid: str) -> bool:
        return bool(getattr(states.get(sid), "busy", False))

    def _is_stopped(sid: str) -> bool:
        e = sessions.get(sid)
        return bool(getattr(states.get(sid), "stopped_by_user", False) is True
                    or (isinstance(e, dict) and e.get("stopped_by_user") is True))

    def _last_ts(sid: str) -> float | None:
        e = sessions.get(sid)
        upd = e.get("updated") if isinstance(e, dict) else None
        return float(upd) if isinstance(upd, (int, float)) else None

    def _aliases(sid: str) -> tuple[str, ...]:
        e = sessions.get(sid)
        if not isinstance(e, dict):
            return ()
        return tuple(x for x in (e.get("mail_sid"), *(e.get("aliases") or [])) if isinstance(x, str) and x)

    due = evaluate_goal_nudges(
        ts,
        is_busy=_is_busy,
        is_stopped=_is_stopped,
        is_checker=_is_checker,
        has_active_pipeline=lambda sid: _standalone_has_active_pipeline(sid, pdir, _aliases(sid)),
        has_waking_item=lambda _sid: False,
        session_last_ts=_last_ts,
        session_exists=_exists,
        db_path=db_path,
    )
    dispatched: list[dict[str, Any]] = []
    path = _resolve_db(db_path)
    for item in due:
        ok, detail = _deliver_direct(active_chat, item["session_id"], item["text"])
        if ok:
            dispatched.append(item)
        else:
            log.warning("standalone goal watchdog wake failed for %s: %s", item["goal_id"], detail)
            # Roll back the pre-incremented nudge counter so transient delivery errors never burn the circuit breaker.
            try:
                with _connect(path, write=True) as conn:
                    conn.execute(
                        "UPDATE goals SET nudges_sent=MAX(0, nudges_sent-1), last_nudge_at=? WHERE id=? AND nudges_sent=?",
                        (item.get("prev_last_nudge_at"), item["goal_id"], item["nudge_num"]),
                    )
            except sqlite3.Error:
                pass
    return dispatched


def start_standalone_watchdog(
    *,
    chat: Any = None,
    pipelines_dir: Path | str | None = None,
    interval: float = 15.0,
) -> threading.Thread:
    """Start daemon thread that only evaluates Goal Watchdog while agent_watcher is inactive."""
    global _STANDALONE_THREAD
    configure_runtime(chat=chat, pipelines_dir=pipelines_dir)
    with _RUNTIME_LOCK:
        if _STANDALONE_THREAD is not None and _STANDALONE_THREAD.is_alive():
            return _STANDALONE_THREAD
        _STANDALONE_STOP.clear()

        def _loop() -> None:
            while not _STANDALONE_STOP.wait(max(1.0, float(interval))):
                if is_watcher_active():
                    continue
                try:
                    run_standalone_watchdog_once()
                except Exception as exc:  # noqa: BLE001
                    log.warning("standalone goal watchdog tick failed: %s", exc)

        t = threading.Thread(target=_loop, name="santaclaude-goal-watchdog", daemon=True)
        _STANDALONE_THREAD = t
        t.start()
        return t


def stop_standalone_watchdog() -> None:
    _STANDALONE_STOP.set()


def nudge_goal(goal_id: str, *, actor: str = "human", db_path: Path | str | None = None) -> dict[str, Any]:
    """Operator-triggered immediate wake of a goal's owner Boss chat."""
    goal, _ = get_goal(goal_id, include_events=False, db_path=db_path)
    if goal["status"] in ("done", "cancelled"):
        raise ServiceError(409, f"cannot wake a {goal['status']} goal")
    sid = goal.get("owner_chat_sid")
    if not sid:
        raise ServiceError(400, "goal has no owner_chat_sid assigned")
    with _RUNTIME_LOCK:
        chat = _RUNTIME_CHAT
        wake_cb = _WAKE_CALLBACK
    if chat is not None and hasattr(chat, "_load_registry"):
        reg = chat._load_registry() or {}
        sessions = reg.get("sessions", reg) if isinstance(reg, dict) else {}
        entry = sessions.get(sid) if isinstance(sessions, dict) else None
        if not isinstance(entry, dict):
            raise ServiceError(404, f"owner chat session {sid!r} not found in registry")
        if entry.get("spawn_kind") == "checker":
            raise ServiceError(409, "cannot wake a read-only checker session")
    now = time.time()
    text = (
        f"[SantaClaude Goal Manual Wake] Operator requested immediate continuation for goal '{goal['title']}' ({goal['id']}).\n"
        + format_progress_block(goal)
    )
    key = f"goal_manual:{goal['id']}:{int(now * 1000)}"
    if wake_cb is not None:
        ok = bool(wake_cb(sid, key, text))
        detail = "queued" if ok else "watcher rejected wake"
    else:
        ok, detail = _deliver_direct(chat, sid, text)
    if not ok:
        raise ServiceError(503, f"could not wake session {sid}: {detail}")
    path = _resolve_db(db_path)
    with _connect(path, write=True) as conn:
        conn.execute(
            "UPDATE goals SET status=CASE WHEN status IN ('paused','blocked') THEN 'active' ELSE status END, "
            "blocked_reason=CASE WHEN status IN ('paused','blocked') THEN NULL ELSE blocked_reason END, "
            "nudges_sent=0, last_nudge_at=?, last_progress_at=?, updated_at=? WHERE id=?",
            (now, now, now, goal["id"]),
        )
        _append_event_tx(conn, goal["id"], "manual_nudge", actor, f"woke {sid}", now)
        updated = _load_goal_tx(conn, goal["id"])
        assert updated is not None
        return updated


# ------------------------------------------------------------------ HTTP service interface (/api/svc/goals/*)

def _q1(query: dict[str, list[str]], key: str, default: str = "") -> str:
    vals = query.get(key)
    return vals[0] if vals else default


def handle_get(sub: str, query: dict[str, list[str]]) -> tuple[int, dict[str, Any]] | None:
    if sub in ("", "list"):
        goals = list_goals(
            status=_q1(query, "status", "open"),
            project=_q1(query, "project") or None,
            cwd=_q1(query, "cwd") or None,
            owner_chat_sid=_q1(query, "owner_chat_sid") or _q1(query, "session_id") or None,
        )
        return 200, {"status": "ok", "goals": goals}
    if sub == "get":
        goal, events = get_goal(_q1(query, "id"))
        return 200, {"status": "ok", "goal": goal, "events": events}
    if sub == "for-session":
        sid = _q1(query, "session_id") or _q1(query, "owner_chat_sid") or None
        cwd = _q1(query, "cwd") or None
        goal = active_goal_for_session(sid, cwd=cwd)
        return 200, {"status": "ok", "goal": goal}
    return None


def handle_post(sub: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
    if not isinstance(body, dict):
        raise ServiceError(400, "request body must be a JSON object")
    if sub == "create":
        goal = create_goal(body, actor=str(body.get("actor") or "boss"))
        return 201, {"status": "ok", "goal": goal}
    if sub == "update":
        goal = update_goal(str(body.get("goal_id") or body.get("id") or ""), body, actor=str(body.get("actor") or "boss"))
        return 200, {"status": "ok", "goal": goal}
    if sub == "milestone":
        goal, ready = update_milestone(
            str(body.get("goal_id") or ""),
            str(body.get("milestone_id") or ""),
            body,
            actor=str(body.get("actor") or "boss"),
        )
        return 200, {"status": "ok", "goal": goal, "ready_to_complete": ready}
    if sub == "add-milestone":
        goal = add_milestone(
            str(body.get("goal_id") or ""),
            body,
            actor=str(body.get("actor") or "boss"),
        )
        return 200, {"status": "ok", "goal": goal}
    if sub == "delete-milestone":
        goal = delete_milestone(
            str(body.get("goal_id") or ""),
            str(body.get("milestone_id") or ""),
            force=bool(body.get("force")),
            actor=str(body.get("actor") or "boss"),
        )
        return 200, {"status": "ok", "goal": goal}
    if sub == "link-pipeline":
        goal = link_pipeline(
            str(body.get("goal_id") or ""),
            str(body.get("pipeline_id") or ""),
            milestone_id=body.get("milestone_id"),
            actor=str(body.get("actor") or "boss"),
        )
        return 200, {"status": "ok", "goal": goal}
    if sub == "status":
        goal = update_goal_status(
            str(body.get("goal_id") or ""),
            str(body.get("action") or ""),
            reason=body.get("reason"),
            auto_continue=body.get("auto_continue"),
            owner_chat_sid=body.get("owner_chat_sid"),
            grace_seconds=body.get("grace_seconds"),
            max_nudges=body.get("max_nudges"),
            actor=str(body.get("actor") or "boss"),
        )
        return 200, {"status": "ok", "goal": goal}
    if sub == "delete":
        return 200, {"ok": True, "goal_id": delete_goal(body.get("goal_id"))}
    if sub == "nudge":
        goal = nudge_goal(str(body.get("goal_id") or ""), actor=str(body.get("actor") or "human"))
        return 200, {"status": "ok", "goal": goal, "woken": True, "session_id": goal["owner_chat_sid"]}
    return None
