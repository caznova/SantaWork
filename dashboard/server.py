#!/usr/bin/env python3
"""
SantaWork - Mission Control & Multi-Agent Observability Dashboard Server
Default: 127.0.0.1:19898

Features:
- Real-time Multi-Agent & Swarm Trace Timeline (PreToolUse, PostToolUse, Handoff, Rotate)
- Inter-Agent Graph & Topology API (/api/agent_graph)
- Loop & Deadlock Detection (flags repeated tool calls & stalls)
- Parallel Worker Kanban Cards & Model Badges (/api/status)
- Bottleneck Profiler Metrics (Dispatch, Model, Execution, Verification)
- macOS desktop notifications are permanently disabled.
- Live Central Services Telemetry
- Fast SQLite Event Store (~/.santawork/events.db)
"""

from __future__ import annotations

import atexit
import contextlib
import copy
import hashlib
import http.client
import http.server
import json
import logging
import os
import queue
import re
import resource
import shutil
import signal
import socket
import socketserver
import sqlite3
import subprocess
import sys
import threading
import tempfile
import time
import urllib.parse
from collections import Counter, OrderedDict, defaultdict, deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # svc_* modules, whether run as a script or imported
import agent_bus  # noqa: E402  (agent mail; import has no side effects, threads start only in run_server)
import svc_agents  # noqa: E402
import svc_chat  # noqa: E402
import svc_codeindex  # noqa: E402
import svc_goals  # noqa: E402
import svc_knowledge  # noqa: E402
import svc_memory  # noqa: E402
import svc_skills  # noqa: E402
import provider_gateway  # noqa: E402
import remote_access  # noqa: E402
import svc_common  # noqa: E402
from svc_common import ServiceError  # noqa: E402
from v2.serve_v2 import (agent_log_response, assistant_blocks, record_timestamp, find_rollout, find_maki_transcript,
                         rollout_prompts, transcript_model, _agent_log_lines, _agent_log_timestamp)  # noqa: E402

SVC_TABS = {"memory": svc_memory, "knowledge": svc_knowledge, "skills": svc_skills, "codeindex": svc_codeindex,
            "chat": svc_chat, "goals": svc_goals}
try:
    import svc_settings
except ImportError:
    pass
else:
    SVC_TABS["settings"] = svc_settings

try:
    import svc_mesh
except ImportError:
    svc_mesh = None
else:
    SVC_TABS["mesh"] = svc_mesh

CHAT_SEND_MAX_BODY_BYTES = 70 * 1024 * 1024


def svc_dispatch(method: str, path: str, arg) -> tuple[int, dict]:
    """/api/svc/<tab>/<sub> → svc_<tab>.handle_get(sub, query) / handle_post(sub, body)."""
    parts = path[len("/api/svc/"):].split("/", 1)
    mod = SVC_TABS.get(parts[0])
    if mod is None:
        return 404, {"status": "error", "message": f"unknown service tab {parts[0]!r}"}
    sub = parts[1] if len(parts) > 1 else ""
    try:
        res = (mod.handle_get if method == "GET" else mod.handle_post)(sub, arg)
    except ServiceError as e:
        return e.status, {"status": "error", "message": e.message}
    return res if res is not None else (404, {"status": "error", "message": f"unknown endpoint {path}"})

HOST, PORT = svc_common.listen_address()
V2_STATIC_DIR = Path(__file__).resolve().parent / "v2" / "static"
SANTA_ROOT = svc_common.SANTA_ROOT
CONFIG_PATH = svc_common.config_path()
DB_PATH = svc_common.santawork_home() / "events.db"


def bootstrap_config(config_path: Path) -> None:
    """Publish a complete template only when the live config is absent."""
    if config_path.name != "santawork.json" or config_path.exists():
        return
    example = config_path.with_name(config_path.stem + "-example.json")
    if not example.exists():
        return
    fd, tmp = tempfile.mkstemp(prefix=config_path.name + ".", suffix=".tmp", dir=config_path.parent)
    try:
        with os.fdopen(fd, "wb") as output, example.open("rb") as source:
            shutil.copyfileobj(source, output)
        try:
            os.link(tmp, config_path)
        except FileExistsError:
            return
        logging.warning("SantaWork: bootstrapped %s from template", config_path)
    finally:
        os.unlink(tmp)


def _find_node() -> str:
    import shutil
    home = Path.home()
    for c in [shutil.which("node"), str(home / ".local/bin/node"), "/opt/homebrew/bin/node", "/usr/local/bin/node",
              *sorted(home.glob(".nvm/versions/node/*/bin/node"), reverse=True)]:
        if c and os.path.exists(str(c)):
            return str(c)
    return "node"


NODE_BIN = _find_node()
PLUGIN_CLI = [NODE_BIN, str(SANTA_ROOT / "mods" / "claude-mod" / "dist" / "index.js")]

_db_lock = threading.Lock()


@contextlib.contextmanager
def _db():
    """One short-lived connection: commits on success, and is closed (sqlite3's own `with conn` never closes it).
    WAL + synchronous=NORMAL: a commit no longer waits for an fsync, so the hooks' 500 ms POSTs stop timing out
    while dozens of agents write at once."""
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        conn.execute("PRAGMA synchronous=NORMAL")
        with conn:
            yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def _db_read():
    """Short-lived WAL reader: no writer lock, no accidental writes or database creation."""
    conn = sqlite3.connect(DB_PATH.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    try:
        yield conn
    finally:
        conn.close()


def send_macos_notification(title: str, msg: str):
    """macOS desktop notifications are permanently disabled."""
    return


def init_events_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _db_lock, _db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")  # persistent: readers and the writer stop blocking each other
        conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                event_type TEXT NOT NULL,
                source_app TEXT,
                session_id TEXT,
                agent_id TEXT,
                role TEXT,
                model TEXT,
                tool_name TEXT,
                tool_input TEXT,
                tool_output TEXT,
                duration_ms REAL,
                status TEXT,
                is_loop INTEGER DEFAULT 0
            )
        """)
        try:
            conn.execute("ALTER TABLE events ADD COLUMN harness TEXT")
        except sqlite3.OperationalError:
            pass
        if "cwd" not in {r[1] for r in conn.execute("PRAGMA table_info(events)")}:
            conn.execute("ALTER TABLE events ADD COLUMN cwd TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_sess ON events(session_id)")
        # record_event runs these lookups for every hook event. With only idx_events_type the loop check scanned
        # every PreToolUse ever stored (28 ms each on a 75 MB db) and the duration lookup every event of the session.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_type_ts ON events(event_type, ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_sess_tool ON events(session_id, tool_name)")
        conn.execute("DROP INDEX IF EXISTS idx_events_type")  # a prefix of idx_events_type_ts


init_events_db()


LABEL_CHARS = 6


def init_sessions_table():
    # Daily session numbering: n restarts at 1 every local day; UNIQUE(day, n) makes a double-assign impossible.
    with _db_lock, _db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                day TEXT NOT NULL,
                n INTEGER NOT NULL,
                title TEXT,
                created REAL NOT NULL,
                UNIQUE(day, n)
            )
        """)
        try:
            conn.execute("ALTER TABLE sessions ADD COLUMN harness TEXT")
        except sqlite3.OperationalError:
            pass


init_sessions_table()


def init_ended_table():
    # Agents that finished (SessionEnd / SubagentStop / swarm worker exit). Live views hide them immediately;
    # a new tool event from the same agent (e.g. a resumed session) clears the mark.
    with _db_lock, _db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ended (
                session_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                ended_at REAL NOT NULL,
                reason TEXT,
                PRIMARY KEY (session_id, agent_id)
            )
        """)


init_ended_table()


def mark_ended(session_id: str, agent_id: str, reason: str | None = None) -> None:
    with _db_lock, _db() as conn:
        conn.execute("INSERT OR REPLACE INTO ended (session_id, agent_id, ended_at, reason) VALUES (?, ?, ?, ?)",
                     (session_id, agent_id, time.time(), reason))


def worker_agent_id(session_id: str, task_id: str) -> str:
    """The hook's id for a swarm worker: "<boss8>:" + ("w-" + task id)[:8] (see hookIdentity in mods/claude-mod)."""
    return f"{(session_id or '')[:8]}:{('w-' + str(task_id))[:8]}"


PIPELINES_DIR = svc_common.santawork_home() / "pipelines"

def pipelines_dir() -> Path:
    """/santa run writes one state file per pipeline here (<pipelineId>.json), so concurrent swarms coexist."""
    return svc_common.santawork_home() / "pipelines"


def _history_duration(obj, start, end):
    explicit = obj.get('duration_ms', obj.get('durationMs'))
    if explicit is not None:
        return explicit
    a, b = _agent_log_timestamp(start), _agent_log_timestamp(end)
    return max(0, round((b - a) * 1000)) if a is not None and b is not None else None

def _history_task(t, repo, pid):
    tid = str(t.get('id') or '')
    safe = re.sub(r'[^A-Za-z0-9._-]', '_', tid)
    summary = {}
    if repo and safe == tid and tid not in ('', '.', '..'):
        path = Path(repo) / '.worktrees' / f'{tid}.summary.json'
        if not path.is_symlink():
            summary = _read_json(path) or {}
    worktree = t.get('worktreePath') or t.get('worktree') or summary.get('worktreePath')
    attempts = t.get('attempts') or []
    model = t.get('actualModel') or t.get('selectedModel') or t.get('model') or summary.get('model')
    cli = t.get('workerCli') or t.get('cli') or summary.get('workerCli') or summary.get('cli')
    if not cli:
        label = str(model or '').lower()
        cli = next((name for name in ('codex', 'zcode', 'pi', 'agy', 'claude')
                    if label.startswith(name + '/') or name == label),
                   'codex' if 'gpt-' in label or 'codex' in label else 'script' if t.get('type') == 'script_only' else 'claude')
    started = t.get('startedAt', t.get('started_at'))
    ended = t.get('completedAt', t.get('completed_at'))
    safe_pid = pid not in ('', '.', '..') and '/' not in pid and '\\' not in pid
    has_log = safe_pid and ((PIPELINES_DIR / f'{pid}.logs' / f'{safe}.log').is_file() or
                            (PIPELINES_DIR.parent / 'runs' / pid / f'{safe}.log').is_file())
    return {**{k: t.get(k) for k in ('id', 'title', 'type', 'status', 'effort', 'error')},
            'depends_on': list(t.get('dependsOn') or t.get('depends_on') or []), 'scope': t.get('scope') or [],
            'cli': cli, 'model': model, 'mode': t.get('mode') or t.get('task_mode'),
            'pinned_card': t.get('pinnedCard', t.get('pinned_card')), 'pinned_job': t.get('pinnedJob', t.get('pinned_job')),
            'jev_meta': t.get('jevMeta', t.get('jev_meta')), 'attempts': attempts, 'attempt_count': len(attempts),
            'relay_count': max(0, len(attempts) - 1), 'startedAt': started, 'completedAt': ended,
            'duration_ms': _history_duration(t, started, ended), 'headSha': summary.get('headSha', t.get('headSha')),
            'hasUncommittedChanges': summary.get('hasUncommittedChanges', t.get('hasUncommittedChanges')),
            'worktreePath': worktree, 'worktreeExists': bool(worktree and os.path.isdir(worktree)),
            'logExists': has_log or bool(t.get('log_file') and os.path.isfile(t['log_file'])),
            'finalAnswerPreview': str(summary.get('finalAnswer') or t.get('finalResult') or '')[:280]}

def _history_harness(state, sid):
    explicit = state.get('launchHarness') or state.get('launch_harness') or session_harness(sid)
    if explicit:
        return explicit
    if os.getenv('SANTA_HARNESS') in ('claude', 'agy', 'codex', 'pi', 'zcode'):
        return os.environ['SANTA_HARNESS']
    for var, name in (('ANTIGRAVITY_CONVERSATION_ID', 'agy'), ('CODEX_THREAD_ID', 'codex'),
                      ('CODEX_SESSION_ID', 'codex'), ('PI_SESSION_ID', 'pi'), ('ZCODE_SESSION_ID', 'zcode')):
        if os.getenv(var):
            return name
    return 'claude'

_FINISHED_TASK_STATUSES = frozenset(("completed", "failed", "cancelled", "skipped"))
_history_cache_lock = threading.Lock()
_history_states: dict[Path, tuple[int, int, dict | None]] = {}


def _compact_pipeline(data: dict | None, *, strip_all_live_log: bool = False) -> dict | None:
    """Drop large live_log payloads from finished tasks (or all tasks for history archive) before caching."""
    if not data:
        return data
    tasks = data.get("tasks")
    if isinstance(tasks, list):
        for t in tasks:
            if not isinstance(t, dict):
                continue
            if strip_all_live_log:
                t.pop("live_log", None)
                t.pop("prompt", None)
            elif t.get("status") in _FINISHED_TASK_STATUSES:
                t.pop("live_log", None)
    return data


def _history_state(path, mtime_ns, size):
    # Per-path versioned cache: updating a pipeline replaces its previous entry instead of
    # retaining hundreds of historical snapshots in an LRU cache.
    with _history_cache_lock:
        cached = _history_states.get(path)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]
    data = _compact_pipeline(_read_json(path), strip_all_live_log=True)
    with _history_cache_lock:
        _history_states[path] = (mtime_ns, size, data)
    return data


