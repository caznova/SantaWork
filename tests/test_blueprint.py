import hashlib
import hmac
import json
import re
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from blueprint import server


STATIC = Path(server.__file__).with_name("static")
PASSWORD = "รหัสทดสอบ +&="
INDEX = "<h1>Blueprint test fixture: DAG swarm</h1>"
CSS = "body { color: #1A1A18; }"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}
JSON = {"Content-Type": "application/json"}


class BlueprintTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.static = Path(temp.name) / "static"
        self.static.mkdir()
        (self.static / "login.html").write_bytes((STATIC / "login.html").read_bytes())
        (self.static / "index.html").write_text(INDEX, encoding="utf-8")
        (self.static / "styles.css").write_text(CSS, encoding="utf-8")

    def start(self, configured=True, **overrides):
        env = {"SANTA_BLUEPRINT_ENV_FILE": ""}
        if configured:
            env["SANTA_BLUEPRINT_PASSWORD"] = PASSWORD
        config = server.BlueprintConfig({**env, **overrides}, self.static)
        self.httpd = server.create_server(port=0, config=config)
        thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(self.stop, self.httpd, thread)
        return config

    @staticmethod
    def stop(httpd, thread):
        httpd.shutdown()
        thread.join()
        httpd.server_close()

    def request(self, method, path, body=None, headers=None):
        client = HTTPConnection(*self.httpd.server_address, timeout=3)
        try:
            client.request(method, path, body=body, headers=headers or {})
            response = client.getresponse()
            return response.status, response.headers, response.read().decode("utf-8")
        finally:
            client.close()

    def unlock(self, password=PASSWORD, as_json=False, headers=None):
        payload = {"password": password}
        if as_json:
            return self.request("POST", "/unlock", json.dumps(payload), {**JSON, **(headers or {})})
        return self.request("POST", "/unlock", urlencode(payload), {**FORM, **(headers or {})})

    @staticmethod
    def cookie(headers):
        return {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}

    def test_unconfigured_fails_closed(self):
        self.start(configured=False)
        status, _, body = self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "configured": False})
        for method, path in (("GET", "/"), ("GET", "/styles.css"), ("POST", "/unlock"),
                             ("POST", "/logout"), ("PUT", "/unknown")):
            with self.subTest(method=method, path=path):
                status, headers, body = self.request(method, path)
                self.assertEqual(status, 503)
                self.assertEqual(headers.get_content_type(), "text/plain")
                self.assertIn("ยังไม่ได้ตั้งค่ารหัสผ่าน", body)

    def test_config_file_and_explicit_overrides(self):
        env_file = self.static.parent / "blueprint.env"
        digest = hashlib.sha256(PASSWORD.encode()).hexdigest()
        env_file.write_text(
            f"SANTA_BLUEPRINT_PASSWORD_SHA256={digest.upper()}\nSANTA_BLUEPRINT_PORT=1234\n",
            encoding="utf-8",
        )
        config = self.start(SANTA_BLUEPRINT_ENV_FILE=str(env_file), SANTA_BLUEPRINT_PORT="5432",
                            SANTA_BLUEPRINT_PASSWORD="ignored")
        self.assertEqual(config.port, 5432)
        self.assertEqual(config.expected_hash, digest)
        self.assertEqual(self.unlock()[0], 303)

    def test_invalid_hash_fails_closed_even_with_plaintext(self):
        self.start(SANTA_BLUEPRINT_PASSWORD_SHA256="invalid")
        self.assertEqual(self.request("GET", "/")[0], 503)

    def test_health_and_head(self):
        self.start()
        status, headers, body = self.request("GET", "/healthz")
        self.assertEqual((status, headers.get_content_type()), (200, "application/json"))
        self.assertEqual(json.loads(body), {"ok": True, "configured": True})
        auth = self.cookie(self.unlock()[1])
        for path, request_headers, expected in (("/healthz", {}, 200), ("/", {}, 401),
                                                 ("/", auth, 200), ("/styles.css", auth, 200)):
            with self.subTest(path=path, status=expected):
                _, get_headers, _ = self.request("GET", path, headers=request_headers)
                status, head_headers, body = self.request("HEAD", path, headers=request_headers)
                self.assertEqual((status, body), (expected, ""))
                self.assertEqual(head_headers["Content-Length"], get_headers["Content-Length"])

    def test_unauthenticated_gate_and_assets(self):
        self.start()
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 401)
        self.assertEqual(headers["Cache-Control"], "private, no-store")
        self.assertIn('action="/unlock"', body)
        self.assertIn('type="password"', body)
        self.assertNotIn("DAG swarm", body)
        self.assertNotIn("ERROR_BANNER", body)
        for path in ("/styles.css", "/index.html", "/unknown"):
            self.assertEqual(self.request("GET", path)[0::2], (401, ""))

    def test_wrong_password_form_and_json(self):
        self.start()
        status, headers, body = self.unlock("wrong")
        self.assertEqual(status, 401)
        self.assertIsNone(headers.get("Set-Cookie"))
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertIn('role="alert"', body)
        self.assertIn("รหัสผ่านไม่ถูกต้อง", body)
        status, headers, body = self.unlock("wrong", as_json=True)
        self.assertEqual((status, headers.get_content_type()), (401, "application/json"))
        self.assertEqual(json.loads(body), {"ok": False, "error": "invalid_password"})

    def test_rate_limit_is_per_ip_and_prefers_cloudflare(self):
        self.start(SANTA_BLUEPRINT_RATE_LIMIT="2")
        for first_hop in ("192.0.2.1", "192.0.2.2"):
            self.assertEqual(self.unlock("wrong", headers={"CF-Connecting-IP": "192.0.2.3",
                                                           "X-Forwarded-For": first_hop})[0], 401)
        cf = {"CF-Connecting-IP": "192.0.2.3"}
        status, _, body = self.unlock(headers=cf)
        self.assertEqual(status, 429)
        self.assertIn('role="alert"', body)
        self.assertIn("ลองใส่รหัสผ่านหลายครั้งเกินไป", body)
        status, _, body = self.unlock(as_json=True, headers={"X-Forwarded-For": "192.0.2.3, 192.0.2.4"})
        self.assertEqual(status, 429)
        self.assertEqual(json.loads(body), {"ok": False, "error": "rate_limited"})
        self.assertEqual(self.unlock()[0], 303)

    def test_rate_window_expires_and_success_clears_failures(self):
        config = self.start(SANTA_BLUEPRINT_RATE_LIMIT="2", SANTA_BLUEPRINT_RATE_WINDOW="5")
        window = self.httpd.failure_window
        ip, wrong, correct = "test", "wrong", config.expected_hash
        with patch.object(server.time, "monotonic", side_effect=(10, 11, 12, 15, 16, 17, 18)):
            self.assertEqual(window.verify(ip, wrong, correct), "invalid_password")
            self.assertEqual(window.verify(ip, wrong, correct), "invalid_password")
            self.assertEqual(window.verify(ip, correct, correct), "rate_limited")
            self.assertIsNone(window.verify(ip, correct, correct))
            self.assertEqual(window.verify(ip, wrong, correct), "invalid_password")
            self.assertEqual(window.verify(ip, wrong, correct), "invalid_password")
            self.assertEqual(window.verify(ip, correct, correct), "rate_limited")

    def test_unlock_redirect_and_protected_files(self):
        self.start()
        status, headers, _ = self.unlock(headers={"X-Forwarded-Proto": "https"})
        self.assertEqual((status, headers["Location"]), (303, "/"))
        cookie = SimpleCookie(headers["Set-Cookie"])[server.COOKIE]
        self.assertTrue(cookie["httponly"])
        self.assertTrue(cookie["secure"])
        self.assertEqual((cookie["samesite"], cookie["path"], cookie["max-age"]), ("Lax", "/", "604800"))
        for path, expected, mime in (("/", INDEX, "text/html"), ("/styles.css", CSS, "text/css")):
            status, response, body = self.request("GET", path, headers=self.cookie(headers))
            self.assertEqual((status, body), (200, expected))
            self.assertEqual(response.get_content_type(), mime)
            self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_json_unlock_and_logout(self):
        self.start()
        status, headers, body = self.unlock(as_json=True, headers={"CF-Visitor": '{"scheme":"https"}'})
        self.assertEqual((status, json.loads(body)), (200, {"ok": True}))
        self.assertIn("; Secure", headers["Set-Cookie"])
        status, logout_headers, body = self.request("POST", "/logout", "{}", {**JSON, **self.cookie(headers)})
        self.assertEqual((status, json.loads(body)), (200, {"ok": True}))
        self.assertIn("Max-Age=0", logout_headers["Set-Cookie"])
        status, headers, _ = self.request("POST", "/logout")
        self.assertEqual((status, headers["Location"]), (303, "/"))
        self.assertIn(f"{server.COOKIE}=;", headers["Set-Cookie"])
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertNotIn("; Secure", headers["Set-Cookie"])
        self.assertEqual(self.request("GET", "/", headers=self.cookie(headers))[0], 401)

    def test_tampered_and_expired_cookie(self):
        config = self.start()
        issued = self.cookie(self.unlock()[1])["Cookie"]
        tampered = issued[:-1] + ("0" if issued[-1] != "0" else "1")
        expiry = str(int(time.time()) - 60)
        signature = hmac.new(config.cookie_secret, expiry.encode(), "sha256").hexdigest()
        for cookie in (tampered, f"{server.COOKIE}={expiry}.{signature}"):
            self.assertEqual(self.request("GET", "/", headers={"Cookie": cookie})[0], 401)

    def test_default_cookie_secret_survives_restart_but_not_password_change(self):
        self.start()
        cookie = self.cookie(self.unlock()[1])
        self.start()
        self.assertEqual(self.request("GET", "/", headers=cookie)[0], 200)
        self.start(SANTA_BLUEPRINT_PASSWORD="rotated")
        self.assertEqual(self.request("GET", "/", headers=cookie)[0], 401)

    def test_body_cap_and_malformed_requests(self):
        self.start()
        for body, headers, expected in (("x" * 4097, JSON, 413), ("[", JSON, 400),
                                        ('{"password":"\\ud800"}', JSON, 400),
                                        ("password=a&password=b", FORM, 400), ("a", {}, 415)):
            with self.subTest(expected=expected, headers=headers):
                self.assertEqual(self.request("POST", "/unlock", body, headers)[0], expected)
        limit = "password=" + "x" * (4096 - len("password="))
        self.assertEqual(self.request("POST", "/unlock", limit, FORM)[0], 401)

    def test_rejects_traversal_nonflat_paths_and_symlinks(self):
        self.start()
        external = self.static.parent / "private.txt"
        external.write_text("private", encoding="utf-8")
        (self.static / "escape.txt").symlink_to(external)
        (self.static / "alias.txt").symlink_to("login.html")
        cookie = self.cookie(self.unlock()[1])
        for path in ("/../server.py", "/%2e%2e/server.py", "/login.html", "/index.html", "/a%2fb.css",
                     "/styles.css%00", "//styles.css", "/escape.txt", "/alias.txt", "/missing.css"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 401)
                self.assertEqual(self.request("GET", path, headers=cookie)[0], 404)

    def test_security_headers_on_success_and_errors(self):
        self.start()
        expected = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
                    "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer",
                    "Content-Security-Policy": server.CSP}
        for method, path in (("HEAD", "/healthz"), ("GET", "/"), ("POST", "/logout"), ("PUT", "/")):
            with self.subTest(method=method, path=path):
                _, headers, _ = self.request(method, path)
                self.assertEqual({key: headers.get(key) for key in expected}, expected)

    def test_published_files_are_sanitized_when_available(self):
        paths = (STATIC / "index.html", STATIC / "styles.css")
        if not all(path.is_file() for path in paths):
            self.skipTest("Published blueprint files are not both present")
        forbidden_patterns = (
            r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b",
            r"/users/",
            r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
        )
        for path in paths:
            contents = path.read_text(encoding="utf-8").casefold()
            for pattern in forbidden_patterns:
                with self.subTest(file=path.name, pattern=pattern):
                    self.assertIsNone(re.search(pattern, contents), "Published file contains a forbidden pattern")


if __name__ == "__main__":
    unittest.main()
