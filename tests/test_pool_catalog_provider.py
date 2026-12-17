"""Gateway model ids must remain distinct from worker CLI providers in pool config."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

# server.py creates ~/.santaclaude/events.db at import; point HOME at a throwaway dir first.
_tmp_home = tempfile.TemporaryDirectory()

SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
spec = importlib.util.spec_from_file_location("dashboard_server_pool_provider", SERVER)
srv = importlib.util.module_from_spec(spec)
with patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec.loader.exec_module(srv)


class PoolCatalogProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.addCleanup(self.tmp.cleanup)
        self.config = self.root / "santawork.json"
        self.config.write_text(json.dumps({
            "mode_routes": {"fast": {"rotation": [{"provider": "a", "model": "glm-5.3-flash", "weight": 1}]}},
        }))
        for patcher in (
            patch.dict(os.environ, {"HOME": str(self.home), "SANTAWORK_HOME": str(self.home / ".santawork")}),
            patch.multiple(srv, CONFIG_PATH=self.config, POOL_HISTORY_PATH=self.root / "pool-changes.jsonl",
                           _catalog_cache={}, _refresh_next_fast=lambda: None, _trigger_mesh_sync=lambda _: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def set_gateway_models(self, models: list[str]) -> None:
        cfg = json.loads(self.config.read_text())
        cfg["custom_providers"] = [{"id": "a", "base_url": "https://gateway.example", "models": models}]
        self.config.write_text(json.dumps(cfg))

    def test_gateway_catalog_uses_a_provider_and_prefix_subgroup(self) -> None:
        ids = ["glm/glm-5.3-flash", "vercel/xai/grok-4.7", "xai/grok-4.7-mini", "mmg/some-model", "plain-model",
               "remote2-mlxserve/Qwen3.8-Flash-Next-Uncensored-MLX-Serve-4bit", "ucllm/Qwen3.8-32B-Instruct"]
        self.set_gateway_models(ids)
        catalog = srv.model_catalog()
        items = catalog["swarm"]
        self.assertEqual([(m["id"], m["pool_provider"], m["subgroup"]) for m in items], [
            ("glm/glm-5.3-flash", "a", "glm"),
            ("mmg/some-model", "a", "mmg"),
            ("plain-model", "a", ""),
            ("remote2-mlxserve/Qwen3.8-Flash-Next-Uncensored-MLX-Serve-4bit", "a", "remote2-mlxserve"),
            ("ucllm/Qwen3.8-32B-Instruct", "a", "ucllm"),
            ("vercel/xai/grok-4.7", "a", "vercel"),
            ("xai/grok-4.7-mini", "a", "xai"),
        ])
        self.assertTrue(all("group" not in m for m in items))
        # every 9router /v1/models id keeps its exact full id as the model: no prefix stripping for any provider
        self.assertEqual([m["model"] for m in items], [m["id"] for m in items])
        self.assertFalse(hasattr(srv, "CUSTOM_GATEWAY_PREFIX"))
        self.assertTrue(all(m["usable"] for m in items))
        self.assertTrue(all(m["pool_provider"] == "a" for m in items))
        print("model_catalog sample:", json.dumps(items[0], sort_keys=True))
        print("model_catalog rows:", json.dumps(items, sort_keys=True))
        self.assertEqual(len(items), len(ids))

    def test_passthrough_catalog_ids_remain_routable_in_saved_pinned_card(self) -> None:
        pinned_ids = [
            "vercel/anthropic/claude-test",
            "vercel/openai/gpt-6-astra",
            "remote2-mlxserve/Qwen3.8-Flash-Next-Uncensored-MLX-Serve-4bit",
            "remote-mlxserve/Cyber-Tiel-Coder-35B-A3B-MLX-oQ4e-MTP",
        ]
        ids = [*pinned_ids, "openrouter/google/gemini-test",
               "cx/gpt-6-astra", "ucllm/Qwen3.8-32B-Instruct-MLX", "cx/shared-model", "other/shared-model", "plain-model"]
        self.set_gateway_models(ids)
        with patch.object(srv.svc_chat, "load_chat_hidden_models", return_value=set()), \
                patch.object(srv, "cli_catalog", return_value=([], [])):
            catalog = srv._fetch_model_catalog()
        self.assertIsNone(catalog["error"])
        items = {m["id"]: m for m in catalog["swarm"]}
        entries = []
        for mid in pinned_ids:
            with self.subTest(mid=mid):
                model = items[mid]
                self.assertEqual(model["model"], mid)
                self.assertEqual(model["pool_provider"], "a")
                self.assertEqual(model["subgroup"], mid.split("/", 1)[0])
                self.assertTrue(model["usable"])
                entries.append({"provider": model["pool_provider"], "model": model["model"]})
        self.assertEqual(items["openrouter/google/gemini-test"]["model"], "openrouter/google/gemini-test")
        self.assertEqual(items["cx/gpt-6-astra"]["model"], "cx/gpt-6-astra")
        self.assertEqual(items["ucllm/Qwen3.8-32B-Instruct-MLX"]["model"], "ucllm/Qwen3.8-32B-Instruct-MLX")
        for mid in ("cx/shared-model", "other/shared-model", "plain-model"):
            self.assertEqual(items[mid]["model"], mid)
        self.assertFalse(items["vercel/anthropic/claude-test"]["pi_only"])
        self.assertTrue(items["vercel/anthropic/claude-test"]["usable"])
        self.assertEqual(catalog["claude"], [])

        current = srv.read_pool_config()
        pinned = {"jev": False, "default_job": "rca", "cards": [
            {"title": "rca", "names": [{"name": "rca"}], "models": entries},
        ]}
        with patch.object(srv, "POOL_HISTORY_PATH", self.root / "pool-changes.jsonl"), \
                patch.object(srv, "_refresh_next_fast"), \
                patch.object(srv, "agy_listed_models", return_value=None):
            code, result = srv.write_pools({"fast": current["fast"]},
                                           current["hash"], "save", pinned=pinned)
        self.assertEqual(code, 200, result)
        saved = json.loads(self.config.read_text())["mode_routes"]["pinned"]["cards"][0]["models"]
        self.assertEqual(saved, [{"provider": "a", "model": mid} for mid in pinned_ids])
        self.assertEqual(result["config"]["pinned"]["cards"][0]["models"], saved)

    def test_catalog_hidden_and_decision_ids(self) -> None:
        hidden = self.root / "chat_hidden_models.json"
        hidden.write_text(json.dumps({"hidden": ["mmf/mimo-auto", "vercel/alibaba/qwen3-max"]}))
        kept = ["cc/claude-opus-5.5", "normal/jeveux-chat", "vercel/openai/gpt-5.5"]
        ids = kept + ["mmf/mimo-auto", "vercel/alibaba/qwen3-max", "oc/jev-1.13-free",
                      "vercel/typesafe-ai/jev", "other/JEV-2", "jev"]
        self.set_gateway_models(ids)
        with patch.object(srv.svc_chat, "CHAT_HIDDEN_MODELS_PATH", hidden, create=True), \
                patch.object(srv, "cli_catalog", return_value=([], [])):
            self.assertEqual([m["id"] for m in srv.model_catalog()["swarm"]], kept)
            hidden.write_text('{"hidden": []}')
            self.assertEqual([m["id"] for m in srv.model_catalog()["swarm"]], kept)
            srv.invalidate_model_catalog()
            self.assertEqual([m["id"] for m in srv.model_catalog()["swarm"]],
                             sorted(kept + ["mmf/mimo-auto", "vercel/alibaba/qwen3-max"]))

    def test_catalog_unavailable_hidden_file(self) -> None:
        hidden = self.root / "chat_hidden_models.json"
        ids = ["mmf/mimo-auto", "normal/model"]
        self.set_gateway_models(ids)
        for contents in (None, "{", "[]", '{"hidden": "model"}', '{"hidden": ["model", 1]}'):
            with self.subTest(contents=contents):
                if contents is not None:
                    hidden.write_text(contents)
                srv.invalidate_model_catalog()
                with patch.object(srv.svc_chat, "CHAT_HIDDEN_MODELS_PATH", hidden, create=True), \
                        patch.object(srv, "cli_catalog", return_value=([], [])), \
                        self.assertLogs(srv.svc_chat.logger, level="WARNING") as logs:
                    catalog = srv.model_catalog()
                self.assertIsNone(catalog["error"])
                self.assertEqual([m["id"] for m in catalog["swarm"]], ids)
                self.assertIn("hidden models", " ".join(logs.output).lower())

    def test_non_chat_filter_is_shared_with_web_chat(self) -> None:
        # The pattern text and flags the two copies carried before they were merged into svc_chat.
        legacy = r"tts|voice|^emb/|embedding|image|whisper|rerank|(?:^|[/_.-])jev(?:$|[/_.-])"
        self.assertIs(srv.NON_CHAT, srv.svc_chat.NON_CHAT_MODELS)
        self.assertEqual(srv.NON_CHAT.pattern, legacy)
        self.assertEqual(srv.NON_CHAT.flags, re.compile(legacy, re.I).flags)
        chat = ["cc/claude-opus-5.5", "normal/jeveux-chat", "vercel/openai/gpt-5.5", "xai/grok-4.7", "emb-chat",
                "x/jevx", "glm/embed-lite"]
        non_chat = ["openai/TTS-1", "eleven/Voice-v2", "emb/bge-m3", "openai/text-EMBEDDING-3", "gemini/IMAGE-gen",
                    "openai/whisper-1", "cohere/Rerank-3", "jev", "oc/jev-1.13-free", "other/JEV-2", "vercel/typesafe-ai/jev",
                    "a_jev.b"]
        ids = chat + non_chat
        hidden = self.root / "chat_hidden_models.json"
        hidden.write_text('{"hidden": []}')
        self.set_gateway_models(ids)
        with patch.object(srv.svc_chat, "CHAT_HIDDEN_MODELS_PATH", hidden, create=True), \
                patch.object(srv, "cli_catalog", return_value=([], [])):
            pool_ids = [m["id"] for m in srv.model_catalog()["swarm"]]
            chat_ids = [m["id"] for m in srv.svc_chat.filter_chat_models([{"id": mid} for mid in ids])]
        self.assertEqual(pool_ids, sorted(chat))
        self.assertEqual(chat_ids, sorted(chat))

    def test_cli_catalog_keeps_cli_providers_and_base_names(self) -> None:
        # CLI-native models (agy/muse) are unaffected by the 9router catalog rules: pool_provider is the CLI
        # itself and pool entries keep their base names (no 9router provider/model id handling whatsoever).
        self.config.write_text(json.dumps({
            "mode_routes": {
                "fast": {"rotation": [{"provider": "agy", "model": "gemini-4-argon"}]},
                "pinned": {"cards": [{"title": "rca", "names": [{"name": "rca"}], "models": [
                    {"provider": "agy", "model": "claude-opus-5-5"},
                    {"provider": "muse", "model": "muse-wonder-1.0"},
                    {"provider": "codex", "model": "unlisted-high"}]}]},
            },
        }))
        with patch.object(srv, "_cli_path", return_value="/usr/bin/mock-cli"), \
                patch.object(srv.provider_gateway, "discover_claude_models", return_value=[("opus", "Opus")]), \
                patch.object(srv.provider_gateway, "discover_codex_models", return_value=[("gpt-high", "GPT High")]), \
                patch.object(srv, "_agy_cli_models", return_value=({"gemini-4-argon-high": "Gemini 4 Argon (High)"}, None)):
            clis, errors = srv.cli_catalog()
        self.assertEqual(errors, [])
        rows = {m["id"]: m for m in clis}
        self.assertEqual(rows["agy/gemini-4-argon-high"],
                         {"id": "agy/gemini-4-argon-high", "provider": "agy", "pool_provider": "agy",
                          "model": "gemini-4-argon-high", "label": "Gemini 4 Argon (High)", "usable": True})
        # pool entries the CLI listing does not cover are listed unchanged, as their base names
        self.assertEqual(rows["agy/claude-opus-5-5"]["pool_provider"], "agy")
        self.assertEqual(rows["agy/claude-opus-5-5"]["model"], "claude-opus-5-5")
        self.assertEqual(srv.base_model(rows["agy/claude-opus-5-5"]["model"], "agy"), "claude-opus-5-5")
        self.assertEqual(rows["muse/muse-wonder-1.0-low"]["pool_provider"], "muse")
        self.assertEqual(rows["claude/opus"]["label"], "Opus")
        self.assertEqual(rows["codex/gpt-high"]["label"], "GPT High")
        self.assertEqual(rows["codex/unlisted-high"]["model"], "unlisted-high")
        self.assertEqual(srv.base_model("gpt-high", "codex"), "gpt-high")
        for m in clis:
            self.assertEqual(m["pool_provider"], m["provider"])
            self.assertIn(m["pool_provider"], ("agy", "muse", "claude", "codex"))
            self.assertTrue(m["usable"])
            self.assertNotIn("/", m["model"])  # CLI ids are plain names, never 9router "provider/model" ids

    def test_pool_config_read_preserves_gateway_provider_without_writing(self) -> None:
        before = self.config.read_bytes()
        self.assertEqual(srv.read_pool_config()["fast"][0]["provider"], "a")
        self.assertEqual(self.config.read_bytes(), before)

        httpd = srv._ThreadedServer(("127.0.0.1", 0), srv.SantaDashboardHandler)
        thread = srv.threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{httpd.server_address[1]}/api/pools/config"
            with urllib.request.urlopen(url, timeout=10) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read())["fast"][0]["provider"], "a")
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)
        self.assertEqual(self.config.read_bytes(), before)

    def test_save_preserves_custom_provider_ids_and_rejects_duplicate_models(self) -> None:
        cfg = json.loads(self.config.read_text())
        cfg["custom_providers"] = [{"id": "glm", "base_url": "https://gateway.example", "models": ["glm-5.3-flash"]}]
        self.config.write_text(json.dumps(cfg))
        base = srv.read_pool_config()["hash"]
        code, result = srv.write_pools({
            "fast": [{"provider": "glm", "model": "glm-5.3-flash", "weight": 1}],
        }, base, "save")
        self.assertEqual(code, 200, result)
        saved = json.loads(self.config.read_text())
        self.assertEqual(saved["mode_routes"]["fast"]["rotation"][0]["provider"], "glm")

        base = srv.read_pool_config()["hash"]
        code, result = srv.write_pools({
            "fast": [
                {"provider": "glm", "model": "glm-5.3-flash", "weight": 1},
                {"provider": "glm", "model": "glm-5.3-flash", "weight": 2},
            ],
        }, base, "save")
        self.assertEqual(code, 400)
        self.assertTrue(any("listed twice" in error for error in result["errors"]), result)


if __name__ == "__main__":
    unittest.main()