def swarm_pipelines(query):
    try:
        limit = max(1, min(100, int(query.get('limit', ['25'])[0])))
    except ValueError:
        return 400, {'status': 'error', 'message': 'invalid limit'}
    try:
        page = int(query.get('page', ['1'])[0])
        if page < 1:
            raise ValueError
    except ValueError:
        return 400, {'status': 'error', 'message': 'invalid page'}
    statuses = ('running', 'completed', 'failed', 'cancelled')
    status_filter = query.get('status', ['all'])[0]
    if status_filter not in ('all', *statuses):
        return 400, {'status': 'error', 'message': 'invalid status'}
    q = query.get('q', [''])[0].casefold()
    tz = datetime.now().astimezone().tzinfo
    if 'tz_offset' in query:
        try:
            minutes = int(query['tz_offset'][0])
            if not -720 <= minutes <= 840:
                raise ValueError
            tz = timezone(timedelta(minutes=minutes))
        except ValueError:
            return 400, {'status': 'error', 'message': 'invalid tz_offset'}
    raw_date = query.get('date', query.get('day', ['']))[0]
    resolved_date = None if raw_date in ('', 'all') else raw_date
    if resolved_date and resolved_date != 'latest':
        try:
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', raw_date):
                raise ValueError
            datetime.strptime(raw_date, '%Y-%m-%d')
        except ValueError:
            return 400, {'status': 'error', 'message': 'invalid date'}

    rows = []
    calendar = {}
    running_count = total_all = 0
    seen_paths: set[Path] = set()
    for path in PIPELINES_DIR.glob('*.json'):
        if path.name.endswith(('.cancel.json', '.relay.json')) or path.is_symlink():
            continue
        try:
            st = path.stat()
            resolved = path.resolve()
            seen_paths.add(resolved)
            state = _history_state(resolved, st.st_mtime_ns, st.st_size)
        except OSError:
            continue
        if not state or not isinstance(state.get('tasks'), list):
            continue
        pid = state.get('pipelineId') or path.stem
        repo = state.get('repoRoot') or state.get('repositoryRoot') or state.get('cwd')
        tasks = [t for t in state['tasks'] if isinstance(t, dict)]
        counts = dict.fromkeys(('completed', 'running', 'pending', 'failed', 'cancelled', 'skipped'), 0)
        for t in tasks:
            if t.get('status') in counts:
                counts[t['status']] += 1
        counts['total'] = len(tasks)
        cancelled = state.get('status') == 'cancelled' or state.get('cancelled')
        if not cancelled and (counts['running'] or counts['pending']):
            status = 'running'
        elif counts['failed']:
            status = 'failed'
        elif counts['cancelled'] and counts['completed'] + counts['cancelled'] == len(tasks):
            status = 'cancelled'
        else:
            status = 'completed'
        total_all += 1
        running_count += status == 'running'
        if q and not any(q in str(v or '').casefold() for v in
                         [pid, state.get('name'), repo] + [t.get(k) for t in tasks for k in ('title', 'id')]):
            continue
        created = state.get('createdAt') or state.get('created_at')
        updated = state.get('updatedAt') or state.get('updated_at')
        ended = state.get('completedAt') or state.get('completed_at')
        sid = state.get('bossSessionId') or state.get('session_id')
        stamp = _agent_log_timestamp(created or updated) or st.st_mtime
        try:
            day = datetime.fromtimestamp(stamp, tz).strftime('%Y-%m-%d')
        except (OSError, OverflowError, ValueError):
            stamp = st.st_mtime
            day = datetime.fromtimestamp(stamp, tz).strftime('%Y-%m-%d')
        if day not in calendar:
            calendar[day] = {'date': day, **dict.fromkeys(('total', *statuses), 0)}
        calendar[day]['total'] += 1
        calendar[day][status] += 1
        if status_filter not in ('all', status):
            continue
        row = {**{k: state.get(k) for k in ('name', 'mode', 'after', 'afterPolicy', 'resumedFrom')},
               'id': pid, 'pipelineId': pid, 'counts': counts, 'status': status, 'bossSessionId': sid,
               'day': day, 'timestamp': stamp, 'repoRoot': repo, 'createdAt': created, 'updatedAt': updated, 'completedAt': ended,
               'duration_ms': _history_duration(state, created, ended or updated)}
        rows.append((stamp, path.stem, row, tasks, state))
    with _history_cache_lock:
        for stale in _history_states.keys() - seen_paths:
            del _history_states[stale]
    days = [calendar[key] for key in sorted(calendar, reverse=True)]
    for entry in days:
        entry['matching'] = entry['total' if status_filter == 'all' else status_filter]
    if resolved_date == 'latest':
        resolved_date = next((d['date'] for d in days if d['matching']), days[0]['date'] if days else None)
    scope = days
    if resolved_date is not None:
        scope = [d for d in days if d['date'] == resolved_date]
        rows = [r for r in rows if r[2]['day'] == resolved_date]
    status_counts = {s: sum(d[s] for d in scope) for s in statuses}
    status_counts['all'] = sum(d['total'] for d in scope)
    rows.sort(key=lambda r: r[:2], reverse=True)
    total = len(rows)
    total_pages = max(1, (total + limit - 1) // limit)
    offset = (page - 1) * limit
    pipelines = []
    for _, stem, row, tasks, state in rows[offset:offset + limit]:
        row['launch_harness'] = _history_harness(state, row['bossSessionId'] or '')
        pid = str(row['id'])
        row['tasks'] = [_history_task(t, row['repoRoot'], pid if Path(pid).name == pid else stem) for t in tasks]
        pipelines.append(row)
    pagination = {'page': page, 'limit': limit, 'total': total, 'total_pages': total_pages,
                  'has_prev': page > 1, 'has_next': page < total_pages}
    return 200, {'status': 'ok', 'pipelines': pipelines, 'date': resolved_date, 'pagination': pagination,
                 'days': days, 'status_counts': status_counts, 'running_count': running_count, 'total_all': total_all}

def legacy_pipeline_file() -> Path:
    """Copy of the most recently updated pipeline (older runners wrote only this file)."""
    return svc_common.santawork_home() / "active_pipeline.json"


def _read_json(f: Path) -> dict | None:
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


_pipeline_cache_lock = threading.Lock()
_hier_pipelines: dict[Path, tuple[tuple, dict]] = {}
_pipeline_files_lock = threading.Lock()
_pipeline_files_key: tuple | None = None
_pipeline_paths: set[Path] = set()
_pipeline_active: set[Path] = set()
_pipeline_stale: dict[Path, tuple] = {}


def _hier_file_key(path: Path) -> tuple:
    try:
        st = path.stat()
        return (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    except FileNotFoundError:
        return ()


def _read_pipeline_cached(path: Path, stamp: tuple | None = None) -> dict | None:
    """Stat-validated shared cache for pipeline JSON files (reused across hierarchy, graph, and cards)."""
    if stamp is None:
        try:
            stamp = _hier_file_key(path)
        except OSError:
            return None
    if not stamp:
        with _pipeline_cache_lock:
            _hier_pipelines.pop(path, None)
        return None
    with _pipeline_cache_lock:
        cached = _hier_pipelines.get(path)
        if cached is not None and cached[0] == stamp:
            return cached[1] or None
    data = _compact_pipeline(_read_json(path))
    with _pipeline_cache_lock:
        _hier_pipelines[path] = (stamp, data or {})
    return data


def _pipeline_file_stamps(now: float, *, include_stale: bool = False) -> list[tuple[Path, tuple]]:
    """Reuse directory membership and expired terminal stamps; runners replace state files atomically."""
    global _pipeline_files_key, _pipeline_paths, _pipeline_active
    directory, legacy = pipelines_dir(), legacy_pipeline_file()
    with _pipeline_files_lock:
        try:
            st = directory.stat()
            key = (directory, st.st_ino, st.st_mtime_ns)
        except FileNotFoundError:
            key = (directory,)
        if key != _pipeline_files_key:
            files = set()
            if len(key) > 1:
                try:
                    with os.scandir(directory) as entries:
                        files = {directory / e.name for e in entries if e.name.endswith('.json')
                                 and not e.name.endswith(('.cancel.json', '.relay.json')) and e.is_file()}
                except FileNotFoundError:
                    key = (directory,)
            _pipeline_files_key, _pipeline_paths, _pipeline_active = key, files, files.copy()
            _pipeline_stale.clear()
            with _pipeline_cache_lock:
                for f in _hier_pipelines.keys() - files - {legacy}:
                    del _hier_pipelines[f]
        stamps = []
        for path in tuple(_pipeline_active):
            stamp = _hier_file_key(path)
            if not stamp:
                _read_pipeline_cached(path, stamp=stamp)
                continue
            if now - stamp[1] / 1e9 > PIPELINE_STALE_S:
                data = _read_pipeline_cached(path, stamp=stamp) or {}
                if data.get('status') in ('completed', 'failed'):
                    _pipeline_stale[path] = stamp
                    _pipeline_active.remove(path)
                    continue
            stamps.append((path, stamp))
        if include_stale:
            stamps.extend(_pipeline_stale.items())
        stamp = _hier_file_key(legacy)
        if stamp:
            pid = (_read_pipeline_cached(legacy, stamp=stamp) or {}).get('pipelineId')
            if not pid or directory / f'{pid}.json' not in _pipeline_paths:
                stamps.append((legacy, stamp))
        else:
            _read_pipeline_cached(legacy, stamp=stamp)
        return sorted(stamps, key=lambda item: (-item[1][1], item[0]))


def pipeline_files() -> list[Path]:
    """Every pipeline state file, newest first, without a duplicate legacy snapshot."""
    return [path for path, _ in _pipeline_file_stamps(time.time(), include_stale=True)]


def _pid_alive(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return True  # runner unknown (old file): never declare it dead on a guess
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def runner_gone(data: dict) -> bool:
    """A runner killed with SIGKILL never marks its pipeline failed; its pid being gone is the only signal."""
    return data.get("status") not in ("completed", "failed") and not _pid_alive(data.get("runner_pid"))


def running_workers() -> set[tuple[str, str]]:
    """(boss session, worker agent id) for tasks any live pipeline reports as running right now.

    Worker liveness comes from the pipelines, not from hooks: `claude --print` exits without firing SessionEnd
    (verified with --debug), so a worker that is not running in any current pipeline is finished.
    """
    live: set[tuple[str, str]] = set()
    for f, stamp in _pipeline_file_stamps(time.time()):
        data = _read_pipeline_cached(f, stamp=stamp)
        if not data or runner_gone(data):
            continue
        sess = data.get("session_id") or ""
        for task in data.get("tasks") or []:
            if task.get("status") == "running":
                tid = str(task.get("id", ""))
                live.update(((sess, worker_agent_id(sess, tid)), (sess, tid)))
    return live


def kill_worker(task_id: str, pipeline_file: Path | None = None, pipeline_id: str | None = None) -> tuple[int, dict]:
    """SIGKILL one running swarm worker's whole process group (dashboard button).

    Only a pid a pipeline reports for a *running* task, and only while that pid is still a group leader
    whose parent is the pipeline's runner — a stale file or a recycled pid must never kill an unrelated process.
    The runner sees the worker die like any failed attempt and relays the task to the next model in the pool.
    Task ids are only unique within a pipeline: pass pipeline_id when several pipelines run at once.
    """
    pipelines = [(f, d) for f in ([pipeline_file] if pipeline_file else pipeline_files()) if (d := _read_pipeline_cached(f))]
    if pipeline_id:
        pipelines = [(f, d) for f, d in pipelines if d.get("pipelineId") == pipeline_id]
    if not pipelines:
        return 404, {"status": "error", "message": "no active pipeline" + (f" {pipeline_id}" if pipeline_id else "")}
    hits = [(f, d, t) for f, d in pipelines for t in d.get("tasks") or [] if str(t.get("id")) == task_id and t.get("status") == "running"]
    if not hits:
        return 404, {"status": "error", "message": f"worker {task_id} is not running"}
    if len(hits) > 1:
        return 409, {"status": "error", "message": f"worker {task_id} runs in {len(hits)} pipelines; pass pipeline_id"}
    state_file, data, task = hits[0]
    pid, runner = task.get("pid"), data.get("runner_pid")
    if not isinstance(pid, int) or pid <= 1 or not isinstance(runner, int):
        return 409, {"status": "error", "message": f"worker {task_id} has no recorded pid (runner predates this dashboard)"}
    r = subprocess.run(["ps", "-o", "ppid=,pgid=", "-p", str(pid)], capture_output=True, text=True, timeout=2)
    parts = r.stdout.split()
    if r.returncode != 0 or len(parts) != 2 or parts != [str(runner), str(pid)]:
        return 409, {"status": "error", "message": f"pid {pid} is no longer worker {task_id} (already exited)"}
    marker = Path(f"{state_file}.{pid}.relay.json")
    try:
        fd, tmp = tempfile.mkstemp(prefix=marker.name, suffix=".tmp", dir=marker.parent)
        try:
            with os.fdopen(fd, "w") as out:
                json.dump({"task": task_id, "pid": pid, "action": "relay", "by": "dashboard",
                           "reason": "killed from the dashboard", "at": time.time()}, out)
            os.replace(tmp, marker)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except OSError as e:
        return 500, {"status": "error", "message": f"cannot record kill reason: {e}"}
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return 409, {"status": "error", "message": f"worker {task_id} already exited"}
    except PermissionError as e:
        return 403, {"status": "error", "message": f"cannot kill pid {pid}: {e}"}
    record_event({"event_type": "WorkerKilled", "status": "killed", "tool_output": f"task={task_id} pid={pid} SIGKILL by=dashboard reason=killed from the dashboard (relay)"})
    return 200, {"status": "ok", "message": f"SIGKILL sent to worker {task_id} (pid {pid}); the runner relays it to the next model"}


def is_dead_worker(session_id: str, agent_id: str, running: set[tuple[str, str]], role: str | None = None) -> bool:
    return (role == "swarm" or ":w-" in (agent_id or "")) and (session_id, agent_id) not in running


def ended_agents() -> set[tuple[str, str]]:
    with _db_read() as conn:
        return {(s_, a_) for s_, a_ in conn.execute("SELECT session_id, agent_id FROM ended")}


def session_label(n: int | None, title: str | None, session_id: str) -> str:
    """Short display name used everywhere: '<n>:<first 6 chars of title>…' (falls back to the session id)."""
    t = " ".join((title or "").split())
    short = (t[:LABEL_CHARS] + ("…" if len(t) > LABEL_CHARS else "")) if t else session_id[:LABEL_CHARS]
    return f"{n}:{short}" if n else short


def register_session(session_id: str, title: str | None = None, day: str | None = None,
                     renew: bool = False, harness: str | None = None) -> dict:
    """Idempotent: first call gives the session today's next number; later calls only refresh the title.
    renew=True (a session resumed on a later day) re-numbers it into today's sequence."""
    day = day or time.strftime("%Y-%m-%d")  # local calendar day → numbering restarts at local midnight
    title = " ".join((title or "").split())[:200] or None
    with _db_lock, _db() as conn:
        row = conn.execute("SELECT day, n, title, harness FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if row is not None and renew and row[0] != day:
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            title = title or row[2]
            harness = row[3] or harness
            row = None
        if row is None:
            n = (conn.execute("SELECT MAX(n) FROM sessions WHERE day = ?", (day,)).fetchone()[0] or 0) + 1
            conn.execute("INSERT INTO sessions (session_id, day, n, title, created, harness) VALUES (?, ?, ?, ?, ?, ?)",
                         (session_id, day, n, title, time.time(), harness))
            row = (day, n, title)
        elif (title and not row[2]) or (harness and not row[3]):
            conn.execute("UPDATE sessions SET title = COALESCE(title, ?), harness = COALESCE(harness, ?) WHERE session_id = ?",
                         (title, harness, session_id))
            row = (row[0], row[1], row[2] or title)
    return {"session_id": session_id, "day": row[0], "n": row[1], "title": row[2],
            "label": session_label(row[1], row[2], session_id)}


CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
AGY_BRAIN_DIR: Path | None = None  # Default under the current HOME at lookup time.
PI_SESSIONS_DIR: Path | None = None
MAKI_SESSIONS_DIR: Path | None = None
CODEX_SESSIONS_DIR = Path.home() / '.codex/sessions'
ZCODE_ROLLOUT_DIR = Path.home() / '.zcode/cli/rollout'
_pi_headers: dict[Path, tuple[int, str | None]] = {}  # path -> (mtime_ns, session.id)
TITLE_TAIL_BYTES = 512 * 1024
_NUM_PREFIX = re.compile(r"^\s*\d+\s*:\s*")
TRANSCRIPT_MISS_TTL_S = 30.0
_transcript_path: dict[str, Path | float] = {}
_title_cache: dict[Path, tuple[tuple[int, int, int], str | None, str | None, str | None]] = {}


def _find_transcript(session_id: str) -> Path | None:
    if not re.fullmatch(r"[\w-]+", session_id):
        return None
    cached = _transcript_path.get(session_id)
    if isinstance(cached, Path):
        return cached
    brain = AGY_BRAIN_DIR or Path.home() / ".gemini" / "antigravity" / "brain"
    agy = brain / session_id / ".system_generated" / "logs" / "transcript.jsonl"
    if isinstance(cached, float) and time.monotonic() < cached and not agy.is_file():
        return None
    path = next(CLAUDE_PROJECTS.glob(f"*/{session_id}.jsonl"), None)
    if path is None:
        if agy.is_file():
            return agy
        path = (find_rollout(session_id, CODEX_SESSIONS_DIR, ZCODE_ROLLOUT_DIR) or _pi_transcript(session_id)
                or _maki_transcript(session_id))
    _transcript_path[session_id] = path if path is not None else time.monotonic() + TRANSCRIPT_MISS_TTL_S
    return path


def _pi_transcript(session_id: str) -> Path | None:
    pi_sessions = PI_SESSIONS_DIR or (Path(os.environ.get("PI_CODING_AGENT_DIR") or (Path.home() / ".pi" / "agent")) / "sessions")
    path = next(pi_sessions.glob(f"*/*_{session_id}.jsonl"), None)
    if path is None:
        # Pi RPC mode may use a different chat id than the UUID in the filename.
        path = next((p for p in pi_sessions.glob("*/*.jsonl") if _pi_header_id(p) == session_id), None)
    return path


def _maki_transcript(session_id: str) -> Path | None:
    xdg = os.environ.get("XDG_STATE_HOME")
    roots = (MAKI_SESSIONS_DIR,) if MAKI_SESSIONS_DIR else tuple(
        r for r in (svc_chat._maki_state_dir() / "maki" / "sessions", Path(xdg) / "maki" / "sessions" if xdg else None,
                    Path.home() / ".local" / "state" / "maki" / "sessions") if r)
    return find_maki_transcript(session_id, roots)


def session_harness(session_id: str) -> str | None:
    if not session_id:
        return None
    with _db_read() as conn:
        row = conn.execute("SELECT harness FROM sessions WHERE session_id=? AND harness IS NOT NULL", (session_id,)).fetchone()
        if not row:
            row = conn.execute("""SELECT harness FROM events WHERE session_id=? AND harness IS NOT NULL
                               AND COALESCE(role, '') <> 'swarm' AND instr(COALESCE(agent_id, ''), ':w-') = 0
                               ORDER BY ts DESC, id DESC LIMIT 1""", (session_id,)).fetchone()
    if row:
        return row[0]
    if not re.fullmatch(r"[\w.-]+", session_id) or session_id in (".", ".."):
        return None
    brain = AGY_BRAIN_DIR or Path.home() / ".gemini/antigravity/brain"
    if (brain / session_id / ".system_generated/logs/transcript.jsonl").is_file():
        return "agy"
    if session_id.startswith("sess_"):
        return "zcode"
    cached = _transcript_path.get(session_id)
    if isinstance(cached, float) and time.monotonic() < cached:
        return None
    rollout = find_rollout(session_id, CODEX_SESSIONS_DIR, ZCODE_ROLLOUT_DIR)
    if rollout:
        return 'zcode' if rollout.name.startswith('model-io-') else 'codex'
    if _pi_transcript(session_id):
        return "pi"
    if _maki_transcript(session_id):
        return "maki"
    return "claude" if any(CLAUDE_PROJECTS.glob(f"*/{session_id}.jsonl")) else None


def _pi_header_id(path: Path) -> str | None:
    try:
        mtime = path.stat().st_mtime_ns
        hit = _pi_headers.get(path)
        if hit and hit[0] == mtime:
            return hit[1]
        with path.open("rb") as f:
            header = f.readline()
    except OSError:
        return None
    try:
        rec = json.loads(header)
    except ValueError:
        rec = None
    sid = rec.get("id") if isinstance(rec, dict) and rec.get("type") == "session" else None
    _pi_headers[path] = (mtime, sid)
    return sid


_released_cache: dict[str, bool] = {}


def _is_released(session_id: str) -> bool:
    """Desktop deleted the session: only `<id>.desktop-released.json` remains (no transcript, no title)."""
    if session_id not in _released_cache:
        _released_cache[session_id] = bool(re.fullmatch(r"[\w-]+", session_id)) and \
            any(CLAUDE_PROJECTS.glob(f"*/{session_id}.desktop-released.json"))
    return _released_cache[session_id]


WORKFLOW_LIVE_STATES = ("queued", "pending", "progress", "running")
_workflow_cache: dict[Path, tuple[float, frozenset[str]]] = {}  # wf state file -> (mtime, finished agent ids)


def workflow_finished_agents(session_ids: set[str]) -> set[tuple[str, str]]:
    """(session, hook agent id) of Workflow-tool subagents that are over, per Claude Code's own run state file
    (<project>/<session>/workflows/wf_*.json, written when a run completes or is killed).

    SubagentStop alone is not enough: a killed workflow never fires it, and the hook gives up (800 ms) when the
    dashboard is busy — such cards idled on screen until GRAPH_WINDOW_S expired.
    """
    out: set[tuple[str, str]] = set()
    for sid in session_ids:
        if not re.fullmatch(r"[\w-]+", sid or ""):
            continue
        for f in CLAUDE_PROJECTS.glob(f"*/{sid}/workflows/wf_*.json"):
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            hit = _workflow_cache.get(f)
            if not hit or hit[0] != mtime:
                data = _read_json(f) or {}
                run_over = data.get("status") not in (None, *WORKFLOW_LIVE_STATES)
                hit = _workflow_cache[f] = (mtime, frozenset(
                    str(e["agentId"]) for e in data.get("workflowProgress") or []
                    if isinstance(e, dict) and e.get("type") == "workflow_agent" and e.get("agentId")
                    and (run_over or e.get("state") not in WORKFLOW_LIVE_STATES)))
            out |= {(sid, f"{sid[:8]}:{a[:8]}") for a in hit[1]}
    return out


def _title_from_lines(lines) -> tuple[str | None, str | None]:
    """(latest custom-title, first user prompt) found in these JSONL lines."""
    title, first_prompt = None, None
    for line in lines:
        if '"custom-title"' not in line and '"session_info"' not in line and '"meta"' not in line and (
            first_prompt is not None or ('"user"' not in line and '"USER_INPUT"' not in line)
        ):
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        kind = rec.get("type")
        if rec.get("t") == "meta":
            name = rec.get("title")
            if isinstance(name, str) and name.strip():
                title = name
            continue
        if rec.get("t") == "msg" and isinstance(rec.get("d"), dict):
            kind, rec = "message", {"message": rec["d"]}
        if kind in ("custom-title", "session_info"):
            name = rec.get("customTitle" if kind == "custom-title" else "name")
            if isinstance(name, str) and name.strip():
                title = name
        elif first_prompt is None and kind in ("user", "message"):
            msg = rec.get("message")
            if not isinstance(msg, dict) or (kind == "message" and msg.get("role") != "user"):
                continue
            text = msg.get("content")
            if isinstance(text, list):
                text = next((x.get("text") for x in text if isinstance(x, dict) and x.get("type") == "text"), None)
            if isinstance(text, str) and text.strip() and not text.lstrip().startswith("<"):
                first_prompt = text
        elif first_prompt is None and kind in ('response_item', 'model_io'):
            first_prompt = next(rollout_prompts(rec), None)
        elif first_prompt is None and kind == "USER_INPUT":
            text = rec.get("content")
            if isinstance(text, str):
                text = text.strip()
                request = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.DOTALL)
                if request:
                    first_prompt = request[1].strip() or None
                elif text and not text.startswith("<"):
                    first_prompt = text
    return title, first_prompt


def transcript_title(session_id: str) -> str | None:
    """The session title Claude Code shows in its UI (latest `custom-title` in the transcript), minus any '<n>:' prefix
    our hook adds. Reuse the first prompt and the last known rename across appends."""
    path = _find_transcript(session_id)
    if not path:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    cached = _title_cache.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    first = previous_title = None
    if cached and cached[0][0] == st.st_ino and st.st_size >= cached[0][2]:
        first, previous_title = cached[2:]
    try:
        with open(path, "rb") as f:
            start = max(0, st.st_size - TITLE_TAIL_BYTES)
            f.seek(start)
            custom, tail_prompt = _title_from_lines(f.read(TITLE_TAIL_BYTES).decode("utf-8", "ignore").splitlines())
            if not start:
                first = first or tail_prompt
            elif not custom and first is None:
                f.seek(0)
                custom, first = _title_from_lines(line.decode('utf-8', 'ignore') for line in f)
    except OSError:
        return None
    custom = custom or previous_title
    title = custom or first
    title = _NUM_PREFIX.sub("", " ".join(title.split())) if title else None
    _title_cache[path] = (stamp, title, first, custom)
    return title


_model_cache: dict[str, tuple[float, str | None]] = {}


def _model_from_file(path: Path, last: bool) -> str | None:
    """`message.model` from a transcript: the latest one (boss, can switch mid-session) or the first (subagent)."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    key = f"{path}|{last}"
    hit = _model_cache.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    model = None
    try:
        with path.open('rb') as f:
            for line in (_agent_log_lines(f) if last else f):
                if b'"model"' not in line and b'"modelId"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                model = transcript_model(rec) if isinstance(rec, dict) else None
                if model:
                    break
    except OSError:
        return None
    _model_cache[key] = (mtime, model)
    return model


def _boss_event_model(session_id: str) -> str | None:
    """Hook-reported boss model (e.g. Maki's SANTA_MAKI_MODEL) when no transcript names one."""
    if not session_id or not DB_PATH.is_file():
        return None
    try:
        with _db_read() as conn:
            row = conn.execute("""SELECT model FROM events WHERE session_id = ? AND COALESCE(role, '') <> 'swarm'
                               AND instr(COALESCE(agent_id, ''), ':w-') = 0
                               AND (agent_id IS NULL OR agent_id IN ('', 'boss', substr(session_id, 1, 8)))
                               AND COALESCE(model, '') <> '' AND lower(model) <> 'unknown'
                               ORDER BY ts DESC, id DESC LIMIT 1""", (session_id,)).fetchone()
    except sqlite3.Error:
        return None
    model = row[0] if row else None
    return model


def agent_model(session_id: str, agent_id: str) -> str | None:
    """Model an agent actually ran on, read from Claude Code's own transcripts (boss: session jsonl;
    Agent-tool subagent: <session>/subagents/agent-<id>.jsonl). Swarm workers carry theirs in the pipeline."""
    boss = agent_id in ((session_id or "")[:8], "boss", "")
    if not boss and (":" not in agent_id or ":w-" in agent_id):
        return None
    tr = _find_transcript(session_id)
    if boss:
        return (_model_from_file(tr, last=True) if tr else None) or _boss_event_model(session_id)
    if not tr:
        return None
    sub = agent_id.split(":", 1)[1]
    hits = sorted((tr.parent / session_id / "subagents").glob(f"agent-{sub}*.jsonl"))
    return _model_from_file(hits[0], last=False) if hits else None


# ── Per-project status from the central services (worker memory / skill resolver / code index) ──
PROJECT_ALIASES: dict[str, str] = {}  # keep identical to mods/claude-mod/src/memory/memoryContext.ts
STATUS_TTL_S = 60.0
_status_cache: dict[str, tuple[float, dict]] = {}
LOCAL_STATUS_TTL_S = 15.0
_local_status_cache: dict[str, tuple[float, dict]] = {}
_status_inflight: set[str] = set()
_status_errors: dict[str, str] = {}
_status_lock = threading.Condition()
# Separate bounded pools: coordinators must never occupy a probe's worker while waiting for it.
_status_probes = ThreadPoolExecutor(max_workers=3, thread_name_prefix="status-probe")
_status_refreshes = ThreadPoolExecutor(max_workers=2, thread_name_prefix="status-refresh")
_SKILL_MARK = re.compile(r"SantaClaude Active Skill: ([\w:.-]+) \(score")
_skill_cache: dict[str, tuple[float, dict]] = {}


def _clean_project(name: str) -> str:
    return re.sub(r"^_+|_+$", "", re.sub(r"[^a-zA-Z0-9_-]", "_", name or "")).lower() or "default"


def memory_project_id(name: str) -> str:
    c = _clean_project(name)
    return PROJECT_ALIASES.get(c, c)


_svc_json = svc_common.svc_json


def _worker_memory_status(project: str) -> dict:
    pid = memory_project_id(project)
    try:
        res = _svc_json(f"{svc_common.WORKER_MEMORY_URL}/v1/memories?scope=project&project={urllib.parse.quote(pid)}&limit=500").get("results", [])
        return {"ok": True, "project_id": pid, "memories": len(res),
                "kinds": dict(Counter(m.get("kind") or "fact" for m in res))}
    except Exception as e:  # report the failure in the UI rather than hiding it
        return {"ok": False, "project_id": pid, "error": str(e)[:120]}


def _code_index_status(project: str) -> dict:
    pid = _clean_project(project)
    if pid.startswith("task_"):
        # Belt and braces for _git_root: probing a task_* scope made the index
        # server auto-register it (tracked-config write + mirror). There is
        # nothing to show for a throwaway worktree, so skip the RPC entirely.
        return {"ok": True, "project_id": pid, "indexed": False,
                "state": "task worktree (never indexed)"}
    try:
        r = _svc_json(svc_common.CODE_INDEX_URL + "/mcp",
                      {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "index_status", "arguments": {"project_id": pid, "worktree_id": "main"}}})
        content = (r.get("result") or {}).get("content") or [{}]
        st = json.loads(content[0].get("text") or "{}")
    except Exception as e:
        return {"ok": False, "project_id": pid, "error": str(e)[:120]}
    if not st.get("ready_generation"):
        return {"ok": True, "project_id": pid, "indexed": False, "state": st.get("state")}
    caps = st.get("structural_capabilities") or {}
    counts = st.get("structural_counts") or {}
    features = []
    if st.get("structural_head"):
        langs = sorted(k for k, v in caps.items() if v in ("ast", "tree_sitter"))
        features.append("structural (" + ", ".join(langs) + ")" if langs else "structural")
    if st.get("semantic_head"):
        features.append(f"semantic ({st.get('embedding_model', 'embeddings')})")
    if (st.get("adaptive") or {}).get("enabled"):
        features.append("adaptive indexing")
    return {"ok": True, "project_id": pid, "indexed": True, "state": st.get("state"),
            "files": counts.get("files"), "symbols": counts.get("symbols"), "edges": counts.get("edges"),
            "points": st.get("points"), "features": features,
            "fresh": bool(st.get("semantic_matches_structural"))}


def _skills_injected(session_ids: list[str]) -> dict:
    """JIT skills the prompt hook injected into these sessions, counted from their transcripts."""
    total, per = 0, Counter()
    for sid in session_ids:
        tr = _find_transcript(sid)
        if not tr:
            continue
        try:
            mtime = tr.stat().st_mtime
        except OSError:
            continue
        hit = _skill_cache.get(sid)
        if not hit or hit[0] != mtime:
            c = Counter()
            with open(tr, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if "SantaClaude Active Skill" in line:
                        c.update(m.group(1) for m in _SKILL_MARK.finditer(line))
            hit = _skill_cache[sid] = (mtime, dict(c))
        per.update(hit[1])
    total = sum(per.values())
    return {"injected": total, "distinct": len(per), "top": [k for k, _ in per.most_common(3)]}


def _skill_inventory_size() -> int:
    # The project snapshot owns the TTL; propagate failures to the per-part error boundary.
    return len(_svc_json(svc_common.SKILL_RESOLVER_URL + "/rpc",
                        {"action": "inventory_get", "payload": {"client_id": "santaclaude"}}).get("skills", []))


def _status_probe(fn, *args) -> dict:
    try:
        result = fn(*args)
        return result if isinstance(result, dict) else {"ok": True, "available": result}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


def _project_status_refresh(project: str, remote: bool) -> None:
    try:
        with _status_lock:
            hit = _status_cache.get(project)
            local = _local_status_cache.get(project)
        if remote:
            futures = [_status_probes.submit(_status_probe, fn, *args) for fn, args in (
                (_worker_memory_status, (project,)), (_code_index_status, (project,)),
                (_skill_inventory_size, ()))]
            memory, index, inventory = [f.result() for f in futures]
            at = time.time()
            out = {"project": project, "worker_memory": memory, "code_index": index,
                   "checked_at": at, "skills": {"available": None, **inventory}}
        else:
            at, previous = hit
            out = {**previous, "skills": dict(previous["skills"])}
        if not local or time.time() - local[0] >= LOCAL_STATUS_TTL_S:
            with _db_read() as conn:
                sids = [r[0] for r in conn.execute(
                    "SELECT DISTINCT session_id FROM events WHERE ts > ?", (time.time() - 86400,))]
            mine = [sid for sid, proj in session_projects(set(sids)).items() if proj == project]
            skills = _skills_injected(mine)
            local = (time.time(), skills)
        out["skills"].update(local[1])
        with _status_lock:
            _local_status_cache[project] = local
            _status_cache[project] = (at, out)
            _status_errors.pop(project, None)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        print(f"🎅 project status refresh failed: {err}", file=sys.stderr)
        with _status_lock:
            _status_errors[project] = err
        if hit is None:
            raise
    finally:
        with _status_lock:
            _status_inflight.discard(project)
            _status_lock.notify_all()


def get_project_status(project: str) -> dict:
    """Cold requests share one compute; cached requests never wait for remote or local I/O."""
    with _status_lock:
        while project not in _status_cache and project in _status_inflight:
            _status_lock.wait()
        hit = _status_cache.get(project)
        local = _local_status_cache.get(project)
        now = time.time()
        remote = not hit or now - hit[0] >= STATUS_TTL_S
        stale = remote or not local or now - local[0] >= LOCAL_STATUS_TTL_S
        refresh = stale and project not in _status_inflight
        if refresh:
            _status_inflight.add(project)
        err = _status_errors.get(project)
    if hit is None:
        _project_status_refresh(project, remote=True)
        return get_project_status(project)
    if refresh:
        try:
            _status_refreshes.submit(_project_status_refresh, project, remote)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            print(f"🎅 project status scheduling failed: {err}", file=sys.stderr)
            with _status_lock:
                _status_errors[project] = err
                _status_inflight.discard(project)
                _status_lock.notify_all()
    out = copy.deepcopy(hit[1])
    out.update(stale=stale, stale_s=round(max(0.0, now - hit[0]), 1))
    if err:
        out["error"] = err
    return out


def session_labels(session_ids: set[str]) -> dict[str, str]:
    """'<daily n>:<title 6 chars>…' for every session. Unknown sessions are numbered on the day of their first event,
    so the dashboard never has to fall back to a raw session id."""
    if not session_ids:
        return {}
    known = _known_sessions(session_ids)
    missing = session_ids - set(known)
    if missing:
        with _db_read() as conn:
            first_ts = conn.execute(
                f"SELECT MIN(ts) FROM events WHERE session_id IN ({','.join('?' * len(missing))}) GROUP BY session_id",
                tuple(missing)).fetchall()
        for day in {time.strftime("%Y-%m-%d", time.localtime(t)) for (t,) in first_ts}:
            _number_day(day)
        known = _known_sessions(session_ids)
    out = {}
    for sid in session_ids:
        n, stored = known.get(sid, (None, None))
        title = transcript_title(sid) or stored or ("closed" if _is_released(sid) else None)
        out[sid] = session_label(n, title, sid) if (n or title) else short_name(sid)  # no transcript: not a real session
    return out


def session_titles(session_ids: set[str]) -> dict[str, str]:
    """Full untruncated session display title ('<n>: <title>') — the hover counterpart of session_labels."""
    if not session_ids:
        return {}
    with _db_read() as conn:
        known = {sid: (n, t) for sid, n, t in conn.execute("SELECT session_id, n, title FROM sessions")
                 if sid in session_ids}
    out = {}
    for sid in session_ids:
        n, stored = known.get(sid, (None, None))
        title = " ".join((transcript_title(sid) or stored or "").split())
        out[sid] = f"{n}: {title}" if n and title else title or (f"{n}: {sid}" if n else sid)
    return out

def _known_sessions(session_ids: set[str]) -> dict[str, tuple[int, str | None]]:
    with _db_read() as conn:
        return {sid: (n, t) for sid, n, t in conn.execute(
            f"SELECT session_id, n, title FROM sessions WHERE session_id IN ({','.join('?' * len(session_ids))})",
            tuple(session_ids))}


def _number_day(day: str) -> None:
    """Number every not-yet-registered real session (has a transcript) that started on `day`, in start order.
    Doing the whole day at once keeps numbers in start order no matter which panel asks first."""
    t0 = time.mktime(time.strptime(day, "%Y-%m-%d"))
    with _db_lock, _db() as conn:
        rows = conn.execute(
            """
            SELECT session_id, MIN(ts) AS first FROM events
            WHERE session_id NOT IN (SELECT session_id FROM sessions)
            GROUP BY session_id HAVING first >= ? AND first < ? ORDER BY first
            """,
            (t0, t0 + 86400),
        ).fetchall()
    for sid, _ in rows:
        if _find_transcript(sid) or _is_released(sid):
            register_session(sid, None, day=day)


def worker_label(task_id: str, title: str | None) -> str:
    """'<task id>:<title 6 chars>…' — like a boss's '<n>:…', so ten "probe NN" tasks stay distinguishable."""
    return f"{task_id}:{short_name(title)}" if title else task_id


def short_name(text: str | None) -> str:
    t = " ".join((text or "").split())
    return t[:LABEL_CHARS] + ("…" if len(t) > LABEL_CHARS else "")


def _normalize_event(data: dict) -> tuple:
    ts = float(data.get("timestamp") or time.time())
    event_type = str(data.get("event_type") or "ToolCall")
    source_app = str(data.get("source_app") or "santaclaude")
    session_id = str(data.get("session_id") or "main")
    agent_id = str(data.get("agent_id") or "boss")
    role = str(data.get("role") or "QA Boss")
    model = str(data.get("model") or "unknown")
    tool_name = str(data.get("tool_name") or "")
    tool_input = str(data.get("tool_input") or "")
    tool_output = str(data.get("tool_output") or "")
    duration_ms = float(data.get("duration_ms") or 0.0)
    status = str(data.get("status") or "completed")
    cwd = str(data.get("cwd") or "") or None

    return (ts, event_type, source_app, session_id, agent_id, role, model, tool_name,
            tool_input, tool_output, duration_ms, status, cwd, data.get("harness") or None)


def _insert_event(conn, event: tuple) -> dict:
    (ts, event_type, source_app, session_id, agent_id, role, model, tool_name,
     tool_input, tool_output, duration_ms, status, cwd, harness) = event
    is_loop = 0
    # Earlier rows in the same batch are visible to both lookups.
    if event_type == "PostToolUse" and duration_ms == 0.0 and tool_name:
        row = conn.execute(
            """SELECT ts FROM events
            WHERE event_type = 'PreToolUse' AND session_id = ? AND tool_name = ? AND tool_input = ?
            ORDER BY id DESC LIMIT 1""", (session_id, tool_name, tool_input),
        ).fetchone()
        if row and ts >= row[0]:
            duration_ms = round((ts - row[0]) * 1000, 1)
    if event_type == "PreToolUse" and tool_name and tool_input and len(tool_input) < 4000:
        count = conn.execute(
            """SELECT count(*) FROM events
            WHERE ts > ? AND event_type = 'PreToolUse' AND tool_name = ? AND tool_input = ?""",
            (ts - 60.0, tool_name, tool_input),
        ).fetchone()[0]
        is_loop = int(count >= 2)
    if event_type in ("PreToolUse", "PostToolUse"):
        conn.execute("DELETE FROM ended WHERE session_id = ? AND agent_id = ?", (session_id, agent_id))
    cur = conn.execute(
        """INSERT INTO events (
            ts, event_type, source_app, session_id, agent_id, role,
            model, tool_name, tool_input, tool_output, duration_ms, status, is_loop, cwd, harness
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (ts, event_type, source_app, session_id, agent_id, role,
         model, tool_name, tool_input, tool_output, duration_ms, status, is_loop, cwd, harness),
    )
    return {"status": "ok", "event_id": cur.lastrowid, "is_loop": bool(is_loop),
            "warning": "Repetitive loop detected!" if is_loop else None}


def _notify_loop(event: tuple) -> None:
    threading.Thread(target=send_macos_notification, daemon=True, args=(
        "⚠️ SantaClaude Loop Alert", f"Agent {event[4]} repeated tool [{event[7]}] 3+ times!")).start()


def record_event(data: dict) -> dict:
    """Synchronous internal callers retain their committed id; HTTP hooks use the FIFO writer."""
    event = _normalize_event(data)
    with _db_lock, _db() as conn:
        result = _insert_event(conn, event)
    if result["is_loop"]:
        _notify_loop(event)
    return result


class _EventWriter:
    def __init__(self, capacity: int = 20000):
        self._queue = queue.Queue(maxsize=capacity)
        self._state = threading.Condition()
        self._thread = None
        self._closed = False
        self._pending = self._dropped = 0
        self._last_error = None
        self._last_batch_ms = 0.0
        self._logged_errors = set()

    def enqueue(self, kind: str, payload: tuple) -> bool:
        with self._state:
            if self._thread is None and not self._closed:
                self._thread = threading.Thread(target=self._run, name="event-writer", daemon=True)
                self._thread.start()
            try:
                if self._closed:
                    raise queue.Full
                self._queue.put_nowait((kind, payload))
            except queue.Full:
                self._dropped += 1
                return False
            self._pending += 1
            return True

    def snapshot(self) -> dict:
        with self._state:
            # Include the in-flight batch: these are all accepted but not yet committed items.
            return {"queue_depth": self._pending, "dropped": self._dropped,
                    "last_error": self._last_error, "last_batch_ms": self._last_batch_ms}

    def flush(self, timeout: float = 5.0) -> bool:
        with self._state:
            return self._state.wait_for(lambda: self._pending == 0, timeout)

    def shutdown(self, timeout: float = 5.0) -> bool:
        with self._state:
            self._closed = True
        done = self.flush(timeout)
        if not done:
            print(f"events writer shutdown timed out: {self.snapshot()}", file=sys.stderr)
        return done

    def _run(self) -> None:
        while True:
            with self._state:
                if self._closed and not self._pending:
                    return
            try:
                batch = [self._queue.get(timeout=0.1)]
            except queue.Empty:
                continue
            for _ in range(199):
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            started, alerts, errors, committed = time.monotonic(), [], [], False
            failed = 0
            try:
                with _db_lock, _db() as conn:
                    conn.execute("BEGIN")  # releasing the first savepoint must not commit the batch
                    for kind, payload in batch:
                        conn.execute("SAVEPOINT event_item")
                        try:
                            if kind == "end":
                                conn.execute("INSERT OR REPLACE INTO ended "
                                             "(session_id, agent_id, ended_at, reason) VALUES (?, ?, ?, ?)", payload)
                            elif _insert_event(conn, payload)["is_loop"]:
                                alerts.append(payload)
                        except Exception as exc:
                            conn.execute("ROLLBACK TO event_item")
                            errors.append(f"{type(exc).__name__}: {exc}")
                            failed += 1
                        conn.execute("RELEASE event_item")
                committed = True
                for event in alerts:  # after commit and outside the DB lock
                    _notify_loop(event)
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
            finally:
                for error in errors:
                    if error not in self._logged_errors:
                        print(f"events writer failed: {error}", file=sys.stderr)
                        self._logged_errors.add(error)
                with self._state:
                    self._last_error = errors[-1] if errors else self._last_error
                    self._last_batch_ms = (time.monotonic() - started) * 1000
                    self._dropped += failed if committed else len(batch)
                    self._pending -= len(batch)
                    self._state.notify_all()
                for _ in batch:
                    self._queue.task_done()


_writer = _EventWriter()
atexit.register(lambda: _writer.shutdown())


EVENT_PREVIEW_CHARS = 1000


def query_events(limit: int = 50, event_type: str | None = None, is_loop: bool | None = None) -> list[dict]:
    # Slice in SQLite so list/status reads never materialize full transcripts in Python.
    # Keep stored payloads intact for duration matching and the lazy /api/event inspector.
    query = """SELECT id, ts, event_type, source_app, session_id, agent_id, role, model, tool_name,
        substr(tool_input, 1, ?) AS tool_input, substr(tool_output, 1, ?) AS tool_output,
        coalesce(length(tool_input), 0) AS tool_input_len, coalesce(length(tool_output), 0) AS tool_output_len,
        duration_ms, status, is_loop FROM events"""
    clauses = []
    params = [EVENT_PREVIEW_CHARS, EVENT_PREVIEW_CHARS]
    if event_type:
        clauses.append("event_type = ?")
        params.append(event_type)
    if is_loop is not None:
        clauses.append("is_loop = ?")
        params.append(1 if is_loop else 0)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)

    with _db_read() as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(query, tuple(params)).fetchall()]
    projects = session_projects({r["session_id"] for r in rows})
    for r in rows:
        r["project"] = projects.get(r["session_id"], r["source_app"])
        r["truncated"] = max(r["tool_input_len"], r["tool_output_len"]) > EVENT_PREVIEW_CHARS
    return rows


ROOT_CACHE_TTL_S = 600
_root_cache: dict[str, tuple[float, str | None]] = {}
_root_pending: dict[str, threading.Event] = {}
_root_lock = threading.Lock()


def _cached_git_root(path: str) -> str | None:
    """Cache hits and misses; concurrent callers share one lookup per path."""
    while True:
        with _root_lock:
            cached = _root_cache.get(path)
            if cached is not None and time.monotonic() - cached[0] < ROOT_CACHE_TTL_S:
                return cached[1]
            pending = _root_pending.get(path)
            if pending is None:
                pending = _root_pending[path] = threading.Event()
                break
        pending.wait()
    try:
        root = _git_root(path)  # never hold the cache lock across a subprocess
        with _root_lock:
            _root_cache[path] = (time.monotonic(), root)
        return root
    finally:
        with _root_lock:
            del _root_pending[path]
            pending.set()


def project_name(cwd: str | None, fallback: str | None) -> str:
    """Repo name for a cwd (git toplevel basename), so `cd mods/claude-mod` inside SantaClaude still counts as SantaClaude."""
    if cwd:
        root = _cached_git_root(cwd)
        if root:
            return os.path.basename(root)
    return fallback or "?"


def session_projects(session_ids: set[str]) -> dict[str, str]:
    """Each session's project = repo of the first cwd it reported (where the session was launched)."""
    if not session_ids:
        return {}
    marks = ",".join("(?)" for _ in session_ids)
    with _db_read() as conn:
        rows = conn.execute(
            f"""
            WITH wanted(session_id) AS (VALUES {marks})
            SELECT session_id, cwd, source_app FROM events
            WHERE id IN (
                SELECT (SELECT id FROM events WHERE session_id = w.session_id
                        AND (cwd IS NOT NULL OR source_app IS NOT NULL) ORDER BY id LIMIT 1)
                FROM wanted w
            )
            """,
            tuple(session_ids),
        ).fetchall()
    return {s: project_name(c, a) for s, c, a in rows}


GRAPH_WINDOW_S = 3600   # sessions idle longer than this drop off the graph
ACTIVE_WINDOW_S = 300   # tool call within 5 min, or a tool still running, counts as active


def get_agent_graph() -> dict:
    """Real topology: each Claude session is a boss; Agent-tool subagents hang off the boss that spawned them.

    Nodes come only from recorded hook events in the last GRAPH_WINDOW_S, grouped by project.
    """
    now = time.time()
    with _db_read() as conn:
        rows = conn.execute(
            """
            SELECT session_id, agent_id, MAX(role), MAX(source_app), MAX(ts), COUNT(*), MAX(id), MIN(ts)
            FROM events WHERE ts > ? AND event_type IN ('PreToolUse', 'PostToolUse')
            GROUP BY session_id, agent_id ORDER BY MAX(ts) DESC
            """,
            (now - GRAPH_WINDOW_S,),
        ).fetchall()

    done = ended_agents() | workflow_finished_agents({r[0] for r in rows})
    gone_sessions = {s_ for (s_, a_) in done if a_ == (s_ or "")[:8]} | {r[0] for r in rows if _is_released(r[0])}
    live_workers = running_workers()
    rows = [r for r in rows if r[0] not in gone_sessions and (r[0], r[1]) not in done
            and not is_dead_worker(r[0], r[1], live_workers, r[2])]
    nodes, edges, bosses = [], [], set()
    projects = session_projects({r[0] for r in rows})
    labels = session_labels({r[0] for r in rows})
    titles = session_titles({r[0] for r in rows})
    with _db_read() as conn:
        last_type = dict(conn.execute(
            f"SELECT id, event_type FROM events WHERE id IN ({','.join('?' * len(rows))})", tuple(r[6] for r in rows),
        ).fetchall()) if rows else {}
    for sess, aid, role, app, last, n, last_id, first in rows:
        # a PreToolUse with no PostToolUse yet = a long tool is still running; that agent is busy, not idle
        running = last_type.get(last_id) == "PreToolUse" and now - last < RUNNING_CAP_S
        app = projects.get(sess, app)
        is_boss = role != "swarm" and aid == (sess or "")[:8]
        node_id = f"{sess}|{aid}"
        if is_boss:
            bosses.add(sess)
        nodes.append({
            "id": node_id, "session_id": sess, "agent_id": aid, "project": app or "?",
            "label": labels.get(sess, sess[:LABEL_CHARS]) if is_boss else short_name(role or "subagent"),
            "title": titles.get(sess, sess) if is_boss else (role or "subagent"),
            "model": agent_model(sess, aid), **({"harness": session_harness(sess)} if is_boss else {}),
            "type": "boss" if is_boss else "subagent", "role": "boss" if is_boss else (role or "subagent"),
            "status": "active" if running or now - last < ACTIVE_WINDOW_S else "idle", "running": running,
            "last_seen": last, "first_seen": first, "events": n,
        })
    for nd in nodes:
        if nd["type"] == "subagent":
            boss_id = f"{nd['session_id']}|{nd['session_id'][:8]}"
            if nd["session_id"] not in bosses:  # boss had no tool calls in window; keep the edge meaningful
                bosses.add(nd["session_id"])
                nodes.append({"id": boss_id, "session_id": nd["session_id"], "agent_id": nd["session_id"][:8],
                              "label": labels.get(nd["session_id"], nd["session_id"][:LABEL_CHARS]),
                              "title": titles.get(nd["session_id"], nd["session_id"]),
                              "project": nd["project"], "type": "boss", "role": "boss", "status": "idle",
                              "harness": session_harness(nd["session_id"]),
                              "model": agent_model(nd["session_id"], nd["session_id"][:8]), "last_seen": nd["last_seen"], "events": 0})
            edges.append({"source": boss_id, "target": nd["id"], "type": "spawned"})
    return {"nodes": nodes, "edges": edges, "window_s": GRAPH_WINDOW_S, "generated_at": now}


CARD_EVENTS = 30  # cards show 6 lines and scroll for the rest


WEBCHAT_GROUP = "WebChat"


def webchat_sessions() -> set[str]:
    try:
        registry = svc_chat._load_registry()
    except OSError:
        return set()
    sids = {sid for sid, c in registry.items()
            if isinstance(c, dict) and c.get("origin") != "mail"}
    return sids | {old for old, new in svc_chat._old_to_new_session_id.items() if new in sids}


def build_hierarchy(nodes: list[dict], edges: list[dict], events: list[dict], workers: list[dict],
                    worker_project: str | None, webchat: set[str] = frozenset()) -> list[dict]:
    """Project → boss → children (subagent / swarm / script). Each boss & subagent carries its last CARD_EVENTS events.

    Swarm pipeline workers are attached to the boss that launched them when the pipeline recorded its session,
    otherwise to the most recently active boss of the launch project (flagged `attached_by: "project"`).
    """
    by_agent: dict[str, list[dict]] = {}
    for e in events:  # newest first
        lst = by_agent.setdefault(f"{e['session_id']}|{e['agent_id']}", [])
        if len(lst) < CARD_EVENTS:
            lst.append({k: e.get(k) for k in ("id", "ts", "event_type", "tool_name", "tool_input", "duration_ms", "is_loop", "status")})
    node_by_id = {n["id"]: dict(n, event_count=n["events"], events=by_agent.get(n["id"], []), children=[],
                                 **({"project": WEBCHAT_GROUP} if n["session_id"] in webchat else {})) for n in nodes}
    for e in edges:
        if e["source"] in node_by_id and e["target"] in node_by_id:
            child = node_by_id[e["target"]]
            child["kind"] = "subagent"
            node_by_id[e["source"]]["children"].append(child)

    for n in node_by_id.values():  # subagents in spawn order
        n["children"].sort(key=lambda c: c.get("first_seen") or 0)

    projects: dict[str, dict] = {}
    for n in node_by_id.values():
        if n["type"] == "boss":
            projects.setdefault(n["project"], {"name": n["project"], "bosses": []})["bosses"].append(n)
    for p in projects.values():  # start order: a new boss appends at the end, an active boss never jumps
        p["bosses"].sort(key=lambda b: (b.get("first_seen") or 0, b.get("session_id") or ""))

    # Swarm workers report hook events as "<boss8>:w-<task id>" children (role "swarm"). Fold those event nodes
    # into the matching pipeline card so each worker appears once, with its live stream.
    swarm_nodes = {}
    for n in list(node_by_id.values()):
        aid = n.get("agent_id") or ""
        if ":w-" in aid or n.get("role") == "swarm":
            swarm_nodes.setdefault((n["session_id"], aid.split(":w-", 1)[-1]), []).append(n)
        n["children"] = [c for c in n["children"] if ":w-" not in (c.get("agent_id") or "") and c.get("role") != "swarm"]

    for w in workers:
        child = dict(w, kind="script" if w.get("type") == "script_only" else "swarm",
                     label=worker_label(str(w.get("id") or ""), w.get("title")))
        matched = []
        task_id = str(w.get("id", ""))
        for key in list(swarm_nodes):
            session, tid = key
            if w.get("launch_session") and session != w["launch_session"]:
                continue
            if task_id.startswith(tid):
                matched.extend(swarm_nodes.pop(key))
        if matched:
            stream = sorted((e for n in matched for e in n["events"]), key=lambda e: e.get("ts") or 0, reverse=True)
            child.update(events=stream[:CARD_EVENTS], event_count=sum(n["event_count"] for n in matched), node_id=matched[0]["id"])
        sess = w.get("launch_session")
        boss = next((b for p in projects.values() for b in p["bosses"] if sess and b["session_id"] == sess), None)
        wp = w.get("launch_project") or worker_project
        if boss is None:
            proj = projects.get(wp or "")
            boss = max(proj["bosses"], key=lambda b: b["last_seen"]) if proj and proj["bosses"] else None
            child["attached_by"] = "project"
        if boss is None:  # nobody to hang it on: show it under its project without a boss
            p = projects.setdefault(wp or "unknown", {"name": wp or "unknown", "bosses": []})
            p.setdefault("orphans", []).append(child)
        else:
            boss["children"].append(child)
    return sorted(projects.values(), key=lambda p: (p["name"].casefold(), p["name"]))  # alphabetical, stable across polls


def hierarchy_response(snapshot):
    # Normalize legacy cards at the wire boundary, without mutating the shared snapshot.
    def cards(items):
        return [{**t, 'depends_on': list(t.get('dependsOn') or t.get('depends_on') or [])}
                if t.get('kind') in ('swarm', 'script') else t for t in items]

    projects = []
    for project in snapshot['projects']:
        p = dict(project)
        p['bosses'] = [{**b, 'children': cards(b['children'])} for b in p['bosses']]
        if 'orphans' in p:
            p['orphans'] = cards(p['orphans'])
        projects.append(p)
    return {**snapshot, 'projects': projects}

def get_hierarchy() -> dict:
    t0 = time.perf_counter()
    graph = get_agent_graph()
    t_graph = time.perf_counter()
    with _db_read() as conn:
        conn.row_factory = sqlite3.Row
        events = [dict(r) for r in conn.execute(
            """
            SELECT id, ts, event_type, session_id, agent_id, tool_name, substr(tool_input, 1, 200) AS tool_input,
                   duration_ms, is_loop, status
            FROM events WHERE ts > ? AND event_type IN ('PreToolUse', 'PostToolUse')
            ORDER BY id DESC LIMIT 1500
            """,
            (time.time() - GRAPH_WINDOW_S,),
        ).fetchall()]
    t_events = time.perf_counter()
    workers = get_worker_cards()
    t_workers = time.perf_counter()
    for w in workers:  # pipelines from different projects run at once: each worker falls back to its own project
        if w.get("launch_cwd"):
            w["launch_project"] = project_name(w["launch_cwd"], None)
    launch_cwd = next((w.get("launch_cwd") for w in workers if w.get("launch_cwd")), None)
    wp = project_name(launch_cwd, None) if launch_cwd else None
    projects = build_hierarchy(graph["nodes"], graph["edges"], events, workers, wp, webchat_sessions())
    end = time.perf_counter()
    if end - t0 > 1.0:  # the pollers must never wait on this: dashboard.err.log is where a slow phase shows up
        print(f"🎅 hierarchy slow: total={end - t0:.1f}s graph={t_graph - t0:.1f}s workers={t_workers - t_events:.1f}s "
              f"events={t_events - t_graph:.1f}s build={end - t_workers:.1f}s", file=sys.stderr)
    return {"projects": projects, "window_s": GRAPH_WINDOW_S, "generated_at": time.time()}


HIERARCHY_TTL_S = 2.0   # retained for callers; unchanged content is not expired by the polling TTL
HIERARCHY_MAX_AGE_S = 30.0  # graph windows/status, transcript metadata and finished pipeline expiry
_hier_snapshot: dict | None = None
_hier_at: float = 0.0
_hier_attempt_at: float = 0.0
_hier_key: tuple | None = None
_hier_refreshing = False
_hier_error: str | None = None
_hier_error_logged: set[str] = set()
_hier_lock = threading.Condition()
_hier_input_lock = threading.Lock()
_hier_reader: sqlite3.Connection | None = None
_hier_reader_id: tuple | None = None


def _hier_change_key() -> tuple:
    """No event payloads or transcript globs on polls. data_version also covers sessions/ended updates.

    Keep one read-only connection: data_version is meaningful only across reads on the SAME connection.
    Separate scalar subqueries let MAX use the rowid index and COUNT use a covering index, not payloads.
    Track every live/recent pipeline's mtime, including edits that don't change the newest file.
    """
    global _hier_reader, _hier_reader_id
    with _hier_input_lock:
        path = DB_PATH.resolve()
        st = path.stat()
        identity = (path, st.st_dev, st.st_ino)
        if _hier_reader is None or identity != _hier_reader_id:
            if _hier_reader is not None:
                _hier_reader.close()
            _hier_reader = None
            _hier_reader = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, check_same_thread=False, timeout=0.1)
            _hier_reader_id = identity
        db_key = _hier_reader.execute(
            "SELECT (SELECT MAX(id) FROM events), (SELECT COUNT(*) FROM events), data_version FROM pragma_data_version"
        ).fetchone()
        pipeline_key = []
        for f, stamp in _pipeline_file_stamps(time.time()):
            data = _read_pipeline_cached(f, stamp=stamp) or {}
            worktrees = tuple((t.get("worktree"), bool(t.get("worktree")) and os.path.isdir(t["worktree"]))
                              for t in data.get("tasks") or [] if t.get("status") not in ("completed", "failed"))
            pipeline_key.append((f, stamp, runner_gone(data), worktrees))
        return (identity, db_key, tuple(pipeline_key))


def _hier_refresh(key: tuple | None = None) -> None:
    """Swap only a successful compute; retain the PRE-compute key so racing writes cannot be lost."""
    global _hier_snapshot, _hier_at, _hier_key, _hier_refreshing, _hier_error, _hier_attempt_at
    out, err = None, "hierarchy refresh interrupted"
    try:
        out, err = get_hierarchy(), None
    except Exception as e:  # noqa: BLE001 — keep the last good snapshot and expose the failure
        err = f"{type(e).__name__}: {e}"
        if err not in _hier_error_logged:
            _hier_error_logged.add(err)
            print(f"🎅 hierarchy refresh failed: {err}", file=sys.stderr)
    finally:
        with _hier_lock:
            _hier_error = err
            if err is None:
                _hier_snapshot, _hier_at, _hier_key = out, time.time(), key
            _hier_attempt_at = time.monotonic()
            _hier_refreshing = False
            _hier_lock.notify_all()


def hierarchy_snapshot(now: float | None = None) -> dict:
    """Serve unchanged content past the polling TTL; one nonblocking refresh on change or after 30 s.

    Cold callers (including warmup) share one compute. Warm callers never wait for a compute. A detected
    change schedules refresh on that very call; subsequent polls see the new body once it completes.
    Non-file state and time-derived fields are re-evaluated at least every HIERARCHY_MAX_AGE_S of polling.
    """
    global _hier_refreshing, _hier_error
    now = time.time() if now is None else now
    try:
        key = _hier_change_key()
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError) as e:
        key = None  # failed validation must never certify cached content as unchanged
        with _hier_lock:
            _hier_error = f"{type(e).__name__}: {e}"
            if _hier_error not in _hier_error_logged:
                _hier_error_logged.add(_hier_error)
                print(f"🎅 hierarchy key failed: {_hier_error}", file=sys.stderr)
    with _hier_lock:
        while _hier_snapshot is None and _hier_refreshing:
            _hier_lock.wait()
        err, at, snap = _hier_error, _hier_at, _hier_snapshot
        retry_ready = not err or time.monotonic() - _hier_attempt_at >= HIERARCHY_TTL_S
        refresh = not _hier_refreshing and retry_ready and (snap is None or key is None or key != _hier_key
                                                           or now - at >= HIERARCHY_MAX_AGE_S or err)
        if snap is None and not refresh:
            raise RuntimeError(err)
        if refresh:
            _hier_refreshing = True
            if snap is not None:
                try:
                    threading.Thread(target=_hier_refresh, args=(key,), name="hierarchy-refresh", daemon=True).start()
                except RuntimeError:
                    _hier_refreshing = False
                    _hier_lock.notify_all()
                    raise
    if snap is None:
        _hier_refresh(key)
        with _hier_lock:
            snap, at, err = _hier_snapshot, _hier_at, _hier_error
        if snap is None:
            raise RuntimeError(err)
    out = dict(snap)
    out["cached_at"] = at
    out["stale_s"] = round(now - at, 1)
    if err:
        out["error"] = err
    return out


PIPELINE_STALE_S = 600  # a finished pipeline's cards stay visible this long, then the panel clears


def _task_cli(task: dict, default_cli: str) -> str:
    if task.get("cli"):
        return task["cli"]
    if task.get("type") == "script_only":
        return "script"
    provider = str(task.get("model") or "").partition("/")[0]
    if provider in ("agy", "muse", "claude", "codex") or provider in WORKER_CLIS:
        return provider
    path = Path(task.get("log_file") or "")
    if path.is_file():
        try:
            with path.open("rb") as stream:
                head = stream.read(2048).decode("utf-8", "replace")
            if re.search(r'"type"\s*:\s*"thread\.started"', head) or "🤖 codex " in head:
                return "codex"
            if re.search(r'"type"\s*:\s*"session"', head) or "🤖 pi " in head:
                return "pi"
            if re.search(r'"type"\s*:\s*"system"', head):
                # maki's stream-json init mirrors claude's, but its tool names are lowercase ("index", "bash")
                if re.search(r'"tools"\s*:\s*\[\s*"(?!mcp__)[a-z]', head):
                    return "maki"
                return "claude"
        except OSError:
            pass
    return default_cli


def _load_pipeline_cards(pipeline_file: Path, now: float, stamp: tuple | None = None) -> list[dict]:
    """Cards of one /santaclaude:run pipeline. Empty once it finished more than PIPELINE_STALE_S ago."""
    if stamp is None:
        try:
            stamp = _hier_file_key(pipeline_file)
        except OSError:
            return []
    data = _read_pipeline_cached(pipeline_file, stamp=stamp)
    if not data:
        return []
    age = now - stamp[1] / 1e9
    tasks = data.get("tasks") or []
    finished = data.get("status") in ("completed", "failed") or runner_gone(data) or all(
        t.get("status") in ("completed", "failed") for t in tasks)
    if finished and age > PIPELINE_STALE_S:
        return []
    tasks = [dict(t) for t in tasks if t.get("status") not in ("completed", "failed")]  # finished workers leave live views
    if not tasks:
        return []
    launch_harness = data.get("launch_harness") or session_harness(str(data.get("session_id") or ""))
    default_cli = _default_cli_from_cfg(_read_json(CONFIG_PATH) or {})
    for t in tasks:
        wt = t.get("worktree")
        t["worktree_exists"] = bool(wt) and os.path.isdir(wt)
        t["pipeline"] = data.get("name")
        t["pipeline_id"] = data.get("pipelineId")
        t["launch_cwd"] = data.get("cwd")
        t["launch_session"] = data.get("session_id")
        t["launch_harness"] = launch_harness
        t["pipeline_mode"] = data.get("mode")
        if 'dependsOn' in t:
            t['depends_on'] = list(t.get('dependsOn') or [])
        t["cli"] = _task_cli(t, default_cli)
    return tasks


_LOG_SECRET = re.compile(r'''(\bBearer\s+|\b(?:SANTA_PI_GATEWAY_KEY|[\w-]*(?:API_KEY|ACCESS_TOKEN|PASSWORD))["']?\s*[:=]\s*["']?)[^\s"'`,}]+''', re.I)


def _redact_log(text: str) -> str:
    return _LOG_SECRET.sub(r"\1[REDACTED]", text)


def _log_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return _redact_log(value)
    return _redact_log(json.dumps(value, ensure_ascii=False))


def _tool_result(value) -> str:
    if isinstance(value, dict) and "content" in value:
        value = value["content"]
    if isinstance(value, list):
        return "\n".join(_log_text(b.get("text", b) if isinstance(b, dict) else b) for b in value)
    return _log_text(value)


class _TaskLog:
    """Stream the run for counts, retaining a bounded entry window and correlation state."""
    def __init__(self, limit: int):
        self.entries = deque(maxlen=limit)
        self.counts = Counter()
        self.calls = OrderedDict()
        self.stream_thinking = set()

    def add(self, kind, text, ts=None, **fields):
        entry = dict(kind=kind, text=_log_text(text), ts=ts, **fields)
        self.entries.append(entry)
        self.counts[kind] += 1
        return entry

    def tool(self, call_id, name, ts, args=None, output=None, error=False):
        key = str(call_id) if call_id is not None else None
        entry = self.calls.get(key)
        if entry is None:
            entry = self.add("tool", name or "tool", ts, tool=name or "tool", is_error=False)
            if key is not None:
                self.calls[key] = entry
                if len(self.calls) > 2000:
                    self.calls.popitem(last=False)
        if args is not None:
            entry["tool_input"] = _log_text(args)
        if output is not None:
            entry["tool_output"] = _tool_result(output)
        if error:
            entry["is_error"] = True
        return entry

    def line(self, line: str, script: bool):
        line = line.rstrip("\r\n")
        if not line:
            return
        if line.startswith("[ERR]"):
            self.add("stderr", line[5:].lstrip(), is_error=True)
            return
        try:
            item = None if script else json.loads(line)
        except ValueError:
            item = None
        if not isinstance(item, dict):
            self.add("system" if line.startswith(("===", "📦", "⚠️", "jev →", "🤖")) else "stdout", line)
            return
        ts = record_timestamp(item)
        kind = item.get("type")
        for block in assistant_blocks(item):
            b = block.get("type")
            if b in ("thinking", "text") and isinstance(block.get(b), str) and block[b]:
                if kind == "message_update":
                    self.stream_thinking.add(block[b])
                elif b == "thinking" and block[b] in self.stream_thinking:
                    self.stream_thinking.discard(block[b])
                    continue
                self.add(b, block[b], ts)
            elif b in ("toolCall", "tool_use"):
                self.tool(block.get("id"), block.get("name"), ts, block.get("arguments", block.get("input", {})))
        if kind in ("message_end", "message", "message_start"):
            self.stream_thinking.clear()
        if kind in ("tool_execution_start", "tool_execution_end"):
            self.tool(item.get("toolCallId"), item.get("toolName"), ts, item.get("args"), item.get("result"), item.get("isError"))
        elif kind == "user" and isinstance(item.get("message"), dict):
            content = item["message"].get("content")
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    self.tool(b.get("tool_use_id"), None, ts, output=b.get("content"), error=b.get("is_error"))
        elif kind == "system" or kind == "session":
            self.add("system", item, ts)
        elif item.get("event") in ("step_update", "result"):
            self.agy(item, ts)
        elif isinstance(item.get("payload_type"), str) and isinstance(item.get("payload"), dict):
            payload = item["payload"]
            if item["payload_type"] == "tool.result":
                facts = payload.get("correlation_facts")
                facts = facts if isinstance(facts, dict) else {}
                self.tool(None, facts.get("tool_name"), ts, output=payload.get("text"), error=facts.get("outcome") not in (None, "success"))
            elif item["payload_type"].startswith("run.terminal."):
                self.add("text", payload.get("text") or payload.get("reason") or payload.get("terminal"), ts,
                         is_error=item["payload_type"] != "run.terminal.completed")

    def agy(self, item, ts):
        payload = item.get(item["event"])
        if not isinstance(payload, dict):
            return
        if item["event"] == "result":
            self.add("text", payload.get("response") or payload.get("error"), ts, is_error=payload.get("status") != "SUCCESS")
        elif payload.get("step_type") == "tool":
            info = payload.get("tool_info")
            info = info if isinstance(info, dict) else {}
            err = info.get("error") or payload.get("error")
            self.tool(payload.get("step_index"), payload.get("tool_name") or info.get("name"), ts,
                      info.get("parameters"), err or info.get("result"), bool(err) or payload.get("state") in ("ERROR", "FAILED"))
        elif payload.get("text_delta"):
            self.add("text", payload["text_delta"], ts)

    def hooks(self, conn, session_id, task_id):
        """Hooks have no toolCallId. Match by name and input, or by call order when input is absent."""
        rows = conn.execute("""SELECT ts,event_type,agent_id,tool_name,substr(tool_input,1,8000),
                                      substr(tool_output,1,8000),duration_ms,status
                               FROM events WHERE session_id=? AND agent_id IN (?,?) ORDER BY ts,id""",
                            (session_id, task_id, worker_agent_id(session_id, task_id)))
        has_stream_tools = self.counts["tool"] > 0
        has_stream = bool(self.entries)
        by_tool = defaultdict(deque)
        pending = defaultdict(deque)

        def input_key(value):
            try:
                return json.dumps(json.loads(value), sort_keys=True, ensure_ascii=False)
            except (TypeError, ValueError):
                return value or ""

        def take(queue, args):
            for i, entry in enumerate(queue):
                value = input_key(entry.get("tool_input"))
                if not args or not value or value == args:
                    del queue[i]
                    return entry
            return None

        for entry in self.entries:
            if entry["kind"] == "tool":
                by_tool[entry["tool"]].append(entry)
        for ts, event, agent, name, args, output, duration, status in rows:
            if event not in ("PreToolUse", "PostToolUse"):
                if not has_stream:
                    self.add("system", output or event, ts, event_type=event, event_status=status)
                continue
            key = input_key(_log_text(args))
            queue = pending[agent, name]
            entry = take(queue, key) if event == "PostToolUse" else None
            if entry is None:
                entry = take(by_tool[name], key)
            if entry is None:
                if has_stream_tools:
                    continue
                entry = self.tool(None, name, ts, args)
            if event == "PreToolUse":
                queue.append(entry)
            else:
                if output and not entry.get("tool_output"):
                    entry["tool_output"] = _log_text(output)
                entry.update(duration_ms=duration, status=status, is_error=entry["is_error"] or status in ("error", "failed"))
            if entry.get("ts") is None:
                entry["ts"] = ts


def task_log_response(params: dict) -> tuple[int, dict]:
    try:
        if any(k not in ("pipeline_id", "task_id", "limit", "raw_bytes") or len(v) != 1 for k, v in params.items()):
            raise ValueError
        pid, tid = (params[key][0] for key in ("pipeline_id", "task_id"))
        if not all(re.fullmatch(r"[A-Za-z0-9._-]+", s) and s not in (".", "..") for s in (pid, tid)):
            raise ValueError
        limit = int(params.get("limit", [600])[0])
        raw_bytes = int(params.get("raw_bytes", [163840])[0])
        if not 1 <= limit <= 2000 or not 1024 <= raw_bytes <= 262144:
            raise ValueError
    except (KeyError, ValueError):
        return 400, {"error": "invalid task_log parameters"}
    try:
        root = (svc_common.santawork_home()).resolve()
        run = root / "runs" / pid
        pipeline, log, summary = ((root / "pipelines" / f"{pid}.json").resolve(), (run / f"{tid}.log").resolve(),
                                  (run / f"{tid}.summary.json").resolve())
        confined = all(root in path.parents for path in (pipeline, log, summary, DB_PATH.resolve()))
    except (OSError, RuntimeError):
        confined = False
    if not confined:
        return 403, {"error": "task path outside dashboard root"}
    data = _read_json(pipeline) or {}
    task = next((t for t in data.get("tasks") or [] if isinstance(t, dict) and str(t.get("id")) == tid), {})
    sess = data.get("session_id")
    meta = {**task, "session_id": sess, "task_id": tid, "pipeline_id": pid, "pipeline_mode": data.get("mode"),
            "launch_harness": data.get("launch_harness") or (session_harness(sess) if sess and DB_PATH.is_file() else None),
            "summary": _read_json(summary)}
    if task or log.is_file():
        meta["cli"] = _task_cli(dict(task, log_file=str(log)), _default_cli_from_cfg(_read_json(CONFIG_PATH) or {}))
    meta.pop("prompt", None)
    parsed = _TaskLog(limit)
    raw = deque()
    size = total = 0
    has_log = False
    if log.is_file():
        try:
            with log.open("rb") as stream:
                has_log = True
                # Snapshot the length so a busy writer cannot keep the request open indefinitely.
                remaining = os.fstat(stream.fileno()).st_size
                while remaining > 0:
                    line = stream.readline(remaining)
                    if not line:
                        break
                    remaining -= len(line)
                    total += len(line)
                    text = line.decode("utf-8", "replace")
                    safe = _redact_log(text).encode("utf-8")[-raw_bytes:]
                    raw.append(safe)
                    size += len(safe)
                    while size - len(raw[0]) >= raw_bytes:
                        size -= len(raw.popleft())
                    parsed.line(text, task.get("type") == "script_only")
        except OSError:
            pass  # Retention can remove a log between lookup and read. Hooks are still useful.
    if sess and DB_PATH.is_file():
        with _db_read() as conn:
            parsed.hooks(conn, sess, tid)
    return 200, {"available": has_log or bool(parsed.entries) or meta["summary"] is not None, "meta": meta,
                 "counts": dict(parsed.counts), "entries": list(parsed.entries),
                 "raw_tail": b"".join(raw)[-raw_bytes:].decode("utf-8", "replace"), "raw_truncated": max(total, size) > raw_bytes}


def get_worker_cards() -> list[dict]:
    """Active worker task cards of every running pipeline (newest pipeline first) for the parallel Kanban view."""
    now = time.time()
    return [t for f, stamp in _pipeline_file_stamps(now) for t in _load_pipeline_cards(f, now, stamp=stamp)]


PROFILER_WINDOW_S = 900
PROFILER_MAX_WINDOW_S = 7 * 86400  # events are pruned after 7 days anyway
THINK_GAP_CAP_S = 120.0  # Post→Pre gaps longer than this are the human idling, not the model
RUNNING_CAP_S = 600.0    # a PreToolUse with no PostToolUse younger than this is drawn as still running
DELEGATE_TOOLS = ("Agent", "Task")
SPAN_KINDS = ("think", "bash", "tools", "delegate")


def _tool_kind(tool: str) -> str:
    if tool in ("Bash", "bash", "run_command", "shell", "exec_command", "local_shell"):
        return "bash"
    return "delegate" if tool in (*DELEGATE_TOOLS, "invoke_subagent", "subagent", "spawn_agent") else "tools"


def compute_spans(rows: list[tuple], now: float | None = None,
                  projects: dict[str, str] | None = None,
                  labels: dict[str, str] | None = None,
                  titles: dict[str, str] | None = None) -> tuple[dict, list[dict]]:
    """Turn hook events into per-agent time spans.

    rows = (ts, event_type, session_id, agent_id, role, source_app, tool_name, duration_ms), ts-ordered.
    think    = an agent's PostToolUse → its next PreToolUse (the model deciding the next call);
    bash/tools/delegate = measured Pre→Post tool durations, placed ending at the PostToolUse;
    running  = the agent's last PreToolUse still has no PostToolUse.
    Each agent is timed only against its own events, so parallel sessions never interleave.
    """
    agents: dict[tuple[str, str], dict] = {}
    spans: list[dict] = []
    prev: dict[tuple[str, str], tuple[float, str, str]] = {}
    for ts, etype, sess, aid, role, app, tool, dur in rows:
        key = (sess or "main", aid or "boss")
        a = agents.get(key)
        if a is None:
            is_boss = key[1] == key[0][:8] or key[1] == "boss"
            a = agents[key] = {
                "key": f"{key[0]}|{key[1]}", "session_id": key[0], "agent_id": key[1], "is_boss": is_boss,
                "label": (labels or {}).get(key[0], key[0][:LABEL_CHARS]) if is_boss else short_name(role or "subagent"),
                "title": (titles or {}).get(key[0], key[0]) if is_boss else (role or "subagent"),
                "role": "boss" if is_boss else (role or "subagent"),
                "project": (projects or {}).get(key[0]) or app or "",
                "events": 0, "first_seen": ts, "last_seen": ts,
            }
        a["events"] += 1
        a["last_seen"] = ts
        p = prev.get(key)
        if etype == "PostToolUse" and dur:
            spans.append({"agent": a["key"], "kind": _tool_kind(tool), "tool": tool,
                          "start": ts - dur / 1000.0, "end": ts})
        elif etype == "PreToolUse" and p and p[1] == "PostToolUse" and 0 < ts - p[0] < THINK_GAP_CAP_S:
            spans.append({"agent": a["key"], "kind": "think", "tool": "", "start": p[0], "end": ts})
        prev[key] = (ts, etype, tool)

    now = time.time() if now is None else now
    for key, (ts, etype, tool) in prev.items():
        if etype == "PreToolUse" and 0 <= now - ts < RUNNING_CAP_S:
            spans.append({"agent": agents[key]["key"], "kind": "running", "tool": tool, "start": ts, "end": now})
    return agents, spans


def _order_agents(agents: list[dict]) -> list[dict]:
    """Group by project (alphabetical), then session (start order); in a session the boss, then children in spawn order."""
    sess_first: dict[str, float] = {}
    for a in agents:
        sess_first[a["session_id"]] = min(sess_first.get(a["session_id"], float("inf")), a["first_seen"])
    return sorted(agents, key=lambda a: (a["project"].casefold(), a["project"], sess_first[a["session_id"]],
                                         a["session_id"], not a["is_boss"], a["first_seen"]))


def compute_agent_breakdown(rows: list[tuple], since: float | None = None, until: float | None = None,
                            projects: dict[str, str] | None = None, labels: dict[str, str] | None = None,
                            titles: dict[str, str] | None = None) -> list[dict]:
    """Per-agent ms per span kind, clipped to [since, until] so a zoomed range only counts what is visible."""
    agents, spans = compute_spans(rows, projects=projects, labels=labels, titles=titles)
    lo = float("-inf") if since is None else since
    hi = float("inf") if until is None else until
    for a in agents.values():
        for k in SPAN_KINDS:
            a[f"{k}_ms"] = 0.0
    by_key = {a["key"]: a for a in agents.values()}
    for s in spans:
        if s["kind"] not in SPAN_KINDS:
            continue
        overlap = min(s["end"], hi) - max(s["start"], lo)
        if overlap > 0:
            by_key[s["agent"]][f"{s['kind']}_ms"] += overlap * 1000
    out = []
    for a in agents.values():
        for k in SPAN_KINDS:
            a[f"{k}_ms"] = int(round(a[f"{k}_ms"]))  # round, not truncate: a 1ms tool call is 0.999 after float math
        a["total_ms"] = sum(a[f"{k}_ms"] for k in SPAN_KINDS)
        out.append(a)
    return _order_agents(out)


def _clamp_range(since: float | None, until: float | None) -> tuple[float, float]:
    now = time.time()
    until = now if until is None else min(until, now)
    since = until - PROFILER_WINDOW_S if since is None else since
    since = max(since, until - PROFILER_MAX_WINDOW_S)
    return (since, until) if since < until else (until - 1, until)


def _rows_between(since: float, until: float) -> list[tuple]:
    # pad the start so a tool that began before the range (Pre outside, Post inside) still has its span
    with _db_read() as conn:
        return conn.execute(
            """
            SELECT ts, event_type, session_id, agent_id, role, source_app, tool_name, duration_ms
            FROM events WHERE ts >= ? AND ts <= ? AND event_type IN ('PreToolUse', 'PostToolUse')
            ORDER BY ts, id
            """,
            (since - THINK_GAP_CAP_S, until + RUNNING_CAP_S),
        ).fetchall()


TIMELINE_TTL_S = 2.0
TIMELINE_CACHE_SIZE = 32  # live buckets and exact historical ranges share a bounded LRU
_timeline_cache: OrderedDict = OrderedDict()
_timeline_inflight: dict[tuple, Future] = {}
_timeline_lock = threading.Lock()


def _timeline_inputs(since: float, until: float) -> dict:
    """Read shared inputs once; rendering still uses the caller's exact padded range."""
    rows = _rows_between(since, until)
    sids = {r[2] for r in rows}
    done = ended_agents() | workflow_finished_agents(sids)
    gone = {s for s, a in done if a == (s or "")[:8]} | {s for s in sids if _is_released(s)}
    return {"rows": rows, "done": done, "gone": gone, "workers": running_workers(),
            "projects": session_projects(sids), "labels": session_labels(sids),
            "session_titles": session_titles(sids),
            "titles": {str(w.get("id", "")): w.get("title") for w in get_worker_cards()}}


def _timeline_snapshot(since: float, until: float) -> dict:
    # swarm.js sends fractional rolling timestamps; its future timeline pad is already clamped to now.
    # Expand both bucket edges, then filter rows BEFORE compute_spans (agent metadata/prev must be exact).
    if until >= time.time() - RUNNING_CAP_S:
        end, window = until // 1, round(until - since)
        key, lo, hi = ("live", end, window), end - window - 1, end + 1
    else:
        key, lo, hi = ("history", since, until), since, until
    with _timeline_lock:
        cutoff = time.monotonic() - TIMELINE_TTL_S
        for expired in [k for k, (at, _) in _timeline_cache.items() if at <= cutoff]:
            del _timeline_cache[expired]
        hit = _timeline_cache.get(key)
        if hit is not None and time.monotonic() - hit[0] < TIMELINE_TTL_S:
            _timeline_cache.move_to_end(key)
            return hit[1]
        flight = _timeline_inflight.get(key)
        owner = flight is None
        if owner:
            flight = _timeline_inflight[key] = Future()
    if not owner:
        return flight.result()  # wait without the cache lock; failures reach every waiting request
    try:
        started = time.monotonic()  # freshness counts from BEFORE I/O, not after a slow build
        snap = _timeline_inputs(lo, hi)
        with _timeline_lock:
            _timeline_cache[key] = (started, snap)
            _timeline_cache.move_to_end(key)
            while len(_timeline_cache) > TIMELINE_CACHE_SIZE:
                _timeline_cache.popitem(last=False)
        flight.set_result(snap)
        return snap
    except BaseException as exc:
        flight.set_exception(exc)
        raise
    finally:
        with _timeline_lock:
            del _timeline_inflight[key]


def _timeline_rows(snap: dict, since: float, until: float) -> list[tuple]:
    return [r for r in snap["rows"] if since - THINK_GAP_CAP_S <= r[0] <= until + RUNNING_CAP_S]


def _label_swarm_workers(agents, titles: dict | None = None) -> None:
    """Swarm worker rows ('<boss8>:w-<task id>') get their pipeline task title instead of the generic role."""
    if titles is None:
        titles = {str(w.get("id", "")): w.get("title") for w in get_worker_cards()}
    for a in agents:
        aid = a.get("agent_id") or ""
        if ":w-" in aid:
            tid = aid.split(":w-", 1)[1]
            title = next((t for i, t in titles.items() if i.startswith(tid)), None)
            a["label"] = worker_label(tid, title)
            a["title"] = f"{tid}: {title}" if title else tid


def get_bottleneck_metrics(since: float | None = None, until: float | None = None) -> dict:
    """Per-agent latency breakdown for [since, until] (default: rolling last PROFILER_WINDOW_S)."""
    since, until = _clamp_range(since, until)
    snap = _timeline_snapshot(since, until)
    rows = _timeline_rows(snap, since, until)
    agents = [a for a in compute_agent_breakdown(rows, since, until, snap["projects"], snap["labels"], snap.get("session_titles")) if a["total_ms"] > 0 or since <= a["last_seen"] <= until]
    _label_swarm_workers(agents, snap["titles"])
    return {"since": since, "until": until, "window_s": int(until - since), "agents": agents, "sample_events": len(rows)}


TIMELINE_MAX_SPANS = 6000


def get_timeline(since: float | None = None, until: float | None = None) -> dict:
    """Spans per agent overlapping [since, until], for the zoomable boss timeline."""
    since, until = _clamp_range(since, until)
    # live view only: agents that ended (SessionEnd/SubagentStop/worker exit) or were deleted in Desktop drop out
    snap = _timeline_snapshot(since, until)
    rows = [r for r in _timeline_rows(snap, since, until)
            if r[2] not in snap["gone"] and (r[2], r[3]) not in snap["done"]
            and not is_dead_worker(r[2], r[3], snap["workers"], r[4])]
    agents, spans = compute_spans(rows, projects=snap["projects"], labels=snap["labels"],
                                  titles=snap.get("session_titles"))
    spans = [s for s in spans if s["end"] >= since and s["start"] <= until]
    live = {s["agent"] for s in spans}
    rows = _order_agents([a for a in agents.values() if a["key"] in live or since <= a["last_seen"] <= until])
    _label_swarm_workers(rows, snap["titles"])
    truncated = len(spans) > TIMELINE_MAX_SPANS
    if truncated:  # keep the longest spans; tiny ones are sub-pixel at this zoom anyway
        spans = sorted(spans, key=lambda s: s["end"] - s["start"], reverse=True)[:TIMELINE_MAX_SPANS]
    return {"since": since, "until": until, "agents": rows, "spans": spans, "truncated": truncated}


# "unknown" until the first real probe lands — never show made-up latencies
_cached_services = {k: {"status": "unknown", "latency_ms": None} for k in ("code_index", "skill_resolver", "worker_memory")}


_cached_next: dict[str, str | None] = {"fast": None}
# "  2. [a/gpt-6-sol[1m]] effort=medium  ◀ next" or "  2. [a/gpt-6-sol[1m]]  ◀ next"
_POOL_LINE = re.compile(r"\[(\S+)\]")


def parse_next_picks(out: str) -> dict[str, str | None]:
    """`santa pool` prints one section per pool. Only fast ever marks a pick (`◀ next`): pinned is a list of
    job cards with random draws, so it has no upcoming pick — never a stale or invented one. An `enabled: …`
    line, `(off)` markers, `effort:` / `jev:` lines and the pinned block's per-card lists are all ignored, so
    a job named "fast" cannot overwrite the real pick either."""
    picks: dict[str, str | None] = {"fast": None}
    section = None
    for line in out.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("enabled:", "effort:", "jev:", "decision model:")):
            continue
        head = re.split(r"[\s(:·—-]", stripped, maxsplit=1)[0]
        if line[:1].strip() and line.rstrip().endswith(":"):  # unindented header line starts a new section
            section = "fast" if head == "fast" and "(off)" not in line else None
        elif section == "fast" and "◀ next" in line and (m := _POOL_LINE.search(line)):
            picks["fast"] = m.group(1).split("/", 1)[-1]  # drop the provider; the model itself may contain "/" or "[1m]"
    return picks


def _refresh_next_fast():
    try:
        out = subprocess.run([*PLUGIN_CLI, "pool"], capture_output=True, text=True, timeout=5).stdout
        _cached_next.update(parse_next_picks(out))
    except (OSError, subprocess.SubprocessError):
        pass


# ── Pool editor: catalog of models + save/reset of the worker pools in config/santawork.json ──
DEFAULT_POOLS_PATH = SANTA_ROOT / "config" / "santawork-default.json"
POOL_HISTORY_PATH = svc_common.santawork_home() / "pool-changes.jsonl"
FAST_EFFORTS = ("low", "medium", "high")
DEFAULT_FAST_EFFORT = "low"
DEFAULT_SWARM_CLIS = ("pi", "maki")
DEFAULT_SWARM_CLI = "maki"
_pool_lock = svc_common.CONFIG_LOCK
CATALOG_ERROR_TTL = 30
_agy_cache: dict = {"key": None, "models": None, "error": None}
NON_CHAT = svc_chat.NON_CHAT_MODELS
WORKER_CLIS = provider_gateway.NATIVE_PROVIDERS


def claude_cli_denied(model: str, provider: str = "") -> bool:
    return False


def cli_usable(model: str, provider: str = "", default_cli: str = DEFAULT_SWARM_CLI) -> bool:
    return not claude_cli_denied(model, provider)


# muse has no command that lists (or validates) its catalog, and wonder ids are not even in its binary:
# each id here was confirmed with `muse exec --model <id>` via local CLI
MUSE_KNOWN = ["muse-spark-1.3", "muse-wonder-1.0"]
# every one of these completed `muse exec --reasoning-effort <e>` on each id above (ultra is gated: muse drops it to xhigh)
MUSE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# mirrors cliBackends.ts NAMED_EFFORT: agy ids end in their tier, muse pool entries are "<id>-<effort>"
NAMED_EFFORT = re.compile(r"-(minimal|low|medium|high|xhigh|max)$")

def base_model(model: str, provider: str) -> str:
    """Worker CLIs (agy/muse) store base model names without a trailing -<effort> suffix; gateway ('a') ids stay as-is."""
    model = str(model or "").strip()
    if provider in ("agy", "muse"):
        return NAMED_EFFORT.sub("", model) or model
    return model


_cli_paths_from_cfg = svc_chat._cli_paths_from_cfg


def _cli_path(name: str, cfg: dict | None = None) -> str | None:
    """SANTA_<NAME>_BIN, then engine_policy.cli_paths (pi/maki; an invalid explicit path is None, not PATH),
    then PATH + common install dirs (launchd starts the dashboard with a bare PATH)."""
    if name not in DEFAULT_SWARM_CLIS:
        return os.environ.get(f"SANTA_{name.upper()}_BIN") or svc_chat._auto_bin(name)
    return svc_chat.resolve_cli_bin(name, cfg)


def validate_cli_paths(raw: object) -> tuple[dict | None, list[str]]:
    if raw is None:
        return None, []
    if not isinstance(raw, dict):
        return None, ["cli_paths must be an object"]
    out, errors = {}, []
    for k, v in raw.items():
        if k not in DEFAULT_SWARM_CLIS:
            errors.append(f"cli_paths: unknown cli {k!r}")
        elif v is not None and (not isinstance(v, str) or len(v) > 512 or any(c in v for c in "\0\r\n")):
            errors.append(f"cli_paths.{k}: must be a string of at most 512 chars without NUL/newlines")
        else:
            out[k] = (v or "").strip()
    return out, errors


def _agy_cli_models() -> tuple[dict[str, str] | None, str | None]:
    """Run `agy models`; returns ({model_id: label}, None) when available, or (None, error_msg) when unavailable."""
    agy = _cli_path("agy")
    if not agy:
        return None, "agy: not installed"
    try:
        mtime = os.path.getmtime(agy) if os.path.exists(agy) else None
    except OSError:
        mtime = None
    cache_key = (agy, mtime)
    if _agy_cache["key"] == cache_key and (_agy_cache["models"] is not None or (
            _agy_cache["error"] is not None and time.time() - _agy_cache.get("at", 0) < CATALOG_ERROR_TTL)):
        return _agy_cache["models"], _agy_cache["error"]
    try:
        out = subprocess.run([agy, "models"], capture_output=True, text=True, timeout=20)
        found: dict[str, str] = {}
        for line in out.stdout.splitlines():
            mid, _, label = line.partition("\t")
            if label and re.fullmatch(r"[A-Za-z0-9][\w.\-\[\]]*", mid.strip()):
                found[mid.strip()] = label.strip()
        if not found:
            err = "agy: no models (run `agy` once in a terminal to log in)"
            _agy_cache.update(key=cache_key, models=None, error=err, at=time.time())
            return None, err
        _agy_cache.update(key=cache_key, models=found, error=None)
        return found, None
    except (OSError, subprocess.TimeoutExpired) as e:
        err = f"agy: {str(e)[:120]}"
        _agy_cache.update(key=cache_key, models=None, error=err, at=time.time())
        return None, err


def agy_listed_models() -> set[str] | None:
    """Set of full model ids reported by `agy models` (e.g. 'gemini-4-argon-high'), or None when unavailable."""
    found, _ = _agy_cli_models()
    return set(found) if found else None


def cli_catalog() -> tuple[list[dict], list[str]]:
    """List native CLI models, retaining any native entry already in a pool."""
    models: dict[tuple[str, str], str] = {}
    errors: list[str] = []
    agy_models, agy_err = _agy_cli_models()
    if agy_err:
        errors.append(agy_err)
    elif agy_models:
        for mid, label in agy_models.items():
            models[("agy", mid)] = label
    for m in MUSE_KNOWN:
        for effort in MUSE_EFFORTS:
            models[("muse", f"{m}-{effort}")] = f"{m} ({effort.capitalize()})"
    if not _cli_path("muse"):
        errors.append("muse: not installed")
    for cli, discover in (("claude", provider_gateway.discover_claude_models),
                          ("codex", provider_gateway.discover_codex_models)):
        if _cli_path(cli):
            models.update({(cli, mid): label for mid, label in discover()})
        else:
            errors.append(f"{cli}: not installed")
    try:
        bootstrap_config(CONFIG_PATH)
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        for pool in [*_pools_from_cfg(cfg).values(), _pinned_models(cfg)]:
            for e in pool if isinstance(pool, list) else []:
                if isinstance(e, dict) and e.get("provider") in WORKER_CLIS and e.get("model"):
                    prov, raw_m = e["provider"], str(e["model"])
                    b = base_model(raw_m, prov)
                    if not any(p == prov and base_model(m, p) == b for (p, m) in models):
                        models.setdefault((prov, raw_m), raw_m)
    except (OSError, ValueError):
        pass
    return ([{"id": f"{cli}/{m}", "provider": cli, "pool_provider": cli, "model": m, "label": label, "usable": True}
             for (cli, m), label in sorted(models.items())], errors)


_catalog_lock = threading.Lock()
_catalog_cache: dict = {}


def model_catalog() -> dict:
    bootstrap_config(CONFIG_PATH)
    try:
        stat = CONFIG_PATH.stat()
        key = (CONFIG_PATH, stat.st_ino, stat.st_mtime_ns)
    except OSError:
        key = (CONFIG_PATH,)
    with _catalog_lock:
        cached = _catalog_cache.get("data")
        if cached is not None and key == _catalog_cache.get("key"):
            ttl = CATALOG_ERROR_TTL if cached["error"] or cached["cli_errors"] else 300
            if time.monotonic() - _catalog_cache["at"] < ttl:
                return cached
        generation = _catalog_cache.get("generation", 0)
    data = _fetch_model_catalog()
    with _catalog_lock:
        if generation == _catalog_cache.get("generation", 0):
            _catalog_cache.update(key=key, at=time.monotonic(), data=data)
    return data


def invalidate_model_catalog() -> None:
    with _catalog_lock:
        _catalog_cache.update(data=None, generation=_catalog_cache.get("generation", 0) + 1)


def _fetch_model_catalog() -> dict:
    clis, cli_errors = cli_catalog()
    swarm, error = [], None
    try:
        hidden = svc_chat.load_chat_hidden_models()
        for provider in provider_gateway.custom_providers(CONFIG_PATH):
            if not provider.get("enabled", True):
                continue
            pid = provider["id"]
            for model in sorted(provider["models"]):
                if model in hidden or f"{pid}/{model}" in hidden or NON_CHAT.search(model):
                    continue
                subgroup = model.partition("/")[0] if pid == "a" and "/" in model else ""
                swarm.append({"id": model if pid == "a" else f"{pid}/{model}",
                              "provider": subgroup if pid == "a" else pid, "pool_provider": pid,
                              "subgroup": subgroup, "model": model, "label": model,
                              "usable": cli_usable(model, pid), "pi_only": claude_cli_denied(model, pid)})
    except (OSError, ValueError):
        error = "Cannot read custom providers"
    return {"swarm": swarm, "claude": [], "clis": clis, "cli_errors": cli_errors,
            "error": error, "fetched_at": time.time()}


def _normalise_pool_provider(provider: object) -> str:
    value = str(provider or "a")
    return value if provider_gateway.SLUG.fullmatch(value) else "a"


def _normalise_pool_entries(entries: list[dict], keep_weight: bool = False) -> list[dict]:
    """Read-migration for any pool/card list: normalise provider, strip agy/muse tier suffix to base,
    strip per-entry `effort` (and `weight` unless `keep_weight`), and dedupe variants keeping the first."""
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        provider = _normalise_pool_provider(entry.get("provider"))
        model = base_model(str(entry.get("model") or ""), provider)
        if not model or (provider, model) in seen:
            continue
        seen.add((provider, model))
        item: dict = {"provider": provider, "model": model}
        if keep_weight:
            try:
                item["weight"] = int(entry.get("weight", 1))
            except (TypeError, ValueError):
                item["weight"] = 1
        out.append(item)
    return out


def _normalise_pool_config(pools: dict) -> dict:
    return {name: _normalise_pool_entries(entries, keep_weight=False) for name, entries in pools.items()}


def _pools_from_cfg(cfg: dict) -> dict:
    return {"fast": cfg.get("mode_routes", {}).get("fast", {}).get("rotation", [])}


def _default_cli_from_cfg(cfg: dict) -> str:
    policy = cfg.get("engine_policy")
    cli = policy.get("default_cli") if isinstance(policy, dict) else None
    return cli if cli in DEFAULT_SWARM_CLIS else DEFAULT_SWARM_CLI


def _fast_effort_from_cfg(cfg: dict) -> str:
    routes = cfg.get("mode_routes") if isinstance(cfg, dict) else None
    fast = routes.get("fast") if isinstance(routes, dict) else None
    effort = fast.get("effort") if isinstance(fast, dict) else None
    return effort if isinstance(effort, str) and effort in FAST_EFFORTS else DEFAULT_FAST_EFFORT


# Pool modes: mode_routes.enabled = subset of POOL_MODES with "pinned" ALWAYS enabled (pinned cannot be disabled;
# fast can be toggled on/off). Absent = fast + pinned. The runner resolves priority pinned > fast.
POOL_MODES = ("fast", "pinned")
DEFAULT_ENABLED = ["fast", "pinned"]

# Pinned pool: mode_routes.pinned = {note, jev, default_job, default_boss, cards: [{title?, description?, names: [{name, description?}],
# models: [{provider, model}]}]}. No weights, no round-robin, no per-entry effort: a task names a job (or Jev picks one),
# effort comes from the task spec at launch, and the runner relays down the SAME card's list on failure.
# Agent Mail boss sessions select models from the card named by default_boss using the same card pick logic.
PINNED_JOB_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
PINNED_JOB_MAX = 32
PINNED_NAMES_CAP = 254  # Jev's API takes at most 255 options, one of them "none"
PINNED_TITLE_MAX = 60
PINNED_DESC_MAX = 300
POOL_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")


def _pinned_block(cfg: dict) -> dict:
    """mode_routes.pinned as on disk; {} when absent or malformed."""
    routes = cfg.get("mode_routes") if isinstance(cfg, dict) else None
    pinned = routes.get("pinned") if isinstance(routes, dict) else None
    return pinned if isinstance(pinned, dict) else {}


def _read_card(card: object) -> dict:
    """One card as the editor sees it: tolerant of hand edits (bad pieces are dropped, never raised on)."""
    card = card if isinstance(card, dict) else {}
    out: dict = {}
    for key in ("title", "description"):
        if isinstance(card.get(key), str) and card[key].strip():
            out[key] = card[key].strip()
    names = []
    for n in card.get("names") if isinstance(card.get("names"), list) else []:
        n = {"name": n} if isinstance(n, str) else n
        if isinstance(n, dict) and isinstance(n.get("name"), str):
            item = {"name": n["name"]}
            if isinstance(n.get("description"), str) and n["description"].strip():
                item["description"] = n["description"].strip()
            names.append(item)
    out["names"] = names
    models = card.get("models") if isinstance(card.get("models"), list) else []
    out["models"] = _normalise_pool_entries([m for m in models if isinstance(m, dict)], keep_weight=False)
    return out


def _legacy_cards(jobs: dict, descriptions: object, order: object = None) -> list[dict]:
    """The earlier `jobs` map ({job: [models]} + optional job_descriptions) as cards: one card per job."""
    names = list(jobs)
    if isinstance(order, list) and len(order) == len(names) and sorted(map(str, order)) == sorted(map(str, names)):
        names = [str(n) for n in order]  # browser objects re-sort integer-like keys; the explicit list wins
    descriptions = descriptions if isinstance(descriptions, dict) else {}
    cards = []
    for job in names:
        item = {"name": str(job)}
        if isinstance(descriptions.get(job), str) and descriptions[job].strip():
            item["description"] = descriptions[job].strip()
        cards.append({"title": str(job), "names": [item], "models": jobs[job] if isinstance(jobs[job], list) else []})
    return cards


def _cards_from_block(block: dict) -> list:
    """Raw (unvalidated) cards of a pinned block; a legacy `jobs` map is migrated, `cards` wins when both exist."""
    if isinstance(block.get("cards"), list):
        return block["cards"]
    if isinstance(block.get("jobs"), dict):
        return _legacy_cards(block["jobs"], block.get("job_descriptions"), block.get("order"))
    return []


def _pinned_view(cfg: dict) -> dict:
    """{jev, default_job, default_boss, cards} for the editor; invalid defaults read as null."""
    block = _pinned_block(cfg)
    cards = [_read_card(c) for c in _cards_from_block(block)]
    names = {n["name"] for c in cards for n in c["names"]}
    labels = _card_labels(cards)
    default = block.get("default_job")
    default_boss = block.get("default_boss")
    return {
        "jev": block.get("jev") is True,
        "default_job": default if isinstance(default, str) and default in names else None,
        "default_boss": default_boss if isinstance(default_boss, str) and default_boss in labels else None,
        "cards": cards,
    }


def _pinned_models(cfg: dict) -> list[dict]:
    return [m for c in _pinned_view(cfg)["cards"] for m in c["models"]]


def _enabled_from_cfg(cfg: dict) -> list[str]:
    routes = cfg.get("mode_routes") if isinstance(cfg, dict) else None
    raw = routes.get("enabled") if isinstance(routes, dict) else None
    if not isinstance(raw, list):
        return list(DEFAULT_ENABLED)
    got = [m for m in POOL_MODES if m in raw]
    if "pinned" not in got:
        got.append("pinned")
    return got


def _cfg_hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:16]


def _resolve_pool_cli(name: str, cfg: dict) -> str | None:
    return _cli_path(name, cfg)


def read_pool_config() -> dict:
    bootstrap_config(CONFIG_PATH)
    raw = CONFIG_PATH.read_bytes()
    cfg = json.loads(raw)
    pools = _normalise_pool_config(_pools_from_cfg(cfg))
    pinned = _pinned_view(cfg)
    resolved = {cli: _resolve_pool_cli(cli, cfg) or "" for cli in DEFAULT_SWARM_CLIS}
    return {**pools, "default_cli": _default_cli_from_cfg(cfg), "fast_effort": _fast_effort_from_cfg(cfg),
            **{f"{cli}_found": bool(path) for cli, path in resolved.items()},
            "claude_found": bool(_resolve_pool_cli("claude", cfg)),
            "codex_found": bool(_resolve_pool_cli("codex", cfg)),
            "cli_paths": _cli_paths_from_cfg(cfg),
            "resolved_cli_paths": resolved,
            "enabled": _enabled_from_cfg(cfg), "pinned": pinned,
            "pinned_labels": _card_labels(pinned.get("cards") or []),
            "hash": _cfg_hash(raw), "defaults_available": DEFAULT_POOLS_PATH.exists()}


# Written by the runner (usage-limit cooldown): a worker model that hit its provider's usage limit
# is benched from every pool until the reported reset time. Keys are spelled like a pool entry.
COOLDOWNS_PATH = svc_common.santawork_home() / "model-cooldowns.json"


def read_cooldowns(now: float) -> dict:
    """Active entries of ~/.santawork/model-cooldowns.json, keyed "provider/model", each with
    until/since/reason/pipeline_id/task_id plus remaining_s. A missing or corrupt file and
    expired entries (until <= now) are no cooldowns — never an error."""
    try:
        data = json.loads(COOLDOWNS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, dict):
        return {}
    out: dict = {}
    for key, entry in models.items():
        if not isinstance(entry, dict):
            continue
        try:
            until = float(entry["until"])
        except (KeyError, TypeError, ValueError):
            continue
        if until <= now:
            continue  # reset time has passed; the runner re-benches on the next hit
        try:
            since = float(entry.get("since") or 0.0)
        except (TypeError, ValueError):
            since = 0.0
        out[str(key)] = {
            "until": until,
            "since": since,
            "reason": str(entry.get("reason") or "")[:200],
            "pipeline_id": entry.get("pipeline_id"),
            "task_id": entry.get("task_id"),
            "remaining_s": until - now,
        }
    return out


def release_cooldown(model: str) -> tuple[int, dict]:
    """Early release (e.g. after topping up the account): drop the exact key, or
    for agy the base model and every named-effort sibling, from model-cooldowns.json
    with one atomic tmp+os.replace write under _pool_lock. Log one history entry and
    return fresh cooldowns. Absent file or unknown key = 404; nothing is created."""
    with _pool_lock:
        try:
            data = json.loads(COOLDOWNS_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 404, {"status": "error", "message": f"not benched: {model} (no cooldowns recorded)"}
        models = data.get("models") if isinstance(data, dict) else None
        provider, sep, model_part = model.partition("/")
        if provider == "agy" and sep:
            base_model_name = NAMED_EFFORT.sub("", model_part)
            base_key = f"agy/{base_model_name}"
            candidates = [base_key, *(f"{base_key}-{effort}" for effort in
                          ("minimal", "low", "medium", "high", "xhigh", "max"))]
            if model not in candidates:
                candidates.append(model)
        else:
            candidates = [model]
        present = [key for key in candidates if isinstance(models, dict) and isinstance(models.get(key), dict)]
        if not present:
            return 404, {"status": "error", "message": f"not benched: {model}"}
        until_values = []
        for key in present:
            try:
                until_values.append(float(models[key].get("until") or 0.0))
            except (TypeError, ValueError):
                until_values.append(0.0)
            del models[key]
        tmp = COOLDOWNS_PATH.with_suffix(f".json.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, COOLDOWNS_PATH)  # atomic: readers see the old or the new file, never half of one
        until = max(until_values)
        until_text = time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(until))
        if provider == "agy" and sep:
            change = f"{model} released with siblings [{', '.join(present)}] (was until {until_text})"
        else:
            change = f"{model} released (was until {until_text})"
        POOL_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(POOL_HISTORY_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "action": "cooldown-release", "changes": [change]}) + "\n")
        return 200, {"status": "ok", "changes": [change], "cooldowns": read_cooldowns(time.time())}


