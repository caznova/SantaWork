import base64
import json
import os
import queue
import re
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def dashboard(tmp_path_factory):
    scratch = tmp_path_factory.mktemp("santawork")
    state = scratch / "state"
    config = scratch / "santawork.json"
    (scratch / "santawork-example.json").write_bytes((ROOT / "config/santawork-example.json").read_bytes())
    home = scratch / "home"
    home.mkdir()
    state.mkdir()
    (state / "desktop.json").write_text('{"port": 33333, "host": "127.0.0.2"}')
    agy = scratch / "agy"
    agy.write_text("#!/bin/sh\nprintf 'mock-agy-medium\\tMock Antigravity\\n'\n")
    agy.chmod(0o700)
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", '''
import os
import sys
from pathlib import Path
from dashboard import server
from unittest.mock import patch
with patch.dict(os.environ, {'SANTAWORK_PORT': '', 'SANTA_DASHBOARD_PORT': '', 'SANTAWORK_HOST': ''}):
    assert server.svc_common.listen_address() == ('127.0.0.2', 33333)
assert server.DEFAULT_SWARM_CLIS == ('pi', 'maki')
server.CONFIG_PATH = Path(sys.argv[1])
server.svc_chat.CONFIG_PATH = server.CONFIG_PATH
assert server.PORT == 0
assert server.svc_common.svc_json(server.svc_common.WORKER_MEMORY_URL + '/healthz')['mode'] == 'builtin-cpu'
server.run_server()
''', str(config)], cwd=ROOT,
        env={**os.environ, "HOME": str(home), "SANTAWORK_HOME": str(state), "SANTAWORK_PORT": "0",
             "SANTA_DASHBOARD_PORT": "9", "SANTAWORK_HOST": "127.0.0.1", "SANTA_BUS": "0",
             "SANTAWORK_GATEWAY_TOKEN": "", "SANTAWORK_PROVIDER_KEY_MOCK_UPSTREAM": "",
             "PATH": str(scratch) + os.pathsep + os.environ["PATH"]},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    lines = queue.Queue()
    def capture():
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=capture, daemon=True).start()
    output = []
    deadline = time.monotonic() + 15
    try:
        while True:
            line = lines.get(timeout=max(.01, deadline - time.monotonic()))
            assert line is not None, "".join(output)
            output.append(line)
            match = re.search(r"SantaWork Dashboard running at (http://127\.0\.0\.1:\d+)", line)
            if match:
                break
        with httpx.Client(base_url=match[1], trust_env=False) as client:
            yield client, state, config
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()


def test_start_and_central_mount(dashboard):
    client, _, config = dashboard
    status = client.get("/api/status").raise_for_status().json()
    assert status["default_cli"] == "maki"
    assert config.exists()
    for service, health in (("worker-memory", "healthz"), ("code-index", "health"), ("skill-resolver", "health")):
        data = client.get(f"/api/central/{service}/{health}").raise_for_status().json()
        assert data["mode"] == "builtin-cpu"
    for method in ("POST", "PUT", "DELETE"):
        res = client.request(method, "/api/central/worker-memory/healthz?test=1", content=b"not json")
        assert res.status_code == 400 and "json" in res.json()["error"]
    deadline = time.monotonic() + 6
    while status["services"]["worker_memory"]["status"] == "unknown" and time.monotonic() < deadline:
        time.sleep(.1)
        status = client.get("/api/status").raise_for_status().json()
    assert status["services"]["worker_memory"]["role"] == "master"
    html = client.get("/").raise_for_status().text
    assert "SantaWork" in html
    for asset in re.findall(r'(?:src|href)="([^" ]+\.(?:js|css)(?:\?[^" ]*)?)"', html):
        assert client.get("/" + asset).status_code == 200, asset


@pytest.fixture
def proxy():
    calls = queue.Queue()
    send_end = threading.Event()
    first = b'data: {"delta":"hello"}\n\n'
    last = b'data: [DONE]\n\n'

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            calls.put((self.path, self.headers, b""))
            if self.path.endswith("/v1/models"):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"data":[{"id":"discovered/model"}]}')
            else:
                self.send_error(404)

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            calls.put((self.path, self.headers, body))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(first) + len(last)))
            self.end_headers()
            self.wfile.write(first)
            self.wfile.flush()
            if send_end.wait(5):
                self.wfile.write(last)

    with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, calls, send_end, first, last
        finally:
            send_end.set()
            server.shutdown()
            thread.join()


def test_providers_pools_and_streaming(dashboard, proxy):
    client, state, config = dashboard
    port, calls, send_end, first, last = proxy
    key = "sk-mock-upstream-key-1234"
    proxy_auth = "mock-user:mock-password"
    provider = {"id": "mock-upstream", "name": "Mock provider", "api_format": "anthropic-messages",
                "base_url": "http://upstream.invalid", "api_key": key, "models": ["initial"],
                "proxy": {"enabled": True, "url": f"http://{proxy_auth}@127.0.0.1:{port}", "no_proxy": "localhost"}}
    assert client.post("/api/providers/save", json={**provider, "id": "claude"}).status_code == 400
    client.post("/api/providers/save", json=provider).raise_for_status()
    secrets_path = state / "provider-secrets.json"
    secrets = json.loads(secrets_path.read_text())
    assert stat.S_IMODE(secrets_path.stat().st_mode) == 0o600
    assert secrets["providers"][provider["id"]]["api_key"] == key
    assert proxy_auth in secrets["providers"][provider["id"]]["proxy_url_secret"]
    assert all(value not in config.read_text() for value in (key, proxy_auth, secrets["gateway_token"]))
    response = client.get("/api/providers").raise_for_status()
    assert all(value not in response.text for value in (key, proxy_auth, secrets["gateway_token"]))
    public = response.json()["providers"][0]
    assert public["has_api_key"] and public["api_key_masked"].endswith("1234")
    assert public["proxy"]["has_credentials"] and "@" not in public["proxy"]["url"]
    client.post("/api/providers/save", json={"id": provider["id"], "name": "Renamed", "proxy": public["proxy"]}).raise_for_status()
    for action in ("test", "discover-models"):
        result = client.post(f"/api/providers/{action}", json={"id": provider["id"], "save": True}).raise_for_status().json()
        assert result["ok"] and result["http_status"] == 200 and result["proxy_used"]
        assert result["models"] == ["discovered/model"] and result["latency_ms"] >= 0
        assert calls.get(timeout=1)[0] == "http://upstream.invalid/models"
        assert calls.get(timeout=1)[0] == "http://upstream.invalid/v1/models"
    catalog = client.get("/api/models/catalog").raise_for_status().json()
    by_provider = {(m["provider"], m["model"]) for m in catalog["clis"] + catalog["swarm"]}
    models = [("agy", "mock-agy-medium"), ("muse", "muse-wonder-1.0-medium"),
              ("claude", "claude-opus-5-5"), ("mock-upstream", "discovered/model")]
    assert set(models) <= by_provider
    assert {m for p, m in by_provider if p == "claude"} >= {
        "claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "opus", "sonnet", "fable", "haiku"}
    pool = {"fast": [{"provider": p, "model": m} for p, m in models], "fast_effort": "medium", "default_cli": "claude"}
    assert client.post("/api/pools/save", json=pool).status_code == 400
    pool["default_cli"] = "pi"
    saved = client.post("/api/pools/save", json=pool).raise_for_status().json()["config"]
    assert saved["default_cli"] == "pi"
    assert [m["provider"] for m in saved["fast"]] == [p for p, _ in models]
    chat_models = client.get("/api/svc/chat/models").raise_for_status().json()["models"]
    assert {m["id"] for m in chat_models} == {"mock-upstream/discovered/model"}
    gateway = "/api/provider-gateway/mock-upstream/chat/completions"
    forwarded = {"X-Forwarded-For": "203.0.113.9"}
    assert client.post(gateway, headers=forwarded).status_code == 401
    with client.stream("POST", gateway + "?stream=true", json={"stream": True},
                       headers={**forwarded, "X-Api-Key": secrets["gateway_token"]}) as res:
        res.raise_for_status()
        assert res.headers["Content-Type"] == "text/event-stream"
        stream = res.iter_raw()
        assert next(stream) == first
        send_end.set()
        assert b"".join(stream) == last
    target, headers, body = calls.get(timeout=1)
    assert target == "http://upstream.invalid/chat/completions?stream=true" and json.loads(body) == {"stream": True}
    assert headers["Authorization"] == f"Bearer {key}" and headers["X-Api-Key"] == key
    assert headers["Proxy-Authorization"] == "Basic " + base64.b64encode(proxy_auth.encode()).decode()
    assert "X-Forwarded-For" not in headers
    client.post("/api/providers/delete", json={"id": provider["id"]}).raise_for_status()
    assert not client.get("/api/providers").json()["providers"]
    assert not json.loads(secrets_path.read_text())["providers"]
    assert client.get(gateway).status_code == 404
    assert not client.get("/api/models/catalog").json()["swarm"]


def test_remote_funnel_access_and_rotation(dashboard):
    client, state, _ = dashboard
    config = "/api/app/remote-config"
    auth = "/api/app/auth"
    registration = "/api/session/register"
    login = client.post(config, json={}).raise_for_status().json()
    token = login["access_token"]
    assert len(token) >= 32
    assert stat.S_IMODE((state / "server-auth.json").stat().st_mode) == 0o600
    assert login["local_url"] == str(client.base_url).rstrip("/") and login["listen_port"] > 0
    funnel = {"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Host": "mybox.tailnet.ts.net", "X-Forwarded-Proto": "https"}
    assert client.get("/api/status", headers=funnel).status_code == 401
    assert client.get("/api/status", headers={"X-Forwarded-For": "203.0.113.9"}).status_code == 401
    assert client.get("/api/status", headers={"Tailscale-User-Login": "someone"}).status_code == 401
    assert client.get("/api/status", headers={"X-Forwarded-Proto": "https"}).status_code == 401
    assert client.get("/api/status", headers={"Host": "rebind.invalid"}).status_code == 403
    assert client.head("/api/status", headers=funnel).status_code == 401
    assert client.post(registration, headers=funnel, json={"session_id": "blocked"}).status_code == 401
    assert "SantaWork Token Login" in client.get("/", headers=funnel).text
    info = client.get("/api/app/remote-status", headers=funnel).raise_for_status()
    assert info.json()["funnel_detected"] and token not in info.text and not info.json()["token_preview"]
    assert client.post(config, headers={"Origin": "https://not-the-dashboard.invalid"}, json={}).status_code == 403
    origin = {**funnel, "Origin": "https://mybox.tailnet.ts.net"}
    assert client.post(auth, headers=origin, json={"token": "wrong"}).status_code == 401
    with httpx.Client(base_url=client.base_url, trust_env=False) as browser:
        cookie = browser.post(auth, headers=origin, json={"token": token}).raise_for_status().headers["Set-Cookie"]
        assert all(flag in cookie for flag in ("HttpOnly", "SameSite=Lax", "Secure")) and token not in cookie
    signed_in = {**origin, "Cookie": cookie.split(";", 1)[0]}
    assert client.post(registration, headers=signed_in, json={"session_id": "remote-cookie", "cwd": str(ROOT)}).status_code == 200
    assert client.post(registration, headers={**signed_in, "Origin": "https://other.invalid"}, json={}).status_code == 403
    assert client.post(config, headers=signed_in, json={}).status_code == 403
    assert client.get("/api/status", headers={**funnel, "X-SantaWork-Token": token}).status_code == 200
    assert client.post(registration, headers={**origin, "Authorization": f"Bearer {token}"},
                       json={"session_id": "remote-bearer"}).status_code == 200
    rotated = client.post(config, json={"rotate_token": True}).raise_for_status().json()["access_token"]
    assert rotated != token and client.get("/api/status", headers=signed_in).status_code == 401
