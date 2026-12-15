"""Req 6 checks: 100%-English UI in scope files, Mesh→Network wording, skill clear actions,
Jev config defaults + fake-transport probe, tunnel manager with mocked tailscale/cloudflared."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "dashboard"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import jev_config
import svc_settings
import svc_skills
import tunnel_manager

THAI = re.compile(r"[\u0e00-\u0e7f]")
SCOPE_UI = ["dashboard/v2/static/tabs/skills.js", "dashboard/v2/static/tabs/codeindex.js",
            "dashboard/v2/static/tabs/mesh.js", "dashboard/central/memory_reorganizer.py",
            "blueprint/server.py", "blueprint/static/index.html", "blueprint/static/login.html",
            "dashboard/v2/static/tabs/settings.js"]


def _temp_env():
    home = tempfile.TemporaryDirectory()
    os.environ["HOME"] = home.name
    os.environ["SANTAWORK_HOME"] = str(Path(home.name) / ".santawork")
    os.environ["SANTAWORK_PORT"] = "19898"
    return home


class TestEnglishUi(unittest.TestCase):
    def test_zero_thai_in_scope_files(self):
        for rel in SCOPE_UI:
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIsNone(THAI.search(text), f"Thai characters remain in {rel}")

    def test_mesh_renamed_to_network(self):
        text = (REPO_ROOT / "dashboard/v2/static/tabs/mesh.js").read_text(encoding="utf-8")
        self.assertIn('title: "Network & Master"', text)
        self.assertIn('group: "Network"', text)
        self.assertIn("Multi-machine SantaWork network:", text)
        self.assertIn('"Join Network"', text)
        self.assertIn('"Leave Network"', text)
        self.assertIn('"Network Nodes"', text)
        self.assertIn('"Not in a network"', text)
        self.assertIn('id: "mesh"', text)          # route id unchanged
        self.assertIn('API = "/api/mesh/"', text)  # backend route unchanged

    def test_skills_status_tips_are_english(self):
        text = (REPO_ROOT / "dashboard/v2/static/tabs/skills.js").read_text(encoding="utf-8")
        self.assertIn("tip:", text)
        self.assertNotRegex(text, r"(?<![A-Za-z])th\s*:")


class TestSkillsClear(unittest.TestCase):
    def setUp(self):
        self.home = _temp_env()
        svc_skills._reset_caches()

    def tearDown(self):
        svc_skills._reset_caches()
        self.home.cleanup()

    def _write_transcript(self, mark: str) -> None:
        root = Path(os.environ["HOME"]) / ".claude" / "projects" / "p1"
        root.mkdir(parents=True, exist_ok=True)
        rec = {"type": "attachment", "timestamp": "2026-12-15T10:00:00.000Z",
               "attachment": {"hookEvent": "UserPromptSubmit",
                              "content": f"--- {mark} ---", "stdout": ""}}
        (root / "s.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")

    def test_inject_mark_rejects_legacy_claude_marker(self):
        self.assertIsNone(svc_skills._INJECT_MARK.search("[SantaClaude Active Skill: old (score 0.9)]"))
        self.assertTrue(svc_skills._INJECT_MARK.search("[SantaWork Active Skill: foo:bar (score 0.62)]"))

    def test_skill_roots_clean_by_default(self):
        labels = [label for label, _ in svc_skills._skill_roots()]
        self.assertEqual(labels, ["own", "learned"])
        with patch.dict(os.environ, {"SANTAWORK_SCAN_HARNESS_SKILLS": "1"}):
            labels = [label for label, _ in svc_skills._skill_roots()]
        self.assertIn("claude", labels)

    def test_clear_stats_and_clear_central_zero_out(self):
        mark = "[SantaWork Active Skill: demo (score 0.9)]"
        self._write_transcript(mark)
        home = Path(os.environ["SANTAWORK_HOME"])
        (home / "skills" / "learned").mkdir(parents=True, exist_ok=True)
        (home / "skills" / "learned" / "demo.md").write_text("x", encoding="utf-8")
        (home / "skill-sync-state.json").write_text('{"demo": "aa"}', encoding="utf-8")
        # with a pre-SantaWork baseline every recorded injection counts…
        svc_skills._write_stats_reset()
        (home / "skill-stats.json").write_text(json.dumps({"reset_at": 0.0}), encoding="utf-8")
        svc_skills._reset_caches()
        self.assertEqual(svc_skills._jit_usage(30)["injected"], 1)
        # …clear_stats moves the baseline to now: 0 injections, and the file is created/reset
        code, res = svc_skills.handle_post("clear_stats", {})
        self.assertEqual(code, 200)
        self.assertGreater(res["reset_at"], 0)
        svc_skills._reset_caches()
        self.assertEqual(svc_skills._jit_usage(30)["injected"], 0)
        # clear_central wipes central (via clear_all RPC), sync state and learned skills
        calls = []
        with patch.object(svc_skills, "_rpc", lambda action, payload, **kw: (calls.append((action, payload)) or {"status": "ok", "deleted": 7})):
            code, res = svc_skills.handle_post("clear_central", {})
        self.assertEqual(code, 200)
        self.assertEqual(res["deleted"], 7)
        self.assertEqual(calls, [("clear_all", {})])
        self.assertFalse((home / "skill-sync-state.json").exists())
        self.assertEqual(list((home / "skills" / "learned").glob("*.md")), [])
        svc_skills._reset_caches()
        self.assertEqual(svc_skills._jit_usage(30)["injected"], 0)

    def test_stats_file_atomically_created_on_first_read(self):
        home = Path(os.environ["SANTAWORK_HOME"])
        self.assertFalse((home / "skill-stats.json").exists())
        baseline = svc_skills._reset_at()
        self.assertTrue((home / "skill-stats.json").exists())
        self.assertAlmostEqual(json.loads((home / "skill-stats.json").read_text())["reset_at"], baseline, places=3)


class TestSettingsPreferences(unittest.TestCase):
    def setUp(self):
        self.home = _temp_env()
        self.cfg = Path(self.home.name) / "santawork.json"

    def tearDown(self):
        self.home.cleanup()

    def _overview(self):
        with patch.object(svc_settings, "config_path", lambda: self.cfg), \
             patch.object(svc_settings, "svc_json", lambda *a, **k: {}), \
             patch.object(tunnel_manager, "find_tailscale", lambda: ""), \
             patch.object(tunnel_manager, "find_cloudflared", lambda: ""):
            return svc_settings.handle_get("overview", {})

    def test_response_language_default_english_and_roundtrip(self):
        code, data = self._overview()
        self.assertEqual(code, 200)
        self.assertEqual(data["preferences"]["response_language"], "English")
        self.assertIn("Thai", data["preferences"]["supported_languages"])
        self.assertTrue(data["mod_connect"]["local_url"].startswith("http://127.0.0.1:"))
        self.assertIn("install-plugin.sh", data["mod_connect"]["install_cmd"])
        self.assertIn("access_token", data["remote_auth"])
        with patch.object(svc_settings, "config_path", lambda: self.cfg):
            code, res = svc_settings.handle_post("preferences", {"response_language": "Thai"})
        self.assertEqual(code, 200)
        code, data = self._overview()
        self.assertEqual(data["preferences"]["response_language"], "Thai")


class TestJevConfig(unittest.TestCase):
    def setUp(self):
        self.home = _temp_env()
        self.cfg = Path(self.home.name) / "santawork.json"

    def tearDown(self):
        self.home.cleanup()

    def test_default_is_opencode_free(self):
        pub = jev_config.get_jev_public(self.cfg)
        self.assertEqual(pub["model"], "jev-1.13-free")
        self.assertEqual(pub["provider"], "opencode")
        self.assertEqual(pub["endpoint"], "https://opencode.ai/zen/v1/systemone")
        self.assertNotIn("api_key", pub)

    def test_save_presets_and_validation(self):
        saved = jev_config.save_jev_config(self.cfg, {"provider": "vercel"})
        self.assertEqual(saved["model"], "typesafe-ai/jev")
        saved = jev_config.save_jev_config(self.cfg, {"provider": "typesafe"})
        self.assertEqual(saved["model"], "jev-latest")
        with self.assertRaises(ValueError):
            jev_config.save_jev_config(self.cfg, {"provider": "custom", "endpoint": "ftp://x/systemone", "model": "m"})
        saved = jev_config.save_jev_config(self.cfg, {"provider": "custom",
                                                      "endpoint": "https://jev.example/systemone", "model": "m1"})
        self.assertEqual(saved["endpoint"], "https://jev.example/systemone")

    def test_test_jev_with_fake_transport(self):
        jev_config.save_jev_config(self.cfg, {"provider": "opencode"})
        seen = {}

        class FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"job": {"choice": "code", "probability": 0.91}}

        class FakeClient:
            def __init__(self, **kw):
                seen["client_kw"] = kw

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, json=None, headers=None):
                seen["url"], seen["payload"], seen["headers"] = url, json, headers
                return FakeResp()

        with patch.object(jev_config.httpx, "Client", FakeClient):
            res = jev_config.test_jev(self.cfg)
        self.assertTrue(res["ok"])
        self.assertEqual(res["choice"], "code")
        self.assertEqual(res["probability"], 0.91)
        self.assertEqual(res["model"], "jev-1.13-free")
        self.assertEqual(seen["url"], "https://opencode.ai/zen/v1/systemone")
        self.assertEqual(seen["headers"]["Authorization"], "Bearer public")  # OpenCode free tier
        self.assertEqual(seen["payload"]["questions"]["job"]["type"], "choice")

    def test_test_jev_reports_errors(self):
        jev_config.save_jev_config(self.cfg, {"provider": "opencode"})

        class Boom:
            def __init__(self, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, *a, **kw):
                raise jev_config.httpx.ConnectError("refused")

        with patch.object(jev_config.httpx, "Client", Boom):
            res = jev_config.test_jev(self.cfg)
        self.assertFalse(res["ok"])
        self.assertIn("refused", res["error"])


class TestTunnelManager(unittest.TestCase):
    def setUp(self):
        self.home = _temp_env()
        self.mgr = tunnel_manager.TunnelManager()

    def tearDown(self):
        self.home.cleanup()

    def test_tailscale_status_parsing(self):
        status = {"BackendState": "Running",
                  "Self": {"UserID": 1, "DNSName": "box.tailnet.ts.net."},
                  "User": {"1": {"LoginName": "me@example.com"}},
                  "AuthURL": "https://login.tailscale.com/a/xyz"}

        class FakeRun:
            def __init__(self, *a, **kw):
                self.stdout, self.stderr, self.returncode = json.dumps(status), "", 0

        with patch.object(tunnel_manager, "find_tailscale", lambda: "/fake/tailscale"), \
             patch.object(tunnel_manager.subprocess, "run", FakeRun):
            info = self.mgr.tailscale_status()
        self.assertTrue(info["installed"])
        self.assertEqual(info["account"], "me@example.com")
        self.assertEqual(info["dns_name"], "box.tailnet.ts.net")
        self.assertEqual(info["funnel_url"], "https://box.tailnet.ts.net")
        self.assertEqual(info["auth_url"], "https://login.tailscale.com/a/xyz")

    def test_quick_tunnel_url_extraction_and_sync(self):
        url = "https://quick-test.trycloudflare.com"
        self.assertEqual(tunnel_manager.extract_trycloudflare("INF | visit " + url + " now"), url)
        self.assertEqual(tunnel_manager.extract_trycloudflare("nothing here"), "")

        class FakeProc:
            pid = 4242

            def __init__(self, *a, **kw):
                self.stdout = iter([b"INF | Your quick Tunnel has been created! Visit it at " + url.encode() + b"\n"])

            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        with patch.object(tunnel_manager, "find_cloudflared", lambda: "/fake/cloudflared"), \
             patch.object(tunnel_manager.subprocess, "Popen", FakeProc):
            res = self.mgr.start_cloudflare(19898, {})
            self.assertTrue(res["ok"])
            self.assertEqual(res["mode"], "quick")
            self.mgr._reader.join(timeout=5)
        self.assertEqual(self.mgr._quick_url, url)
        state = json.loads((Path(os.environ["SANTAWORK_HOME"]) / "tunnel.json").read_text())
        self.assertEqual(state["public_url"], url)
        self.assertEqual(state["provider"], "cloudflare")
        auth = json.loads((Path(os.environ["SANTAWORK_HOME"]) / "server-auth.json").read_text())
        self.assertEqual(auth["public_url"], url)

    def test_configure_validation(self):
        with self.assertRaises(ValueError):
            self.mgr.configure({"provider": "bogus"})
        with self.assertRaises(ValueError):
            self.mgr.configure({"cloudflare_mode": "bogus"})
        state = self.mgr.configure({"provider": "cloudflare", "auto_start": True, "cloudflare_mode": "token",
                                    "cloudflare_token": "tok"})
        self.assertTrue(state["auto_start"])
        self.assertEqual(state["cloudflare_token"], "tok")


if __name__ == "__main__":
    unittest.main()