def validate_default_cli(value: object) -> tuple[str | None, list[str]]:
    if value is None:
        return None, []
    if isinstance(value, str) and value in DEFAULT_SWARM_CLIS:
        return value, []
    return None, ['default_cli must be "pi" or "maki"']


def validate_fast_effort(effort: object) -> tuple[str | None, list[str]]:
    """None = the save did not touch mode_routes.fast.effort (leave as on disk). Otherwise low|medium|high."""
    if effort is None:
        return None, []
    if not isinstance(effort, str) or effort not in FAST_EFFORTS:
        return None, [f'fast: effort must be one of {", ".join(FAST_EFFORTS)} (got "{effort}")']
    return effort, []


def validate_fast_agy_tiers(fast_entries: list[dict], effort: str,
                            agy_models: set[str] | None) -> list[str]:
    """When the agy listing is available, every agy base model in fast must have a `<base>-<effort>` tier."""
    if not agy_models:
        return []
    errors: list[str] = []
    for e in fast_entries:
        if isinstance(e, dict) and e.get("provider") == "agy" and e.get("model"):
            variant = f"{e['model']}-{effort}"
            if variant not in agy_models:
                errors.append(f"fast: agy has no {variant}")
    return errors


def validate_pools(pools: dict, deduped: list[str] | None = None) -> tuple[dict, list[str]]:
    """Normalise editor input; returns (clean pools, errors). Fast is a plain round-robin: any incoming weight
    is dropped, never validated. agy/muse model names have their effort suffix stripped to base, per-entry
    `effort` keys are stripped everywhere, and duplicate agy/muse variants in the same pool are deduped."""
    clean, errors = {}, []
    for name in ("fast",):
        entries = pools.get(name) if isinstance(pools, dict) else None
        if not isinstance(entries, list) or not entries:
            errors.append(f"{name}: needs at least one model")
            clean[name] = []
            continue
        seen, out = set(), []
        for e in entries:
            e = e if isinstance(e, dict) else {}
            raw_model = str(e.get("model") or "").strip()
            provider = _normalise_pool_provider(e.get("provider"))
            model = base_model(raw_model, provider)
            if not model:
                errors.append(f"{name}: empty model name")
                continue
            if (provider, model) in seen:
                if provider in ("agy", "muse"):
                    if deduped is not None:
                        deduped.append(f"{name}: deduped {provider}/{raw_model} -> {provider}/{model}")
                    continue
                raw_provider = str(e.get("provider") or "a")
                errors.append(f"{name}: {model} listed twice" if raw_provider == provider
                              else f"{name}: {model} duplicated after provider normalization")
                continue
            seen.add((provider, model))
            out.append({"provider": provider, "model": model})
        clean[name] = out
    if isinstance(pools, dict) and "fast_effort" in pools:
        _, eff_errs = validate_fast_effort(pools.get("fast_effort"))
        errors += eff_errs
    return clean, errors


