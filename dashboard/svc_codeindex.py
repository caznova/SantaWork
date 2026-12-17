"""Service tab: codeindex — Code Index dashboard for SantaClaude's built-in Code Index & Watcher.

All read data comes from the built-in Code Index (CODE_INDEX_URL, MCP JSON-RPC) plus the
built-in async folder watcher (`/api/v1/watchers`; no launchd, no plist).

Endpoints (GET /api/svc/codeindex/<sub>):
    overview[?fresh=1]                         upstream health + latency, built-in watcher jobs, one card per index
    search?project_id&worktree_id&q&mode&limit search_code playground -> [{path, line, name, kind, score, ...}]
    lsp?project_id&worktree_id                 lsp_status backends (installed / version)

POST /api/svc/codeindex/{delete_project, purge_stale, watch_add, watch_remove, watch_sync, watch_settings}.
"""
from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

if __package__:
    from .svc_common import CODE_INDEX_URL, ServiceError, central_role_info, read_token, svc_json
else:
    from svc_common import CODE_INDEX_URL, ServiceError, central_role_info, read_token, svc_json

TOKEN_REL = ".code-index/admin.token"
CACHE_TTL = 10.0
SEARCH_MODES = ("auto", "structural", "semantic", "hybrid")
_SNIPPET_MAX = 400
STATUS_WORKERS = 4

_cache: dict = {}
_cache_lock = threading.Lock()
_cache_epoch = 0
_deleting_projects: set[str] = set()


def _cached(key: str, fn, fresh: bool = False):
    """~10s read cache. The lock only guards the dict — the upstream call runs outside it."""
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key) if not fresh else None
        epoch = _cache_epoch
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]
    val = fn()
    with _cache_lock:
        if epoch == _cache_epoch:
            _cache[key] = (time.time(), val)
    return val


def _rpc(name: str, args: dict, timeout: float = 8.0):
    """tools/call on the code index MCP endpoint -> parsed JSON payload. Tool errors raise ServiceError."""
    r = svc_json(
        CODE_INDEX_URL + "/mcp",
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
        token=read_token(TOKEN_REL),
        timeout=timeout,
    )
    if r.get("error"):
        err = r["error"]
        raise ServiceError(502, f"{name}: {err.get('message') if isinstance(err, dict) else err}")
    res = r.get("result") or {}
    text = "".join(c.get("text", "") for c in res.get("content") or [] if isinstance(c, dict))
    if res.get("isError"):
        if '"busy"' in text:
            raise ServiceError(503, f"{name}: upstream busy, retry later: {text[:300]}")
        m = re.match(r"ERROR (\d{3})\b", text)
        raise ServiceError(int(m.group(1)) if m else 502, f"{name}: {text[:300]}")
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ServiceError(502, f"{name}: non-JSON result: {text[:200]}") from exc


def _health() -> dict:
    t0 = time.time()
    role_meta = central_role_info()
    target_url = (f"{role_meta['host_url'].rstrip('/')}{CODE_INDEX_URL}"
                  if role_meta["storage_role"] == "client" and role_meta.get("host_url")
                  else CODE_INDEX_URL)
    try:
        h = svc_json(CODE_INDEX_URL + "/health", timeout=5)
        return {
            "ok": bool(h.get("ok", True)),
            "url": target_url,
            "latency_ms": round((time.time() - t0) * 1000, 1),
            "transport": h.get("transport"),
            "service": h.get("service"),
            **role_meta,
        }
    except ServiceError as e:
        return {
            "ok": False,
            "url": target_url,
            "latency_ms": round((time.time() - t0) * 1000, 1),
            "error": e.message,
            **role_meta,
        }


def _watchers() -> dict:
    """Built-in in-app async watcher folders (GET /api/v1/watchers)."""
    try:
        w = svc_json(CODE_INDEX_URL + "/api/v1/watchers", token=read_token(TOKEN_REL), timeout=5)
        return {
            "items": w.get("folders") or [],
            "settings": {k: v for k, v in w.items() if k != "folders"},
            "error": None,
        }
    except ServiceError as e:
        return {"items": [], "settings": {}, "error": e.message}


def _card(project_id: str, worktree_id: str, st: dict) -> dict:
    ready = st.get("ready") or {}
    counts = st.get("structural_counts") or {}
    caps = st.get("structural_capabilities") or {}
    job = st.get("embedding_job") or {}
    return {
        "project_id": project_id,
        "worktree_id": worktree_id,
        "state": st.get("state"),
        "pending_generation": st.get("pending_generation"),
        "last_error": st.get("last_error"),
        "ready_generation": st.get("ready_generation"),
        "branch": ready.get("branch"),
        "base_commit": (ready.get("base_commit") or "")[:10] or None,
        "source_instance": ready.get("source_instance"),
        "published": ready.get("published"),
        "seq": ready.get("seq"),
        "files": counts.get("files"),
        "symbols": counts.get("symbols"),
        "edges": counts.get("edges"),
        "semantic_matches_structural": st.get("semantic_matches_structural"),
        "caps": {k: v for k, v in caps.items() if v is not None and k != "tree_sitter_error"},
        "embedding": {"status": job.get("status"), "points": (job.get("stats") or {}).get("points_total")} if job else None,
        "supported_modes": st.get("supported_modes") or [],
    }


