"""Regression coverage for the built-in Code Index watcher provisioner (scripts/ensure-project-watcher.py)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ensure-project-watcher.py"
spec = importlib.util.spec_from_file_location("ensure_project_watcher", SCRIPT)
epw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(epw)


def git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class _RecordingServer(BaseHTTPRequestHandler):
    requests: list[tuple[str, str, dict]] = []
    status_code: int = 200
    auth: str | None = None

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).auth = self.headers.get("Authorization")
        type(self).requests.append((self.command, self.path, body))
        payload = json.dumps({"ok": True, "queued": True, "folder": body}).encode("utf-8")
        self.send_response(type(self).status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class BuiltinWatcherProvisionerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = {"PATH": os.environ.get("PATH", os.defpath)}
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        _RecordingServer.requests = []
        _RecordingServer.status_code = 200
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingServer)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_resolves_saved_connection_and_default_port(self) -> None:
        state = self.base / ".santawork"
        state.mkdir()
        with mock.patch.dict(os.environ, {**self.env, "HOME": str(self.base)}, clear=True):
            self.assertEqual(epw.connection()["serverUrl"], "http://127.0.0.1:19898")
            (state / "mod-config.json").write_text(json.dumps({"server_url": f"http://127.0.0.1:{self.port}"}))
            self.assertEqual(epw.connection()["serverUrl"], f"http://127.0.0.1:{self.port}")

    def make_repo(self, name: str) -> Path:
        repo = self.base / name
        repo.mkdir(parents=True)
        git("init", "-q", cwd=repo)
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init", cwd=repo)
        return repo

    def test_linked_worktree_and_temp_paths_are_skipped(self) -> None:
        repo = self.make_repo("proj")
        wt = self.base / "linked"
        git("worktree", "add", "-q", str(wt), cwd=repo)

        with mock.patch.object(epw, "is_temp_path", return_value=False):
            res_wt = epw.ensure_watcher(str(wt))
        self.assertTrue(res_wt.get("skipped"), res_wt)
        self.assertEqual(_RecordingServer.requests, [])

        # Temp paths are skipped before posting
        res_tmp = epw.ensure_watcher(str(repo))
        self.assertTrue(res_tmp.get("skipped"), res_tmp)
        self.assertEqual(_RecordingServer.requests, [])

    def test_registers_primary_checkout_and_normalizes_project_name(self) -> None:
        repo = self.make_repo("Hermex")
        subdir = repo / "src" / "nested"
        subdir.mkdir(parents=True)

        with mock.patch.object(epw, "is_temp_path", return_value=False), \
                mock.patch.dict(os.environ, {**self.env, "SANTAWORK_PORT": str(self.port), "SANTAWORK_AUTH_TOKEN": "test-token"}, clear=True):
            res = epw.ensure_watcher(str(subdir))

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["project_id"], "hermex")
        self.assertEqual(res["path"], str(repo.resolve()))
        self.assertEqual(len(_RecordingServer.requests), 1)
        self.assertEqual(_RecordingServer.auth, "Bearer test-token")
        method, path, body = _RecordingServer.requests[0]
        self.assertEqual((method, path), ("POST", "/api/central/code-index/api/v1/watchers/add"))
        self.assertEqual(body, {"path": str(repo.resolve()), "project_id": "hermex"})

    def test_explicit_id_and_ephemeral_task_skip_and_offline_graceful(self) -> None:
        repo = self.make_repo("MyRepo")
        with mock.patch.object(epw, "is_temp_path", return_value=False), \
                mock.patch.dict(os.environ, {**self.env, "SANTAWORK_PORT": str(self.port)}, clear=True):
            skipped = epw.ensure_watcher(str(repo), project_id="task_123")
            self.assertTrue(skipped.get("skipped"))
            ok = epw.ensure_watcher(str(repo), project_id="custom-id")
            self.assertTrue(ok["ok"])
            self.assertEqual(ok["project_id"], "custom-id")

        with mock.patch.object(epw, "is_temp_path", return_value=False), \
                mock.patch.dict(os.environ, {**self.env, "SANTAWORK_SERVER_URL": "http://127.0.0.1:9"}, clear=True):
            offline = epw.ensure_watcher(str(repo))
            self.assertFalse(offline["ok"])
            self.assertIn("error", offline)


if __name__ == "__main__":
    unittest.main()