def validate_enabled(enabled: object) -> tuple[list[str] | None, list[str]]:
    """None = the save did not touch modes (leave as on disk). Otherwise a subset of POOL_MODES that ALWAYS
    includes "pinned" (pinned cannot be disabled; fast can be toggled on/off)."""
    if enabled is None:
        return None, []
    if not isinstance(enabled, list):
        return None, ["modes: enabled must be a list of pool modes"]
    got, seen = [], set()
    for mode in enabled:
        mode = str(mode)
        if mode not in POOL_MODES:
            return None, [f'modes: unknown pool mode "{mode}" (expected {", ".join(POOL_MODES)})']
        if mode not in seen:
            seen.add(mode)
            got.append(mode)
    if "pinned" not in got:
        return None, ["modes: pinned pool cannot be disabled"]
    return got, []


def _pin_name_ok(name: object) -> bool:
    return isinstance(name, str) and 1 <= len(name) <= PINNED_JOB_MAX and bool(PINNED_JOB_RE.fullmatch(name))


def _pin_name_error(name: object) -> str:
    return (f'pinned: job name "{name}" must be 1-{PINNED_JOB_MAX} characters of lowercase letters, '
            f'digits, "-" or "_", starting with a letter or digit')


def _card_label(card: dict, index: int) -> str:
    """How the history and the errors name a card: its title, else its first job name, else its place."""
    title = str(card.get("title") or "").strip()
    if title:
        return title
    names = card.get("names") if isinstance(card.get("names"), list) else []
    first = str((names[0] or {}).get("name") or "").strip() if names else ""
    return first or f"card {index + 1}"


