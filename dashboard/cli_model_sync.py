"""Sync SantaWork's active Custom Providers (minus ignored / non-chat models) into the global model lists of
the Pi (~/.pi/agent/models.json) and Maki (~/.config/maki/{init.lua,providers.toml,plugin.toml}) CLIs.

Never writes API keys: both CLIs resolve tokens at request time from ~/.santawork/provider-secrets.json
(fallback ~/.claude/settings.json env.ANTHROPIC_AUTH_TOKEN for the default gateway provider "a").
"""
from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
import urllib.parse
from pathlib import Path

if __package__:
    from . import provider_gateway, svc_common
else:
    import provider_gateway
    import svc_common

TARGETS = ("pi", "maki")
NON_CHAT = re.compile(r"(?:^|/)(?:tts|voice|whisper|emb|embedding|embeddings|rerank|moderation)(?:$|[-_/])", re.I)
VISION = re.compile(r"claude|gpt|gemini|kimi|grok|vl|vision", re.I)
OPENAI_RESPONSES = re.compile(r"^(?:(?:cx|openai)/)?(?:gpt-|o[134]-|codex)", re.I)
ANTHROPIC = re.compile(r"^(?:(?:cc|anthropic)/|claude)", re.I)
# ponytail: name-based tier heuristic; add an explicit per-model tier in custom_providers if this misfiles models.
WEAK = re.compile(r"haiku|flash|mini|nano|lite|small|fast", re.I)
STRONG = re.compile(r"opus|ultra|max|large|sol|terra|astra|argon|-pro\b", re.I)
FALLBACK_MODEL_KEYS = ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                       "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL")
NO_MODELS = "No enabled custom providers or models configured in SantaWork"


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _backup_write(path: Path, text: str) -> None:
    if path.is_file():
        _write(path.with_name(path.name + ".bak"), path.read_text(encoding="utf-8"))
    _write(path, text)


def _providers(config_path, home: Path) -> list[dict]:
    if provider_gateway.has_configured_providers(config_path):
        raw = [p for p in provider_gateway.custom_providers(config_path) if p.get("enabled", True)]
    else:
        env = _read_json(home / ".claude" / "settings.json").get("env") or {}
        base = env.get("ANTHROPIC_BASE_URL") if isinstance(env, dict) else None
        if not isinstance(base, str) or not base.strip():
            raise ValueError(NO_MODELS)
        models = [env[k] for k in FALLBACK_MODEL_KEYS if isinstance(env.get(k), str) and env[k].strip()]
        raw = [{"id": "a", "name": "9router", "base_url": base.strip(), "api_format": "auto", "models": models}]
    out = []
    for p in raw:
        models = list(dict.fromkeys(m for m in p.get("models") or [] if isinstance(m, str) and not NON_CHAT.search(m)))
        if not models or not isinstance(p.get("base_url"), str):
            continue
        out.append({
            "orig_id": p["id"],
            "slug": "9router" if p["id"] == "a" else p["id"],
            "name": str(p.get("name") or p["id"]),
            "base": p["base_url"].strip().rstrip("/").removesuffix("/v1"),
            "api_format": provider_gateway.API_FORMATS.get(p.get("api_format"), "openai-completions"),
            "models": models,
        })
    if not out:
        raise ValueError(NO_MODELS)
    return out


# ---------------------------------------------------------------- Pi

def _pi_key_command(orig_id: str, secrets: Path, claude: Path) -> str:
    script = (
        "import json\n"
        "def r(p):\n"
        " try:\n  d=json.load(open(p))\n  return d if isinstance(d,dict) else {}\n"
        " except Exception:\n  return {}\n"
        f"k=((r({str(secrets)!r}).get('providers') or {{}}).get({orig_id!r}) or {{}}).get('api_key') or ''\n"
        + (f"k=k or (r({str(claude)!r}).get('env') or {{}}).get('ANTHROPIC_AUTH_TOKEN') or ''\n" if orig_id == "a" else "")
        + "print(k)\n"
    )
    return "!/usr/bin/python3 -c " + shlex.quote(f"exec({script!r})")


def _pi_provider(p: dict, secrets: Path, claude: Path) -> dict:
    fmt, base = p["api_format"], p["base"]
    api = fmt if fmt in ("anthropic-messages", "openai-responses") else "openai-completions"
    models = []
    for mid in p["models"]:
        m = {
            "id": mid, "name": mid, "reasoning": True,
            "input": ["text", "image"] if VISION.search(mid) else ["text"],
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            "contextWindow": 1000000 if "[1m]" in mid else 200000,
            "maxTokens": 32000,
        }
        if fmt == "auto" and OPENAI_RESPONSES.match(mid):
            m.update(api="openai-responses", baseUrl=base + "/v1")
        elif fmt == "auto" and ANTHROPIC.match(mid):
            m.update(api="anthropic-messages", baseUrl=base)
        models.append(m)
    return {
        "baseUrl": base if api == "anthropic-messages" else base + "/v1",
        "api": api,
        "apiKey": _pi_key_command(p["orig_id"], secrets, claude),
        "models": models,
    }