def _status_card(p: dict) -> dict:
    pid, wt = p.get("project_id") or "", p.get("worktree_id") or "main"
    try:
        st = _rpc("index_status", {"project_id": pid, "worktree_id": wt})
        if not isinstance(st, dict):
            raise ServiceError(502, "index_status: unexpected payload")
        return _card(pid, wt, st)
    except ServiceError as e:
        return {"project_id": pid, "worktree_id": wt, "error": e.message}


def _overview() -> dict:
    health = _health()
    watchers = _watchers()
    projects, list_error = [], None
    try:
        listed = _rpc("list_projects", {})
        if isinstance(listed, dict):
            listed = listed.get("projects") or []
        listed = [p for p in listed if isinstance(p, dict) and p.get("project_id")] if isinstance(listed, list) else []
        with ThreadPoolExecutor(max_workers=STATUS_WORKERS) as ex:
            projects = list(ex.map(_status_card, listed))
    except ServiceError as e:
        list_error = e.message
    by_pid = {w.get("project_id"): w for w in watchers["items"]}
    for c in projects:
        c["watcher"] = by_pid.get(c["project_id"])
    projects.sort(key=lambda c: (c.get("state") != "ready", "error" in c, c["project_id"], c["worktree_id"]))
    return {
        "checked_at": time.time(),
        "upstream": health,
        "watchers": watchers["items"],
        "watchers_error": watchers["error"],
        "watcher_settings": watchers["settings"],
        "projects": projects,
        "list_error": list_error,
    }


def _q(query: dict, key: str, default: str = "") -> str:
    v = query.get(key) or [default]
    return (v[0] or default).strip()


def _search(query: dict) -> tuple[int, dict]:
    pid, wt, q = _q(query, "project_id"), _q(query, "worktree_id", "main"), _q(query, "q")
    mode = _q(query, "mode", "structural")
    if not pid:
        return 400, {"status": "error", "message": "project_id required"}
    if not q:
        return 400, {"status": "error", "message": "q required"}
    if mode not in SEARCH_MODES:
        return 400, {"status": "error", "message": f"mode must be one of {', '.join(SEARCH_MODES)}"}
    try:
        limit = max(1, min(50, int(_q(query, "limit", "20"))))
    except ValueError:
        return 400, {"status": "error", "message": "limit must be an integer"}
    args = {"project_id": pid, "worktree_id": wt, "query": q, "mode": mode, "limit": limit}
    d = _cached("search:" + json.dumps(args, sort_keys=True), lambda: _rpc("search_code", args, timeout=30))
    results = []
    for r in (d.get("results") or []) if isinstance(d, dict) else []:
        snippet = r.get("snippet") or ""
        results.append({
            "path": r.get("path"),
            "line": r.get("start_line"),
            "end_line": r.get("end_line"),
            "name": r.get("name"),
            "kind": r.get("kind"),
            "source": r.get("source"),
            "match": r.get("match"),
            "score": r.get("score"),
            "snippet": snippet[:_SNIPPET_MAX] + ("…" if len(snippet) > _SNIPPET_MAX else ""),
        })
    return 200, {
        "project_id": pid,
        "worktree_id": wt,
        "query": q,
        "mode_requested": mode,
        "mode_used": d.get("mode_used"),
        "generation": d.get("generation"),
        "branch": d.get("branch"),
        "semantic_matches_structural": d.get("semantic_matches_structural"),
        "results": results,
    }


def _lsp(query: dict) -> tuple[int, dict]:
    pid, wt = _q(query, "project_id"), _q(query, "worktree_id", "main")
    if not pid:
        return 400, {"status": "error", "message": "project_id required"}
    d = _cached(f"lsp:{pid}/{wt}", lambda: _rpc("lsp_status", {"project_id": pid, "worktree_id": wt}, timeout=20))
    backends = {
        k: {"installed": bool(v.get("installed")), "version": v.get("version"), "build_context": v.get("build_context")}
        for k, v in ((d.get("backends") or {}) if isinstance(d, dict) else {}).items()
        if isinstance(v, dict)
    }
    return 200, {
        "project_id": pid,
        "worktree_id": wt,
        "generation": d.get("generation"),
        "lifecycle": d.get("lifecycle"),
        "backends": backends,
    }


def handle_get(sub: str, query: dict) -> tuple[int, dict] | None:
    if sub == "overview":
        fresh = _q(query, "fresh") in ("1", "true")
        return 200, _cached("overview", _overview, fresh=fresh)
    if sub == "search":
        return _search(query)
    if sub == "lsp":
        return _lsp(query)
    return None


