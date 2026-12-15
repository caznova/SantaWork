import hashlib
import hmac
import json
import os
import re
import signal
import threading
import time
from collections import OrderedDict, deque
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote


SESSION_AGE = 604800
COOKIE = "sc_bp_auth"
CSP = (
    "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; "
    "img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
ASSET_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}
ERRORS = {
    "invalid_password": "Incorrect password, please try again",
    "rate_limited": "Too many password attempts, please wait a moment and try again",
    "invalid_request": "Could not read the request, please try again",
    "body_too_large": "The submitted data is too large, please try again",
}


class BlueprintConfig:
    def __init__(self, environ=None, static_dir=None):
        environ = os.environ if environ is None else environ
        default_file = Path.home() / ".santaclaude" / "blueprint.env"
        env_file = environ.get("SANTA_BLUEPRINT_ENV_FILE", default_file)
        settings = {}
        if env_file:
            try:
                lines = Path(env_file).expanduser().read_text(encoding="utf-8").splitlines()
            except FileNotFoundError:
                lines = []
            for line in lines:
                key, sep, value = line.partition("=")
                key = key.strip()
                if sep and key.startswith("SANTA_BLUEPRINT_"):
                    settings[key] = value
        settings.update(environ)

        self.host = settings.get("SANTA_BLUEPRINT_HOST", "127.0.0.1")
        self.port = int(settings.get("SANTA_BLUEPRINT_PORT", "19895"))
        self.rate_limit = int(settings.get("SANTA_BLUEPRINT_RATE_LIMIT", "15"))
        self.rate_window = int(settings.get("SANTA_BLUEPRINT_RATE_WINDOW", "300"))
        if self.rate_limit < 1 or self.rate_window < 1:
            raise ValueError("Blueprint rate limit and window must be positive")
        self.static_dir = Path(static_dir or Path(__file__).with_name("static")).resolve()

        expected_hash = settings.get("SANTA_BLUEPRINT_PASSWORD_SHA256", "")
        password = settings.get("SANTA_BLUEPRINT_PASSWORD", "")
        if expected_hash:
            self.expected_hash = (
                expected_hash.lower() if re.fullmatch(r"[0-9a-fA-F]{64}", expected_hash) else None
            )
        else:
            self.expected_hash = hashlib.sha256(password.encode("utf-8")).hexdigest() if password else None
        secret = settings.get("SANTA_BLUEPRINT_COOKIE_SECRET")
        self.cookie_secret = None
        if self.expected_hash:
            self.cookie_secret = (
                secret.encode("utf-8") if secret else hashlib.sha256(
                    b"santaclaude-blueprint-cookie-v1:" + self.expected_hash.encode("ascii")
                ).digest()
            )


class FailureWindow:
    def __init__(self, limit, window):
        self.limit = limit
        self.window = window
        self.failures = OrderedDict()
        self.lock = threading.Lock()

    def verify(self, ip, submitted_hash, expected_hash):
        with self.lock:
            now = time.monotonic()
            cutoff = now - self.window
            while self.failures and next(iter(self.failures.values()))[-1] <= cutoff:
                self.failures.popitem(last=False)
            failures = self.failures.get(ip, deque())
            while failures and failures[0] <= cutoff:
                failures.popleft()
            if len(failures) >= self.limit:
                return "rate_limited"
            if hmac.compare_digest(submitted_hash, expected_hash):
                self.failures.pop(ip, None)
                return None
            failures.append(now)
            self.failures[ip] = failures
            self.failures.move_to_end(ip)
            return "invalid_password"