def validate_pinned_cards(pinned: object, deduped: list[str] | None = None) -> tuple[dict, list[str]]:
    """Normalise pinned editor input {"jev", "default_job", "cards"} (a legacy `jobs` map migrates too);
    returns (clean block, errors). Card order and model order are significant. Job names are unique across
    ALL cards — the runner and Jev key on the name alone — and at most 254 in total (Jev's API takes 255
    options, one of them "none"). A card may hold zero names (Jev and specs cannot reach it) or zero models.
    The same model may sit in many cards, once inside one card. agy/muse tier suffixes and per-entry `effort`
    keys are stripped to base names; duplicate variants in the same card are deduped keeping the first."""
    if not isinstance(pinned, dict):
        return {}, ["pinned: expected {\"jev\", \"default_job\", \"cards\": [...]}"]
    raw_cards = _cards_from_block(pinned)
    clean_cards: list[dict] = []
    errors: list[str] = []
    taken: dict[str, str] = {}  # job name -> label of the card that already has it
    labels: list[str] = []

    for i, raw in enumerate(raw_cards):
        card = raw if isinstance(raw, dict) else {}
        label = _card_label(card, i)
        labels.append(label)
        out: dict = {}
        title = card.get("title")
        if isinstance(title, str) and title.strip():
            title = title.strip()
            if len(title) > PINNED_TITLE_MAX:
                errors.append(f"pinned/{label}: title must be at most {PINNED_TITLE_MAX} characters")
            else:
                out["title"] = title
        desc = card.get("description")
        if isinstance(desc, str) and desc.strip():
            desc = desc.strip()
            if len(desc) > PINNED_DESC_MAX:
                errors.append(f"pinned/{label}: description must be at most {PINNED_DESC_MAX} characters")
            else:
                out["description"] = desc

        names: list[dict] = []
        raw_names = card.get("names") if isinstance(card.get("names"), list) else []
        for n in raw_names:
            n = {"name": n} if isinstance(n, str) else n
            n = n if isinstance(n, dict) else {}
            name = str(n.get("name") or "")
            if not _pin_name_ok(name):
                errors.append(_pin_name_error(name))
                continue
            if name in taken:
                errors.append(f'pinned: name "{name}" is already in card "{taken[name]}" (also in card "{label}")')
                continue
            item = {"name": name}
            nd = n.get("description")
            if isinstance(nd, str) and nd.strip():
                nd = nd.strip()
                if len(nd) > PINNED_DESC_MAX:
                    errors.append(f'pinned/{label}: name "{name}" description must be at most {PINNED_DESC_MAX} characters')
                else:
                    item["description"] = nd
            taken[name] = label
            names.append(item)
        out["names"] = names

        models: list[dict] = []
        seen: set[tuple[str, str]] = set()
        raw_models = card.get("models") if isinstance(card.get("models"), list) else []
        for e in raw_models:
            e = e if isinstance(e, dict) else {}
            raw_model = str(e.get("model") or "").strip()
            provider = _normalise_pool_provider(e.get("provider"))
            model = base_model(raw_model, provider)
            if not model:
                errors.append(f"pinned/{label}: empty model name")
                continue
            if (provider, model) in seen:
                if provider in ("agy", "muse"):
                    if deduped is not None:
                        deduped.append(f"pinned/{label}: deduped {provider}/{raw_model} -> {provider}/{model}")
                    continue
                errors.append(f"pinned/{label}: {model} listed twice" if str(e.get("provider") or "a") == provider
                              else f"pinned/{label}: {model} duplicated after provider normalization")
                continue
            seen.add((provider, model))
            models.append({"provider": provider, "model": model})
        out["models"] = models
        clean_cards.append(out)

    total = sum(len(c["names"]) for c in clean_cards)
    if total > PINNED_NAMES_CAP:
        errors.append(f"pinned: at most {PINNED_NAMES_CAP} job names in total (got {total})")

    default = pinned.get("default_job")
    if default is None or (isinstance(default, str) and not default.strip()):
        default = None
    elif not isinstance(default, str) or default not in taken:
        errors.append(f'pinned: default job "{default}" is not a job name in any card')
        default = None
    else:
        default = str(default)

    unique_labels = _card_labels(clean_cards)
    default_boss = pinned.get("default_boss")
    if default_boss is None or (isinstance(default_boss, str) and not default_boss.strip()):
        default_boss = None
    elif not isinstance(default_boss, str) or default_boss not in unique_labels:
        errors.append(f'pinned: default boss "{default_boss}" is not a card in pinned')
        default_boss = None
    else:
        default_boss = str(default_boss)

    return {"jev": pinned.get("jev") is True, "default_job": default, "default_boss": default_boss,
            "cards": clean_cards}, errors


