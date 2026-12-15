"""Regression coverage for the automatic code-index watcher provisioner."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ensure-project-watcher.py"
spec = importlib.util.spec_from_file_location("ensure_project_watcher", SCRIPT)
epw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(epw)


def git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class ProvisioningHarness(unittest.TestCase):
    """Run git for real while recording every external provisioner command."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.calls: list[list[str]] = []
        self.launchctl_calls: list[list[str]] = []
        self.real_run = subprocess.run
        self.patches = [
            mock.patch.object(epw.Path, "home", return_value=self.home),
            mock.patch.object(epw, "is_temp_path", return_value=False),
            mock.patch.object(epw, "CODE_INDEX_URL", "http://127.0.0.1:9"),
        ]
        for patch in self.patches:
            patch.start()

        def fake_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "git":
                return self.real_run(cmd, *args, **kwargs)
            self.calls.append(cmd)
            if cmd and cmd[0] == "launchctl":
                self.launchctl_calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, '{"generation": "fake"}', "")

        self.subprocess_patch = mock.patch.object(epw.subprocess, "run", side_effect=fake_run)
        self.subprocess_patch.start()

    def tearDown(self) -> None:
        self.subprocess_patch.stop()
        for patch in reversed(self.patches):
            patch.stop()
        self.tmp.cleanup()

    def make_repo(self, name: str) -> Path:
        repo = self.base / name
        repo.mkdir()
        git("init", "-q", cwd=repo)
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "i", cwd=repo)
        return repo

    def create_sender_runtime(self) -> tuple[Path, Path, Path]:
        python_bin, baseline, unity, _ = epw.sender_paths(self.home)
        for path in (python_bin, baseline, unity):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")
        return python_bin, baseline, unity

    def write_host_identity(self, source_instance: str = "remote", worktree_id: str = "remote-main") -> None:
        host_file = epw.santa_paths(self.home)[4]
        host_file.parent.mkdir(parents=True, exist_ok=True)
        host_file.write_text(json.dumps({"source_instance": source_instance, "worktree_id": worktree_id}), encoding="utf-8")


class EphemeralRootTests(ProvisioningHarness):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.make_repo("proj")
        self.worktree = self.repo / ".worktrees" / "task_a"
        git("worktree", "add", "-q", str(self.worktree), cwd=self.repo)

    def test_linked_worktree_is_skipped(self) -> None:
        res = epw.ensure_watcher(str(self.worktree))
        self.assertTrue(res.get("skipped"), res)
        self.assertEqual(self.launchctl_calls, [])


class HostIdentityTests(ProvisioningHarness):
    def test_unknown_home_without_host_file_refuses_before_writing(self) -> None:
        repo = self.make_repo("proj")

        res = epw.ensure_watcher(str(repo))

        self.assertEqual(res["reason"], "unknown host identity, write ~/.santaclaude/code-index/host.json")
        self.assertFalse(epw.santa_paths(self.home)[1].exists())
        self.assertFalse(epw.santa_paths(self.home)[3].exists())
        self.assertEqual(self.calls, [])

    def test_host_file_sets_identity_and_sender_paths_under_home(self) -> None:
        repo = self.make_repo("proj")
        python_bin, baseline, _ = self.create_sender_runtime()
        self.write_host_identity()

        res = epw.ensure_watcher(str(repo))

        self.assertTrue(res["ok"], res)
        config = json.loads(Path(res["config_path"]).read_text(encoding="utf-8"))
        self.assertEqual(config["source_instance"], "remote")
        self.assertEqual(config["worktree_id"], "remote-main")
        self.assertEqual(config["admin_token_file"], str(self.home / ".code-index" / "admin.token"))
        plist = Path(res["plist_path"]).read_text(encoding="utf-8")
        self.assertIn(str(python_bin), plist)
        self.assertIn(str(baseline), plist)
        self.assertIn(str(self.home / "work" / "code-index-vm"), plist)
        self.assertTrue(any(call[:3] == [str(python_bin), str(baseline), "sync"] for call in self.calls))

    def test_runtime_missing_skips_without_writing_a_plist(self) -> None:
        repo = self.make_repo("proj")
        self.write_host_identity()

        res = epw.ensure_watcher(str(repo))

        self.assertEqual(res["reason"], "sender runtime missing")
        self.assertFalse((epw.santa_paths(self.home)[1] / "proj.json").exists())
        self.assertFalse((epw.santa_paths(self.home)[3] / "io.santaclaude.codeindex.watcher.proj.plist").exists())
        self.assertEqual(self.calls, [])

    def test_mac_defaults_without_host_file_are_unchanged(self) -> None:
        repo = self.make_repo("proj")
        python_bin, baseline, _ = self.create_sender_runtime()
        with mock.patch.object(epw, "MAC_HOME", self.home):
            res = epw.ensure_watcher(str(repo))

        self.assertTrue(res["ok"], res)
        config = json.loads(Path(res["config_path"]).read_text(encoding="utf-8"))
        self.assertEqual(config["source_instance"], "operator-mac")
        self.assertEqual(config["worktree_id"], "main")
        self.assertEqual(config["admin_token_file"], str(self.home / ".code-index" / "admin.token"))
        plist = Path(res["plist_path"]).read_text(encoding="utf-8")
        self.assertIn(str(python_bin), plist)
        self.assertIn(str(baseline), plist)

    def test_explicit_identity_flags_override_host_file(self) -> None:
        repo = self.make_repo("proj")
        self.create_sender_runtime()
        self.write_host_identity()

        res = epw.ensure_watcher(str(repo), worktree_id="manual", source_instance="manual-host")

        config = json.loads(Path(res["config_path"]).read_text(encoding="utf-8"))
        self.assertEqual(config["source_instance"], "manual-host")
        self.assertEqual(config["worktree_id"], "manual")


class UnitySenderSelectionTests(ProvisioningHarness):
    def test_unity_repo_uses_unity_sender(self) -> None:
        repo = self.make_repo("unityrepo")
        (repo / "ProjectSettings").mkdir()
        (repo / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 6000.2.1f1\n", encoding="utf-8")
        python_bin, _, unity = self.create_sender_runtime()
        self.write_host_identity()

        res = epw.ensure_watcher(str(repo))

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["sync_script"], str(unity))
        self.assertTrue(any(call[:3] == [str(python_bin), str(unity), "sync"] for call in self.calls))


if __name__ == "__main__":
    unittest.main()