def _validate_scope(pid, wt):
    for key, val in (("project_id", pid), ("worktree_id", wt)):
        if not isinstance(val, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", val):
            raise ServiceError(400, f"{key} must be a non-empty identifier without path separators")


def _purge_stale(body: dict) -> tuple[int, dict]:
    global _cache_epoch
    dry_run = body.get("dry_run", True)
    if not isinstance(dry_run, bool):
        raise ServiceError(400, "dry_run must be a boolean")
    payload = {"dry_run": dry_run}
    if "project_id" in body:
        pid, wt = body["project_id"], body.get("worktree_id", "main")
        _validate_scope(pid, wt)
        payload["project"] = f"{pid}::{wt}"
    token = read_token(TOKEN_REL)
    result = svc_json(CODE_INDEX_URL + "/api/v1/admin/purge_stale", payload, token=token, timeout=120)
    if not dry_run:
        with _cache_lock:
            _cache_epoch += 1
            _cache.clear()
    projects = result.get("projects") or []
    return 200, {
        "status": "ok",
        "dry_run": bool(result.get("dry_run", dry_run)),
        "projects": projects,
        "total_stale_points": sum(
            sum(p["stale"].values()) for p in projects if isinstance(p, dict) and isinstance(p.get("stale"), dict)
        ),
        "total_deleted_points": sum(int(p.get("deleted_points") or 0) for p in projects if isinstance(p, dict)),
    }


def _delete_project(body: dict) -> tuple[int, dict]:
    global _cache_epoch
    pid, wt, confirm = body.get("project_id"), body.get("worktree_id"), body.get("confirm")
    _validate_scope(pid, wt)
    if confirm != f"{pid}/{wt}":
        raise ServiceError(400, f"confirm must exactly match {pid}/{wt}")
    token = read_token(TOKEN_REL)

    with _cache_lock:
        if pid in _deleting_projects:
            raise ServiceError(409, f"deletion already in progress for {pid}")
        _deleting_projects.add(pid)
    watcher = {"removed": False}
    try:
        try:
            svc_json(CODE_INDEX_URL + "/api/v1/watchers/remove", {"project_id": pid}, token=token, timeout=10)
            watcher["removed"] = True
        except ServiceError:
            pass
        try:
            result = svc_json(
                CODE_INDEX_URL + "/api/v1/admin/delete_project",
                {"project_id": pid, "worktree_id": wt},
                token=token,
                timeout=120,
            )
        except ServiceError as e:
            message = (
                "not indexed" if e.status == 404
                else "indexing in progress — try again when it finishes" if e.status == 409
                else e.message
            )
            if "timed out" in e.message.lower() or "timeout" in e.message.lower():
                message += "; delete may still be completing on the server"
            return e.status, {"status": "error", "message": message, "watcher": watcher}
        with _cache_lock:
            _cache_epoch += 1
            _cache.clear()
        return 200, {"status": "ok", "project_id": pid, "worktree_id": wt, "service": result, "watcher": watcher}
    finally:
        with _cache_lock:
            _deleting_projects.remove(pid)


WATCH_ACTIONS = {"watch_add": "add", "watch_remove": "remove", "watch_sync": "sync", "watch_settings": "settings"}


def _watch(action: str, body: dict) -> tuple[int, dict]:
    global _cache_epoch
    if action in ("add", "remove") and not (body.get("path") or body.get("project_id")):
        raise ServiceError(400, "path or project_id required")
    res = svc_json(
        CODE_INDEX_URL + "/api/v1/watchers/" + action,
        body or {},
        token=read_token(TOKEN_REL),
        timeout=30,
    )
    with _cache_lock:
        _cache_epoch += 1
        _cache.clear()
    return 200, {"status": "ok", "result": res}


def handle_post(sub: str, body: dict) -> tuple[int, dict] | None:
    if sub == "purge_stale":
        return _purge_stale(body or {})
    if sub == "delete_project":
        return _delete_project(body or {})
    if sub in WATCH_ACTIONS:
        return _watch(WATCH_ACTIONS[sub], body or {})
    return None


WATCH_ACTIONS = {"watch_add": "add", "watch_remove": "remove", "watch_sync": "sync", "watch_settings": "settings"}


def _watch(action: str, body: dict) -> tuple[int, dict]:
    global _cache_epoch
    if action in ("add", "remove") and not (body.get("path") or body.get("project_id")):
        raise ServiceError(400, "path or project_id required")
    res = svc_json(CODE_INDEX_URL + "/api/v1/watchers/" + action, body or {}, token=read_token(TOKEN_REL),
                   timeout=300 if action in ("add", "sync") else 10)
    with _cache_lock:
        _cache_epoch += 1
        _cache.clear()
    return 200, {"status": "ok", "result": res}