def _pin_key(m: dict) -> str:
    provider = _normalise_pool_provider(m.get("provider"))
    return f"{provider}/{base_model(str(m.get('model') or ''), provider)}"


EMPTY_PINNED = {"jev": False, "default_job": None, "default_boss": None, "cards": []}


def _card_labels(cards: list) -> list[str]:
    """History label per card, made unique (`rca`, `rca (2)`) so two cards can share a title."""
    used, out = set(), []
    for i, card in enumerate(cards):
        label = _card_label(card if isinstance(card, dict) else {}, i)
        if label in used:
            n = 2
            while f"{label} ({n})" in used:
                n += 1
            label = f"{label} ({n})"
        used.add(label)
        out.append(label)
    return out


def _match_cards(before: list, after: list, b_labels: list, a_labels: list) -> dict[int, int]:
    """before index -> after index. Shared job names first (a title is display-only, so a rename keeps the
    card), then the same label; what is left is a removal and an addition."""
    pairs: dict[int, int] = {}
    used_b: set[int] = set()
    name_sets_b = [{n.get("name") for n in (c.get("names") or [])} for c in before]
    name_sets_a = [{n.get("name") for n in (c.get("names") or [])} for c in after]
    for ai in range(len(after)):
        best, best_n = None, 0
        for bi in range(len(before)):
            if bi in used_b:
                continue
            shared = len(name_sets_a[ai] & name_sets_b[bi])
            if shared > best_n:
                best, best_n = bi, shared
        if best is not None and best_n:
            pairs[best] = ai
            used_b.add(best)
    for ai in range(len(after)):
        if ai in pairs.values():
            continue
        for bi in range(len(before)):
            if bi in used_b or b_labels[bi] != a_labels[ai]:
                continue
            pairs[bi] = ai
            used_b.add(bi)
            break
    return pairs


def _pinned_diff(before: dict, after: dict) -> list[str]:
    """History lines for the pinned block. A card is named by its title (else its first job name); a title
    change therefore reads as `- card old` + `+ card new`, the same way a keyed rename always has. Job
    names are tracked by the card that holds them, so retitling a card is not a name move."""
    before = before if isinstance(before, dict) else {}
    after = after if isinstance(after, dict) else {}
    b_cards = [c for c in (before.get("cards") or []) if isinstance(c, dict)]
    a_cards = [c for c in (after.get("cards") or []) if isinstance(c, dict)]
    b_labels, a_labels = _card_labels(b_cards), _card_labels(a_cards)
    changes: list[str] = []

    if bool(before.get("jev")) != bool(after.get("jev")):
        changes.append(f"pinned: jev {'on' if before.get('jev') else 'off'} -> {'on' if after.get('jev') else 'off'}")
    if before.get("default_job") != after.get("default_job"):
        changes.append(f"pinned: default job {before.get('default_job') or 'none'} -> {after.get('default_job') or 'none'}")
    if before.get("default_boss") != after.get("default_boss"):
        changes.append(f"pinned: default boss {before.get('default_boss') or 'none'} -> {after.get('default_boss') or 'none'}")

    pairs = _match_cards(b_cards, a_cards, b_labels, a_labels)  # before index -> after index
    inv = {ai: bi for bi, ai in pairs.items()}
    changes += [f"pinned: - card {b_labels[bi]}" for bi in range(len(b_cards)) if bi not in pairs]

    b_names = {n.get("name"): bi for bi, c in enumerate(b_cards) for n in (c.get("names") or [])}
    a_names = {n.get("name"): ai for ai, c in enumerate(a_cards) for n in (c.get("names") or [])}
    moved = {n for n in b_names if n in a_names and pairs.get(b_names[n]) != a_names[n]}
    for name in sorted(moved, key=lambda n: (b_names[n], str(n))):
        changes.append(f"pinned: name {name} moved {b_labels[b_names[name]]} -> {a_labels[a_names[name]]}")

    for ai, a_card in enumerate(a_cards):
        label = a_labels[ai]
        if ai not in inv:
            changes.append(f"pinned: + card {label}")
            changes += [f"pinned/{label}: + name {n.get('name')}" for n in (a_card.get("names") or [])]
            changes += [f"pinned/{label}: + {_pin_key(m)}" for m in (a_card.get("models") or [])]
            continue
        bi = inv[ai]
        old = b_labels[bi]
        if old != label:
            changes.append(f"pinned: - card {old}")
            changes.append(f"pinned: + card {label}")
        b_card = b_cards[bi]
        b_set = [n.get("name") for n in (b_card.get("names") or [])]
        a_set = [n.get("name") for n in (a_card.get("names") or [])]
        changes += [f"pinned/{label}: - name {n}" for n in b_set if n not in a_set and n not in moved]
        changes += [f"pinned/{label}: + name {n}" for n in a_set if n not in b_set and n not in moved]

        b_models = {_pin_key(m): m for m in (b_card.get("models") or []) if isinstance(m, dict)}
        a_models = {_pin_key(m): m for m in (a_card.get("models") or []) if isinstance(m, dict)}
        changes += [f"pinned/{label}: + {k}" for k in a_models if k not in b_models]
        changes += [f"pinned/{label}: - {k}" for k in b_models if k not in a_models]
        if [k for k in b_models if k in a_models] != [k for k in a_models if k in b_models]:
            changes.append(f"pinned/{label}: reordered")
    return changes


def _pool_diff(before: dict, after: dict) -> list[str]:
    changes = []
    old_cli = before.get("default_cli", DEFAULT_SWARM_CLI)
    if "default_cli" in after and old_cli != after["default_cli"]:
        changes.append(f"default_cli: {old_cli} -> {after['default_cli']}")
    if "enabled" in after:  # absent = this save did not touch the mode ticks
        b, a = list(before.get("enabled") or []), list(after["enabled"])
        if b != a:
            changes.append(f"modes: enabled {', '.join(b) or 'none'} -> {', '.join(a) or 'none'}")
    if "fast_effort" in after:  # absent = this save did not touch fast effort
        b_eff = before.get("fast_effort") or DEFAULT_FAST_EFFORT
        a_eff = after["fast_effort"]
        if b_eff != a_eff:
            changes.append(f"fast: effort {b_eff} -> {a_eff}")
    b_list = [_pin_key(m) for m in before.get("fast", []) if isinstance(m, dict)]
    a_list = [_pin_key(m) for m in after.get("fast", []) if isinstance(m, dict)]
    b_set, a_set = set(b_list), set(a_list)
    changes += [f"fast: + {m}" for m in a_list if m not in b_set]
    changes += [f"fast: - {m}" for m in b_list if m not in a_set]
    if [m for m in b_list if m in a_set] != [m for m in a_list if m in b_set]:
        changes.append("fast: reordered")
    if "pinned" in after:  # absent = this save did not touch pinned
        changes += _pinned_diff(before.get("pinned") or EMPTY_PINNED, after["pinned"])
    for k, v in (after.get("cli_paths") or {}).items():
        old = (before.get("cli_paths") or {}).get(k, "")
        if old != v:
            changes.append(f"cli_paths.{k}: {old or 'auto'} -> {v or 'auto'}")
    return changes


def write_pools(pools: dict, base_hash: str, action: str, pinned: object = None,
                enabled: object = None, fast_effort: object = None, default_cli: object = None,
                cli_paths: object = None) -> tuple[int, dict]:
    """Atomic, optimistic-concurrency write of the worker pools into config/santawork.json.
    409 if the file changed since the editor loaded it (base_hash), so nobody silently overwrites someone else.
    `pinned` ({jev, default_job, default_boss, cards}) replaces mode_routes.pinned's jev/default_job/default_boss/cards
    (note and other keys kept) and deletes the legacy jobs/job_descriptions/order keys; `enabled` replaces
    mode_routes.enabled (pinned is always required); `fast_effort` sets mode_routes.fast.effort; `default_cli`
    sets engine_policy.default_cli. Any leftover shared_pool key is removed. Omitted settings stay as on disk."""
    if fast_effort is None and isinstance(pools, dict) and "fast_effort" in pools:
        fast_effort = pools.get("fast_effort")
    pools_in = {k: v for k, v in pools.items() if k != "fast_effort"} if isinstance(pools, dict) else pools
    deduped: list[str] = []
    clean, errors = validate_pools(pools_in, deduped)
    pinned_clean = None
    if pinned is not None:
        pinned_clean, pinned_errors = validate_pinned_cards(pinned, deduped)
        errors += pinned_errors
    enabled_clean, enabled_errors = validate_enabled(enabled)
    errors += enabled_errors
    effort_clean, effort_errors = validate_fast_effort(fast_effort)
    errors += effort_errors
    default_cli_clean, cli_errors = validate_default_cli(default_cli)
    errors += cli_errors
    cli_paths_clean, path_errors = validate_cli_paths(cli_paths)
    errors += path_errors
    if errors:
        return 400, {"status": "error", "errors": errors}
    with _pool_lock:
        bootstrap_config(CONFIG_PATH)
        raw = CONFIG_PATH.read_bytes()
        if base_hash and base_hash != _cfg_hash(raw):
            return 409, {"status": "conflict", "message": "config/santawork.json changed since you loaded it — reload and re-apply",
                         "current": read_pool_config()}
        cfg = json.loads(raw)
        effective_effort = effort_clean if effort_clean is not None else _fast_effort_from_cfg(cfg)
        tier_errors = validate_fast_agy_tiers(clean["fast"], effective_effort, agy_listed_models())
        if tier_errors:
            return 400, {"status": "error", "errors": tier_errors}
        before = {**_normalise_pool_config(_pools_from_cfg(cfg)), "fast_effort": _fast_effort_from_cfg(cfg),
                  "default_cli": _default_cli_from_cfg(cfg), "enabled": _enabled_from_cfg(cfg), "pinned": _pinned_view(cfg),
                  "cli_paths": _cli_paths_from_cfg(cfg)}
        fast_block = cfg.setdefault("mode_routes", {}).setdefault("fast", {})
        fast_block["rotation"] = clean["fast"]
        cfg.pop("shared_pool", None)
        after = dict(clean)
        if default_cli_clean is not None:
            if not isinstance(cfg.setdefault("engine_policy", {}), dict):
                return 400, {"status": "error", "errors": ["engine_policy must be an object"]}
            cfg["engine_policy"]["default_cli"] = default_cli_clean
            after["default_cli"] = default_cli_clean
        if cli_paths_clean:
            ep = cfg.setdefault("engine_policy", {})
            if not isinstance(ep, dict):
                return 400, {"status": "error", "errors": ["engine_policy must be an object"]}
            stored = ep.get("cli_paths") if isinstance(ep.get("cli_paths"), dict) else {}
            ep["cli_paths"] = {**stored, **cli_paths_clean}
            after["cli_paths"] = cli_paths_clean
        if effort_clean is not None:
            fast_block["effort"] = effort_clean
            after["fast_effort"] = effort_clean
        if enabled_clean is not None:
            cfg["mode_routes"]["enabled"] = enabled_clean
            after["enabled"] = enabled_clean
        if pinned_clean is not None:
            routes = cfg["mode_routes"]
            block = routes.get("pinned") if isinstance(routes.get("pinned"), dict) else {}
            for legacy in ("jobs", "job_descriptions", "order"):  # superseded by cards
                block.pop(legacy, None)
            block.update(pinned_clean)
            routes["pinned"] = block
            after["pinned"] = pinned_clean
        svc_common.write_json(CONFIG_PATH, cfg)
        changes = _pool_diff(before, after)
        POOL_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(POOL_HISTORY_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "action": action, "changes": changes}) + "\n")
    _on_mesh_config_applied(("cards",))
    _trigger_mesh_sync(("cards",))
    return 200, {"status": "ok", "changes": changes, "deduped": deduped, "config": read_pool_config()}


