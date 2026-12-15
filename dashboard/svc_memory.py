"""Service tab: memory — Worker Memory dashboard on the SantaClaude gateway (19642).

See svc_common.py for the handler contract. Everything here goes through the gateway's HTTP API with the
admin token from ~/.santawork/worker-memory.token (read server-side, never returned to the browser).

What the gateway can and cannot tell us (it has no direct access to authority.db):
  * Active memories      = GET /v1/memories per scope (approved AND indexed=1 only), ≤500 per scope.
  * Pending / unpublished = /v1/admin/pending, /v1/admin/unpublished.
  * History (deleted / superseded / rejected) has no list API -> counted from the audit trail
    (memory.delete / memory.update / memory.reject events) and labelled as such.
  * There is no "list projects" API: project ids are discovered from ~/projects (same cleaning + aliases as
    server.py's memory_project_id), the audit trail, the pending/unpublished queues, and "default".
  * Hosts and run tokens have no GET API -> reported as unavailable. Chat keys: GET /v1/admin/chat-keys.
Reads are cached for CACHE_TTL_S so tab polling does not hammer the Central service; writes clear the cache.
"""
from __future__ import annotations

import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from svc_common import WORKER_MEMORY_URL, ServiceError, read_token, svc_json

BASE_URL = WORKER_MEMORY_URL
TOKEN_REL = ".santawork/worker-memory.token"
CACHE_TTL_S = 20.0
LIST_LIMIT = 500        # gateway caps GET /v1/memories at 500
AUDIT_LIMIT = 1000      # gateway caps GET /v1/admin/audit at 1000
MAX_TEXT = 8 * 1024     # gateway MAX_TEXT
KINDS = ("fact", "preference", "decision")
# keep identical to server.py PROJECT_ALIASES / mods/claude-mod memoryContext.ts
PROJECT_ALIASES: dict[str, str] = {}
_MEM_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_PROJECT = re.compile(r"[A-Za-z0-9_.-]{1,128}")

_cache: dict = {}
_cache_lock = threading.Lock()


# ------------------------------------------------------------------ plumbing

def _token() -> str:
    return read_token(TOKEN_REL)  # optional: the built-in in-app memory needs no token file


def _gw(path: str, body: dict | None = None, method: str | None = None, timeout: float = 6.0):
    return svc_json(BASE_URL + path, body, token=_token(), timeout=timeout, method=method)


