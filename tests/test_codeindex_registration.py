"""Regression: swarm task worktrees must never be auto-registered as code-index projects.

Old behaviour (real path: services/code-index/app/indexer.py Config.resolve): ANY /mcp or
/sync call carrying an unseen project_id appended it to the tracked
services/code-index/etc/server.json and created a mirror dir. A dashboard status strip
polling a worker session's cwd (.worktrees/task_<id>) therefore wrote a throwaway
"task_<id>" project into a tracked config, grew a qdrant collection nobody uses, and
blocked a deploy. Now registration refuses task_* ids; normal repos still register.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "services" / "code-index" / "app" / "indexer.py"
spec = importlib.util.spec_from_file_location("codeindex_indexer_reg", APP)
indexer = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = indexer  # dataclasses resolves field types via sys.modules
spec.loader.exec_module(indexer)
Fail = indexer.Fail


def load_config(root: Path) -> "indexer.Config":
    return indexer.Config.load(root / "etc" / "server.json")


class TaskWorktreeRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "etc").mkdir()
        (self.root / "mirror").mkdir()
        secrets = self.root / "etc" / "secrets.json"
        secrets.write_text(json.dumps({"query_token": "q", "admin_token": "a", "qdrant_api_key": "k"}))
        self.cfg_path = self.root / "etc" / "server.json"
        self.cfg_path.write_text(json.dumps({
            "qdrant_url": "http://127.0.0.1:1",
            "ollama_url": "http://127.0.0.1:1",
            "secrets_file": str(secrets),
            "projects": [{"project_id": "realproj", "worktree_id": "main",
                          "collection": "realproj__main",
                          "mirror_dir": str(self.root / "mirror" / "realproj-main")}],
        }))
        # resolve() derives new mirrors from ROOT (services/code-index); aim it at
        # the fixture so a test never writes into the real checkout.
        self._orig_root = indexer.ROOT
        indexer.ROOT = self.root

    def tearDown(self) -> None:
        indexer.ROOT = self._orig_root
        self.tmp.cleanup()

    def on_disk(self) -> list[dict]:
        return json.loads(self.cfg_path.read_text())["projects"]

    def test_task_project_id_is_refused(self) -> None:
        cfg = load_config(self.root)
        with self.assertRaises(Fail) as ctx:
            cfg.resolve("task_fix-marker-robust", "main")
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual([p["project_id"] for p in self.on_disk()], ["realproj"])
        self.assertNotIn("task_fix-marker-robust::main", cfg.projects)

    def test_nothing_is_written_for_a_refused_id(self) -> None:
        cfg = load_config(self.root)
        before = self.cfg_path.read_text()
        with self.assertRaises(Fail):
            cfg.resolve("task_fix-marker-robust", "main")
        self.assertEqual(self.cfg_path.read_text(), before)
        self.assertFalse((self.root / "mirror" / "task_fix_marker_robust-main").exists())
        self.assertNotIn("task_fix-marker-robust::main", cfg.projects)

    def test_task_worktree_id_is_refused_too(self) -> None:
        cfg = load_config(self.root)
        before = self.cfg_path.read_text()
        with self.assertRaises(Fail):
            cfg.resolve("brandnew", "task_x")
        self.assertEqual(self.cfg_path.read_text(), before)
        self.assertFalse((self.root / "mirror" / "brandnew-task_x").exists())

    def test_task_prefix_is_case_insensitive(self) -> None:
        cfg = load_config(self.root)
        with self.assertRaises(Fail):
            cfg.resolve("TASK_x", "main")

    def test_normal_repo_still_auto_registers(self) -> None:
        cfg = load_config(self.root)
        pr = cfg.resolve("brandnew", "main")
        self.assertEqual(pr.collection, "brandnew__main")
        self.assertTrue((self.root / "mirror" / "brandnew-main").is_dir())
        on_disk = self.on_disk()
        self.assertEqual([p["project_id"] for p in on_disk], ["realproj", "brandnew"])
        self.assertEqual(on_disk[1]["collection"], "brandnew__main")

    def test_configured_project_still_resolves_without_rewrite(self) -> None:
        cfg = load_config(self.root)
        before = self.cfg_path.read_text()
        pr = cfg.resolve("realproj", "main")
        self.assertEqual(pr.collection, "realproj__main")
        self.assertEqual(self.cfg_path.read_text(), before)

    def test_preexisting_registration_survives_even_with_task_prefix(self) -> None:
        """The refusal is at AUTO-CREATE time only: a project an operator configured
        by hand keeps resolving (sync to it must not break after an upgrade)."""
        raw = json.loads(self.cfg_path.read_text())
        raw["projects"].append({"project_id": "task_legacy", "worktree_id": "main",
                                "collection": "task_legacy__main",
                                "mirror_dir": str(self.root / "mirror" / "task_legacy-main")})
        self.cfg_path.write_text(json.dumps(raw))
        cfg = load_config(self.root)
        pr = cfg.resolve("task_legacy", "main")
        self.assertEqual(pr.collection, "task_legacy__main")


if __name__ == "__main__":
    unittest.main()