def _sync_pi(providers: list[dict], home: Path, secrets: Path) -> dict:
    pi_dir = Path(os.environ.get("PI_CODING_AGENT_DIR") or home / ".pi" / "agent")
    claude = home / ".claude" / "settings.json"
    out = {p["slug"]: _pi_provider(p, secrets, claude) for p in providers}
    path = pi_dir / "models.json"
    _backup_write(path, json.dumps({"providers": out}, indent=2, ensure_ascii=False) + "\n")
    settings_path = pi_dir / "settings.json"
    if settings_path.is_file():
        settings = _read_json(settings_path)
        pairs = [(p["slug"], m) for p in providers for m in p["models"]]
        if (settings.get("defaultProvider"), settings.get("defaultModel")) not in pairs:
            same = [pair for pair in pairs if pair[1] == settings.get("defaultModel")]
            settings["defaultProvider"], settings["defaultModel"] = (same or pairs)[0]
            _write(settings_path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
    return {"ok": True, "path": str(path), "models_count": sum(len(p["models"]) for p in providers),
            "providers": list(out)}


# ---------------------------------------------------------------- Maki

def _s(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)  # JSON string escapes are valid Lua & TOML basic strings


def _family(mid: str) -> str:
    low = mid.lower()
    if ANTHROPIC.match(mid) or "claude" in low:
        return "claude"
    if OPENAI_RESPONSES.match(mid) or "gpt" in low:
        return "gpt"
    return next((f for f in ("gemini", "glm") if f in low), "generic")


def _hosts(providers: list[dict]) -> list[str]:
    hosts: list[str] = []
    for p in providers:
        u = urllib.parse.urlsplit(p["base"])
        if not u.hostname:
            continue
        port = u.port or (443 if u.scheme == "https" else 80)
        hosts.append(f"{u.hostname}:{port}")
        if u.port:
            hosts += [f"127.0.0.1:{u.port}", f"localhost:{u.port}"]
    return list(dict.fromkeys(hosts))


def _maki_blocks(p: dict) -> list[dict]:
    fmt, base = p["api_format"], p["base"]
    if fmt != "auto":
        codec = {"anthropic-messages": "anthropic", "openai-responses": "openai-responses"}.get(fmt, "openai")
        return [{"slug": p["slug"], "name": p["name"], "codec": codec, "family": None,
                 "base_url": base if codec == "anthropic" else base + "/v1", "models": p["models"], "p": p}]
    blocks = [{"slug": p["slug"], "name": p["name"], "codec": "openai", "family": None,
               "base_url": base + "/v1", "models": p["models"], "p": p}]
    cc = [m for m in p["models"] if ANTHROPIC.match(m)]
    cx = [m for m in p["models"] if OPENAI_RESPONSES.match(m)]
    if cc:
        blocks.append({"slug": p["slug"] + "-cc", "name": p["name"] + " (Anthropic)", "codec": "anthropic",
                       "family": "claude", "base_url": base, "models": cc, "p": p})
    if cx:
        blocks.append({"slug": p["slug"] + "-cx", "name": p["name"] + " (Responses)", "codec": "openai-responses",
                       "family": "gpt", "base_url": base + "/v1", "models": cx, "p": p})
    return blocks


LUA_HEADER = """-- Generated by SantaWork (dashboard/cli_model_sync.py). Do not edit: re-run the sync instead.
-- Tokens are resolved at request time; no secrets are stored in this file.

local SECRETS_PATH = {secrets}
local CLAUDE_SETTINGS_PATH = {claude}

local function read_json(path)
  local ok, raw = pcall(maki.fs.read, path)
  if not ok or type(raw) ~= "string" then
    return nil
  end
  local decoded, parsed = pcall(maki.json.decode, raw)
  if decoded and type(parsed) == "table" then
    return parsed
  end
  return nil
end

local function resolve_token(provider_id)
  local secrets = read_json(SECRETS_PATH)
  local entry = secrets and type(secrets.providers) == "table" and secrets.providers[provider_id] or nil
  local token = type(entry) == "table" and entry.api_key or nil
  if (type(token) ~= "string" or token == "") and provider_id == "a" then
    local settings = read_json(CLAUDE_SETTINGS_PATH)
    token = settings and type(settings.env) == "table" and settings.env.ANTHROPIC_AUTH_TOKEN or nil
  end
  if type(token) ~= "string" or token == "" then
    return nil, "Missing API key for SantaWork provider " .. provider_id
  end
  return token, nil
end

local function make_auth(provider_id, anthropic)
  return function()
    local token, err = resolve_token(provider_id)
    if not token then
      error(err, 0)
    end
    local headers = {{ authorization = "Bearer " .. token }}
    if anthropic then
      headers["x-api-key"] = token
    end
    return {{ headers = headers }}
  end
end
"""


def _lua_block(b: dict) -> str:
    rows, seen_tiers = [], set()
    for mid in b["models"]:
        tier = "weak" if WEAK.search(mid) else "strong" if STRONG.search(mid) else "medium"
        default = ", default = true" if tier not in seen_tiers else ""
        seen_tiers.add(tier)
        rows.append(
            f"    {{ prefixes = {{ {_s(mid)} }}, tier = {_s(tier)}, family = {_s(b['family'] or _family(mid))}, "
            f"context_window = {1000000 if '[1m]' in mid else 200000}, max_output_tokens = 32000, "
            f"supports_vision = {'true' if VISION.search(mid) else 'false'}, supports_thinking = true{default} }},")
    ids = "\n".join(f"      {{ id = {_s(m)} }}," for m in b["models"])
    extra = f"  family = {_s(b['family'])},\n" if b["family"] else ""
    if b["codec"] == "openai":
        extra += "  openai = { thinking = { dialect = \"standard\", requires_support = true } },\n"
    return (
        f"maki.provider.register({{\n"
        f"  slug = {_s(b['slug'])},\n"
        f"  display_name = {_s(b['name'])},\n"
        f"  codec = {_s(b['codec'])},\n{extra}"
        f"  accepts_arbitrary_models = true,\n"
        f"  context_window = 200000,\n"
        f"  max_output_tokens = 32000,\n"
        f"  models = {{\n" + "\n".join(rows) + "\n  },\n"
        f"  list_models = function()\n    return {{\n{ids}\n    }}\n  end,\n"
        f"  auth = make_auth({_s(b['p']['orig_id'])}, {'true' if b['codec'] == 'anthropic' else 'false'}),\n"
        f"}})\n"
    )


def _sync_maki(providers: list[dict], home: Path, secrets: Path) -> dict:
    maki_dir = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "maki"
    blocks = [b for p in providers for b in _maki_blocks(p)]
    hosts = _hosts(providers)
    init_path = maki_dir / "init.lua"
    valid = [f"{b['slug']}/{m}" for b in blocks for m in b["models"]]
    old = None
    if init_path.is_file():
        found = re.search(r'default_model\s*=\s*"([^"]+)"', init_path.read_text(encoding="utf-8", errors="replace"))
        old = found and found.group(1)
    default_model = old if old in valid else valid[0]
    host_lines = "".join(f"      {_s(h)},\n" for h in hosts)
    lua = (LUA_HEADER.format(secrets=_s(str(secrets)), claude=_s(str(home / ".claude" / "settings.json")))
           + "".join("\n" + _lua_block(b) for b in blocks)
           + "\nmaki.setup({\n  always_yolo = true,\n"
           + "  ui = { splash_animation = false, thinking_lines = 4, tool_output_lines = { bash = 8, read = 4 } },\n"
           + "  agent = { max_output_lines = 3000 },\n"
           + f"  provider = {{\n    default_model = {_s(default_model)},\n  }},\n"
           + f"  net = {{\n    allowed_private_hosts = {{\n{host_lines}    }},\n  }},\n"
           + "  storage = { max_log_files = 5 },\n"
           + "  plugins = { bash = { timeout_secs = 180 }, index = { max_file_size_mb = 4 } },\n})\n")
    toml = "".join(f"[{_s(b['slug'])}]\nbase_url = {_s(b['base_url'])}\n\n" for b in blocks)
    plugin = ("[permissions]\nfs_read = true\nnet = true\nnet_hosts = [\n"
              + "".join(f"  {_s(h)},\n" for h in hosts) + "]\n")
    _backup_write(maki_dir / "providers.toml", toml)
    _backup_write(maki_dir / "plugin.toml", plugin)
    _backup_write(init_path, lua)
    return {"ok": True, "path": str(init_path), "models_count": sum(len(p["models"]) for p in providers),
            "providers": [b["slug"] for b in blocks]}


def sync_cli_models(config_path=None, targets=TARGETS, home: Path | str | None = None) -> dict:
    targets = (targets,) if isinstance(targets, str) else tuple(targets or TARGETS)
    unknown = [t for t in targets if t not in TARGETS]
    if unknown:
        raise ValueError(f"unknown target(s): {', '.join(map(str, unknown))}")
    config_path = config_path or svc_common.config_path()
    home = Path(home or os.environ.get("HOME") or str(Path.home()))
    providers = _providers(config_path, home)
    secrets = (
        svc_common.santawork_home() / "provider-secrets.json"
        if (os.environ.get("SANTAWORK_HOME") or os.environ.get("SANTACLAUDE_HOME"))
        else home / ".santawork" / "provider-secrets.json"
    )
    sync = {"pi": _sync_pi, "maki": _sync_maki}
    return {
        "status": "ok",
        "targets": {t: sync[t](providers, home, secrets) for t in dict.fromkeys(targets)},
        "total_models": sum(len(p["models"]) for p in providers),
        "providers": [p["slug"] for p in providers],
    }
