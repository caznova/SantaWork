"""Knowledge Gate tab (dashboard/svc_knowledge.py) against a fake worker-memory gateway.

Exercises the real handlers through server.py's svc_dispatch router: upstream paths and auth header, the
overview aggregation (queue + report + rules, partial when one upstream fails), review proxying and
input validation.
"""
from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_tmp_home = tempfile.TemporaryDirectory()
_prev_home = os.environ.get("HOME")
os.environ["HOME"] = _tmp_home.name
try:
    SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
    spec = importlib.util.spec_from_file_location("dashboard_server_svc_knowledge", SERVER)
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)
finally:
    if _prev_home is not None:
        os.environ["HOME"] = _prev_home
kn = srv.svc_knowledge

TOKEN = "test-token-not-real"
QUEUE = [{"proposal_id": "kp_0123456789abcdef", "op": "new", "target": "memory", "kind": "fact", "actor": "swarm",
          "text": "tests need REDIS_URL", "why": "R020", "tags": ["task_bound"], "corroborations": 1}]
REPORT = {"total": 3, "by_action": {"auto_reject": 1, "auto_approve": 1, "queue_for_boss": 1},
          "by_rule": {"R018-skill-generator-junk": 1}, "by_state": {"decided": 3}, "tags": {"generator_fingerprint": 1},
          "recent": []}
RULES = {"version": 4, "sha256": "ab" * 32, "created_at": 1, "source": "default_rules.yaml", "file_error": None, "yaml": "schema: x"}


class FakeGateway(BaseHTTPRequestHandler):
    calls: list = []
    fail: set = set()

    def log_message(self, *a):
        pass

    def _send(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, method):
        u = urllib.parse.urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}") if n else None
        FakeGateway.calls.append((method, self.path, self.headers.get("Authorization"), body))
        if u.path in FakeGateway.fail:
            return self._send(503, {"detail": "down"})
        if u.path == "/v1/knowledge/queue":
            return self._send(200, {"items": QUEUE, "count": 1})
        if u.path == "/v1/knowledge/shadow-report":
            return self._send(200, REPORT)
        if u.path == "/v1/knowledge/rules":
            return self._send(200, RULES)
        if u.path == "/v1/knowledge/review":
            return self._send(200, {"proposal_id": body["proposal_id"], "verdict": body["verdict"], "status": "approved",
                                    "mem_id": "mem_x"})
        return self._send(404, {"detail": "nope"})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


class SvcKnowledgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeGateway)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self) -> None:
        self.home = tempfile.TemporaryDirectory()
        self.old_home = os.environ.get("HOME")
        os.environ["HOME"] = self.home.name
        (Path(self.home.name) / ".santaclaude").mkdir()
        (Path(self.home.name) / ".santaclaude" / "worker-memory.token").write_text(TOKEN + "\n")
        self.old_url = kn.WORKER_MEMORY_URL
        kn.WORKER_MEMORY_URL = self.url
        with kn._cache_lock:
            kn._cache.clear()
        FakeGateway.calls = []
        FakeGateway.fail = set()

    def tearDown(self) -> None:
        kn.WORKER_MEMORY_URL = self.old_url
        os.environ["HOME"] = self.old_home
        self.home.cleanup()

    def test_overview_combines_queue_report_and_rules_with_the_admin_token(self):
        status, out = srv.svc_dispatch("GET", "/api/svc/knowledge/overview", {"days": ["7"]})
        self.assertEqual(status, 200)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["queue"][0]["proposal_id"], "kp_0123456789abcdef")
        self.assertEqual(out["report"]["by_rule"], {"R018-skill-generator-junk": 1})
        self.assertEqual(out["rules"]["version"], 4)
        paths = sorted(c[1] for c in FakeGateway.calls)
        self.assertEqual(paths, ["/v1/knowledge/queue?limit=100", "/v1/knowledge/rules", "/v1/knowledge/shadow-report?days=7.0"])
        self.assertTrue(all(c[2] == f"Bearer {TOKEN}" for c in FakeGateway.calls))

    def test_one_upstream_down_gives_a_partial_overview_not_a_failure(self):
        FakeGateway.fail = {"/v1/knowledge/rules"}
        status, out = srv.svc_dispatch("GET", "/api/svc/knowledge/overview", {"refresh": ["1"]})
        self.assertEqual((status, out["status"]), (200, "partial"))
        self.assertIn("rules", out["errors"])
        self.assertEqual(len(out["queue"]), 1)

    def test_review_is_proxied_and_validated(self):
        status, out = srv.svc_dispatch("POST", "/api/svc/knowledge/review",
                                       {"proposal_id": "kp_0123456789abcdef", "verdict": "approve", "note": "ok"})
        self.assertEqual((status, out["status"], out["outcome"], out["mem_id"]), (200, "ok", "approved", "mem_x"))
        self.assertEqual(FakeGateway.calls[-1][3], {"proposal_id": "kp_0123456789abcdef", "verdict": "approve", "note": "ok"})
        for bad in ({"proposal_id": "../x", "verdict": "approve"}, {"proposal_id": "kp_0123456789abcdef", "verdict": "drop"}):
            status, _ = srv.svc_dispatch("POST", "/api/svc/knowledge/review", bad)
            self.assertEqual(status, 400)

    def test_missing_token_is_a_clear_503(self):
        (Path(self.home.name) / ".santaclaude" / "worker-memory.token").unlink()
        status, out = srv.svc_dispatch("GET", "/api/svc/knowledge/overview", {"refresh": ["1"]})
        self.assertEqual(status, 200)
        self.assertEqual(out["status"], "partial")
        self.assertTrue(all("token missing" in v for v in out["errors"].values()))


if __name__ == "__main__":
    unittest.main()
