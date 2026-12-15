"""Gateway model ids must remain distinct from worker CLI providers in pool config."""
from __future__ import annotations

import importlib.util
import io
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
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".claude" / "settings.json").write_text(json.dumps({
            "env": {"ANTHROPIC_BASE_URL": "https://gateway.example", "ANTHROPIC_AUTH_TOKEN": "test"},
        }))
        self.config = self.root / "santaclaude.json"
        self.config.write_text(json.dumps({
            "mode_routes": {"fast": {"rotation": [{"provider": "glm", "model": "glm-5.3-flash", "weight": 1}]}},
        }))
        self.old = (srv.CONFIG_PATH, srv._catalog_cache.copy(), Path.home)
        srv.CONFIG_PATH = self.config
        srv._catalog_cache.update(at=0.0, data=None)
        self._home = patch("pathlib.Path.home", return_value=self.home)
        self._home.start()

    def tearDown(self) -> None:
        self._home.stop()
        srv.CONFIG_PATH, srv._catalog_cache, _ = self.old
        self.tmp.cleanup()

    def test_gateway_catalog_uses_a_provider_and_prefix_subgroup(self) -> None:
        ids = ["glm/glm-5.3-flash", "vercel/xai/grok-4.7", "xai/grok-4.7-mini", "mmg/some-model", "plain-model",
               "remote2-mlxserve/Qwen3.8-Flash-Next-Uncensored-MLX-Serve-4bit", "ucllm/Qwen3.8-32B-Instruct"]
        payload = {"data": [{"id": model} for model in ids]}
        with patch.object(srv.urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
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
        payload = json.dumps({"data": [{"id": mid} for mid in ids]}).encode()
        with patch.object(srv.svc_chat, "load_chat_hidden_models", return_value=set()), \
                patch.object(srv, "cli_catalog", return_value=([], [])), \
                patch.object(srv.urllib.request, "urlopen", return_value=io.BytesIO(payload)) as fetch:
            catalog = srv._fetch_model_catalog()
        self.assertIsNone(catalog["error"])
        self.assertTrue(fetch.call_args.args[0].full_url.endswith("/v1/models"))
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
        self.assertTrue(items["vercel/anthropic/claude-test"]["pi_only"])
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
        payload = json.dumps({"data": [{"id": mid} for mid in ids]}).encode()
        with patch.object(srv.svc_chat, "CHAT_HIDDEN_MODELS_PATH", hidden, create=True), \
                patch.object(srv, "cli_catalog", return_value=([], [])), \
                patch.object(srv.urllib.request, "urlopen", side_effect=lambda *a, **kw: io.BytesIO(payload)):
            self.assertEqual([m["id"] for m in srv.model_catalog()["swarm"]], kept)
            hidden.write_text('{"hidden": []}')
            self.assertEqual([m["id"] for m in srv.model_catalog()["swarm"]], kept)
            srv._catalog_cache.update(at=0.0, data=None)
            self.assertEqual([m["id"] for m in srv.model_catalog()["swarm"]],
                             sorted(kept + ["mmf/mimo-auto", "vercel/alibaba/qwen3-max"]))

    def test_catalog_unavailable_hidden_file(self) -> None:
        hidden = self.root / "chat_hidden_models.json"
        ids = ["mmf/mimo-auto", "normal/model"]
        payload = json.dumps({"data": [{"id": mid} for mid in ids]}).encode()
        for contents in (None, "{", "[]", '{"hidden": "model"}', '{"hidden": ["model", 1]}'):
            with self.subTest(contents=contents):
                if contents is not None:
                    hidden.write_text(contents)
                srv._catalog_cache.update(at=0.0, data=None)
                with patch.object(srv.svc_chat, "CHAT_HIDDEN_MODELS_PATH", hidden, create=True), \
                        patch.object(srv, "cli_catalog", return_value=([], [])), \
                        patch.object(srv.urllib.request, "urlopen", return_value=io.BytesIO(payload)), \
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
        payload = json.dumps({"data": [{"id": mid} for mid in ids]}).encode()
        with patch.object(srv.svc_chat, "CHAT_HIDDEN_MODELS_PATH", hidden, create=True), \
                patch.object(srv, "cli_catalog", return_value=([], [])), \
                patch.object(srv.urllib.request, "urlopen", return_value=io.BytesIO(payload)):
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
                    {"provider": "muse", "model": "muse-wonder-1.0"}]}]},
            },
        }))
        with patch.object(srv, "_cli_path", return_value="/usr/bin/mock-cli"), \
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
        for m in clis:
            self.assertEqual(m["pool_provider"], m["provider"])
            self.assertIn(m["pool_provider"], ("agy", "muse"))
            self.assertTrue(m["usable"])
            self.assertNotIn("/", m["model"])  # CLI ids are plain names, never 9router "provider/model" ids

    def test_pool_config_read_normalizes_gateway_provider_without_writing(self) -> None:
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

    def test_save_normalizes_gateway_provider_and_rejects_normalized_duplicates(self) -> None:
        base = srv.read_pool_config()["hash"]
        code, result = srv.write_pools({
            "fast": [{"provider": "glm", "model": "glm-5.3-flash", "weight": 1}],
        }, base, "save")
        self.assertEqual(code, 200, result)
        saved = json.loads(self.config.read_text())
        self.assertEqual(saved["mode_routes"]["fast"]["rotation"][0]["provider"], "a")

        base = srv.read_pool_config()["hash"]
        code, result = srv.write_pools({
            "fast": [
                {"provider": "a", "model": "glm-5.3-flash", "weight": 1},
                {"provider": "glm", "model": "glm-5.3-flash", "weight": 2},
            ],
        }, base, "save")
        self.assertEqual(code, 400)
        self.assertTrue(any("duplicated after provider normalization" in error for error in result["errors"]), result)


if __name__ == "__main__":
    unittest.main()
