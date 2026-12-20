"""Unified Built-in & Mesh-Master-Aware Central Router.

`CentralServicesManager` runs all three Central Services (code-index, skill-resolver,
worker-memory) fully in-process on CPU. `configure_mesh_routing` turns a machine into a Mesh
Follower: the local CPU embedder is unloaded immediately (freeing RAM) and every request is
transparently forwarded to `{master_url}/api/central/{service}/{subpath}` with the mesh bearer
token and an `X-SantaWork-Mesh-Forward: 1` marker (loop prevention: an already-forwarded request
on a non-master returns 503 not_master). Switching back to master serves locally again.

Milestone M4: `handle_http` is the mount point M3b wires into dashboard/server.py.
"""
from __future__ import annotations

from .builtin_codeindex import BuiltinCodeIndex
from .builtin_memory import BuiltinMemory
from .builtin_skills import BuiltinSkills
from .codeindex_watcher import CodeIndexWatcher
from .cpu_embedder import CpuEmbedder

SERVICES = ("code-index", "skill-resolver", "worker-memory")
FORWARD_HEADER = "X-SantaWork-Mesh-Forward"


class CentralServicesManager:
    def __init__(self, state_dir, embedder=None):
        self.state_dir = state_dir
        self.embedder = embedder or CpuEmbedder()
        self.skills = BuiltinSkills(state_dir, self.embedder)
        self.memory = BuiltinMemory(state_dir, self.embedder, skill_sink=self.skills.learn_from_gate)
        self.codeindex = BuiltinCodeIndex(state_dir, self.embedder)
        self._is_master = True
        self._master_url = ""
        self._mesh_token = ""
        self._services = {"code-index": self.codeindex, "skill-resolver": self.skills,
                          "worker-memory": self.memory}
        self.reorganizer = self.memory.reorganizer
        self.reorganizer.is_master = self.is_master
        self.watcher = CodeIndexWatcher(self)
        self.codeindex.watcher = self.watcher

    # ------------------------------------------------------------------ in-process daemons (no launchd)

    def start_background_daemons(self) -> None:
        self.watcher.start()
        self.reorganizer.start()

    def stop_background_daemons(self) -> None:
        self.watcher.stop()
        self.reorganizer.stop()

    def notify_active_cwd(self, cwd):
        try:
            return self.watcher.notify_active_cwd(cwd)
        except Exception:
            return None

    # ------------------------------------------------------------------ mesh routing

    def configure_mesh_routing(self, is_master: bool, master_url: str | None = None,
                               mesh_token: str | None = None) -> None:
        self._is_master = bool(is_master)
        self._master_url = (master_url or "").rstrip("/")
        self._mesh_token = mesh_token or ""
        if not self._is_master and self._master_url:
            self.embedder.unload()  # Follower delegates to the Master: free CPU RAM now

    def is_master(self) -> bool:
        return self._is_master

    def _forward(self, service: str, method: str, subpath: str, query: dict,
                 body) -> tuple:
        import httpx
        url = f"{self._master_url}/api/central/{service}/{subpath.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self._mesh_token}",
                   FORWARD_HEADER: "1", "Content-Type": "application/json"}
        data = body if isinstance(body, (bytes, bytearray)) else None
        json_body = None
        if isinstance(body, dict):
            json_body = body
        elif isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        params: list[tuple[str, str]] = []
        for k, v in (query or {}).items():
            if v is None:
                continue
            if isinstance(v, (list, tuple)):
                for item in v:
                    if item is not None:
                        params.append((str(k), str(item)))
            else:
                params.append((str(k), str(v)))
        try:
            res = httpx.request(method.upper(), url, params=params,
                                json=json_body, content=data, headers=headers, timeout=45.0)
        except Exception as exc:
            return 502, {"error": "mesh_forward_failed", "detail": str(exc)}
        try:
            return res.status_code, res.json()
        except Exception:
            return res.status_code, {"error": "bad_upstream_json", "detail": res.text[:500]}

    # ------------------------------------------------------------------ dispatch

    def handle_http(self, service: str, method: str, subpath: str, query: dict,
                    body=None, headers: dict | None = None) -> tuple:
        service = str(service or "").strip().lower()
        if service not in SERVICES:
            return 404, {"error": f"unknown service '{service}'", "services": list(SERVICES)}
        headers = headers or {}
        already_forwarded = any(str(k).lower() == FORWARD_HEADER.lower() for k in headers)
        local_only = service == "code-index" and subpath.strip("/").startswith("api/v1/watchers")
        if not self._is_master and self._master_url and not local_only:
            if already_forwarded:
                return 503, {"error": "not_master"}  # forwarding loop guard
            return self._forward(service, method, subpath, query, body)
        if isinstance(body, (bytes, bytearray)):
            import json as _json
            try:
                body = _json.loads(bytes(body).decode("utf-8")) if body else {}
            except (ValueError, UnicodeDecodeError):
                return 400, {"error": "invalid json body"}
        elif body is None:
            body = {}
        if not isinstance(body, dict):
            return 400, {"error": "body must be a json object"}
        try:
            return self._services[service].handle(method, subpath, query or {}, body)
        except Exception as exc:
            return 500, {"error": "internal_error", "detail": str(exc)}
