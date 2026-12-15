"""Regression/contract tests for the dashboard v2 proxy server (dashboard/v2/serve_v2.py).

v2 must serve its own static shell and relay every /api/* call to the old dashboard
verbatim — same status, same headers that matter, binary-safe body — while turning
"upstream unreachable" into 502 and never masking the upstream's own 4xx/5xx.

These tests exercise the REAL serve_v2 module (loaded by file path) against a real
fake-upstream http.server; no proxy logic is copied into the test.
"""
from __future__ import annotations

import http.client
import http.server
import importlib.util
import json
import socket
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVE_V2 = ROOT / "dashboard" / "v2" / "serve_v2.py"
spec = importlib.util.spec_from_file_location("serve_v2_under_test", SERVE_V2)
v2 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v2)

# Every byte value, so a text-decoding proxy anywhere in the chain fails this test.
BINARY = bytes(range(256)) * 4


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class FakeUpstream(http.server.BaseHTTPRequestHandler):
    """Stands in for the old dashboard: canned /api answers + full request log."""
    protocol_version = "HTTP/1.1"
    requests: list[dict] = []

    def _json(self, code: int, obj: dict, extra: dict | None = None) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _record(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        FakeUpstream.requests.append({
            "method": self.command, "path": self.path,
            "content_type": self.headers.get("Content-Type"),
            "content_length": self.headers.get("Content-Length"),
            "origin": self.headers.get("Origin"), "body": body,
        })
        return body

    def do_GET(self):
        self._record()
        if self.path.startswith("/api/status"):
            self._json(200, {"status": "ok", "path": self.path})
        elif self.path == "/api/blob":
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(BINARY)))
            self.send_header("Content-Disposition", 'attachment; filename="render.png"')
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(BINARY)
        elif self.path == "/api/boom":
            self._json(500, {"status": "error", "message": "upstream exploded"})
        else:
            self._json(404, {"status": "error", "message": "no such route"})

    def _echo(self):
        body = self._record()
        self._json(200, {"method": self.command, "path": self.path,
                         "content_type": self.headers.get("Content-Type"),
                         "body": body.decode("utf-8", "replace")})

    do_POST = _echo
    do_PUT = _echo
    do_PATCH = _echo
    do_DELETE = _echo

    def log_message(self, format, *args):  # noqa: A002
        return


class ProxyContractTests(unittest.TestCase):
    """serve_v2 ↔ fake upstream, both on ephemeral ports."""

    @classmethod
    def setUpClass(cls):
        cls.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
        cls.upstream_port = cls.upstream.server_address[1]
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()
        FakeUpstream.requests = []
        cls.srv = v2.make_server("127.0.0.1", 0, f"http://127.0.0.1:{cls.upstream_port}")
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.upstream.shutdown()
        cls.upstream.server_close()

    def req(self, method="GET", path="/", body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            r = conn.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        finally:
            conn.close()

    # ── proxy pass-through ───────────────────────────────────────────────────

    def test_get_json_passthrough_with_query_string(self):
        status, headers, body = self.req(path="/api/status?limit=5&q=a+b")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["content-type"])
        data = json.loads(body)
        self.assertEqual(data["path"], "/api/status?limit=5&q=a+b")  # path + query intact

    def test_post_body_and_content_type_passthrough(self):
        payload = '{"session_id":"abc","n":1}'
        status, _, body = self.req(method="POST", path="/api/events",
                                   body=payload.encode(),
                                   headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        echo = json.loads(body)
        self.assertEqual(echo["path"], "/api/events")
        self.assertEqual(echo["body"], payload)
        self.assertEqual(echo["content_type"], "application/json")
        rec = FakeUpstream.requests[-1]
        self.assertEqual(rec["method"], "POST")
        self.assertEqual(rec["content_length"], str(len(payload)))  # length preserved, not 0

    def test_delete_method_passthrough(self):
        status, _, body = self.req(method="DELETE", path="/api/svc/memory/forget?id=7")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["method"], "DELETE")

    def test_upstream_404_passthrough_not_502(self):
        status, headers, body = self.req(path="/api/nope")
        self.assertEqual(status, 404)
        self.assertEqual(headers["content-type"], "application/json")
        self.assertIn("no such route", body.decode())

    def test_upstream_500_passthrough_not_502(self):
        status, _, body = self.req(path="/api/boom")
        self.assertEqual(status, 500)
        self.assertIn("upstream exploded", body.decode())

    def test_binary_body_and_disposition_passthrough(self):
        status, headers, body = self.req(path="/api/blob")
        self.assertEqual(status, 200)
        self.assertEqual(body, BINARY)  # byte-exact: no text decoding on the way through
        self.assertEqual(headers["content-type"], "image/png")
        self.assertEqual(headers["content-disposition"], 'attachment; filename="render.png"')
        self.assertEqual(headers["x-content-type-options"], "nosniff")

    def test_proxy_rewrites_origin_to_upstream(self):
        # The v1 same-origin check compares Origin's host:port with its own Host;
        # the proxy must present the upstream origin, not the v2 port.
        status, _, _ = self.req(method="POST", path="/api/events", body=b"{}",
                                headers={"Content-Type": "application/json",
                                         "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 200)
        self.assertEqual(FakeUpstream.requests[-1]["origin"], f"http://127.0.0.1:{self.upstream_port}")

    def test_upstream_down_answers_502_json(self):
        dead = _free_port()
        srv = v2.make_server("127.0.0.1", 0, f"http://127.0.0.1:{dead}")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=15)
            conn.request("GET", "/api/status")
            r = conn.getresponse()
            body = r.read()
            conn.close()
            self.assertEqual(r.status, 502)
            data = json.loads(body)
            self.assertEqual(data["status"], "error")
            self.assertEqual(data["message"], f"upstream dashboard unreachable at http://127.0.0.1:{dead}")
        finally:
            srv.shutdown()
            srv.server_close()

    # ── static shell ─────────────────────────────────────────────────────────

    def test_index_served_at_root(self):
        status, headers, body = self.req(path="/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        self.assertEqual(headers["cache-control"], "no-cache")
        html = body.decode()
        self.assertIn("app.js", html)
        self.assertIn("SantaWork", html)

    def test_nested_static_file_served(self):
        status, headers, body = self.req(path="/tabs/overview.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers["content-type"])
        self.assertIn("V2.register", body.decode())

    def test_path_traversal_blocked_403(self):
        for path in ("/../server.py", "/%2e%2e/server.py", "/tabs/../../dashboard/server.py",
                     "/..%2f..%2fserver.py"):
            status, _, body = self.req(path=path)
            self.assertEqual(status, 403, path)
            self.assertNotIn(b"ThreadingMixIn", body)  # dashboard/server.py must not leak

    def test_missing_static_file_404(self):
        status, _, _ = self.req(path="/tabs/nope.js")
        self.assertEqual(status, 404)

    def test_non_api_post_404(self):
        status, _, _ = self.req(method="POST", path="/", body=b"{}")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
