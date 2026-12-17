"""Code Index tab: svc_codeindex handlers against a fake built-in Code Index & Watcher endpoint."""
from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_tmp_home = tempfile.TemporaryDirectory()
_prev_home = os.environ.get("HOME")
os.environ["HOME"] = _tmp_home.name

SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
spec = importlib.util.spec_from_file_location("dashboard_server_ci", SERVER)
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)
ci = srv.svc_codeindex
if _prev_home is not None:
    os.environ["HOME"] = _prev_home

STATUS_READY = {
    "project_id": "santawork", "worktree_id": "main", "ready_generation": "812b7b828eca4ef5",
    "ready": {"generation": "812b7b828eca4ef5", "branch": "main",
              "base_commit": "c0789e7cf84bb735592daf08dc7e0bb38cca3bfe", "source_instance": "operator-mac",
              "published": 1791156488.7, "seq": 201, "mirror": "/secret/mirror/path"},
    "state": "ready", "pending_generation": None, "last_error": None,
    "semantic_matches_structural": True,
    "structural_counts": {"files": 518, "symbols": 3459, "edges": 33622},
    "structural_capabilities": {"python": "ast", "swift": "tree_sitter", "tree_sitter_error": None,
                                "grammar_errors": None, "extraction_version": 3},
    "embedding_job": {"status": "ready", "stats": {"points_total": 4328}},
    "supported_modes": ["auto", "structural", "semantic", "hybrid"],
}


def tool_text(payload, is_error=False):
    res = {"content": [{"type": "text", "text": payload if isinstance(payload, str) else json.dumps(payload)}]}
    if is_error:
        res["isError"] = True
    return {"jsonrpc": "2.0", "id": 1, "result": res}


class FakeIndex(BaseHTTPRequestHandler):
    calls: list = []
    health_status = 200
    delete_status = 200
    search_busy = False

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        type(self).calls.append(("GET", self.path, None))
        if self.path == "/health":
            return self._send(type(self).health_status, {"ok": type(self).health_status == 200, "service": "builtin-code-index", "transport": "in-app"})
        if self.path == "/api/v1/watchers":
            return self._send(200, {"enabled": True, "interval_s": 300, "running": True, "syncing": False, "folders": [
                {"project_id": "santawork", "worktree_id": "main", "path": "/Users/aof/projects/SantaWork", "exists": True, "last_synced_at": 1700000000}
            ]})
        return self._send(404, {"error": "not_found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).calls.append(("POST", self.path, body))
        if self.path.startswith("/api/v1/watchers/"):
            return self._send(200, {"ok": True, "queued": True, "echo": body})
        if self.path.startswith(("/api/v1/projects/", "/api/v1/admin/delete_project")):
            return self._send(type(self).delete_status, {"ok": type(self).delete_status == 200, "deleted": True})
        if self.path == "/mcp":
            params = body.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            if name == "list_projects":
                return self._send(200, tool_text({"projects": [{"project_id": "santawork", "worktree_id": "main", "ready_generation": "812b7b828eca4ef5"}]}))
            if name == "index_status":
                return self._send(200, tool_text(STATUS_READY))
            if name == "search_code":
                if type(self).search_busy:
                    return self._send(200, tool_text('{"busy": true}', is_error=True))
                return self._send(200, tool_text({"mode_used": args.get("mode", "structural"), "total": 1, "results": [
                    {"path": "dashboard/server.py", "line": 42, "name": "run_server", "kind": "function", "score": 0.98, "snippet": "def run_server():"}
                ]}))
            if name == "lsp_status":
                return self._send(200, tool_text({"backends": {"python": {"installed": True, "version": "1.0"}}}))
        return self._send(404, {"error": "unknown"})


class CodeIndexTabTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("HOME")
        os.environ["HOME"] = self.home.name
        FakeIndex.calls = []
        FakeIndex.health_status = 200
        FakeIndex.delete_status = 200
        FakeIndex.search_busy = False
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeIndex)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self._saved_url = ci.CODE_INDEX_URL
        ci.CODE_INDEX_URL = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        ci._cache.clear()

    def tearDown(self) -> None:
        ci.CODE_INDEX_URL = self._saved_url
        ci._cache.clear()
        self.httpd.shutdown()
        self.httpd.server_close()
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home
        self.home.cleanup()

    def test_overview_shapes_cards_and_builtin_watchers_and_caches(self) -> None:
        code, ov = ci.handle_get("overview", {})
        self.assertEqual(code, 200)
        self.assertTrue(ov["upstream"]["ok"])
        self.assertEqual(len(ov["projects"]), 1)
        card = ov["projects"][0]
        self.assertEqual(card["project_id"], "santawork")
        self.assertNotIn("mirror", json.dumps(card))
        self.assertEqual(card["watcher"]["path"], "/Users/aof/projects/SantaWork")
        self.assertTrue(ov["watcher_settings"]["enabled"])

        n = len(FakeIndex.calls)
        code2, _ = ci.handle_get("overview", {})
        self.assertEqual(code2, 200)
        self.assertEqual(len(FakeIndex.calls), n)  # served from TTL cache

        code3, _ = ci.handle_get("overview", {"fresh": ["1"]})
        self.assertEqual(code3, 200)
        self.assertGreater(len(FakeIndex.calls), n)

    def test_search_lsp_and_watch_actions(self) -> None:
        code, res = ci.handle_get("search", {"project_id": ["santawork"], "worktree_id": ["main"], "q": ["run_server"]})
        self.assertEqual(code, 200)
        self.assertEqual(res["results"][0]["name"], "run_server")

        ci._cache.clear()
        FakeIndex.search_busy = True
        with self.assertRaises(srv.svc_common.ServiceError) as busy_ctx:
            ci.handle_get("search", {"project_id": ["santawork"], "worktree_id": ["main"], "q": ["run_server"]})
        self.assertEqual(busy_ctx.exception.status, 503)

        code_lsp, lsp = ci.handle_get("lsp", {"project_id": ["santawork"], "worktree_id": ["main"]})
        self.assertEqual(code_lsp, 200)
        self.assertTrue(lsp["backends"]["python"]["installed"])

        for action, payload in (
            ("watch_add", {"path": "/tmp/demo", "project_id": "demo"}),
            ("watch_remove", {"project_id": "demo"}),
            ("watch_sync", {"project_id": "demo"}),
            ("watch_settings", {"enabled": True, "interval_s": 180}),
        ):
            c, r = ci.handle_post(action, payload)
            self.assertEqual(c, 200, (action, r))

    def test_delete_requires_confirmation_and_unknown_routes_are_404(self) -> None:
        with self.assertRaises(srv.svc_common.ServiceError) as err_ctx:
            ci.handle_post("delete_project", {"project_id": "santawork", "worktree_id": "main", "confirm": "wrong"})
        self.assertEqual(err_ctx.exception.status, 400)
        code, res = ci.handle_post("delete_project", {"project_id": "santawork", "worktree_id": "main", "confirm": "santawork/main"})
        self.assertEqual(code, 200, res)
        self.assertIsNone(ci.handle_get("unknown", {}))
        self.assertIsNone(ci.handle_post("unknown", {}))


if __name__ == "__main__":
    unittest.main()
