"""cli_paths (pi/maki binaries), POST /api/pools/default-pinned, ignored_models filtering."""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_tmp_home = tempfile.TemporaryDirectory()
with mock.patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location("dashboard_server_bins", ROOT / "dashboard" / "server.py")
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)


class BinsAndDefaultPinnedTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "santawork.json"
        self.hist = self.root / "pool-changes.jsonl"
        self.config.write_text(json.dumps({"version": 7, "mode_routes": {
            "fast": {"rotation": [{"provider": "a", "model": "glm-5.3-flash"}]},
            "pinned": {"default_boss": None, "cards": [
                {"title": "rca", "names": [{"name": "rca"}], "models": [{"provider": "agy", "model": "gemini-4-argon"}]}]}}}))
        for name, value in (("CONFIG_PATH", self.config), ("POOL_HISTORY_PATH", self.hist),
                            ("_refresh_next_fast", lambda: None), ("agy_listed_models", lambda: None)):
            p = mock.patch.object(srv, name, value)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("SANTA_PI_BIN", None)
        os.environ.pop("SANTA_MAKI_BIN", None)

    def test_cli_paths_saved_resolved_and_typo_is_not_found(self) -> None:
        exe = self.root / "pi"
        exe.write_text("#!/bin/sh\n")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        base = srv.read_pool_config()["hash"]
        code, res = srv.write_pools({"fast": [{"provider": "a", "model": "glm-5.3-flash"}]}, base, "save",
                                    cli_paths={"pi": str(exe), "maki": str(self.root / "nope")})
        self.assertEqual(code, 200, res)
        self.assertIn(f"cli_paths.pi: auto -> {exe}", res["changes"])
        cfg = res["config"]
        self.assertEqual(cfg["cli_paths"], {"pi": str(exe), "maki": str(self.root / "nope")})
        self.assertEqual(cfg["resolved_cli_paths"], {"pi": str(exe), "maki": ""})
        self.assertTrue(cfg["pi_found"])
        self.assertFalse(cfg["maki_found"])  # explicit typo never falls back to PATH
        base = cfg["hash"]
        code, res = srv.write_pools({"fast": []}, base, "save", cli_paths={"pi": "a\nb"})
        self.assertEqual(code, 400)
        code, res = srv.write_pools({"fast": []}, base, "save", cli_paths="x")
        self.assertEqual(code, 400)

    def test_default_pinned_validates_card_and_logs(self) -> None:
        code, res = srv.write_default_pinned({"default_pinned": "ghost"})
        self.assertEqual(code, 400)
        code, res = srv.write_default_pinned({"default_boss": "rca"})
        self.assertEqual((code, res["default_pinned"], res["cards"]), (200, "rca", ["rca"]))
        self.assertEqual(json.loads(self.config.read_text())["mode_routes"]["pinned"]["default_boss"], "rca")
        self.assertEqual(res["hash"], srv.read_pool_config()["hash"])
        code, res = srv.write_default_pinned({"default_pinned": None})
        self.assertIsNone(res["default_pinned"])
        last = json.loads(self.hist.read_text().splitlines()[-1])
        self.assertEqual(last["changes"], ["pinned: default_pinned rca -> none"])

    def test_ignored_models_are_skipped(self) -> None:
        prov = {"id": "glm", "enabled": True, "models": ["m1", "m2"], "ignored_models": ["m2"]}
        with mock.patch.object(srv.provider_gateway, "custom_providers", return_value=[prov]), \
                mock.patch.object(srv, "cli_catalog", return_value=([], [])):
            self.assertEqual([m["model"] for m in srv.model_catalog()["swarm"]], ["m1"])


if __name__ == "__main__":
    unittest.main()