def _trigger_mesh_sync(sections: tuple[str, ...]) -> None:
    try:
        import mesh_config_sync
        mesh_config_sync.trigger_sync_async(config_path=CONFIG_PATH, bump_sections=sections)
    except Exception:
        logging.getLogger(__name__).debug("Mesh sync trigger failed", exc_info=True)


def _on_mesh_config_applied(sections) -> None:
    invalidate_model_catalog()
    if "cards" in sections:
        _refresh_next_fast()


def write_default_pinned(data: dict) -> tuple[int, dict]:
    """Set mode_routes.pinned.default_boss (the "Default Pinned" card) to a card label, or None for auto."""
    raw = data.get("default_pinned", data.get("default_boss")) if isinstance(data, dict) else None
    if raw is not None and not isinstance(raw, str):
        return 400, {"status": "error", "errors": ["default_pinned must be a string or null"]}
    clean_val = (raw or "").strip() or None
    with _pool_lock:
        bootstrap_config(CONFIG_PATH)
        cfg = json.loads(CONFIG_PATH.read_bytes())
        routes = cfg.setdefault("mode_routes", {})
        block = routes.get("pinned") if isinstance(routes.get("pinned"), dict) else {}
        labels = _card_labels(_cards_from_block(block))
        if clean_val is not None and clean_val not in labels:
            return 400, {"status": "error", "errors": [f"unknown pinned card {clean_val!r}"], "cards": labels}
        old = block.get("default_boss")
        changes = []
        if old != clean_val:
            block["default_boss"] = clean_val
            routes["pinned"] = block
            svc_common.write_json(CONFIG_PATH, cfg)
            changes = [f"pinned: default_pinned {old or 'none'} -> {clean_val or 'none'}"]
            POOL_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(POOL_HISTORY_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": time.time(), "action": "default-pinned", "changes": changes}) + "\n")
        digest = _cfg_hash(CONFIG_PATH.read_bytes())
    if changes:
        invalidate_model_catalog()
        _trigger_mesh_sync(("cards",))
    return 200, {"status": "ok", "default_pinned": clean_val, "cards": labels, "hash": digest, "changes": changes}


def copy_to_clipboard(text: str) -> bool:
    cmds = {"darwin": [["pbcopy"]], "win32": [["clip"]]}.get(sys.platform, [["wl-copy"], ["xclip", "-selection", "clipboard"]])
    for cmd in cmds:
        if not shutil.which(cmd[0]):
            continue
        try:
            if subprocess.run(cmd, input=text.encode("utf-8"), capture_output=True, timeout=5).returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            continue
    return False


def reset_pools(base_hash: str) -> tuple[int, dict]:
    """Write config/santawork-default.json back into the config: fast, fast_effort, the mode ticks
    and the pinned cards seeded there. Supports both full santawork.json (mode_routes) and flat
    pool-default shapes; an older defaults file (no enabled / no pinned) leaves that part alone."""
    try:
        d = json.loads(DEFAULT_POOLS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return 500, {"status": "error", "errors": [f"cannot read {DEFAULT_POOLS_PATH.name}: {e}"]}
    src = d.get("mode_routes") if isinstance(d.get("mode_routes"), dict) else d
    pinned = src.get("pinned") if isinstance(src.get("pinned"), dict) else None
    raw_enabled = src.get("enabled") if isinstance(src.get("enabled"), list) else None
    enabled = None
    if raw_enabled is not None:
        enabled = [m for m in POOL_MODES if m in raw_enabled]
        if "pinned" not in enabled:
            enabled.append("pinned")
    fast_effort = src.get("fast_effort")
    if fast_effort is None and isinstance(src.get("fast"), dict):
        fast_effort = src["fast"].get("effort")
    if fast_effort is None:
        fast_effort = DEFAULT_FAST_EFFORT
    fast_list = src["fast"].get("rotation", []) if isinstance(src.get("fast"), dict) else src.get("fast", [])
    return write_pools({"fast": fast_list}, base_hash, "reset-default",
                       pinned, enabled, fast_effort=fast_effort)


def pool_history(limit: int = 30) -> list[dict]:
    try:
        lines = POOL_HISTORY_PATH.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in reversed(lines[-limit:]):
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def get_model_pools(cfg: dict, next_picks: dict) -> list[dict]:
    """Worker pools for /api/status. Fast is equal turns (its weights are dropped, whatever is on disk)
    with configurable effort (default low) and carries the `next` marker."""
    fast_effort = _fast_effort_from_cfg(cfg)

    def equal_turns(name: str, rotation: list[dict], note: str) -> dict:
        entries = _normalise_pool_entries(rotation, keep_weight=False)
        total = len(entries) or 1
        models = [{
            "model": f"{m.get('provider')}/{m.get('model')}", "effort": fast_effort,
            "weight": 1, "share": round(100 / total),
            "next": name == "fast" and m.get("model") == next_picks.get("fast"),
        } for m in entries]
        return {"name": name, "kind": "weighted", "note": note, "models": models}

    routes = cfg.get("mode_routes", {})
    pools = [
        equal_turns("fast", routes.get("fast", {}).get("rotation", []), routes.get("fast", {}).get("note", "")),
    ]
    return [p for p in pools if p["models"]]


def _next_pick_fingerprint() -> tuple:
    # `santa pool` peeks the default scope, not the per-pipeline rotation cursors.
    state_dir = svc_common.santawork_home()
    bootstrap_config(CONFIG_PATH)
    paths = (CONFIG_PATH, state_dir / "pool-fast-default.json", state_dir / "model-cooldowns.json")
    fingerprint = []
    for path in paths:
        try:
            stat = path.stat()
            fingerprint.append((stat.st_mtime_ns, stat.st_size))
        except OSError:
            fingerprint.append(None)  # absent/unavailable; safety refresh still runs
    return tuple(fingerprint)


def _probe_central_services() -> None:
    for service, endpoint in (("code-index", "/health"), ("skill-resolver", "/health"),
                              ("worker-memory", "/healthz")):
        start = time.monotonic()
        result = {"status": "offline"}
        try:
            code, health = svc_common.get_central_manager().handle_http(service, "GET", endpoint, {}, None)
            result["code"] = code
            if 200 <= code < 300:
                result["status"] = "online"
                if isinstance(health, dict) and health.get("mode"):
                    result["mode"] = health["mode"]
            else:
                message = (health.get("error") or health.get("message")) if isinstance(health, dict) else None
                result["error"] = str(message or f"HTTP {code}")
        except Exception as exc:
            result["error"] = str(exc)
        result["latency_ms"] = round((time.monotonic() - start) * 1000)
        _cached_services[service.replace("-", "_")] = result


def _poll_services_once(previous: tuple | None, refreshed_at: float) -> tuple:
    _probe_central_services()
    fingerprint = _next_pick_fingerprint()
    now = time.monotonic()
    # Cooldowns can expire without a file write; also bound staleness after CLI failures.
    if fingerprint != previous or now - refreshed_at >= 300:
        _refresh_next_fast()  # retains the existing five-second subprocess timeout
        previous, refreshed_at = fingerprint, now
    return previous, refreshed_at


def _background_services_poller():
    previous, refreshed_at = None, 0.0
    while True:
        previous, refreshed_at = _poll_services_once(previous, refreshed_at)
        time.sleep(5)


_pruner_error: str | None = None


def _background_events_pruner():
    global _pruner_error
    while True:
        try:
            cutoff = time.time() - 7 * 86400
            while True:
                with _db_lock, _db() as conn:
                    deleted = conn.execute(
                        "DELETE FROM events WHERE id IN (SELECT id FROM events WHERE ts < ? LIMIT 5000)",
                        (cutoff,),
                    ).rowcount
                if deleted < 5000:
                    break
                time.sleep(0.01)  # outside the lock: give queued hook writers a turn between commits
            _pruner_error = None
        except Exception as e:
            _pruner_error = f"{type(e).__name__}: {e}"
            print(f"🎅 events pruner failed: {_pruner_error}", file=sys.stderr)
        time.sleep(3600)


_git_info_lock = threading.Lock()
_git_info_cache = None
_git_info_generation = 0
GIT_INFO_MAX_AGE = 30.0


def _git_info_key() -> tuple:
    git_dir = SANTA_ROOT / ".git"
    if git_dir.is_file():
        git_dir = (SANTA_ROOT / git_dir.read_text().strip().removeprefix("gitdir: ")).resolve()
    common = git_dir
    if (git_dir / "commondir").exists():
        common = (git_dir / (git_dir / "commondir").read_text().strip()).resolve()
    head = (git_dir / "HEAD").read_text().strip()
    paths = [git_dir / "HEAD", git_dir / "index"]
    if head.startswith("ref: "):
        ref = head[5:]
        # Worktree-private refs live beside HEAD; normal branches are shared.
        ref_dir = git_dir if ref.startswith(("refs/bisect/", "refs/worktree/", "refs/rewritten/")) else common
        paths.extend([ref_dir / ref, common / "packed-refs"])
    stamps = []
    for path in paths:
        try:
            stat = path.stat()
            stamps.append((str(path), stat.st_mtime_ns, stat.st_size))
        except FileNotFoundError:
            stamps.append((str(path), None, None))
    return (str(SANTA_ROOT), head, tuple(stamps))


def get_git_info() -> dict:
    global _git_info_cache, _git_info_generation
    try:
        key = _git_info_key()
    except (OSError, ValueError):
        key = None  # Missing/unreadable metadata: preserve the uncached git fallback.
    with _git_info_lock:
        if key is not None and _git_info_cache is not None:
            cached_key, expires, info = _git_info_cache
            if key == cached_key and time.monotonic() < expires:
                return dict(info)
        _git_info_generation += 1
        generation = _git_info_generation
    started = time.monotonic()
    info = _read_git_info()
    with _git_info_lock:
        try:
            # Never publish across a mutation or over a newer concurrent refresh.
            if key is not None and generation == _git_info_generation and key == _git_info_key() and info["head"] != "unknown":
                _git_info_cache = (key, started + GIT_INFO_MAX_AGE, dict(info))
        except (OSError, ValueError):
            _git_info_cache = None
    return info


def _read_git_info() -> dict:
    try:
        branch = subprocess.check_output(["git", "branch", "--show-current"], cwd=SANTA_ROOT, stderr=subprocess.DEVNULL, text=True).strip()
        head = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=SANTA_ROOT, stderr=subprocess.DEVNULL, text=True).strip()
        # A read-only probe must not refresh index metadata and invalidate its own key.
        status_lines = subprocess.check_output(["git", "status", "--porcelain", "-uno"], cwd=SANTA_ROOT, stderr=subprocess.DEVNULL, text=True,
                                               env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"}).splitlines()
        return {"branch": branch or "detached", "head": head, "dirty": len(status_lines) > 0, "changed_files": len(status_lines)}
    except Exception:
        return {"branch": "unknown", "head": "unknown", "dirty": False, "changed_files": 0}


def _git(args: list[str], cwd: str, timeout: float = 2.5) -> subprocess.CompletedProcess:
    """Run read-only probes without optional index writes that can leak locks on timeout."""
    argv = ["git", "--no-optional-locks", *args]
    started = time.monotonic()
    try:
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        logging.getLogger(__name__).warning(
            "%s git timeout cwd=%r argv=%r timeout=%ss elapsed=%.3fs",
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), cwd, argv, timeout, time.monotonic() - started,
        )
        raise


def _git_root(path: str) -> str | None:
    if not path or not os.path.isdir(path):
        return None
    try:
        # The git COMMON dir is the main checkout's .git, so a session inside a
        # linked worktree (.worktrees/task_* but also a human one) reports the
        # main repo instead of the worktree name. Labeling the worktree itself
        # made the status strip poll a project_status for "task_<id>" — which the
        # code-index server auto-registers on first probe.
        r = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], path)
        common = r.stdout.strip() if r.returncode == 0 else ""
        if not common:  # old git without --path-format
            r = _git(["rev-parse", "--show-toplevel"], path)
            common = r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return None
    if not common:
        return None
    if not os.path.isabs(common):
        common = os.path.abspath(os.path.join(path, common))
    root = os.path.dirname(common) if os.path.basename(common) == ".git" else common
    return root if os.path.isdir(root) else None


def get_projects() -> list[dict]:
    """Git repos that Claude sessions worked in during the last 24h (from hook cwd), newest first."""
    with _db_read() as conn:
        rows = conn.execute(
            """
            SELECT cwd, source_app, MAX(ts) FROM events WHERE ts > ?
            GROUP BY cwd, source_app ORDER BY MAX(ts) DESC
            """,
            (time.time() - 86400,),
        ).fetchall()
    seen: dict[str, dict] = {}
    for cwd, app, last in rows:
        # legacy events have no cwd: best-effort guess ~/projects/<source_app>
        root = _cached_git_root(cwd or str(Path.home() / "projects" / (app or "")))
        if root and root not in seen:
            seen[root] = {"name": os.path.basename(root), "path": root, "last_seen": last}
    if str(SANTA_ROOT) not in seen:
        seen[str(SANTA_ROOT)] = {"name": SANTA_ROOT.name, "path": str(SANTA_ROOT), "last_seen": 0}
    return list(seen.values())


is_same_origin = remote_access.is_same_origin


ALLOWED_EDITORS = {"cursor": "Cursor", "code": "Visual Studio Code"}


_ASSET_REF = re.compile(r'(\b(?:src|href)=")([\w./-]+\.(?:js|css|html))(?:\?v=[^"]*)?(")')


def versioned_html(page: Path) -> bytes:
    """The page with every local .js/.css/.html reference stamped ?v=<mtime>. The Cloudflare edge and browsers cache
    .js/.css by URL; without a new URL per change they kept serving the old chat.js next to the new page."""
    def stamp(m: re.Match) -> str:
        try:
            v = int((page.parent / m.group(2).lstrip("/")).stat().st_mtime)
        except OSError:
            return m.group(0)
        return f"{m.group(1)}{m.group(2)}?v={v}{m.group(3)}"
    return _ASSET_REF.sub(stamp, page.read_text(encoding="utf-8")).encode("utf-8")


class SantaDashboardHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(V2_STATIC_DIR), **kwargs)

    def handle(self) -> None:
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            logging.getLogger(__name__).debug("HTTP request: client disconnected")

    def log_message(self, format, *args):  # noqa: A002
        return

    def end_headers(self) -> None:
        if getattr(self, "_proxied_response", False):
            return super().end_headers()
        # static files: always revalidate (Last-Modified → 304), so a deploy never pairs new HTML with a cached old JS
        if self.path.startswith(("/v2api/", "/api/")) or self.path.split("?", 1)[0] in ("/", "/index.html"):
            self.send_header("Cache-Control", "no-store")
        elif not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def _json(self, code: int, obj: dict, headers=None) -> None:
        body = json.dumps(obj).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            logging.getLogger(__name__).debug("JSON response: client disconnected")

    def _html(self, page: Path) -> None:
        body = versioned_html(page)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            logging.getLogger(__name__).debug("HTML response: client disconnected")

    def _static(self, path: str, roots: tuple[Path, ...]) -> None:
        # Resolve before checking containment: neither encoded ../ nor symlinks may leave a static root.
        decoded = urllib.parse.unquote(path)
        parts = decoded.split("/")
        if "\x00" in decoded or ".." in parts or "\\" in decoded:
            self.send_error(403, "path traversal rejected")
            return
        for root in roots:
            root = root.resolve()
            candidate = root.joinpath(*parts).resolve()
            if candidate != root and root not in candidate.parents:
                self.send_error(403, "path traversal rejected")
                return
            if not candidate.is_file():
                continue
            try:
                file = candidate.open("rb")
            except OSError:
                self.send_error(404, "file unavailable")
                return
            with file:
                self.send_response(200)
                self.send_header("Content-Type", self.guess_type(str(candidate)))
                self.send_header("Content-Length", str(os.fstat(file.fileno()).st_size))
                self.end_headers()
                shutil.copyfileobj(file, self.wfile)
            return
        if decoded in {f"tabs/{tab}.{ext}" for tab in ("mesh", "settings") for ext in ("js", "css")}:
            body = b"/* Optional tab not installed. */"
            self.send_response(200)
            self.send_header("Content-Type", self.guess_type(decoded))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404, "file not found")

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0))
        try:
            return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
        except ValueError:
            return {}

    def _reject_before_body(self, code: int, obj: dict) -> None:
        """Answer without consuming the request body, then close the socket cleanly.

        The bytes the client already sent are still queued, so a plain close()
        goes out as a TCP reset and can discard the response we just wrote (the
        413 body-limit path). Drain what is pending — bounded, since a client
        that overstates Content-Length may never send the rest — and mark the
        connection closed so keep-alive does not parse the leftover as a request.
        """
        self._json(code, obj)
        self.close_connection = True
        try:
            previous_timeout = self.connection.gettimeout()
            self.connection.settimeout(0.25)
        except OSError:
            return
        try:
            read_some = getattr(self.rfile, "read1", None) or self.rfile.read
            while read_some(65536):
                pass
        except (OSError, ValueError):
            pass
        try:
            self.connection.settimeout(previous_timeout)
        except OSError:
            pass

    def _agents(self, method: str) -> None:
        """/api/agents/* (agent mail): svc_agents owns every route; bus off -> 503 {"configured": false}."""
        parsed = urllib.parse.urlparse(self.path)
        body = None
        if method == "POST":
            try:
                n = int(self.headers.get("Content-Length", ""))
            except ValueError:
                n = -1
            if n < 0 or n > agent_bus.MAX_PO_BODY:
                self._reject_before_body(413 if n > 0 else 411, {"error": "body_size"})
                return
            try:
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            except (UnicodeDecodeError, ValueError):
                self._json(400, {"error": "invalid:json"})
                return
        self._json(*svc_agents.handle(method, parsed.path, urllib.parse.parse_qs(parsed.query), body, self.headers))

    def _raw_body(self) -> bytes:
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("Transfer-Encoding is not supported")
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = -1
        if not 0 <= size <= CHAT_SEND_MAX_BODY_BYTES:
            raise ValueError("invalid or excessive Content-Length")
        body = self.rfile.read(size)
        if len(body) != size:
            raise ValueError("incomplete request body")
        return body

    def _json_body(self) -> dict:
        try:
            body = json.loads(self._raw_body() or b"{}")
        except ValueError as exc:
            raise ValueError("invalid JSON body") from exc
        if not isinstance(body, dict):
            raise ValueError("expected a JSON object")
        return body

    def _is_loopback_client(self) -> bool:
        return remote_access.is_loopback(self.client_address[0], self.headers)

    def _is_mesh_p2p(self, path: str) -> bool:
        return svc_mesh is not None and (
            path in ("/api/mesh/accept-join", "/api/mesh/topology-sync", "/api/mesh/ping", "/api/mesh/config-sync")
            or (path == "/api/mesh/set-master" and bool(remote_access.bearer(self.headers))))

    def _is_mesh_central_forward(self, path: str) -> bool:
        return (path.startswith("/api/central/") and "X-SantaWork-Mesh-Forward" in self.headers
                and bool(token := remote_access.bearer(self.headers))
                and remote_access.matches(token, getattr(svc_common.get_central_manager(), "_mesh_token", None)))

    def _is_mesh_dashboard_proxy(self) -> bool:
        return (svc_mesh is not None and self.headers.get("X-SantaWork-Mesh-Proxy") == "1"
                and remote_access.matches(remote_access.bearer(self.headers), svc_mesh.get_manager().secret))

    _MESH_NODE_RE = re.compile(r"/mesh-node/([A-Za-z0-9][A-Za-z0-9._-]{0,63})(/.*)?")

    def _proxy_mesh_node(self, method: str, parsed_url) -> bool:
        match = self._MESH_NODE_RE.fullmatch(parsed_url.path)
        if self.headers.get("X-SantaWork-Mesh-Proxy-Hop") or self._is_mesh_dashboard_proxy():
            self._reject_before_body(508, {"error": "mesh proxy hop limit exceeded"})
            return True
        if not match or svc_mesh is None:
            self._reject_before_body(404, {"error": "unknown mesh node"})
            return True
        node_id, subpath = match.groups()
        path = subpath or "/"
        decoded = urllib.parse.unquote(path)
        if (decoded.startswith("//") or "\\" in decoded or any(ord(c) < 32 for c in decoded)
                or any(part in (".", "..") for part in decoded.split("/"))):
            self._reject_before_body(400, {"error": "invalid mesh proxy path"})
            return True
        mgr = svc_mesh.get_manager()
        target, error = mgr.resolve_peer_url(node_id)
        if error or not target:
            self._reject_before_body(404, {"error": error or "unknown mesh node"})
            return True
        prefix = f"/mesh-node/{node_id}"
        query = f"?{parsed_url.query}" if parsed_url.query else ""
        if method == "GET" and (subpath is None or (target == "self" and path in ("/", "/index.html"))):
            self.send_response(302)
            self.send_header("Location", ("/" if target == "self" else prefix + "/") + query)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        if target == "self":
            self.path = path + query
            return False

        upstream = urllib.parse.urlsplit(target)
        if (upstream.scheme not in ("http", "https") or not upstream.hostname or upstream.username is not None
                or upstream.path or upstream.query or upstream.fragment or not mgr.secret):
            self._reject_before_body(502, {"error": "invalid mesh peer address"})
            return True
        body = None if method == "GET" else self._raw_body()
        headers = {key: self.headers[key] for key in ("Accept", "Content-Type", "If-Modified-Since", "If-None-Match", "Range")
                   if key in self.headers}
        headers.update({"Authorization": f"Bearer {mgr.secret}", "X-SantaWork-Mesh-Proxy": "1",
                        "X-SantaWork-Mesh-Proxy-Hop": "1"})
        connect = http.client.HTTPSConnection if upstream.scheme == "https" else http.client.HTTPConnection
        with contextlib.closing(connect(upstream.hostname, upstream.port, timeout=45)) as conn:
            try:
                conn.request(method, path + query, body, headers)
                with conn.getresponse() as response:
                    self._write_upstream(response, prefix, target, path)
            except (OSError, http.client.HTTPException):
                if getattr(self, "_proxied_response", False):
                    self.close_connection = True
                elif method == "GET" and path in ("/", "/index.html"):
                    page = (f"<!doctype html><html lang='en'><meta charset='utf-8'>"
                            f"<title>Cannot reach {node_id} · SantaWork</title><h1>Cannot reach mesh node {node_id}</h1>"
                            f"<a href='{prefix}/'>Retry</a> · <a href='/'>Return to this dashboard</a>").encode()
                    self.send_response(502)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(page)))
                    self.end_headers()
                    self.wfile.write(page)
                else:
                    self._json(502, {"error": f"Cannot reach mesh node {node_id}"})
        return True

    def _write_upstream(self, response: http.client.HTTPResponse, prefix: str, target: str, path: str) -> None:
        self._proxied_response = True
        self.send_response(response.status)
        for name in ("Content-Type", "Content-Encoding", "Cache-Control", "Last-Modified", "ETag",
                     "Content-Range", "Content-Disposition", "Content-Security-Policy", "X-Content-Type-Options",
                     "Retry-After", "X-Accel-Buffering"):
            if name in response.headers:
                self.send_header(name, response.headers[name])
        location = response.getheader("Location")
        if location:
            try:
                redirect = urllib.parse.urlsplit(urllib.parse.urljoin(target + path, location))
            except ValueError:
                redirect = None
            if redirect and f"{redirect.scheme}://{redirect.netloc}" == target:
                self.send_header("Location", prefix + urllib.parse.urlunsplit(("", "", redirect.path or "/",
                                                                               redirect.query, redirect.fragment)))
        if response.length is not None and response.status not in (204, 304):
            self.send_header("Content-Length", str(response.length))
        else:
            self.close_connection = True
        self.end_headers()
        while chunk := response.read1(64 * 1024):
            self.wfile.write(chunk)

    def _dispatch(self):
        self._proxied_response = False
        parsed = urllib.parse.urlsplit(self.path)
        path, method = parsed.path, self.command
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        mesh_proxy = self._is_mesh_dashboard_proxy()
        local = self._is_loopback_client() and not mesh_proxy
        if local and host is not None and not remote_access.local_host(host):
            self._json(403, {"error": "unrecognized local Host"})
            return
        for old in ("/api/network/", "/api/svc/network/", "/api/svc/mesh/"):
            if path.startswith(old):
                self.path = "/api/mesh/" + self.path[len(old):]
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                break
        if path.startswith("/api/provider-gateway/"):
            if local and method == "POST" and not is_same_origin(origin, host):
                self._json(403, {"error": "cross-origin request rejected"})
                return
            bootstrap_config(CONFIG_PATH)
            provider_gateway.forward(self, CONFIG_PATH, method, path[len("/api/provider-gateway/"):],
                                     parsed.query, local or mesh_proxy)
            return
        auth = remote_access.load_auth() if not local or path.startswith("/api/app/") else {}
        token = auth.get("access_token")
        bearer = remote_access.bearer(self.headers)
        explicit = any(remote_access.matches(value, token) for value in (bearer, self.headers.get("X-SantaWork-Token")))
        signed_in = explicit or remote_access.authenticated_cookie(self.headers, token)
        central = path.startswith("/api/central/")
        mesh_forward = not local and not signed_in and self._is_mesh_central_forward(path)
        mesh_p2p = self._is_mesh_p2p(path)
        login = path == "/api/app/auth" and method == "POST"
        if path == "/api/app/remote-status" and method == "GET":
            info = remote_access.status(self.headers, *self.server.server_address[:2], auth)
            if not (local or signed_in):
                info["token_preview"] = ""
            self._json(200, info)
            return
        if not (local or signed_in or mesh_forward or mesh_proxy or mesh_p2p or login
                or auth.get("require_token_remote") is False):
            if method == "GET" and path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(remote_access.LOGIN_PAGE)
            else:
                self._json(401, {"error": "SantaWork access token required"})
            return
        if method not in ("GET", "HEAD") and not (mesh_forward or mesh_proxy or mesh_p2p or (explicit and not local)
                or is_same_origin(origin, host, local=local, headers=self.headers, auth=auth)):
            self._reject_before_body(403, {"error": "cross-origin request rejected"})
            return
        if path.startswith("/mesh-node/") and method in ("GET", "POST", "PUT", "DELETE"):
            if not self._proxy_mesh_node(method, parsed):
                self._dispatch()
            return
        if login:
            if not remote_access.matches(self._json_body().get("token"), token):
                self._json(401, {"error": "invalid access token"})
                return
            cookie = f"{remote_access.COOKIE}={remote_access.session(token)}; Path=/; HttpOnly; SameSite=Lax"
            if self.headers.get("X-Forwarded-Proto", "").lower() == "https" or (origin or "").startswith("https://"):
                cookie += "; Secure"
            self._json(200, {"status": "ok"}, {"Set-Cookie": cookie})
        elif path == "/api/app/remote-config" and method == "POST":
            if not local:
                self._json(403, {"error": "remote configuration requires loopback"})
                return
            config = remote_access.configure(self._json_body())
            self._json(200, {**remote_access.status(self.headers, *self.server.server_address[:2], config),
                             "access_token": config["access_token"], "allowed_origins": config.get("allowed_origins", [])})
        elif central and method in ("GET", "POST", "DELETE", "PUT"):
            service, _, subpath = path[len("/api/central/"):].partition("/")
            query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
            body = self._raw_body() if method != "GET" else None
            self._json(*svc_common.get_central_manager().handle_http(service, method, "/" + subpath, query, body,
                                                                    dict(self.headers)))
        elif path.startswith("/api/mesh/") and svc_mesh is not None and method in ("GET", "POST"):
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            body = self._json_body() if method == "POST" else None
            self._json(*svc_mesh.handle_api(method, path, query, body, dict(self.headers)))
        elif path == "/api/providers" and method == "GET":
            bootstrap_config(CONFIG_PATH)
            self._json(200, provider_gateway.list_providers(CONFIG_PATH))
        elif path in ("/api/proxies", "/api/svc/proxies", "/api/svc/proxies/", "/api/svc/proxies/list") and method == "GET":
            bootstrap_config(CONFIG_PATH)
            self._json(200, provider_gateway.list_proxies(CONFIG_PATH))
        elif path.startswith(("/api/proxies/", "/api/svc/proxies/")) and method == "POST":
            bootstrap_config(CONFIG_PATH)
            self._json(*provider_gateway.handle_proxy(CONFIG_PATH, path.rsplit("/proxies/", 1)[1], self._json_body()))
        elif path == "/api/pools/default-pinned" and method == "POST":
            self._json(*write_default_pinned(self._json_body()))
        elif path == "/api/app/clipboard" and method == "POST":
            # only the machine running the dashboard owns this clipboard
            text = str(self._json_body().get("text") or "")
            self._json(200, {"status": "ok", "copied": local and copy_to_clipboard(text)})
        elif path == "/api/cli-models/sync" and method == "POST":
            import cli_model_sync
            body = self._json_body()
            targets = body.get("targets")
            if targets is None:
                targets = body.get("cli")
            if isinstance(targets, str):
                targets = [targets]
            if targets is None or targets == []:
                targets = ["pi", "maki"]
            if not isinstance(targets, list) or not all(isinstance(cli, str) for cli in targets):
                raise ValueError("targets must be a CLI name or an array of CLI names")
            try:
                self._json(200, cli_model_sync.sync_cli_models(CONFIG_PATH, targets=targets))
            except ValueError as exc:
                self._json(400, {"status": "error", "error": str(exc), "message": str(exc)})
        elif path.startswith("/api/providers/") and method == "POST":
            self._provider_action(path[len("/api/providers/"):])
        elif method == "GET":
            self._get()
        elif method == "POST":
            self._post()
        else:
            self._json(405, {"error": "method not allowed"})

    def _provider_action(self, action: str) -> None:
        bootstrap_config(CONFIG_PATH)
        body = self._json_body()
        if action == "reload":
            pid = body.get("id")
            if pid is not None and (not isinstance(pid, str) or not provider_gateway.SLUG.fullmatch(pid)
                                    or pid in WORKER_CLIS):
                raise ValueError("invalid or reserved provider ID")
            self._json(200, provider_gateway.reload_provider_models(CONFIG_PATH, pid, on_change=invalidate_model_catalog))
            return
        code, result = provider_gateway.handle(CONFIG_PATH, action, body, on_change=invalidate_model_catalog)
        if code == 200 and not result.get("dry_run"):
            if action in ("save", "delete", "set-ignored") or result.get("provider"):
                invalidate_model_catalog()
            if changes := result.get("pool_changes"):
                hist_action = "provider-refresh" if action == "discover-models" else "provider-ignore"
                with _pool_lock:
                    POOL_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
                    with POOL_HISTORY_PATH.open("a", encoding="utf-8") as f:
                        f.write(json.dumps({"ts": time.time(), "action": hist_action, "changes": changes}) + "\n")
                _refresh_next_fast()
        self._json(code, result)

    def _route(self):
        try:
            self._dispatch()
        except (ValueError, ServiceError) as exc:
            self._json(getattr(exc, "status", 400), {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            raise
        except OSError:
            self._json(500, {"error": "dashboard I/O error"})

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_PATCH = do_OPTIONS = _route

    def _post(self):
        # 1. Event Ingestion API
        if self.path == "/api/events":
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else "{}"
            try:
                event_data = json.loads(body)
                if "cwd" in event_data:
                    svc_common.notify_active_cwd(event_data["cwd"])
                queued = _writer.enqueue("event", _normalize_event(event_data))
                resp = {"status": "ok" if queued else "error", "event_id": None, "queued": queued}
                code = 200 if queued else 503
            except Exception as e:
                resp = {"status": "error", "message": str(e)}
                code = 400

            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(resp).encode("utf-8"))
            return

        elif self.path.startswith("/api/agents/"):
            self._agents("POST")
            return

        # 4. Open in Editor (Cursor / VS Code)
        elif self.path == "/api/open_editor":
            data = self._body()
            target = str(data.get("path") or SANTA_ROOT)
            app = ALLOWED_EDITORS.get(str(data.get("editor") or "code"))
            if not app or not os.path.exists(target):
                self._json(400, {"status": "error", "message": f"unknown editor or missing path: {target}"})
                return
            # argv list, no shell: the path is data, never interpreted
            r = subprocess.run(["open", "-a", app, target], capture_output=True, text=True, timeout=5)
            ok = r.returncode == 0
            self._json(200 if ok else 500, {"status": "ok" if ok else "error",
                                            "message": f"Opened in {app}: {target}" if ok else r.stderr.strip()})
            return

        # 5. Review sign-off: records who/what was reviewed at which HEAD. It does NOT merge anything.
        elif self.path in ("/api/pools/save", "/api/pools/config", "/api/pools/reset"):
            data = self._body()
            if not self.path.endswith("reset"):
                # "enabled", "pinned" and "fast_effort" are optional: callers may omit them to keep disk values
                fp = data.get("fast_pool") if isinstance(data.get("fast_pool"), dict) else {}
                raw_eff = data.get("fast_effort") if "fast_effort" in data else fp.get("effort")
                code, resp = write_pools({"fast": data.get("fast")},
                                         str(data.get("base_hash") or ""), "save",
                                         data.get("pinned"), data.get("enabled"),
                                         fast_effort=raw_eff, default_cli=data.get("default_cli"),
                                         cli_paths=data.get("cli_paths"))
            else:
                code, resp = reset_pools(str(data.get("base_hash") or ""))
            self._json(code, resp)
            return

        # Release one usage-limit cooldown early (e.g. after topping up the provider account)
        elif self.path == "/api/pools/cooldown/release":
            model = str(self._body().get("model") or "")
            if not model:
                self._json(400, {"status": "error", "message": "model required"})
                return
            self._json(*release_cooldown(model))
            return

        elif self.path.startswith("/api/svc/"):
            if self.path == "/api/svc/chat/send":
                try:
                    content_length = int(self.headers.get("Content-Length", ""))
                except ValueError:
                    content_length = -1
                if content_length < 0:
                    self._reject_before_body(411, {"status": "error", "message": "Content-Length required"})
                    return
                if content_length > CHAT_SEND_MAX_BODY_BYTES:
                    self._reject_before_body(413, {"status": "error", "message": "chat message exceeds 70 MB"})
                    return
            self._json(*svc_dispatch("POST", self.path, self._body()))
            return

        elif self.path == "/api/worker/kill":
            data = self._body()
            task_id = str(data.get("task_id") or "")
            if not task_id:
                self._json(400, {"status": "error", "message": "task_id required"})
                return
            self._json(*kill_worker(task_id, pipeline_id=str(data.get("pipeline_id") or "") or None))
            return

        elif self.path == "/api/agent/end":
            data = self._body()
            sid, aid = str(data.get("session_id") or ""), str(data.get("agent_id") or "")
            if not sid or not aid:
                self._json(400, {"status": "error", "message": "session_id and agent_id required"})
                return
            queued = _writer.enqueue("end", (sid, aid, time.time(), data.get("reason")))
            self._json(200 if queued else 503, {"status": "ok" if queued else "error", "queued": queued})
            return

        elif self.path == "/api/session/register":
            data = self._body()
            sid = str(data.get("session_id") or "")
            if not sid:
                self._json(400, {"status": "error", "message": "session_id required"})
                return
            if "cwd" in data:
                svc_common.notify_active_cwd(data["cwd"])
            self._json(200, register_session(sid, data.get("title"), renew=bool(data.get("renew")), harness=data.get("harness")))
            return

        # 6. JIT skill sync via the plugin CLI (same as the Stop hook)
        elif self.path == "/api/sync_skills":
            try:
                r = subprocess.run([*PLUGIN_CLI, "skill-sync"], capture_output=True, text=True, timeout=30)
                out = (r.stdout.strip() or "No new or changed skills to sync.")
                self._json(200 if r.returncode == 0 else 500,
                           {"status": "ok" if r.returncode == 0 else "error", "message": out + ("\n" + r.stderr.strip() if r.returncode else "")})
            except (OSError, subprocess.SubprocessError) as e:
                self._json(500, {"status": "error", "message": str(e)})
            return

        self.send_response(404)
        self.end_headers()

    def _get(self):
        parsed = urllib.parse.urlparse(self.path)

        # 1. Query Observability Events
        if parsed.path == "/api/events":
            params = urllib.parse.parse_qs(parsed.query)
            limit = int(params.get("limit", ["50"])[0])
            event_type = params.get("event_type", [None])[0]
            is_loop_val = params.get("is_loop", [None])[0]
            is_loop = (is_loop_val == "1" or is_loop_val == "true") if is_loop_val is not None else None

            events = query_events(limit=limit, event_type=event_type, is_loop=is_loop)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "ok", "events": events, "count": len(events)}).encode("utf-8"))
            return

        # 2. Multi-Agent Topology Graph API
        elif parsed.path == "/api/agent_graph":
            graph = get_agent_graph()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(graph).encode("utf-8"))
            return

        elif parsed.path in ("/api/profiler", "/api/timeline"):
            params = urllib.parse.parse_qs(parsed.query)

            def num(name: str) -> float | None:
                try:
                    return float(params[name][0])
                except (KeyError, ValueError, IndexError):
                    return None
            fn = get_bottleneck_metrics if parsed.path == "/api/profiler" else get_timeline
            self._json(200, fn(num("since"), num("until")))
            return

        elif parsed.path == "/api/models/catalog":
            refresh = urllib.parse.parse_qs(parsed.query).get("refresh", [""])[0].strip().lower() in ("1", "true", "yes")
            if refresh:
                if provider_gateway.has_configured_providers(CONFIG_PATH):
                    provider_gateway.reload_provider_models(CONFIG_PATH, on_change=invalidate_model_catalog)
                invalidate_model_catalog()
            self._json(200, model_catalog())
            return

        elif parsed.path == "/api/pools/config":
            # cooldowns live outside config/santawork.json, so they never change "hash"
            # (pool.js's save/conflict logic hashes the config file only)
            self._json(200, {**read_pool_config(), "history": pool_history(), "cooldowns": read_cooldowns(time.time())})
            return

        elif parsed.path == "/api/pools/stats":
            from svc_pool_stats import pool_stats
            self._json(200, pool_stats(svc_common.santawork_home() / "model-attempts.jsonl", time.time()))
            return

        elif parsed.path == "/api/project_status":
            name = urllib.parse.parse_qs(parsed.query).get("project", [""])[0]
            self._json(200 if name else 400, get_project_status(name) if name else {"error": "project required"})
            return

        elif parsed.path == '/api/swarm/pipelines':
            self._json(*swarm_pipelines(urllib.parse.parse_qs(parsed.query, keep_blank_values=True)))
            return

        elif parsed.path == "/api/hierarchy":
            self._json(200, hierarchy_response(hierarchy_snapshot()))
            return

        elif parsed.path == "/api/event":
            try:
                eid = int(urllib.parse.parse_qs(parsed.query).get("id", ["0"])[0])
            except ValueError:
                eid = 0
            with _db_read() as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute("SELECT * FROM events WHERE id = ?", (eid,)).fetchone()
            self._json(200 if row else 404, dict(row) if row else {"status": "error", "message": "not found"})
            return

        elif parsed.path == "/api/svc/chat/upload":
            code, result = svc_chat.handle_get_upload(urllib.parse.parse_qs(parsed.query))
            if code != 200:
                self._json(code, result)
                return
            path, mime = result
            try:
                with path.open("rb") as upload:
                    size = os.fstat(upload.fileno()).st_size
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(size))
                    disposition = "inline" if mime in svc_chat.IMAGE_MIME_TYPES else "attachment"
                    # Offer the user's filename, not the uniquified name on disk.
                    download_name = svc_chat._upload_display_name(path.name)
                    self.send_header("Content-Disposition", disposition + '; filename="' + download_name + '"')
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    shutil.copyfileobj(upload, self.wfile)
            except OSError:
                self._json(404, {"status": "error", "message": "upload not found"})
            return

        elif parsed.path.startswith("/api/svc/"):
            self._json(*svc_dispatch("GET", parsed.path, urllib.parse.parse_qs(parsed.query)))
            return

        elif parsed.path.startswith("/api/agents/"):
            self._agents("GET")
            return

        elif parsed.path == "/api/projects":
            self._json(200, {"status": "ok", "projects": get_projects()})
            return

        # 4. Overall Dashboard Status & Telemetry
        elif parsed.path == "/api/status":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()

            try:
                bootstrap_config(CONFIG_PATH)
                cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.exists() else {}
                pools = get_model_pools(cfg, dict(_cached_next))
            except (OSError, ValueError) as e:
                cfg = {}
                pools = [{"name": "config", "kind": "error", "note": f"cannot read {CONFIG_PATH}: {e}", "models": []}]

            role = svc_common.central_role_info()
            services_status = {key: {**health, **role} for key, health in _cached_services.items()}

            recent_events = query_events(limit=5)
            with _db_read() as _c:
                loop_recent = _c.execute("SELECT count(*) FROM events WHERE is_loop=1 AND ts > ?", (time.time() - 300,)).fetchone()[0]
            loop_events = [1] * loop_recent

            git_info = get_git_info()
            workers = get_worker_cards()
            status = {
                "active_pipeline": f"SantaWork Swarm ({git_info['branch']}@{git_info['head']})",
                "default_cli": _default_cli_from_cfg(cfg),
                "pools": pools,
                "workers_count": len(workers),
                "workers": workers,
                "services": services_status,
                "observability": {
                    "recent_events": len(recent_events),
                    "loops_detected": len(loop_events) > 0,
                    "latest_event": recent_events[0] if recent_events else None,
                    "writer": _writer.snapshot(),
                },
                "git": git_info,
                "time": time.time(),
            }
            self.wfile.write(json.dumps(status).encode("utf-8"))
            return

        if parsed.path == "/api/swarm/task_log":
            params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            self._json(*task_log_response(params))
            return
        if parsed.path == "/v2api/agent_log":
            params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            self._json(*agent_log_response(params, Path.home()))
            return
        if parsed.path.startswith(("/api/", "/v2api/")):
            self.send_error(404, "unknown API endpoint")
            return

        if parsed.path in ("/", "/index.html"):
            self._html(V2_STATIC_DIR / "index.html")
            return
        self._static(parsed.path.lstrip("/"), (V2_STATIC_DIR,))


class _ThreadedServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128  # listen backlog (default 5): every agent's hook connects at once in a fan-out


def _raise_fd_limit(want: int = 4096) -> None:
    """launchd starts the dashboard with a 256 open-file soft limit; a burst of hook requests (one socket + one
    db connection per thread) ran past it ("sqlite3.OperationalError: unable to open database file")."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = want if hard == resource.RLIM_INFINITY else min(want, hard)
    if soft != resource.RLIM_INFINITY and soft < target:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (ValueError, OSError) as e:
            print(f"⚠️ cannot raise open-file limit from {soft}: {e}", file=sys.stderr)


def run_server():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # normal exit runs the bounded atexit drain
    _raise_fd_limit()
    bootstrap_config(CONFIG_PATH)
    remote_access.load_auth()
    import mesh_config_sync
    mesh_config_sync.register_on_applied(_on_mesh_config_applied)
    provider_gateway.start_auto_reload(CONFIG_PATH, on_change=invalidate_model_catalog)
    try:
        central_manager = svc_common.get_central_manager(start_daemons=True)
        if svc_mesh is not None:
            svc_mesh.get_manager().start_background(central_manager=central_manager)
    except Exception:
        logging.getLogger(__name__).warning("Central services or mesh startup failed", exc_info=True)
    server_type = _ThreadedServer
    if ":" in HOST:
        class IPv6Server(_ThreadedServer):
            address_family = socket.AF_INET6

        server_type = IPv6Server
    with server_type((HOST, PORT), SantaDashboardHandler) as httpd:
        svc_chat.DASHBOARD_URL = svc_common.local_url(*httpd.server_address[:2])
        threading.Thread(target=_background_services_poller, daemon=True).start()
        threading.Thread(target=_background_events_pruner, daemon=True).start()
        threading.Thread(target=hierarchy_snapshot, name="hierarchy-warmup", daemon=True).start()
        agent_bus.start_background(events_db=DB_PATH, chat=svc_chat)
        svc_goals.start_standalone_watchdog(chat=svc_chat, pipelines_dir=pipelines_dir())
        print(f"SantaWork Dashboard running at {svc_chat.DASHBOARD_URL}", flush=True)
        try:
            import tunnel_manager
            tunnel_manager.get_manager().auto_start_if_enabled(httpd.server_address[1])
        except Exception:
            tunnel_manager = None
        try:
            httpd.serve_forever()
        finally:
            try:
                if tunnel_manager is not None:
                    tunnel_manager.get_manager().shutdown()
            except Exception:
                pass


if __name__ == "__main__":
    run_server()