def _cached(key: str, fn, refresh: bool = False):
    """TTL cache. The lock only guards the dict — never held across the upstream call."""
    if not refresh:
        with _cache_lock:
            hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_TTL_S:
            return hit[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (time.time(), val)
    return val


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _q(query: dict, name: str, default: str = "") -> str:
    v = (query or {}).get(name)
    return (v[0] if isinstance(v, list) and v else v if isinstance(v, str) else default).strip() or default


def _int(v, default: int, lo: int, hi: int) -> int:
    try:
        return min(max(int(v), lo), hi)
    except (TypeError, ValueError):
        return default


def _bad(msg: str) -> tuple:
    return 400, {"status": "error", "message": msg}


def _clean_project(name: str) -> str:
    c = re.sub(r"^_+|_+$", "", re.sub(r"[^a-zA-Z0-9_-]", "_", name or "")).lower() or "default"
    return PROJECT_ALIASES.get(c, c)


# ------------------------------------------------------------------ cached upstream reads

def _whoami(refresh=False) -> dict:
    return _cached("whoami", lambda: _gw("/v1/whoami"), refresh)


def _pending(refresh=False) -> list:
    return _cached("pending", lambda: _gw("/v1/admin/pending").get("results", []), refresh)


def _unpublished(refresh=False) -> list:
    return _cached("unpublished", lambda: _gw("/v1/admin/unpublished").get("results", []), refresh)


def _audit(refresh=False) -> list:
    return _cached("audit", lambda: _gw(f"/v1/admin/audit?limit={AUDIT_LIMIT}").get("results", []), refresh)


def _list(project: str | None, refresh=False) -> list:
    """Active memories (approved AND indexed) of one scope. project=None -> shared."""
    if project is None:
        path = f"/v1/memories?scope=shared&limit={LIST_LIMIT}"
    else:
        path = f"/v1/memories?scope=project&project={urllib.parse.quote(project, safe='')}&limit={LIST_LIMIT}"
    return _cached("list:" + (project or "\0shared"), lambda: _gw(path).get("results", []), refresh)


def _projects(refresh=False) -> list:
    names = {"default"}
    try:
        names.update(_clean_project(p.name) for p in (Path.home() / "projects").iterdir()
                     if p.is_dir() and not p.name.startswith("."))
    except OSError:
        pass
    for row in _audit(refresh) + _pending(refresh) + _unpublished(refresh):
        if row.get("project"):
            names.add(str(row["project"]))
    return sorted(n for n in names if _PROJECT.fullmatch(n))


def _all_lists(refresh=False) -> dict:
    """{"shared": [...], "<project>": [...]} for every discovered project, fetched in parallel."""
    projects = _projects()  # discovery inputs are cached; only the per-scope lists honour refresh
    with ThreadPoolExecutor(max_workers=6) as ex:
        shared = ex.submit(_list, None, refresh)
        futs = {p: ex.submit(_list, p, refresh) for p in projects}
        out = {"shared": shared.result()}
        out.update({p: f.result() for p, f in futs.items()})
    return out


# ------------------------------------------------------------------ aggregation

def _history_from_audit(audit: list) -> dict:
    """No list API for history rows: count the lifecycle events in the audit trail instead."""
    deleted = sum(1 for a in audit if a.get("action") == "memory.delete" and a.get("ok"))
    superseded = sum(1 for a in audit if a.get("action") == "memory.update")  # supersede commits even if indexing failed
    rejected = sum(1 for a in audit if a.get("action") == "memory.reject" and a.get("ok"))
    return {"deleted": deleted, "superseded": superseded, "rejected": rejected,
            "total": deleted + superseded + rejected, "source": "audit",
            "window_full": len(audit) >= AUDIT_LIMIT}


def _overview(refresh: bool) -> dict:
    t0 = time.time()
    svc_json(BASE_URL + "/healthz", timeout=4.0)  # unauthenticated liveness; raises → status passthrough
    latency_ms = round((time.time() - t0) * 1000, 1)
    who = _whoami(refresh)
    pending, unpub, audit = _pending(refresh), _unpublished(refresh), _audit(refresh)
    lists = _all_lists(refresh)

    project_breakdown, kinds = {}, {k: 0 for k in KINDS}
    for name, rows in lists.items():
        if rows:
            project_breakdown[name] = len(rows)
        for r in rows:
            kinds[r.get("kind") or "fact"] = kinds.get(r.get("kind") or "fact", 0) + 1
    active = sum(len(v) for v in lists.values())
    truncated = sorted(k for k, v in lists.items() if len(v) >= LIST_LIMIT)
    return {
        "status": "ok",
        "cached_at": time.time(),
        "gateway": {"url": BASE_URL, "healthy": True, "latency_ms": latency_ms,
                    "identity": {k: who.get(k) for k in ("kind", "host_id", "role", "permissions")}},
        "summary": {
            "active_memories": active,
            "shared_memories": len(lists.get("shared", [])),
            "pending_proposals": len(pending),
            "approved_unindexed": len(unpub),
            "history": _history_from_audit(audit),
            "audit_events": max((a.get("id") or 0 for a in audit), default=0),  # AUTOINCREMENT id = events ever written
            "enrolled_hosts": None,
            "total_records": None,
        },
        "project_breakdown": dict(sorted(project_breakdown.items(), key=lambda kv: -kv[1])),
        "kind_breakdown": kinds,
        "projects": sorted(lists),
        "truncated": truncated,
        "pending_items": pending[:5],
        "unavailable": {
            "enrolled_hosts": "gateway has no GET /v1/admin/hosts (enroll/revoke only)",
            "total_records": "no row-count API; history is counted from the audit trail",
        },
    }


def _memories(query: dict) -> dict:
    refresh = _q(query, "refresh") == "1"
    project = _q(query, "project", "all")
    kind = _q(query, "kind", "all")
    status = _q(query, "status", "approved")
    search = _q(query, "search").lower()
    limit = _int(_q(query, "limit"), 25, 1, 200)
    offset = _int(_q(query, "offset"), 0, 0, 10**6)
    if status not in ("approved", "pending", "unpublished", "all"):
        raise ServiceError(400, f"unsupported status {status!r} (approved|pending|unpublished|all)")

    rows: list = []
    if status in ("approved", "all"):
        if project == "all":
            for v in _all_lists(refresh).values():
                rows.extend(v)
        elif project == "shared":
            rows.extend(_list(None, refresh))
        elif _PROJECT.fullmatch(project):
            rows.extend(_list(project, refresh))
        else:
            raise ServiceError(400, "bad project")
    if status in ("pending", "all"):
        rows.extend(dict(r, status="pending") for r in _pending(refresh))
    if status in ("unpublished", "all"):
        rows.extend(dict(r, unpublished=True) for r in _unpublished(refresh))

    def keep(r: dict) -> bool:
        if project == "shared" and r.get("scope") != "shared":
            return False
        if project not in ("all", "shared") and r.get("project") != project:
            return False
        if kind != "all" and r.get("kind") != kind:
            return False
        return not search or search in (r.get("text") or "").lower() or search in (r.get("mem_id") or "").lower()

    rows = sorted((r for r in rows if keep(r)), key=lambda r: -(r.get("updated_at") or 0))
    return {"status": "ok", "results": rows[offset:offset + limit], "total": len(rows),
            "limit": limit, "offset": offset}


def _hosts(refresh: bool) -> dict:
    who = _whoami(refresh)
    keys = _cached("chat_keys", lambda: _gw("/v1/admin/chat-keys").get("chat_keys", []), refresh)
    actors: dict = {}
    for a in _audit(refresh):
        host = a.get("actor_host") or "anon"
        e = actors.setdefault(host, {"actor_host": host, "kinds": set(), "roles": set(), "events": 0,
                                     "denied": 0, "last_seen": 0})
        e["events"] += 1
        e["denied"] += 0 if a.get("ok") else 1
        e["kinds"].add(a.get("actor_kind") or "?")
        if a.get("actor_role"):
            e["roles"].add(a["actor_role"])
        e["last_seen"] = max(e["last_seen"], a.get("ts") or 0)
    actor_rows = sorted(({**e, "kinds": sorted(e["kinds"]), "roles": sorted(e["roles"])} for e in actors.values()),
                        key=lambda e: -e["last_seen"])
    return {
        "status": "ok",
        "identity": {k: who.get(k) for k in ("kind", "host_id", "role", "permissions", "allowed_projects")},
        "chat_keys": [{k: c.get(k) for k in ("key_id", "label", "host_id", "created_at", "revoked_at")} for c in keys],
        "hosts": None,
        "run_tokens": None,
        "audit_actors": actor_rows,
        "unavailable": {
            "hosts": "gateway exposes no host listing (POST /v1/admin/hosts enroll + revoke only)",
            "run_tokens": "gateway exposes no run-token listing (mint + revoke only)",
        },
    }


def _audit_view(query: dict) -> dict:
    rows = _audit(_q(query, "refresh") == "1")
    action = _q(query, "action", "all")
    limit = _int(_q(query, "limit"), 200, 1, AUDIT_LIMIT)
    actions = sorted({a.get("action") for a in rows if a.get("action")})
    if action != "all":
        rows = [a for a in rows if a.get("action") == action]
    return {"status": "ok", "results": rows[:limit], "matched": len(rows), "actions": actions,
            "total_events": max((a.get("id") or 0 for a in _audit()), default=0)}


def _scope_args(scope: str, project: str) -> tuple:
    if scope not in ("shared", "project"):
        raise ServiceError(400, "scope must be 'shared' or 'project'")
    if scope == "project" and not _PROJECT.fullmatch(project or ""):
        raise ServiceError(400, "project is required for project scope")
    return scope, (project if scope == "project" else None)


def _export(query: dict) -> dict:
    scope, project = _scope_args(_q(query, "scope", "shared"), _q(query, "project"))
    path = "/v1/export?scope=" + scope + (f"&project={urllib.parse.quote(project, safe='')}" if project else "")
    res = _gw(path, timeout=30.0).get("results", [])
    return {"status": "ok", "scope": scope, "project": project, "count": len(res), "results": res}


def handle_get(sub: str, query: dict) -> tuple[int, dict] | None:
    refresh = _q(query, "refresh") == "1"
    if sub == "overview":
        return 200, _overview(refresh)
    if sub == "pending":
        return 200, {"status": "ok", "results": _pending(refresh)}
    if sub == "unpublished":
        res = _unpublished(refresh)
        return 200, {"status": "ok", "results": res, "count": len(res)}
    if sub == "memories":
        return 200, _memories(query)
    if sub == "audit":
        return 200, _audit_view(query)
    if sub == "hosts":
        return 200, _hosts(refresh)
    if sub == "export":
        return 200, _export(query)
    if sub == "reorganize_status":
        return 200, _gw("/v1/santa/reorganize/status")
    return None


# ------------------------------------------------------------------ writes (each one confirm()-gated in the UI)

def _mem_id(body: dict) -> str:
    mid = str((body or {}).get("mem_id") or "")
    if not _MEM_ID.fullmatch(mid):
        raise ServiceError(400, "valid mem_id required")
    return mid


def _search(body: dict) -> dict:
    query = str(body.get("query") or "").strip()
    if not query or len(query) > 2048:
        raise ServiceError(400, "query must be 1-2048 chars")
    project = str(body.get("project") or "all")
    limit = _int(body.get("limit"), 15, 1, 50)
    if project == "all":  # every scope that actually holds active memories
        targets = [(None if k == "shared" else k) for k, v in _all_lists().items() if v]
    elif project == "shared":
        targets = [None]
    elif _PROJECT.fullmatch(project):
        targets = [project]
    else:
        raise ServiceError(400, "bad project")
    hits: list = []
    for p in targets:
        payload = {"query": query, "limit": limit, "scope": "shared" if p is None else "project"}
        if p is not None:
            payload["project"] = p
        hits.extend(_gw("/v1/memories/search", payload, timeout=20.0).get("results", []))
    hits.sort(key=lambda r: -(r.get("score") or 0))
    return {"status": "ok", "results": hits[:limit], "total": min(len(hits), limit),
            "searched": ["shared" if p is None else p for p in targets]}


REORG_ACTIONS = {"reorganize": "/v1/santa/reorganize",
                 "reorganize_restore": "/v1/santa/reorganize/restore",
                 "reorganize_settings": "/v1/santa/reorganize/settings"}


def handle_post(sub: str, body: dict) -> tuple[int, dict] | None:
    body = body or {}
    if sub == "search":
        return 200, _search(body)
    if sub in REORG_ACTIONS:
        res = _gw(REORG_ACTIONS[sub], body, timeout=600.0)
        clear_cache()
        return 200, {"status": "ok", "result": res}

    if sub == "approve":
        payload = {"mem_id": _mem_id(body)}
        if body.get("expected_revision") is not None:
            payload["expected_revision"] = _int(body["expected_revision"], 1, 1, 10**9)
        res = _gw("/v1/admin/approve", payload)
    elif sub == "reject":
        res = _gw("/v1/admin/reject", {"mem_id": _mem_id(body)})
    elif sub == "update":
        text = str(body.get("text") or "").strip()
        if not text or len(text) > MAX_TEXT:
            return _bad(f"text must be 1-{MAX_TEXT} chars")
        if body.get("expected_revision") is None:
            return _bad("expected_revision required")
        res = _gw("/v1/admin/update", {"mem_id": _mem_id(body), "text": text,
                                       "expected_revision": _int(body["expected_revision"], 1, 1, 10**9)})
    elif sub == "delete":
        res = _gw("/v1/admin/memories/" + urllib.parse.quote(_mem_id(body), safe=""), method="DELETE")
    elif sub == "create":
        text = str(body.get("text") or "").strip()
        kind = str(body.get("kind") or "fact")
        if not text or len(text) > MAX_TEXT:
            return _bad(f"text must be 1-{MAX_TEXT} chars")
        if kind not in KINDS:
            return _bad("kind must be fact|preference|decision")
        scope, project = _scope_args(str(body.get("scope") or "project"), str(body.get("project") or "").strip())
        payload = {"scope": scope, "kind": kind, "text": text}
        if project:
            payload["project"] = project
        proposed = _gw("/v1/memories/propose", payload)
        clear_cache()
        res = {"proposed": proposed, "mem_id": proposed.get("mem_id"), "approved": None}
        if body.get("auto_approve") and proposed.get("mem_id"):
            try:
                res["approved"] = _gw("/v1/admin/approve", {"mem_id": proposed["mem_id"]})
            except ServiceError as e:  # proposal exists; tell the UI it is still pending
                res["approve_error"] = e.message
        return 200, {"status": "ok", **res}
    else:
        return None
    clear_cache()
    return 200, {"status": "ok", "result": res}
