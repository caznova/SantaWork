"""Regression tests for admin-only project deletion and read-only lookup."""
from __future__ import annotations

import http.client
import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "services" / "code-index" / "app"
spec = importlib.util.spec_from_file_location("codeindex_delete_app", APP_DIR / "app.py")
app_module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = app_module
spec.loader.exec_module(app_module)


class FakeQdrant:
    def __init__(self) -> None:
        self.collections = {"scratch__main", "other__main"}
        self.dropped: list[str] = []

    def drop_collection(self, name: str) -> None:
        self.dropped.append(name)
        self.collections.discard(name)

    def version(self) -> str:
        return "fake"

    def count(self, name: str, flt: dict | None = None) -> int:
        return 0


class DeleteProjectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "etc").mkdir()
        (self.root / "mirror").mkdir()
        self.config_path = self.root / "etc" / "server.json"
        secrets = self.root / "etc" / "secrets.json"
        secrets.write_text(json.dumps({"query_token": "query", "admin_token": "admin",
                                       "qdrant_api_key": "fake"}), encoding="utf-8")
        self.projects = [
            {"project_id": "scratch", "worktree_id": "main",
             "collection": "scratch__main",
             "mirror_dir": str(self.root / "mirror" / "scratch-main")},
            {"project_id": "other", "worktree_id": "main",
             "collection": "other__main",
             "mirror_dir": str(self.root / "mirror" / "other-main")},
        ]
        self.config_path.write_text(json.dumps({"secrets_file": str(secrets),
                                               "projects": self.projects}), encoding="utf-8")
        self.original_root = app_module.Config.resolve.__globals__["ROOT"]
        app_module.Config.resolve.__globals__["ROOT"] = self.root
        self.cfg = app_module.Config.load(self.config_path)
        self.qd = FakeQdrant()
        self.app = app_module.App(self.cfg, self.root, test_qd=self.qd,
                                  test_emb=object())
        app_module.APP = self.app
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app_module.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        app_module.APP = None
        app_module.Config.resolve.__globals__["ROOT"] = self.original_root
        self.tmp.cleanup()

    def post(self, route: str, body: dict, token: str = "admin") -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            conn.request("POST", route, json.dumps(body), headers={
                "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def configured(self) -> list[dict]:
        return json.loads(self.config_path.read_text(encoding="utf-8"))["projects"]

    def test_delete_cleans_project_without_affecting_other(self) -> None:
        pr = self.cfg.projects["scratch::main"]
        pr.mirror_dir.mkdir()
        (pr.mirror_dir / "file.py").write_text("pass", encoding="utf-8")
        self.app.state.write(pr, {"ready_generation": None, "pending": {
            "generation": "g1", "status": "receiving",
            "stage": str(self.app.staging / "scratch__main__g1")}})
        stage = self.app.staging / "scratch__main__g1"
        stage.mkdir()
        (stage / "file.py").write_text("pass", encoding="utf-8")
        self.app.structural.publish("scratch|main", "main", "g1",
                                    {"file.py": "pass"}, seq=1, meta={})
        state_path = self.app.state.path(pr)

        status, result = self.post("/api/v1/admin/delete_project", {
            "project_id": "scratch", "worktree_id": "main"})

        self.assertEqual(status, 200, result)
        self.assertTrue(result["deleted"])
        self.assertEqual(result["collections_dropped"], ["scratch__main"])
        self.assertEqual(result["collections_failed"], [])
        self.assertTrue(result["mirror_removed"])
        self.assertTrue(result["state_removed"])
        self.assertTrue(result["staging_removed"])
        self.assertFalse(pr.mirror_dir.exists())
        self.assertFalse(state_path.exists())
        self.assertFalse(stage.exists())
        self.assertNotIn(pr.key, self.cfg.projects)
        self.assertEqual([p["project_id"] for p in self.configured()], ["other"])
        self.assertEqual(self.qd.dropped, ["scratch__main"])
        self.assertIsNone(self.app.structural.status("scratch|main", "main")["structural"])

    def test_unknown_returns_404_without_registering(self) -> None:
        known_status, known_result = self.post("/api/v1/admin/delete_project", {
            "project_id": "scratch", "worktree_id": "main"})
        self.assertEqual(known_status, 200, known_result)
        before = self.config_path.read_text(encoding="utf-8")
        status, result = self.post("/api/v1/admin/delete_project", {
            "project_id": "unknown", "worktree_id": "main"})
        self.assertEqual(status, 404, result)
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), before)
        self.assertNotIn("unknown::main", self.cfg.projects)
        self.assertFalse((self.root / "mirror" / "unknown-main").exists())
        self.assertEqual(self.qd.dropped, ["scratch__main"])

    def test_indexing_generation_returns_409_without_cleanup(self) -> None:
        pr = self.cfg.projects["scratch::main"]
        stage = self.app.staging / "scratch__main__g1"
        stage.mkdir()
        self.app.state.write(pr, {"pending": {"generation": "g1",
                                             "status": "indexing", "stage": str(stage)}})
        status, result = self.post("/api/v1/admin/delete_project", {
            "project_id": "scratch", "worktree_id": "main"})
        self.assertEqual(status, 409, result)
        self.assertEqual(len(self.configured()), 2)
        self.assertTrue(stage.exists())
        self.assertEqual(self.qd.dropped, [])

    def test_missing_ids_return_400(self) -> None:
        status, result = self.post("/api/v1/admin/delete_project", {
            "project_id": "scratch"})
        self.assertEqual(status, 400, result)
        self.assertEqual(len(self.configured()), 2)

    def test_first_sync_inventory_does_not_register_until_begin(self) -> None:
        before = self.config_path.read_text(encoding="utf-8")
        scope = {"project_id": "unknown", "worktree_id": "main"}
        status, result = self.post("/sync/inventory", scope)
        self.assertEqual(status, 200, result)
        self.assertEqual(result, {"generation": None, "files": {}, "file_count": 0})
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), before)
        self.assertNotIn("unknown::main", self.cfg.projects)
        self.assertFalse((self.root / "mirror" / "unknown-main").exists())

        status, result = self.post("/sync/begin", scope)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["status"], "receiving")
        self.assertIsNone(result["base_generation"])
        self.assertEqual(result["base_files"], {})
        self.assertIn("unknown::main", self.cfg.projects)
        self.assertIn("unknown", [p["project_id"] for p in self.configured()])

    def test_inventory_during_deletion_returns_409(self) -> None:
        pr = self.cfg.projects["scratch::main"]
        with self.cfg.deleting(pr):
            status, result = self.post("/sync/inventory", {
                "project_id": "scratch", "worktree_id": "main"})
        self.assertEqual(status, 409, result)
        self.assertEqual(len(self.configured()), 2)

    def test_query_token_cannot_delete(self) -> None:
        status, result = self.post("/api/v1/admin/delete_project", {
            "project_id": "scratch", "worktree_id": "main"}, token="query")
        self.assertEqual(status, 403, result)
        self.assertEqual(len(self.configured()), 2)
        self.assertEqual(self.qd.dropped, [])
        # The denial must be due to token scope, not a missing route.
        status, result = self.post("/api/v1/admin/delete_project", {
            "project_id": "scratch", "worktree_id": "main"})
        self.assertEqual(status, 200, result)

    def test_mirror_outside_root_is_not_removed(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("safe", encoding="utf-8")
        self.cfg.projects["scratch::main"].mirror_dir = outside
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        raw["projects"][0]["mirror_dir"] = str(outside)
        self.config_path.write_text(json.dumps(raw), encoding="utf-8")

        status, result = self.post("/api/v1/admin/delete_project", {
            "project_id": "scratch", "worktree_id": "main"})
        self.assertEqual(status, 200, result)
        self.assertFalse(result["mirror_removed"])
        self.assertEqual((outside / "keep.txt").read_text(encoding="utf-8"), "safe")

    def test_active_embedding_job_returns_409(self) -> None:
        pr = self.cfg.projects["scratch::main"]
        self.app.state.write(pr, {"pending": None,
                                  "embedding": {"status": "queued"}})
        status, result = self.post("/api/v1/admin/delete_project", {
            "project_id": "scratch", "worktree_id": "main"})
        self.assertEqual(status, 409, result)
        self.assertEqual(len(self.configured()), 2)
        self.assertEqual(self.qd.dropped, [])

    def test_orphan_staging_directory_is_removed(self) -> None:
        stage = self.app.staging / "scratch__main__abandoned"
        stage.mkdir()
        status, result = self.post("/api/v1/admin/delete_project", {
            "project_id": "scratch", "worktree_id": "main"})
        self.assertEqual(status, 200, result)
        self.assertTrue(result["staging_removed"])
        self.assertFalse(stage.exists())

    def test_symlinked_staging_does_not_delete_target(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("safe", encoding="utf-8")
        link = self.app.staging / "scratch__main__malicious"
        link.symlink_to(outside, target_is_directory=True)
        status, result = self.post("/api/v1/admin/delete_project", {
            "project_id": "scratch", "worktree_id": "main"})
        self.assertEqual(status, 200, result)
        self.assertFalse(link.exists())
        self.assertEqual((outside / "keep.txt").read_text(encoding="utf-8"), "safe")

    def test_shared_collection_is_not_dropped(self) -> None:
        self.cfg.projects["other::main"].collection = "scratch__main"
        status, result = self.post("/api/v1/admin/delete_project", {
            "project_id": "scratch", "worktree_id": "main"})
        self.assertEqual(status, 200, result)
        self.assertNotIn("scratch__main", self.qd.dropped)
        self.assertTrue(result["collections_failed"])

    def test_failed_collection_drop_keeps_registration_for_retry(self) -> None:
        original_drop = self.qd.drop_collection

        def fail_drop(name: str) -> None:
            raise RuntimeError("qdrant offline")

        self.qd.drop_collection = fail_drop
        status, result = self.post("/api/v1/admin/delete_project", {
            "project_id": "scratch", "worktree_id": "main"})
        self.assertEqual(status, 500, result)
        self.assertIn("project cleanup incomplete", result["error"])
        self.assertIn("qdrant offline", result["error"])
        self.assertIn("collections_dropped=[]", result["error"])
        self.assertIn("structural_removed=True", result["error"])
        self.assertIn("registration_removed=False", result["error"])
        self.assertIn("scratch__main", self.qd.collections)
        self.assertIn("scratch::main", self.cfg.projects)
        self.assertIn("scratch", [p["project_id"] for p in self.configured()])

        self.qd.drop_collection = original_drop
        status, result = self.post("/api/v1/admin/delete_project", {
            "project_id": "scratch", "worktree_id": "main"})
        self.assertEqual(status, 200, result)
        self.assertTrue(result["deleted"])
        self.assertEqual(result["collections_dropped"], ["scratch__main"])
        self.assertNotIn("scratch__main", self.qd.collections)
        self.assertNotIn("scratch::main", self.cfg.projects)
        self.assertEqual([p["project_id"] for p in self.configured()], ["other"])

    def test_unknown_read_only_tool_does_not_register(self) -> None:
        before = self.config_path.read_text(encoding="utf-8")
        status, result = self.post("/mcp", {"jsonrpc": "2.0", "id": 1,
            "method": "tools/call", "params": {"name": "index_status",
            "arguments": {"project_id": "unknown", "worktree_id": "main"}}}, token="query")
        self.assertEqual(status, 200, result)
        self.assertTrue(result["result"]["isError"])
        self.assertIn("not indexed", result["result"]["content"][0]["text"])
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), before)
        self.assertNotIn("unknown::main", self.cfg.projects)
        self.assertFalse((self.root / "mirror" / "unknown-main").exists())

    def test_unknown_search_does_not_register(self) -> None:
        before = self.config_path.read_text(encoding="utf-8")
        status, result = self.post("/api/v1/search", {
            "project_id": "unknown", "worktree_id": "main", "query": "needle"},
            token="query")
        self.assertEqual(status, 404, result)
        self.assertIn("not indexed", result["error"])
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), before)
        self.assertNotIn("unknown::main", self.cfg.projects)


if __name__ == "__main__":
    unittest.main()
