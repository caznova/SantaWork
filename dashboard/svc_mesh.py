"""Mesh & Master tab service: `/api/mesh/<sub>` (server.py) and `/api/svc/mesh/<sub>` (tab).

Trust boundary: `ping`, `topology-sync`, `config-sync` and forwarded `set-master` come from other machines and must
carry `Authorization: Bearer <mesh_secret>`; `accept-join` is authorised by a one-time invite token. Everything
else is local admin (same-origin checked by server.py). `mesh_secret` and invite tokens are never returned
by admin endpoints.
"""
from __future__ import annotations

import threading
from typing import Any

import mesh_manager
import mesh_config_sync
from mesh_manager import MeshError, MeshManager

_manager: MeshManager | None = None
_lock = threading.Lock()


def get_manager() -> MeshManager:
    global _manager
    with _lock:
        if _manager is None:
            _manager = MeshManager()
        return _manager


def set_manager(m: MeshManager) -> None:
    global _manager
    with _lock:
        _manager = m


def _pop(body: dict, *names: str, default=None):
    for n in names:
        if n in body:
            return body[n]
    return default


def handle_api(method: str, path: str, query: dict, body: Any, headers: dict | None = None,
               manager: MeshManager | None = None) -> tuple[int, dict]:
    m = manager or get_manager()
    hdr = {str(k).lower(): v for k, v in (headers or {}).items()}
    auth = str(hdr.get("authorization") or "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    sub = path[len("/api/mesh/"):] if path.startswith("/api/mesh/") else path
    sub = sub.strip("/").replace("/api/svc/mesh/", "", 1)
    method = method.upper()
    body = body if isinstance(body, dict) else {}
    try:
        if sub in ("ping", "topology-sync", "config-sync") or (sub == "set-master" and auth):
            if not m.authorized(token):
                return 401, {"error": "unauthorized", "message": "missing or invalid mesh bearer token"}
        if sub == "ping":
            if method != "GET":
                return 405, {"error": "method_not_allowed"}
            if m.status()["role"] == "master" and (body.get("node_id") or _first(query, "node_id")):
                m.touch_peer(str(body.get("node_id") or _first(query, "node_id")), True, None)
            return 200, m.ping()
        if sub == "topology-sync":
            return (200, m.topology_sync(body)) if method == "POST" else (405, {"error": "method_not_allowed"})
        if sub in ("config-sync", "config-sync-now"):
            if method != "POST":
                return 405, {"error": "method_not_allowed"}
            if sub == "config-sync":
                return 200, mesh_config_sync.apply_incoming_sync(body, home=m.home, manager=m)
            return 200, mesh_config_sync.sync_with_mesh_now(home=m.home, manager=m)
        if sub == "accept-join":
            return (200, m.accept_join(body)) if method == "POST" else (405, {"error": "method_not_allowed"})
        if sub == "set-master":
            if method != "POST":
                return 405, {"error": "method_not_allowed"}
            res = m.set_master(str(_pop(body, "target_node_id", "node_id", default="") or ""), force=bool(body.get("force")))
            return 200, res if "peers" in res else {"ok": True, **res, **{k: v for k, v in m.status().items() if k in ("role", "master_node_id", "master_epoch", "master_url")}}
        if sub == "status":
            return (200, m.status()) if method == "GET" else (405, {"error": "method_not_allowed"})
        if sub == "nodes":
            if method != "GET":
                return 405, {"error": "method_not_allowed"}
            st = m.status()
            return 200, {"node_id": st["node_id"], "node_name": st["node_name"], "role": st["role"], "nodes": st["nodes"]}
        if sub == "peers":
            return (200, {"peers": m.status()["peers"]}) if method == "GET" else (405, {"error": "method_not_allowed"})
        if method != "POST":
            return 404, {"error": "not_found"}
        if sub == "init":
            return 200, m.init_master(_opt(body, "node_id"), _opt(body, "node_name"), _opt(body, "advertise_url"))
        if sub == "invite":
            return 200, m.create_invite(int(body.get("ttl_seconds") or 3600), bool(body.get("single_use", True)))
        if sub == "join":
            return 200, m.join_mesh(str(body.get("master_url") or ""), str(body.get("invite_token") or ""),
                                    str(body.get("node_id") or ""), str(body.get("node_name") or ""),
                                    str(body.get("advertise_url") or ""))
        if sub == "leave":
            return 200, m.leave_mesh()
        return 404, {"error": "not_found", "message": f"unknown mesh endpoint '{sub}'"}
    except MeshError as e:
        return e.status, {"error": e.message, "message": e.message}
    except (TypeError, ValueError) as e:
        return 400, {"error": "bad_request", "message": str(e)}


def _first(query: dict, key: str):
    v = (query or {}).get(key)
    return v[0] if isinstance(v, list) and v else v


def _opt(body: dict, key: str):
    v = body.get(key)
    return v if isinstance(v, str) and v.strip() else None


def handle_get(sub: str, query: dict) -> tuple[int, dict]:
    return handle_api("GET", sub, query, None)


def handle_post(sub: str, body: dict) -> tuple[int, dict]:
    return handle_api("POST", sub, {}, body)


__all__ = ["handle_api", "handle_get", "handle_post", "get_manager", "set_manager", "MeshError"]