class BlueprintHandler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, format, *args):
        pass

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Cache-Control", "private, no-store")
        super().end_headers()

    def parse_request(self):
        if not super().parse_request():
            return False
        try:
            target = self.requestline.split()[1]
            self.route = unquote(target.partition("?")[0], errors="strict")
        except UnicodeError:
            self.route = None
        if not self.config.expected_hash and not (
            self.route == "/healthz" and self.command in ("GET", "HEAD")
        ):
            self.respond(503, "No access password has been set up yet")
            return False
        return True

    @property
    def config(self):
        return self.server.config

    def respond(self, status, body=b"", content_type="text/plain; charset=utf-8", headers=()):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def respond_json(self, status, payload, headers=()):
        self.respond(status, json.dumps(payload), "application/json", headers)

    def static_file(self, name):
        try:
            path = (self.config.static_dir / name).resolve()
            if path.is_relative_to(self.config.static_dir) and path.parent == self.config.static_dir:
                return path
        except (OSError, RuntimeError, ValueError):
            pass
        return None

    def show_login(self, status, error=None):
        path = self.static_file("login.html")
        try:
            if path is None or path.name != "login.html":
                raise FileNotFoundError
            template = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            self.respond(503, "Could not open the login page")
            return
        banner = f'<p class="error" role="alert">{ERRORS[error]}</p>' if error else ""
        self.respond(status, template.replace("<!-- ERROR_BANNER -->", banner), "text/html; charset=utf-8")

    def signature(self, expiration):
        return hmac.new(self.config.cookie_secret, expiration.encode("ascii"), "sha256").hexdigest()

    def authenticated(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
        except CookieError:
            return False
        if not cookie or not re.fullmatch(r"[0-9]{1,12}\.[a-f0-9]{64}", cookie.value):
            return False
        expiration, signature = cookie.value.split(".", 1)
        return int(expiration) > time.time() and hmac.compare_digest(signature, self.signature(expiration))

    def do_GET(self):
        if self.route == "/healthz":
            self.respond_json(200, {"ok": True, "configured": bool(self.config.expected_hash)})
            return
        if not self.authenticated():
            if self.route == "/":
                self.show_login(401)
            else:
                self.respond(401)
            return
        if self.route == "/":
            name, content_type = "index.html", "text/html; charset=utf-8"
        else:
            name = (self.route or "")[1:] if (self.route or "").startswith("/") else ""
            if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", name) or ".." in name:
                self.respond(404)
                return
            content_type = ASSET_TYPES.get(Path(name).suffix)
            if content_type is None:
                self.respond(404)
                return
        path = self.static_file(name)
        try:
            if path is None or path.name != name or not path.is_file():
                raise FileNotFoundError
            data = path.read_bytes()
        except OSError:
            self.respond(404)
            return
        self.respond(200, data, content_type)

    do_HEAD = do_GET

    def client_ip(self):
        for header in ("CF-Connecting-IP", "X-Forwarded-For"):
            ip = self.headers.get(header, "").split(",", 1)[0].strip()
            if ip:
                return ip
        return self.client_address[0]

    def cookie_header(self, value, max_age):
        secure = (
            self.headers.get("X-Forwarded-Proto", "").strip().lower() == "https"
            or '"https"' in self.headers.get("CF-Visitor", "")
        )
        attributes = f"{COOKIE}={value}; HttpOnly; SameSite=Lax; Path=/; Max-Age={max_age}"
        return ("Set-Cookie", attributes + ("; Secure" if secure else ""))

    def unlock_error(self, status, error, is_json):
        if is_json:
            self.respond_json(status, {"ok": False, "error": error})
        else:
            self.show_login(status, error)

    def do_POST(self):
        if self.route not in ("/unlock", "/logout"):
            self.respond(404 if self.authenticated() else 401)
            return
        content_type = self.headers.get_content_type()
        is_json = content_type == "application/json"
        if self.route == "/logout":
            self.auth_success(is_json, self.cookie_header("", 0))
            return
        sizes = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(sizes) != 1 or not re.fullmatch(r"[0-9]+", sizes[0]):
            self.unlock_error(400, "invalid_request", is_json)
            return
        size = sizes[0].lstrip("0") or "0"
        if len(size) > 4 or int(size) > 4096:
            self.unlock_error(413, "body_too_large", is_json)
            return
        if not is_json and content_type != "application/x-www-form-urlencoded":
            self.unlock_error(415, "invalid_request", is_json)
            return
        try:
            body = self.rfile.read(int(size))
            if len(body) != int(size):
                raise ValueError
            text = body.decode("utf-8")
            if is_json:
                payload = json.loads(text)
                password = payload.get("password") if isinstance(payload, dict) else None
            else:
                passwords = parse_qs(text, keep_blank_values=True, errors="strict").get("password", [])
                password = passwords[0] if len(passwords) == 1 else None
            if not isinstance(password, str):
                raise ValueError
            submitted_hash = hashlib.sha256(password.encode("utf-8")).hexdigest()
        except (ValueError, RecursionError, TimeoutError):
            self.unlock_error(400, "invalid_request", is_json)
            return
        error = self.server.failure_window.verify(self.client_ip(), submitted_hash, self.config.expected_hash)
        if error:
            self.unlock_error(429 if error == "rate_limited" else 401, error, is_json)
            return
        expiration = str(int(time.time()) + SESSION_AGE)
        value = f"{expiration}.{self.signature(expiration)}"
        self.auth_success(is_json, self.cookie_header(value, SESSION_AGE))

    def auth_success(self, is_json, cookie):
        if is_json:
            self.respond_json(200, {"ok": True}, (cookie,))
        else:
            self.respond(303, headers=(cookie, ("Location", "/")))


def create_server(host=None, port=None, config=None):
    config = BlueprintConfig() if config is None else config
    address = (config.host if host is None else host, config.port if port is None else port)
    server = ThreadingHTTPServer(address, BlueprintHandler, bind_and_activate=False)
    server.config = config
    server.failure_window = FailureWindow(config.rate_limit, config.rate_window)
    try:
        server.server_bind()
        server.server_activate()
    except OSError:
        server.server_close()
        raise
    return server


def stop_server(signum, frame):
    raise SystemExit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop_server)
    with create_server() as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
