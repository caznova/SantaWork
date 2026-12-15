"""Exercise the dashboard UI switch through the real HTTP handler."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
_tmp_home = tempfile.TemporaryDirectory()
with patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location("dashboard_ui_switch_under_test", ROOT / "dashboard/server.py")
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)


class DashboardUISwitchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = srv._ThreadedServer(("127.0.0.1", 0), srv.SantaDashboardHandler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def request(self, path: str, ui: str | None = None) -> tuple[int, dict, bytes]:
        with patch.dict(os.environ, {"SANTA_DASHBOARD_UI": ui or "v2"}):
            conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
            try:
                conn.request("GET", path)
                response = conn.getresponse()
                return response.status, dict(response.getheaders()), response.read()
            finally:
                conn.close()

    def test_v2_root_and_versioned_nested_assets(self) -> None:
        code, headers, body = self.request("/")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        html = body.decode()
        self.assertIn('<span class="brand-name">SantaWork</span>', html)
        self.assertIn('id="bottom-nav"', html)
        self.assertNotIn('brand-sub', html)
        self.assertNotIn('>v3<', html)
        mtime = int((srv.V2_STATIC_DIR / "tabs/overview.js").stat().st_mtime)
        self.assertIn(f'src="tabs/overview.js?v={mtime}"', html)
        self.assertIn('href="tabs/overview.css?v=', html)
        self.assertEqual(self.request("/index.html")[2].decode(), html)
        self.assertEqual(self.request("/tabs/overview.js")[0], 200)
        self.assertEqual(self.request("/tabs/overview.css")[0], 200)
        self.assertEqual(self.request("/app.js")[2], (srv.V2_STATIC_DIR / "app.js").read_bytes())

    def test_legacy_routes_return_404(self) -> None:
        for path in ("/legacy", "/legacy/", "/legacy/index.html", "/chat.html",
                     "/legacy/chat.html", "/chat.js", "/v2/"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)

    def test_static_traversal_cannot_read_outside_either_root(self) -> None:
        for path in ("/../server.py", "/%2e%2e/server.py", "/legacy/%2e%2e/server.py",
                     "/v2/%2e%2e/server.py", "/%2e%2e%2fserver.py"):
            with self.subTest(path=path):
                self.assertIn(self.request(path)[0], (403, 404))
        self.assertEqual(self.request("/v2api/not-agent-log")[0], 404)

    def test_agent_log_uses_temporary_home_and_validates_id(self) -> None:
        project = Path(_tmp_home.name) / ".claude/projects/test-project"
        project.mkdir(parents=True, exist_ok=True)
        transcript = project / "session-123.jsonl"
        transcript.write_text(json.dumps({
            "type": "assistant", "timestamp": "2026-10-17T00:00:01Z",
            "message": {"content": [{"type": "thinking", "thinking": "fixture thought"}]},
        }) + "\n", encoding="utf-8")
        with patch.object(Path, "home", return_value=Path(_tmp_home.name)):
            code, _, body = self.request("/v2api/agent_log?session_id=../x")
            self.assertEqual(code, 400)
            self.assertEqual(json.loads(body)["status"], "error")
            code, headers, body = self.request("/v2api/agent_log?session_id=session-123")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        data = json.loads(body)
        self.assertTrue(data["available"])
        self.assertEqual(data["entries"][0]["text"], "fixture thought")

    def test_santa_dashboard_ui_env_still_serves_v2(self) -> None:
        code, headers, body = self.request("/", "legacy")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        html = body.decode()
        self.assertIn('<span class="brand-name">SantaWork</span>', html)
        self.assertIn('id="bottom-nav"', html)
        self.assertNotIn('brand-sub', html)
        self.assertNotIn('>v3<', html)
        self.assertIn('src="tabs/overview.js?v=', html)


if __name__ == "__main__":
    unittest.main()
