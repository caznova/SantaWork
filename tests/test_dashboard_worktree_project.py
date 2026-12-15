"""Regression: the dashboard must label swarm task worktrees as their MAIN repo.

Old behaviour (dashboard/server.py): a worker session inside
/Users/alice/projects/SantaClaude/.worktrees/task_<id> got project_name "task_<id>"
(git rev-parse --show-toplevel of a linked worktree is the worktree itself). The
Mission Control status strip then polled /api/project_status?project=task_<id> every
60s, and _code_index_status POSTed index_status for it — which the code-index server
auto-registers into its tracked server.json (this is how task_fix-marker-robust got in,
observed on remote host 2026-10-16 22:36:48). Now _git_root resolves the git COMMON dir (the
main checkout), and _code_index_status refuses to probe task_* ids at all.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

# server.py creates ~/.santaclaude/events.db at import; point HOME at a throwaway dir first.
# HOME is restored right after import: leaving it hijacked pollutes every later module
# in the same pytest process (this bit test_dashboard_profiler in the full run).
_tmp_home = tempfile.TemporaryDirectory()
_prev_home = os.environ.get("HOME")
os.environ["HOME"] = _tmp_home.name

SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
spec = importlib.util.spec_from_file_location("dashboard_server_wt", SERVER)
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

if _prev_home is not None:
    os.environ["HOME"] = _prev_home


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


class WorktreeProjectNameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.main = Path(cls.tmp.name) / "mainrepo"
        cls.main.mkdir()
        git(cls.main, "init", "-q")
        (cls.main / "f.txt").write_text("x\n")
        git(cls.main, "add", ".")
        git(cls.main, "commit", "-qm", "init")
        git(cls.main, "worktree", "add", "-q", str(Path(cls.tmp.name) / "wt" / "task_fix-marker-robust"), "HEAD")
        cls.wt = Path(cls.tmp.name) / "wt" / "task_fix-marker-robust"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_linked_worktree_resolves_to_main_checkout(self) -> None:
        # git prints the /private symlink-resolved prefix on macOS; compare realpaths.
        self.assertEqual(os.path.realpath(srv._git_root(str(self.wt))), os.path.realpath(self.main))

    def test_main_checkout_resolves_to_itself(self) -> None:
        self.assertEqual(os.path.realpath(srv._git_root(str(self.main))), os.path.realpath(self.main))

    def test_project_name_of_worktree_is_main_repo_name(self) -> None:
        srv._root_cache.clear()
        self.assertEqual(srv.project_name(str(self.wt), "task_fix-marker-robust"), "mainrepo")

    def test_non_repo_still_falls_back(self) -> None:
        self.assertIsNone(srv._git_root(str(self.tmp.name)))


class CodeIndexProbeRefusalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[dict] = []
        self._orig = srv._svc_json

    def tearDown(self) -> None:
        srv._svc_json = self._orig

    def _spy(self, result: dict):
        def fake(url, body=None, token="", timeout=4.0):
            self.calls.append({"url": url, "body": body})
            return result
        return fake

    def test_task_id_is_never_probed(self) -> None:
        srv._svc_json = self._spy({})
        d = srv._code_index_status("task_fix-marker-robust")
        self.assertEqual(self.calls, [])                      # no RPC at all
        self.assertTrue(d["ok"])
        self.assertIs(d["indexed"], False)

    def test_normal_project_still_probes_the_index(self) -> None:
        srv._svc_json = self._spy({"result": {"content": [
            {"type": "text", "text": '{"project_id": "realproj", "ready_generation": null, "state": "empty"}'}]}})
        d = srv._code_index_status("realproj")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("/mcp", self.calls[0]["url"])
        self.assertEqual(self.calls[0]["body"]["params"]["arguments"]["project_id"], "realproj")
        self.assertEqual(self.calls[0]["body"]["params"]["name"], "index_status")
        self.assertTrue(d["ok"])


if __name__ == "__main__":
    unittest.main()
