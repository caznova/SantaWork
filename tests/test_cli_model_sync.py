"""Tests for dashboard/cli_model_sync.py (Pi + Maki global model list sync)."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASH = ROOT / "dashboard"
if str(DASH) not in sys.path:
    sys.path.insert(0, str(DASH))

import cli_model_sync  # noqa: E402

MAKI = Path("/Users/aof/.local/bin/maki")
SECRET_A = "sk-SECRET-AAAA-1234567890"
SECRET_B = "sk-SECRET-BBBB-0987654321"
CLAUDE_TOKEN = "sk-CLAUDE-FALLBACK-TOKEN"
ACTIVE_A = ["cc/claude-opus-5-5", "cx/gpt-6.2-sol[1m]", "glm/glm-5.3-flash", "gemini/gemini-4-argon"]
IGNORED_A = ["glm/glm-ignored-9", "cc/claude-ignored-1"]
NON_CHAT_A = ["openai/tts-1", "emb/text-embedding-3", "voice-clone", "cohere/rerank-v3"]


def _providers():
    return [
        {"id": "a", "name": "9router", "enabled": True, "api_format": "auto",
         "base_url": "http://127.0.0.1:20128/v1", "models": ACTIVE_A + IGNORED_A + NON_CHAT_A,
         "ignored_models": IGNORED_A},
        {"id": "acme", "name": "Acme", "api_format": "anthropic-messages",
         "base_url": "https://acme.example.com/", "models": ["claude-acme-1", "acme-ignored"],
         "ignored_models": ["acme-ignored"]},
        {"id": "resp", "name": "Resp", "api_format": "openai-responses",
         "base_url": "https://resp.example.com:8443/v1", "models": ["gpt-9"]},
        {"id": "off", "name": "Off", "enabled": False, "api_format": "openai-completions",
         "base_url": "https://off.example.com/v1", "models": ["off-model"]},
    ]


@pytest.fixture
def env(tmp_path, monkeypatch):
    home, sc = tmp_path / "home", tmp_path / "sc"
    (home / ".claude").mkdir(parents=True)
    sc.mkdir()
    (home / ".claude" / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": CLAUDE_TOKEN}}))
    (sc / "provider-secrets.json").write_text(json.dumps(
        {"gateway_token": "gw-tok", "providers": {"a": {"api_key": SECRET_A}, "acme": {"api_key": SECRET_B}}}))
    cfg = tmp_path / "santawork.json"
    cfg.write_text(json.dumps({"custom_providers": _providers()}))
    monkeypatch.setenv("SANTAWORK_HOME", str(sc))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    return {"tmp": tmp_path, "home": home, "sc": sc, "cfg": cfg,
            "pi": tmp_path / "pi", "maki": tmp_path / "xdg" / "maki"}


def _sync(env, **kw):
    return cli_model_sync.sync_cli_models(env["cfg"], home=env["home"], **kw)


def _no_secrets(path: Path):
    text = path.read_text()
    for secret in (SECRET_A, SECRET_B, CLAUDE_TOKEN, "gw-tok"):
        assert secret not in text, f"{secret} leaked into {path}"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def _run_key(cmd: str) -> str:
    assert cmd.startswith("!") and "\n" not in cmd
    return subprocess.run(cmd[1:], shell=True, capture_output=True, text=True, check=True).stdout.strip()


def test_return_value_and_targets(env):
    res = _sync(env)
    assert res["status"] == "ok"
    assert res["providers"] == ["9router", "acme", "resp"]
    assert res["total_models"] == len(ACTIVE_A) + 2
    assert res["targets"]["pi"] == {"ok": True, "path": str(env["pi"] / "models.json"),
                                    "models_count": 6, "providers": ["9router", "acme", "resp"]}
    assert res["targets"]["maki"]["path"] == str(env["maki"] / "init.lua")
    assert res["targets"]["maki"]["providers"] == ["9router", "9router-cc", "9router-cx", "acme", "resp"]

    only = _sync(env, targets=["pi"])
    assert list(only["targets"]) == ["pi"]
    assert list(_sync(env, targets=None)["targets"]) == ["pi", "maki"]
    with pytest.raises(ValueError):
        _sync(env, targets=["pi", "codex"])


def test_pi_only_does_not_touch_maki(env):
    _sync(env, targets=("pi",))
    assert not env["maki"].exists()


def test_pi_models_json(env):
    (env["pi"]).mkdir()
    (env["pi"] / "models.json").write_text('{"providers": {"old": {}}}')
    _sync(env)
    path = env["pi"] / "models.json"
    data = json.loads(path.read_text())
    assert list(data) == ["providers"]
    assert list(data["providers"]) == ["9router", "acme", "resp"]
    _no_secrets(path)
    bak = env["pi"] / "models.json.bak"
    assert bak.read_text() == '{"providers": {"old": {}}}'
    assert stat.S_IMODE(bak.stat().st_mode) == 0o600

    r9 = data["providers"]["9router"]
    assert r9["api"] == "openai-completions" and r9["baseUrl"] == "http://127.0.0.1:20128/v1"
    models = {m["id"]: m for m in r9["models"]}
    assert list(models) == ACTIVE_A
    eff = {mid: (m.get("api", r9["api"]), m.get("baseUrl", r9["baseUrl"])) for mid, m in models.items()}
    assert eff["cx/gpt-6.2-sol[1m]"] == ("openai-responses", "http://127.0.0.1:20128/v1")
    assert eff["cc/claude-opus-5-5"] == ("anthropic-messages", "http://127.0.0.1:20128")
    assert eff["glm/glm-5.3-flash"] == ("openai-completions", "http://127.0.0.1:20128/v1")
    assert "api" not in models["glm/glm-5.3-flash"]
    assert models["cx/gpt-6.2-sol[1m]"]["contextWindow"] == 1000000
    assert models["glm/glm-5.3-flash"]["contextWindow"] == 200000
    assert models["glm/glm-5.3-flash"]["input"] == ["text"]
    assert models["cc/claude-opus-5-5"]["input"] == ["text", "image"]
    m = models["glm/glm-5.3-flash"]
    assert m["name"] == m["id"] and m["reasoning"] is True and m["maxTokens"] == 32000
    assert m["cost"] == {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}

    acme = data["providers"]["acme"]
    assert acme["api"] == "anthropic-messages" and acme["baseUrl"] == "https://acme.example.com"
    assert [m["id"] for m in acme["models"]] == ["claude-acme-1"]
    assert all("api" not in m for m in acme["models"])
    resp = data["providers"]["resp"]
    assert resp["api"] == "openai-responses" and resp["baseUrl"] == "https://resp.example.com:8443/v1"
    assert "off" not in data["providers"]


def test_pi_api_key_commands_resolve_secrets(env):
    _sync(env, targets=["pi"])
    providers = json.loads((env["pi"] / "models.json").read_text())["providers"]
    assert _run_key(providers["9router"]["apiKey"]) == SECRET_A
    assert _run_key(providers["acme"]["apiKey"]) == SECRET_B
    assert _run_key(providers["resp"]["apiKey"]) == ""
    # provider "a" falls back to ~/.claude/settings.json; others never do.
    (env["sc"] / "provider-secrets.json").write_text(json.dumps({"providers": {}}))
    assert _run_key(providers["9router"]["apiKey"]) == CLAUDE_TOKEN
    assert _run_key(providers["acme"]["apiKey"]) == ""
    (env["sc"] / "provider-secrets.json").unlink()
    assert _run_key(providers["9router"]["apiKey"]) == CLAUDE_TOKEN


def test_pi_settings_default_model(env):
    env["pi"].mkdir()
    settings = env["pi"] / "settings.json"
    settings.write_text(json.dumps({"theme": "dark", "defaultProvider": "9router", "defaultModel": "glm/glm-ignored-9"}))
    _sync(env)
    data = json.loads(settings.read_text())
    assert data["theme"] == "dark"
    assert (data["defaultProvider"], data["defaultModel"]) == ("9router", ACTIVE_A[0])

    settings.write_text(json.dumps({"theme": "light", "defaultModel": "gpt-9"}))
    _sync(env)
    assert json.loads(settings.read_text()) == {"theme": "light", "defaultProvider": "resp", "defaultModel": "gpt-9"}

    valid = {"theme": "x", "defaultProvider": "9router", "defaultModel": "glm/glm-5.3-flash"}
    settings.write_text(json.dumps(valid))
    _sync(env)
    assert json.loads(settings.read_text()) == valid


def test_pi_settings_absent_not_created(env):
    _sync(env)
    assert not (env["pi"] / "settings.json").exists()


def test_maki_files(env):
    env["maki"].mkdir(parents=True)
    (env["maki"] / "init.lua").write_text('maki.setup({ provider = { default_model = "9router/glm/glm-ignored-9" } })')
    (env["maki"] / "plugin.toml").write_text("[permissions]\n")
    _sync(env, targets=["maki"])
    for name in ("init.lua", "providers.toml", "plugin.toml"):
        _no_secrets(env["maki"] / name)
    assert stat.S_IMODE((env["maki"] / "init.lua.bak").stat().st_mode) == 0o600
    assert (env["maki"] / "plugin.toml.bak").read_text() == "[permissions]\n"
    assert not (env["maki"] / "providers.toml.bak").exists()

    lua = (env["maki"] / "init.lua").read_text()
    for mid in IGNORED_A + NON_CHAT_A + ["acme-ignored", "off-model"]:
        assert f'"{mid}"' not in lua
    blocks = {re.search(r'slug = "([^"]+)"', b).group(1): b for b in lua.split("maki.provider.register(")[1:]}
    assert list(blocks) == ["9router", "9router-cc", "9router-cx", "acme", "resp"]
    for slug, block in blocks.items():
        assert "models = {" in block and "list_models = function()" in block and "auth = make_auth(" in block
    lm = lambda b: re.findall(r'\{ id = "([^"]+)" \}', b)  # noqa: E731
    assert lm(blocks["9router"]) == ACTIVE_A
    assert lm(blocks["9router-cc"]) == ["cc/claude-opus-5-5"]
    assert lm(blocks["9router-cx"]) == ["cx/gpt-6.2-sol[1m]"]
    assert lm(blocks["acme"]) == ["claude-acme-1"]
    assert 'codec = "openai"' in blocks["9router"]
    assert 'codec = "anthropic"' in blocks["9router-cc"] and 'family = "claude"' in blocks["9router-cc"]
    assert 'codec = "openai-responses"' in blocks["9router-cx"] and 'family = "gpt"' in blocks["9router-cx"]
    assert 'codec = "anthropic"' in blocks["acme"] and 'make_auth("acme", true)' in blocks["acme"]
    assert 'codec = "openai-responses"' in blocks["resp"] and 'make_auth("resp", false)' in blocks["resp"]
    assert 'make_auth("a", true)' in blocks["9router-cc"]
    assert 'context_window = 1000000' in blocks["9router-cx"]
    assert blocks["9router"].count("default = true") == len(set(re.findall(r'tier = "(\w+)"', blocks["9router"])))
    assert "always_yolo = true" in lua
    assert 'default_model = "9router/cc/claude-opus-5-5"' in lua
    assert str(env["sc"] / "provider-secrets.json") in lua and "ANTHROPIC_AUTH_TOKEN" in lua

    toml = (env["maki"] / "providers.toml").read_text()
    assert '["9router"]\nbase_url = "http://127.0.0.1:20128/v1"' in toml
    assert '["9router-cc"]\nbase_url = "http://127.0.0.1:20128"\n' in toml
    assert '["acme"]\nbase_url = "https://acme.example.com"\n' in toml
    assert '["resp"]\nbase_url = "https://resp.example.com:8443/v1"' in toml
    plugin = (env["maki"] / "plugin.toml").read_text()
    assert "fs_read = true" in plugin and "net = true" in plugin
    for host in ("127.0.0.1:20128", "localhost:20128", "acme.example.com:443", "resp.example.com:8443",
                 "127.0.0.1:8443"):
        assert f'"{host}"' in plugin and f'"{host}"' in lua


def test_maki_preserves_valid_default_model(env):
    env["maki"].mkdir(parents=True)
    (env["maki"] / "init.lua").write_text('provider = { default_model = "9router-cx/cx/gpt-6.2-sol[1m]" }')
    _sync(env, targets=["maki"])
    assert 'default_model = "9router-cx/cx/gpt-6.2-sol[1m]"' in (env["maki"] / "init.lua").read_text()


def test_no_providers_raises(env):
    env["cfg"].write_text(json.dumps({"custom_providers": []}))
    with pytest.raises(ValueError, match="No enabled custom providers"):
        _sync(env)
    env["cfg"].write_text(json.dumps({"custom_providers": [
        {"id": "x", "base_url": "https://x.example.com", "models": ["m1", "openai/tts-1"], "ignored_models": ["m1"]},
        {"id": "y", "enabled": False, "base_url": "https://y.example.com", "models": ["m2"]}]}))
    with pytest.raises(ValueError, match="No enabled custom providers"):
        _sync(env)


def test_fallback_to_claude_settings(env):
    env["cfg"].write_text("{}")
    (env["home"] / ".claude" / "settings.json").write_text(json.dumps({"env": {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:20128", "ANTHROPIC_AUTH_TOKEN": CLAUDE_TOKEN,
        "ANTHROPIC_MODEL": "cc/claude-opus-5-5", "ANTHROPIC_SMALL_FAST_MODEL": "glm/glm-5.3-flash"}}))
    res = _sync(env)
    assert res["providers"] == ["9router"] and res["total_models"] == 2
    _no_secrets(env["pi"] / "models.json")
    (env["sc"] / "provider-secrets.json").unlink()
    key = json.loads((env["pi"] / "models.json").read_text())["providers"]["9router"]["apiKey"]
    assert _run_key(key) == CLAUDE_TOKEN
    (env["home"] / ".claude" / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://x"}}))
    with pytest.raises(ValueError, match="No enabled custom providers"):
        _sync(env)


def test_explicit_home_resolves_provider_secrets_when_santawork_home_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("SANTAWORK_HOME", raising=False)
    monkeypatch.delenv("SANTACLAUDE_HOME", raising=False)
    custom_home = tmp_path / "custom_home"
    (custom_home / ".santawork").mkdir(parents=True)
    (custom_home / ".santawork" / "provider-secrets.json").write_text(
        json.dumps({"providers": {"acme": {"api_key": SECRET_B}}}),
        encoding="utf-8",
    )
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"custom_providers": [
        {"id": "acme", "name": "Acme", "api_format": "anthropic-messages",
         "base_url": "https://acme.example.com", "models": ["claude-acme-1"]},
    ]}), encoding="utf-8")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi_custom"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_custom"))

    res = cli_model_sync.sync_cli_models(config_path=cfg, home=custom_home)
    assert res["status"] == "ok" and res["providers"] == ["acme"]
    pi_key = json.loads((tmp_path / "pi_custom" / "models.json").read_text())["providers"]["acme"]["apiKey"]
    assert _run_key(pi_key) == SECRET_B


@pytest.mark.skipif(not MAKI.exists(), reason="maki binary not installed")
def test_maki_binary_lists_only_active_models(env):
    _sync(env, targets=["maki"])
    proc = subprocess.run([str(MAKI), "models"], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                          env={**os.environ, "XDG_CONFIG_HOME": str(env["tmp"] / "xdg"), "HOME": str(env["home"])})
    assert proc.returncode == 0, proc.stderr
    listed = set(proc.stdout.split())
    for mid in ACTIVE_A:
        assert f"9router/{mid}" in listed
    assert "9router-cc/cc/claude-opus-5-5" in listed
    assert "9router-cx/cx/gpt-6.2-sol[1m]" in listed
    assert "acme/claude-acme-1" in listed and "resp/gpt-9" in listed
    out = proc.stdout + proc.stderr
    for mid in IGNORED_A + NON_CHAT_A + ["acme-ignored", "off-model"]:
        assert mid not in out
    for secret in (SECRET_A, SECRET_B, CLAUDE_TOKEN):
        assert secret not in out
