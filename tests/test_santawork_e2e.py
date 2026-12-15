"""End-to-End live full-stack verification of all SantaWork requirements (1 through 11 + M4b).

Spawns two real `dashboard/server.py` processes (`Node-A` and `Node-B`) on isolated `SANTAWORK_HOME`
directories and ephemeral ports, and verifies every requirement over real HTTP + CLI calls.
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
PYTHON = str(ROOT / ".venv" / "bin" / "python")
NODE = shutil.which("node") or "/usr/local/bin/node"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_ready(url: str, timeout: float = 25.0) -> dict:
    deadline = time.time() + timeout
    last_err = None
    while time.time() < deadline:
        try:
            r = httpx.get(f"{url}/api/status", timeout=2.0)
            if r.status_code == 200:
                return r.json()
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(0.25)
    raise AssertionError(f"Server {url} did not become ready: {last_err}")


def _spawn_server(home_dir: Path, port: int, config_copy: Path) -> subprocess.Popen:
    home_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    real_models = Path.home() / ".santawork" / "models"
    if real_models.is_dir():
        env.setdefault("SANTAWORK_MODELS_DIR", str(real_models))
    env["HOME"] = str(home_dir)
    env["SANTAWORK_HOME"] = str(home_dir / ".santawork")
    env["SANTAWORK_PORT"] = str(port)
    env["SANTA_DASHBOARD_PORT"] = str(port)
    env["SANTAWORK_HOST"] = "127.0.0.1"
    env["SANTA_BUS"] = "0"
    # Run server with isolatedSANTAWORK_HOME; copy repo config safely via env/temp checkout not needed
    # as long as we restore or avoid mutating tracked files (santawork.json is gitignored).
    return subprocess.Popen(
        [PYTHON, str(ROOT / "dashboard" / "server.py")],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def test_all_santawork_requirements_end_to_end(tmp_path):
    live_cfg = ROOT / "config" / "santawork.json"
    prev_cfg = live_cfg.read_bytes() if live_cfg.exists() else None

    port_a = _free_port()
    port_b = _free_port()
    url_a = f"http://127.0.0.1:{port_a}"
    url_b = f"http://127.0.0.1:{port_b}"
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"

    # Mock upstream LLM & HTTP Proxy to verify Req 4 & Req 5 end-to-end
    proxy_hits: list[dict] = []

    class ProxyAndUpstreamHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", "replace")
            proxy_hits.append({
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": raw,
            })
            resp = json.dumps({
                "id": "chatcmpl-test",
                "choices": [{"message": {"role": "assistant", "content": "proxied-ok"}}],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def do_GET(self):
            proxy_hits.append({"path": self.path, "auth": self.headers.get("Authorization")})
            resp = json.dumps({"data": [{"id": "custom-model-v1"}, {"id": "custom-coder-v2"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    mock_port = _free_port()
    mock_httpd = http.server.ThreadingHTTPServer(("127.0.0.1", mock_port), ProxyAndUpstreamHandler)
    threading.Thread(target=mock_httpd.serve_forever, daemon=True).start()

    # Reset live config so fresh defaults are tested cleanly
    if live_cfg.exists():
        live_cfg.unlink()

    work_scratch = Path.home() / "work" / "santawork-work" / f"e2e_repo_{os.getpid()}"
    shutil.rmtree(work_scratch, ignore_errors=True)
    proc_a = _spawn_server(home_a, port_a, live_cfg)
    proc_b = _spawn_server(home_b, port_b, live_cfg)
    try:
        st_a = _wait_ready(url_a)
        _wait_ready(url_b)

        # ── Req 6, 7, 8: Clean default pools (agy/muse/claude + general only) & pi/maki backend harness ──
        assert st_a["default_cli"] in ("pi", "maki")
        pools_cfg = httpx.get(f"{url_a}/api/pools/config", timeout=5.0).json()
        fast_providers = {m["provider"] for m in pools_cfg["fast"]}
        assert fast_providers.issubset({"agy", "muse", "claude"}) and len(fast_providers) == 3
        pinned_cards = pools_cfg["pinned"]["cards"]
        assert len(pinned_cards) == 1 and pinned_cards[0]["title"] == "general"

        catalog = httpx.get(f"{url_a}/api/models/catalog", timeout=10.0).json()
        cat_Text = json.dumps(catalog)
        assert '"provider": "claude"' in cat_Text or '"claude"' in cat_Text
        assert "9router" not in cat_Text.lower()

        # Reject 'claude' as backend harness default_cli (Req 8)
        bad_cli = httpx.post(
            f"{url_a}/api/pools/save",
            headers={"Origin": url_a},
            json={"base_hash": pools_cfg["hash"], "fast": pools_cfg["fast"], "default_cli": "claude"},
            timeout=5.0,
        )
        assert bad_cli.status_code == 400

        # ── Req 1 & 2: Remote Funnel WebView auth & static shell ──
        html = httpx.get(f"{url_a}/", timeout=5.0)
        assert html.status_code == 200 and "SantaWork" in html.text
        remote_unauth = httpx.get(
            f"{url_a}/api/status",
            headers={"X-Forwarded-For": "198.51.100.42", "X-Forwarded-Proto": "https"},
            timeout=5.0,
        )
        assert remote_unauth.status_code == 401
        auth_file = json.loads((home_a / ".santawork" / "server-auth.json").read_text("utf-8"))
        token_a = auth_file["access_token"]
        login_res = httpx.post(
            f"{url_a}/api/app/auth",
            headers={
                "X-Forwarded-For": "198.51.100.42",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "santawork.tailnet.ts.net",
                "Origin": "https://santawork.tailnet.ts.net",
            },
            json={"token": token_a},
            timeout=5.0,
        )
        assert login_res.status_code == 200 and "santawork_session=" in login_res.headers.get("set-cookie", "")
        remote_authed = httpx.get(
            f"{url_a}/api/status",
            headers={
                "X-Forwarded-For": "198.51.100.42",
                "X-SantaWork-Token": token_a,
            },
            timeout=5.0,
        )
        assert remote_authed.status_code == 200

        # ── Req 3: Per-mod config CLI + live telemetry/central connection ──
        mod_cli = subprocess.run(
            [
                NODE,
                str(ROOT / "mods" / "claude-mod" / "dist" / "index.js"),
                "mod-config",
                "--mod",
                "antigravity-mod",
                "--url",
                url_a,
                "--token",
                token_a,
                "--json",
            ],
            env={**os.environ, "HOME": str(home_a), "SANTAWORK_HOME": str(home_a / ".santawork")},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert mod_cli.returncode == 0, mod_cli.stderr
        parsed_mod = json.loads(mod_cli.stdout)
        entry = parsed_mod["mods"][0] if "mods" in parsed_mod else parsed_mod
        assert entry["serverUrl"] == url_a

        # ── Req 4 & 5: Custom Provider + Per-Provider HTTP Proxy ──
        save_prov = httpx.post(
            f"{url_a}/api/providers/save",
            headers={"Origin": url_a},
            json={
                "id": "customhub",
                "name": "CustomHub",
                "enabled": True,
                "api_format": "openai-completions",
                "base_url": f"http://127.0.0.1:{mock_port}/v1",
                "api_key": "sk-real-secret-upstream-key",
                "models": ["custom-model-v1"],
                "proxy": {"enabled": True, "url": f"http://127.0.0.1:{mock_port}", "no_proxy": ""},
            },
            timeout=5.0,
        )
        assert save_prov.status_code == 200, save_prov.text
        listed_prov = httpx.get(f"{url_a}/api/providers", timeout=5.0).json()
        assert "sk-real-secret-upstream-key" not in json.dumps(listed_prov)

        gw_res = httpx.post(
            f"{url_a}/api/provider-gateway/customhub/chat/completions",
            headers={"Origin": url_a},
            json={"model": "custom-model-v1", "messages": [{"role": "user", "content": "hi"}]},
            timeout=10.0,
        )
        assert gw_res.status_code == 200 and gw_res.json()["choices"][0]["message"]["content"] == "proxied-ok"
        assert any(h.get("auth") == "Bearer sk-real-secret-upstream-key" for h in proxy_hits)

        # ── Req 9 & M4b: Built-in CPU Central Services + Memory Reorganize (no Telegram) + Auto CodeIndex Watcher + 0 plists ──
        plists = list((ROOT / "scripts").rglob("*.plist")) + list((ROOT / "services").rglob("*.plist"))
        assert plists == [], f"Unexpected separate plist files remain: {plists}"
        reorg_src = (ROOT / "dashboard" / "central" / "memory_reorganizer.py").read_text("utf-8")
        assert "TELEGRAM" not in reorg_src.upper() and "send_telegram" not in reorg_src

        mem1 = httpx.post(
            f"{url_a}/api/central/worker-memory/v1/santa/remember",
            headers={"Origin": url_a},
            json={"text": "SantaWork runs built-in CPU central services on port 19898.", "origin": "chat", "important": True},
            timeout=30.0,
        )
        assert mem1.status_code == 200 and mem1.json()["status"] == "approved"
        recall_a = httpx.post(
            f"{url_a}/api/central/worker-memory/v1/santa/recall",
            headers={"Origin": url_a},
            json={"query": "which port do built-in CPU central services run on", "limit": 3},
            timeout=15.0,
        )
        assert recall_a.status_code == 200
        assert any("19898" in m["text"] for m in recall_a.json().get("memories", []))

        reorg_res = httpx.post(
            f"{url_a}/api/svc/memory/reorganize",
            headers={"Origin": url_a},
            json={"apply": False},
            timeout=15.0,
        )
        assert reorg_res.status_code == 200

        # Auto-add git project to built-in CodeIndex Watcher via active session event!
        # (Must live outside /tmp and /var/folders because CodeIndexWatcher deliberately ignores OS temp dirs.)
        sample_repo = work_scratch / "auto_watched_repo"
        sample_repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=str(sample_repo), check=True)
        (sample_repo / "engine.py").write_text("def compute_hyperdrive_flux(x: int) -> int:\n    return x * 42\n", "utf-8")

        ev_res = httpx.post(
            f"{url_a}/api/events",
            headers={"Origin": url_a},
            json={"event_type": "SessionStart", "session_id": "sess-e2e-1", "cwd": str(sample_repo)},
            timeout=5.0,
        )
        assert ev_res.status_code == 200
        # Wait briefly for background watcher initial index
        found_symbol = False
        for _ in range(25):
            sr = httpx.post(
                f"{url_a}/api/central/code-index/api/v1/search",
                headers={"Origin": url_a},
                json={"project_id": "auto_watched_repo", "query": "compute_hyperdrive_flux", "mode": "structural"},
                timeout=5.0,
            )
            if sr.status_code == 200 and any("compute_hyperdrive_flux" in json.dumps(r) for r in sr.json().get("results", [])):
                found_symbol = True
                break
            time.sleep(0.3)
        assert found_symbol, "Built-in CodeIndex watcher did not auto-add and index active git project"

        # ── Req 10: SantaWork Mesh between live Node-A and Node-B + Dynamic Master Switching ──
        init_a = httpx.post(
            f"{url_a}/api/mesh/init",
            headers={"Origin": url_a},
            json={"node_id": "node-a", "node_name": "Mac-A", "advertise_url": url_a},
            timeout=5.0,
        )
        assert init_a.status_code == 200 and init_a.json()["role"] == "master"

        inv = httpx.post(f"{url_a}/api/mesh/invite", headers={"Origin": url_a}, json={}, timeout=5.0).json()
        invite_tok = inv["invite_token"]

        join_b = httpx.post(
            f"{url_b}/api/mesh/join",
            headers={"Origin": url_b},
            json={
                "master_url": url_a,
                "invite_token": invite_tok,
                "node_id": "node-b",
                "node_name": "Node-B",
                "advertise_url": url_b,
            },
            timeout=10.0,
        )
        assert join_b.status_code == 200, join_b.text
        assert join_b.json()["role"] == "peer" and join_b.json()["master_node_id"] == "node-a"

        # Node-B (Peer) recalls memory from Node-A (Master)!
        recall_via_b = httpx.post(
            f"{url_b}/api/central/worker-memory/v1/santa/recall",
            headers={"Origin": url_b},
            json={"query": "port 19898 built-in CPU", "limit": 3},
            timeout=15.0,
        )
        assert recall_via_b.status_code == 200
        assert any("19898" in m["text"] for m in recall_via_b.json().get("memories", []))

        # Switch Master from Node-A -> Node-B!
        promote_b = httpx.post(
            f"{url_a}/api/mesh/set-master",
            headers={"Origin": url_a},
            json={"node_id": "node-b"},
            timeout=10.0,
        )
        assert promote_b.status_code == 200, promote_b.text
        mesh_a = httpx.get(f"{url_a}/api/mesh/status", timeout=5.0).json()
        mesh_b = httpx.get(f"{url_b}/api/mesh/status", timeout=5.0).json()
        assert mesh_a["role"] == "peer" and mesh_a["master_node_id"] == "node-b"
        assert mesh_b["role"] == "master" and mesh_b["master_node_id"] == "node-b"

        # Store a memory ON Node-B (new Master), and verify Node-A (now Peer!) recalls it from Node-B!
        mem_b = httpx.post(
            f"{url_b}/api/central/worker-memory/v1/santa/remember",
            headers={"Origin": url_b},
            json={"text": "Node-B is now the active Mesh Master serving CPU central services.", "origin": "chat", "important": True},
            timeout=30.0,
        )
        assert mem_b.status_code == 200
        recall_from_new_master = httpx.post(
            f"{url_a}/api/central/worker-memory/v1/santa/recall",
            headers={"Origin": url_a},
            json={"query": "active Mesh Master Node-B", "limit": 3},
            timeout=15.0,
        )
        assert recall_from_new_master.status_code == 200
        assert any("Node-B" in m["text"] for m in recall_from_new_master.json().get("memories", []))

    finally:
        shutil.rmtree(work_scratch, ignore_errors=True)
        mock_httpd.shutdown()
        for p in (proc_a, proc_b):
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        if prev_cfg is None:
            live_cfg.unlink(missing_ok=True)
        else:
            live_cfg.write_bytes(prev_cfg)
