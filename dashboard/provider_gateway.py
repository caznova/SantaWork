from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from urllib.parse import unquote

import httpx

if __package__:
    from . import mesh_config_sync, remote_access, svc_common
else:
    import mesh_config_sync
    import remote_access
    import svc_common

SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
NATIVE_PROVIDERS = ("agy", "muse", "claude", "codex")
BACKEND_HARNESSES = ("pi", "maki")
_CLI_BIN_DIRS = ("~/.local/bin", "~/.bun/bin", "~/.cargo/bin", "/opt/homebrew/bin", "/usr/local/bin")


def _resolve_harness_bin(name: str, cfg: dict | None = None) -> str | None:
    env = os.environ.get(f"SANTA_{name.upper()}_BIN")
    if env:
        return env if (os.path.isfile(env) and os.access(env, os.X_OK)) else None
    try:
        if __package__:
            from . import svc_chat
        else:
            import svc_chat
        found = svc_chat.resolve_cli_bin(name, cfg if isinstance(cfg, dict) else {})
        return found if (found and os.path.isfile(found) and os.access(found, os.X_OK)) else None
    except Exception:  # noqa: BLE001
        pass
    ep = cfg.get("engine_policy") if isinstance(cfg, dict) else None
    raw_paths = ep.get("cli_paths") if isinstance(ep, dict) else None
    explicit = os.path.expanduser(str((raw_paths or {}).get(name) or "").strip()) if isinstance(raw_paths, dict) else ""
    if explicit:
        return os.path.abspath(explicit) if (os.path.isfile(explicit) and os.access(explicit, os.X_OK)) else None
    found = shutil.which(name)
    if found:
        return found
    for d in _CLI_BIN_DIRS:
        cand = os.path.join(os.path.expanduser(d), name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def connected_harnesses(cfg: dict | None = None) -> list[str]:
    return [cli for cli in BACKEND_HARNESSES if _resolve_harness_bin(cli, cfg)]
CLAUDE_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "opus", "sonnet", "fable", "haiku")
CODEX_FALLBACK_MODELS = ("gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-astra",
                        "gpt-6-sol", "gpt-6-luna", "gpt-5.6-luna")


def discover_claude_models() -> list[tuple[str, str]]:
    override = (os.environ.get("SANTAWORK_CLAUDE_MODELS") or "").strip()
    items = [s.strip() for s in override.split(",") if s.strip()] if override else list(CLAUDE_MODELS)
    return [(m, f"{m} (Claude Subscription)") for m in items]


def discover_codex_models(home: Path | None = None) -> list[tuple[str, str]]:
    override = (os.environ.get("SANTAWORK_CODEX_MODELS") or "").strip()
    if override:
        return [(m, f"{m} (Codex Subscription)") for m in (s.strip() for s in override.split(",")) if m]
    codex_home = (os.environ.get("CODEX_HOME") or "").strip()
    cache_file = (Path(codex_home) if codex_home else (home or Path.home()) / ".codex") / "models_cache.json"
    found: list[tuple[str, str]] = []
    try:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
        for item in (raw.get("models") or []) if isinstance(raw, dict) else []:
            if isinstance(item, dict) and item.get("visibility") == "list":
                slug = str(item.get("slug") or "").strip()
                if slug and re.fullmatch(r"[A-Za-z0-9][\w.\-\[\]]*", slug):
                    found.append((slug, f"{str(item.get('display_name') or slug).strip() or slug} (Codex Subscription)"))
    except (OSError, ValueError):
        pass
    return list(dict.fromkeys(found)) or [(m, f"{m} (Codex Subscription)") for m in CODEX_FALLBACK_MODELS]
API_FORMATS = {"auto": "auto", "openai-completions": "openai-completions", "openai-responses": "openai-responses",
               "anthropic-messages": "anthropic-messages", "openai": "openai-completions",
               "anthropic": "anthropic-messages"}


def _secret_path():
    return svc_common.santawork_home() / "provider-secrets.json"


def _secrets() -> dict:
    path = _secret_path()
    data = svc_common.read_json(path)
    if path.exists():
        path.chmod(0o600)
    return data


def gateway_token(data: dict) -> str:
    return os.environ.get("SANTAWORK_GATEWAY_TOKEN") or data.get("gateway_token", "")


def client_token() -> str:
    return gateway_token(_secrets()) or "local"


def _key(provider_id: str, data: dict) -> str:
    return (os.environ.get(f"SANTAWORK_PROVIDER_KEY_{provider_id.upper()}")
            or data.get("providers", {}).get(provider_id, {}).get("api_key", ""))


def custom_providers(config_path) -> list[dict]:
    return [{**provider, "models": active_models(provider)}
            for provider in _custom_providers(svc_common.read_json(config_path))]


def has_configured_providers(config_path) -> bool:
    try:
        cfg = svc_common.read_json(config_path)
    except (OSError, ValueError):
        return False
    return isinstance(cfg.get("custom_providers"), list) and len(_custom_providers(cfg)) > 0


def _custom_providers(cfg) -> list[dict]:
    items = cfg.get("custom_providers", [])
    if not isinstance(items, list):
        raise ValueError("custom_providers must be a list")
    return [p for p in items if isinstance(p, dict) and isinstance(p.get("id"), str)
            and SLUG.fullmatch(p["id"]) and p["id"] not in NATIVE_PROVIDERS]


def _text(value, field):
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(f"invalid {field}")
    return value.strip()


def _url(value, field, *, proxy=False) -> httpx.URL:
    value = _text(value, field)
    if "?" in value or "#" in value or "\\" in value or any(c.isspace() for c in value):
        raise ValueError(f"invalid {field}")
    try:
        url = httpx.URL(value)
        schemes = ("http", "https", "socks5") if proxy else ("http", "https")
        if (url.scheme in schemes and url.host and (url.port is None or 0 < url.port <= 65535)
                and (url.path == "/" if proxy else not url.userinfo)):
            return url
    except (httpx.InvalidURL, ValueError):
        pass
    raise ValueError(f"invalid {field}")


def _safe_proxy(url) -> str:
    return str(url.copy_with(username=None, password=None)).rstrip("/")


def active_models(provider: dict) -> list[str]:
    ignored = set(provider.get("ignored_models") or [])
    return [model for model in provider.get("models", []) if model not in ignored]


def prune_stale_ignored_models(models: list[str], ignored_models: list[str]) -> tuple[list[str], list[str]]:
    valid = set(models)
    return [m for m in ignored_models if m in valid], [m for m in ignored_models if m not in valid]


def _cfg_file_hash(config_path) -> str:
    try:
        return hashlib.sha256(Path(config_path).read_bytes()).hexdigest()[:16]
    except OSError:
        return ""


def _card_label(card: dict, index: int) -> str:
    title = str(card.get("title") or "").strip()
    if title:
        return title
    names = card.get("names") if isinstance(card.get("names"), list) else []
    first = names[0] if names else None
    name = first.strip() if isinstance(first, str) else str(first.get("name") or "").strip() if isinstance(first, dict) else ""
    return name or f"card {index + 1}"


def _card_labels(cards: list) -> list[str]:
    used: set[str] = set()
    out: list[str] = []
    for i, card in enumerate(cards):
        label = _card_label(card if isinstance(card, dict) else {}, i)
        n = 2
        while label in used:
            label = f"{label} ({n})"
            n += 1
        used.add(label)
        out.append(label)
    return out


def _entry_provider_id(entry: dict, custom_ids: set[str]) -> str:
    value = str(entry.get("provider") or "a").strip() or "a"
    return value if value in NATIVE_PROVIDERS or value == "a" or value in custom_ids else "a"


def _provider_pool_usage(cfg: dict, provider_id: str) -> dict[str, list[str]]:
    routes = cfg.get("mode_routes")
    if not isinstance(routes, dict):
        return {}
    custom_ids = {p["id"] for p in _custom_providers(cfg)} | {provider_id}
    usage: dict[str, list[str]] = {}

    def record(entries, label: str) -> None:
        for entry in entries if isinstance(entries, list) else []:
            model = str(entry.get("model") or "").strip() if isinstance(entry, dict) else ""
            if model and _entry_provider_id(entry, custom_ids) == provider_id and label not in usage.setdefault(model, []):
                usage[model].append(label)

    fast = routes.get("fast")
    if isinstance(fast, dict):
        record(fast.get("rotation"), "Fast pool")
    pinned = routes.get("pinned")
    if isinstance(pinned, dict):
        if isinstance(pinned.get("cards"), list):
            for card, label in zip(pinned["cards"], _card_labels(pinned["cards"])):
                record(card.get("models") if isinstance(card, dict) else None, f"Pinned · {label}")
        elif isinstance(pinned.get("jobs"), dict):
            for job_name, entries in pinned["jobs"].items():
                record(entries, f"Pinned · {job_name}")
    return usage


def _remove_provider_models_from_pools(cfg: dict, provider_id: str, model_ids: set[str]) -> tuple[list[dict], list[str]]:
    if not model_ids or not isinstance(cfg, dict) or not isinstance(cfg.get("mode_routes"), dict):
        return [], []
    routes = cfg["mode_routes"]
    custom_ids = {p["id"] for p in _custom_providers(cfg)} | {provider_id}
    removed: list[dict] = []
    pool_changes: list[str] = []

    def split(entries: list) -> tuple[list, list[str]]:
        kept, dropped = [], []
        for entry in entries:
            model = str(entry.get("model") or "").strip() if isinstance(entry, dict) else ""
            if model and model in model_ids and _entry_provider_id(entry, custom_ids) == provider_id:
                dropped.append(model)
            else:
                kept.append(entry)
        return kept, list(dict.fromkeys(dropped))

    def note(bucket: str, label: str | None, dropped: list[str], emptied: bool) -> None:
        for model in dropped:
            pool_changes.append(f"{bucket}{': ' if label is None else '/' + label + ': '}- {provider_id}/{model}")
            removed.append({"model": model, "pool": "fast" if bucket == "fast" else "pinned", "card": label,
                            "label": "Fast pool" if label is None else f"Pinned · {label}", "emptied": emptied})

    fast = routes.get("fast")
    if isinstance(fast, dict) and isinstance(fast.get("rotation"), list):
        kept, dropped = split(fast["rotation"])
        if dropped:
            fast["rotation"] = kept
            note("fast", None, dropped, not kept)
            if not kept:
                enabled = routes.get("enabled")
                if not isinstance(enabled, list) or "fast" in enabled:
                    routes["enabled"] = ["pinned"]
                    pool_changes.append("modes: enabled fast, pinned -> pinned")
    pinned = routes.get("pinned")
    if isinstance(pinned, dict):
        if isinstance(pinned.get("cards"), list):
            for card, label in zip(pinned["cards"], _card_labels(pinned["cards"])):
                if isinstance(card, dict) and isinstance(card.get("models"), list):
                    kept, dropped = split(card["models"])
                    if dropped:
                        card["models"] = kept
                        note("pinned", label, dropped, not kept)
        elif isinstance(pinned.get("jobs"), dict):
            for job_name, entries in pinned["jobs"].items():
                if isinstance(entries, list):
                    kept, dropped = split(entries)
                    if dropped:
                        pinned["jobs"][job_name] = kept
                        note("pinned", str(job_name), dropped, not kept)
    return removed, pool_changes


def _public(provider, data, cfg=None) -> dict:
    provider_id = provider["id"]
    key = _key(provider_id, data)
    record = data.get("providers", {}).get(provider_id, {})
    proxy = provider.get("proxy") or {}
    proxy_url = proxy.get("url") or ""
    has_credentials = bool(record.get("proxy_url_secret"))
    if proxy_url:
        url = _url(proxy_url, "proxy URL", proxy=True)
        has_credentials = has_credentials or bool(url.userinfo)
        proxy_url = _safe_proxy(url)
    return {"id": provider_id, "name": provider.get("name", provider_id), "enabled": provider.get("enabled", True),
            "api_format": provider.get("api_format", "openai-completions"),
            "base_url": str(_url(provider["base_url"], "base URL")).rstrip("/"), "models": provider.get("models", []),
            "proxy_ids": provider.get("proxy_ids") or [], "ignored_models": provider.get("ignored_models") or [],
            "active_models": active_models(provider),
            "pool_usage": _provider_pool_usage(cfg, provider_id) if isinstance(cfg, dict) else {},
            "has_api_key": bool(key), "api_key_masked": ("sk-…" + key[-4:] if len(key) > 7 else "••••") if key else "",
            "proxy": {"enabled": bool(proxy.get("enabled")), "url": proxy_url, "no_proxy": proxy.get("no_proxy", ""),
                      "has_credentials": has_credentials}}


def list_providers(config_path) -> dict:
    with svc_common.CONFIG_LOCK:
        cfg = svc_common.read_json(config_path)
        data = _secrets()
        return {"providers": [_public(provider, data, cfg) for provider in _custom_providers(cfg)],
                "gateway": {"enabled": True, "path": "/api/provider-gateway", "has_token": bool(gateway_token(data))},
                "connected_harnesses": connected_harnesses(cfg)}


def _model_ids(value, field):
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list of IDs")
    models = list(dict.fromkeys(_text(model, "model ID") for model in value))
    if any(not model or not model.isprintable() for model in models):
        raise ValueError("invalid model ID")
    return models


def _provider_input(body, old, record, cfg):
    provider_id = body["id"]
    name = _text(body.get("name", old.get("name", provider_id)), "name") or provider_id
    base_url = str(_url(body.get("base_url", old.get("base_url")), "base URL")).rstrip("/")
    fmt = _text(body.get("api_format", old.get("api_format", "openai-completions")), "API format")
    if fmt not in API_FORMATS:
        raise ValueError("invalid API format")
    enabled = body.get("enabled", old.get("enabled", True))
    proxy = body.get("proxy", old.get("proxy") or {})
    if not isinstance(proxy, dict) or not isinstance(enabled, bool) or not isinstance(proxy.get("enabled", False), bool):
        raise ValueError("invalid enabled or proxy settings")
    raw_url = _text(proxy.get("url", ""), "proxy URL")
    url = _url(raw_url, "proxy URL", proxy=True) if raw_url else None
    safe_url = _safe_proxy(url) if url else ""
    if proxy.get("enabled") and not url:
        raise ValueError("an enabled proxy requires a URL")
    no_proxy = proxy.get("no_proxy", "")
    if isinstance(no_proxy, list):
        no_proxy = ", ".join(_text(item, "no_proxy") for item in no_proxy)
    no_proxy = _text(no_proxy, "no_proxy")
    if url and url.userinfo:
        record["proxy_url_secret"] = str(url)
    elif proxy.get("clear_credentials") is True or safe_url != (old.get("proxy") or {}).get("url", ""):
        record.pop("proxy_url_secret", None)
    if "api_key" in body:
        key = _text(body["api_key"], "API key")
        if not key.isascii():
            raise ValueError("API key must be ASCII")
        if key:
            record["api_key"] = key
        else:
            record.pop("api_key", None)
    proxy_ids = body.get("proxy_ids", old.get("proxy_ids", []))
    if not isinstance(proxy_ids, list) or any(not isinstance(pid, str) or not SLUG.fullmatch(pid) for pid in proxy_ids):
        raise ValueError("proxy_ids must be a list of proxy IDs")
    if "proxy_ids" in body and set(proxy_ids) - _pool(cfg).keys():
        raise ValueError("unknown mapped proxy ID")
    return {"id": provider_id, "name": name, "enabled": enabled, "api_format": API_FORMATS[fmt],
            "base_url": base_url, "models": _model_ids(body.get("models", old.get("models", [])), "models"),
            "ignored_models": _model_ids(body.get("ignored_models", old.get("ignored_models", [])), "ignored_models"),
            "proxy_ids": list(dict.fromkeys(proxy_ids)),
            "proxy": {"enabled": proxy.get("enabled", False), "url": safe_url, "no_proxy": no_proxy}}


def _update(config_path, provider_id, body):
    with svc_common.CONFIG_LOCK:
        cfg = svc_common.read_json(config_path)
        items = cfg.get("custom_providers", [])
        if not isinstance(items, list) or not all(isinstance(p, dict) for p in items):
            raise ValueError("custom_providers must be a list of objects")
        old = next((item for item in items if item.get("id") == provider_id), None)
        old_data = _secrets()
        data = {**old_data, "providers": dict(old_data.get("providers", {}))}
        provider = None
        newly_ignored: list[str] = []
        vanished_models: list[str] = []
        removed: list[dict] = []
        pool_changes: list[str] = []
        dry_run = body is not None and body.get("dry_run") is True
        if body is None:
            if old is None:
                return 404, {"error": "unknown provider"}
            items = [p for p in items if p.get("id") != provider_id]
            data["providers"].pop(provider_id, None)
        else:
            prev_ignored = set((old or {}).get("ignored_models") or [])
            prev_models = list((old or {}).get("models") or [])
            record = dict(data["providers"].get(provider_id, {}))
            provider = _provider_input(body, old or {}, record, cfg)
            newly_ignored = [m for m in provider["ignored_models"] if m not in prev_ignored]
            new_model_set = set(provider["models"])
            vanished_models = [m for m in prev_models if m not in new_model_set]
            if dry_run:
                removed, pool_changes = _remove_provider_models_from_pools(
                    copy.deepcopy(cfg), provider_id, set(provider["ignored_models"]))
                return 200, {"status": "ok", "dry_run": True, "newly_ignored": newly_ignored,
                             "removed_from_pools": removed, "pool_changes": pool_changes,
                             "provider": _public(old or provider, old_data, cfg)}
            data["providers"][provider_id] = record
            if old is None:
                items.append(provider)
            else:
                items[items.index(old)] = provider
            if not data.get("gateway_token"):
                data["gateway_token"] = secrets.token_urlsafe(32)
        cfg["custom_providers"] = items
        drop_ids = (set(provider["ignored_models"]) | set(vanished_models)) if provider else set(old.get("models") or [])
        removed, pool_changes = _remove_provider_models_from_pools(cfg, provider_id, drop_ids)
        prev_hash = _cfg_file_hash(config_path)
        _write_config(config_path, cfg, data, old_data)
        return 200, {"status": "ok", "created": provider is not None and old is None,
                     **({"provider": _public(provider, data, cfg)} if provider else {}),
                     "newly_ignored": newly_ignored, "vanished_models": vanished_models,
                     "removed_from_pools": removed, "pool_changes": pool_changes,
                     "prev_config_hash": prev_hash, "config_hash": _cfg_file_hash(config_path),
                     "connected_harnesses": connected_harnesses(cfg)}


def _write_config(config_path, cfg, data, old_data):
    # ponytail: atomic per file with rollback on I/O errors; add a journal if crash recovery across both files is needed.
    if data != old_data:
        svc_common.write_json(_secret_path(), data)
    try:
        svc_common.write_json(config_path, cfg)
    except (OSError, ValueError):
        if data != old_data:
            svc_common.write_json(_secret_path(), old_data)
        raise


def _pool(cfg):
    entries = cfg.get("proxy_pool", [])
    if not isinstance(entries, list) or any(not isinstance(p, dict) or not isinstance(p.get("id"), str)
                                            or not SLUG.fullmatch(p["id"]) for p in entries):
        raise ValueError("proxy_pool must be a list of proxies with valid IDs")
    return {p["id"]: p for p in entries}


def _public_proxy(proxy, records):
    url = _url(proxy["url"], "proxy URL", proxy=True)
    return {"id": proxy["id"], "name": proxy["name"], "enabled": proxy["enabled"], "url": _safe_proxy(url),
            "no_proxy": proxy.get("no_proxy", ""), "has_credentials": bool(records.get(proxy["id"], {}).get("url_secret"))}


def list_proxies(config_path) -> dict:
    with svc_common.CONFIG_LOCK:
        pool = _pool(svc_common.read_json(config_path))
        records = _secrets().get("proxies", {})
        return {"proxies": [_public_proxy(proxy, records) for proxy in pool.values()]}


def handle_proxy(config_path, action, body) -> tuple[int, dict]:
    if action not in ("save", "delete", "test"):
        return 404, {"error": "unknown proxy action"}
    proxy_id = body.get("id")
    if not isinstance(proxy_id, str) or not SLUG.fullmatch(proxy_id):
        return 400, {"error": "invalid proxy ID"}
    with svc_common.CONFIG_LOCK:
        cfg = svc_common.read_json(config_path)
        pool = _pool(cfg)
        old = pool.get(proxy_id)
        if old is None and action != "save":
            return 404, {"error": "unknown proxy"}
        old_data = _secrets()
        records = dict(old_data.get("proxies", {}))
        if action == "test":
            proxy_url = _pool_proxy_url(old, records)
        else:
            if action == "delete":
                del pool[proxy_id]
                records.pop(proxy_id, None)
                for provider in _custom_providers(cfg):
                    if proxy_id in (provider.get("proxy_ids") or []):
                        provider["proxy_ids"] = [pid for pid in provider["proxy_ids"] if pid != proxy_id]
                result = {"status": "ok"}
            else:
                old = old or {}
                url = _url(body.get("url", old.get("url")), "proxy URL", proxy=True)
                name = _text(body.get("name", old.get("name", proxy_id)), "name") or proxy_id
                enabled = body.get("enabled", old.get("enabled", True))
                if not isinstance(enabled, bool):
                    raise ValueError("invalid enabled setting")
                rules = _text(body.get("no_proxy", old.get("no_proxy", "")), "no_proxy")
                safe_url = _safe_proxy(url)
                if body.get("clear_credentials") is True:
                    records.pop(proxy_id, None)
                elif url.userinfo:
                    records[proxy_id] = {"url_secret": str(url)}
                elif safe_url != old.get("url"):
                    records.pop(proxy_id, None)
                pool[proxy_id] = {"id": proxy_id, "name": name, "enabled": enabled, "url": safe_url, "no_proxy": rules}
                result = {"status": "ok", "proxy": _public_proxy(pool[proxy_id], records)}
            cfg["proxy_pool"] = list(pool.values())
            _write_config(config_path, cfg, {**old_data, "proxies": records}, old_data)
            return 200, result
    target = _url(body.get("test_url") or "https://opencode.ai/zen/v1/models", "test URL")
    start = time.monotonic()
    ok, status, error = False, None, "Could not reach the test URL through this proxy"
    try:
        with httpx.Client(proxy=proxy_url, timeout=10.0, trust_env=False) as client:
            with client.stream("GET", target) as response:
                ok, status = response.is_success, response.status_code
                error = None if ok else f"Test URL returned HTTP {status}"
    except httpx.HTTPError:
        pass
    return 200, {"ok": ok, "http_status": status, "latency_ms": round((time.monotonic() - start) * 1000), "error": error}


def _bypass(url: httpx.URL, rules: str) -> bool:
    host = url.host.lower().rstrip(".")
    port = url.port or (443 if url.scheme == "https" else 80)
    for rule in re.split(r"[,\s]+", rules.lower()):
        if not rule:
            continue
        if rule == "*":
            return True
        try:
            if ipaddress.ip_address(host) in ipaddress.ip_network(rule, strict=False):
                return True
        except ValueError:
            pass
        try:
            authority = httpx.URL("http://" + rule.lstrip("*."))
            domain = authority.host.rstrip(".")
            if (domain and (authority.port is None or authority.port == port)
                    and (host == domain or host.endswith("." + domain))):
                return True
        except (ValueError, httpx.InvalidURL):
            pass
    return False


def _proxy(provider, data):
    proxy = provider.get("proxy") or {}
    base = _url(provider["base_url"], "base URL")
    rules = proxy.get("no_proxy") or ""
    if isinstance(rules, list):
        rules = ",".join(rules)
    if not proxy.get("enabled") or _bypass(base, rules):
        return None
    url = _url(proxy.get("url"), "proxy URL", proxy=True)
    secret_url = data.get("providers", {}).get(provider["id"], {}).get("proxy_url_secret")
    if secret_url:
        secret_url = _url(secret_url, "proxy URL", proxy=True)
        if _safe_proxy(secret_url) == _safe_proxy(url):
            url = secret_url
    return str(url)


def _pool_proxy_url(proxy, records):
    url = _url(proxy["url"], "proxy URL", proxy=True)
    secret = records.get(proxy["id"], {}).get("url_secret")
    if secret:
        secret = _url(secret, "proxy URL", proxy=True)
        if _safe_proxy(secret) == _safe_proxy(url):
            return str(secret)
    return str(url)


def _proxies_for_provider(provider, cfg, data) -> list[str | None]:
    ids = provider.get("proxy_ids") or []
    if ids:
        base = _url(provider["base_url"], "base URL")
        pool = _pool(cfg)
        records = data.get("proxies", {})
        proxies = [_pool_proxy_url(pool[pid], records) for pid in ids if pid in pool and pool[pid].get("enabled")
                   and not _bypass(base, pool[pid].get("no_proxy") or "")]
        if proxies:
            return proxies
    return [_proxy(provider, data)]


def _target(provider, path, query="") -> str:
    base = str(_url(provider["base_url"], "base URL")).rstrip("/")
    if base.endswith("/v1") and path.startswith("v1/"):
        path = path[3:]
    return f"{base}/{path}" + (f"?{query}" if query else "")


def _upstream_headers(provider, data, incoming=None):
    headers = {h: incoming[h] for h in ("Content-Type", "Accept", "Anthropic-Version", "Anthropic-Beta",
                                       "OpenAI-Beta", "Idempotency-Key") if incoming is not None and h in incoming}
    key = _key(provider["id"], data)
    if key:
        headers["Authorization"] = "Bearer " + key
    if API_FORMATS.get(provider.get("api_format")) == "anthropic-messages":
        headers.setdefault("Anthropic-Version", "2023-06-01")
        if key:
            headers["X-Api-Key"] = key
    return headers


def _discover(provider, data, start):
    # Callers stub _discover(p, data, start) in tests, so the config rides inside the snapshot as `_cfg`.
    proxies = _proxies_for_provider(provider, provider["_cfg"], data)
    headers = _upstream_headers(provider, data)
    for attempt, proxy in enumerate(proxies, 1):
        try:
            with httpx.Client(proxy=proxy, timeout=15.0, trust_env=False) as client:
                res = client.get(_target(provider, "models"), headers=headers)
                if res.status_code in (404, 405) and _target(provider, "v1/models") != str(res.url):
                    res = client.get(_target(provider, "v1/models"), headers=headers)
            break
        except httpx.TransportError:
            if attempt == len(proxies):
                raise
    models = []
    valid = False
    if res.is_success:
        try:
            payload = res.json()
            items = payload.get("data", payload.get("models")) if isinstance(payload, dict) else payload
            if isinstance(items, list):
                valid = True
                for item in items:
                    model = item.get("id") if isinstance(item, dict) else item
                    if isinstance(model, str) and model.strip() and model.isprintable():
                        models.append(model.strip())
        except ValueError:
            pass
    return {"ok": res.is_success and valid, "http_status": res.status_code,
            "latency_ms": round((time.monotonic() - start) * 1000), "proxy_used": proxy is not None,
            "models": list(dict.fromkeys(models))}


_auto_reload: dict[str, dict] = {}
_auto_reload_lock = threading.Lock()
_inflight_reload: set = set()


def reload_provider_models(config_path, provider_id=None, on_change=None) -> dict:
    with svc_common.CONFIG_LOCK:
        cfg = svc_common.read_json(config_path)
        snapshot = [{**p, "_cfg": cfg} for p in _custom_providers(cfg)
                    if p.get("enabled", True) and (provider_id is None or p["id"] == provider_id)]
        data = _secrets()
    reloaded: list[str] = []
    pruned_ignored: dict[str, list[str]] = {}
    cards_changed = False
    for p in snapshot:
        try:
            result = _discover(p, data, time.monotonic())
        except (httpx.HTTPError, OSError):
            continue
        if not result["ok"] or not result["models"]:
            continue
        new_models = result["models"]
        with svc_common.CONFIG_LOCK:
            latest = svc_common.read_json(config_path)
            current = next((q for q in _custom_providers(latest) if q["id"] == p["id"]), None)
            if current is None or str(current.get("base_url") or "") != str(p.get("base_url") or ""):
                continue
            kept, pruned = prune_stale_ignored_models(new_models, current.get("ignored_models") or [])
            active_set = set(new_models) - set(kept)
            stale_pool_models = (set(current.get("models") or []) - set(new_models)) | set(kept) | {
                m for m in _provider_pool_usage(latest, p["id"]) if m not in active_set
            }
            _, pool_changes = _remove_provider_models_from_pools(latest, p["id"], stale_pool_models)
            if (list(current.get("models") or []) == new_models
                    and list(current.get("ignored_models") or []) == kept
                    and not pool_changes):
                continue
            current.update(models=new_models, ignored_models=kept)
            svc_common.write_json(config_path, latest)
        if pool_changes:
            cards_changed = True
        reloaded.append(p["id"])
        if pruned:
            pruned_ignored[p["id"]] = pruned
    if len(reloaded) > 0 and on_change is not None:
        try:
            on_change()
        except Exception:  # noqa: BLE001 - reload result must not depend on the callback
            pass
    bump = [*(["ignore_list"] if pruned_ignored else []), *(["cards"] if cards_changed else [])]
    if bump:
        mesh_config_sync.trigger_sync_async(config_path=config_path, bump_sections=tuple(bump))
    return {"ok": True, "reloaded": reloaded, "pruned_ignored": pruned_ignored}


def start_auto_reload(config_path, interval_s: float = 300.0, initial_delay_s: float = 5.0, on_change=None) -> None:
    key = str(config_path)
    with _auto_reload_lock:
        if key in _auto_reload:
            return
        entry: dict = {"stop": threading.Event()}
        _auto_reload[key] = entry

    def loop() -> None:
        if entry["stop"].wait(initial_delay_s):
            return
        while True:
            try:
                reload_provider_models(config_path, on_change=on_change)
            except Exception:  # noqa: BLE001 - background loop must survive
                pass
            if entry["stop"].wait(interval_s):
                return

    entry["thread"] = threading.Thread(target=loop, daemon=True)
    entry["thread"].start()


def trigger_auto_reload_async(config_path, provider_id=None, on_change=None) -> None:
    key = (str(config_path), provider_id or "")
    with _auto_reload_lock:
        if key in _inflight_reload:
            return
        _inflight_reload.add(key)

    def run() -> None:
        try:
            reload_provider_models(config_path, provider_id=provider_id, on_change=on_change)
        except Exception:  # noqa: BLE001 - background reload must survive
            pass
        finally:
            with _auto_reload_lock:
                _inflight_reload.discard(key)

    threading.Thread(target=run, daemon=True).start()


def handle(config_path, action, body, *, on_change=None):
    if action not in ("save", "delete", "test", "discover-models", "set-ignored"):
        return 404, {"error": "unknown provider action"}
    provider_id = body.get("id")
    if not isinstance(provider_id, str) or not SLUG.fullmatch(provider_id) or provider_id in NATIVE_PROVIDERS:
        return 400, {"error": "invalid or reserved provider ID"}
    if action in ("save", "delete"):
        code, res = _update(config_path, provider_id, body if action == "save" else None)
        if code == 200 and res.get("dry_run") is not True:
            bump = ["custom_providers", "ignore_list"] if action == "save" else ["custom_providers"]
            if res.get("pool_changes"):
                bump.append("cards")
            mesh_config_sync.trigger_sync_async(config_path=config_path, bump_sections=tuple(bump))
            if action == "save" and (res.get("created") or not (res.get("provider") or {}).get("models")):
                trigger_auto_reload_async(config_path, provider_id=provider_id, on_change=on_change)
        return code, res
    with svc_common.CONFIG_LOCK:
        cfg = svc_common.read_json(config_path)
        provider = next((p for p in _custom_providers(cfg) if p["id"] == provider_id), None)
        if provider is None:
            return 404, {"error": "unknown provider"}
        data = _secrets()
        if action == "set-ignored":
            if "ignored_models" in body:
                ignored = _model_ids(body["ignored_models"], "ignored_models")
            else:
                if not isinstance(body.get("ignored"), bool):
                    raise ValueError("ignored must be a boolean")
                model, = _model_ids([body.get("model")], "ignored_models")
                ids = dict.fromkeys(provider.get("ignored_models") or [])
                if body["ignored"]:
                    ids[model] = None
                else:
                    ids.pop(model, None)
                ignored = list(ids)
            newly_ignored = [m for m in ignored if m not in set(provider.get("ignored_models") or [])]
            if body.get("dry_run") is True:
                removed, pool_changes = _remove_provider_models_from_pools(copy.deepcopy(cfg), provider_id, set(ignored))
                return 200, {"status": "ok", "dry_run": True, "newly_ignored": newly_ignored,
                             "removed_from_pools": removed, "pool_changes": pool_changes,
                             "provider": _public(provider, data, cfg)}
            prev_hash = _cfg_file_hash(config_path)
            provider["ignored_models"] = ignored
            removed, pool_changes = _remove_provider_models_from_pools(cfg, provider_id, set(ignored))
            svc_common.write_json(config_path, cfg)
            mesh_config_sync.trigger_sync_async(config_path=config_path,
                                                bump_sections=("ignore_list", *(["cards"] if pool_changes else [])))
            return 200, {"status": "ok", "newly_ignored": newly_ignored, "removed_from_pools": removed,
                         "pool_changes": pool_changes, "prev_config_hash": prev_hash,
                         "config_hash": _cfg_file_hash(config_path), "provider": _public(provider, data, cfg)}
    start = time.monotonic()
    try:
        result = _discover({**provider, "_cfg": cfg}, data, start)
    except (httpx.HTTPError, OSError):
        return 502, {"error": "Could not reach upstream through the configured connection", "ok": False,
                     "http_status": None, "models": [], "latency_ms": round((time.monotonic() - start) * 1000)}
    if result["ok"] and action == "discover-models" and body.get("save") is True:
        with svc_common.CONFIG_LOCK:
            latest = svc_common.read_json(config_path)
            current = next((p for p in _custom_providers(latest) if p["id"] == provider_id), None)
            managed = ("models", "ignored_models")  # async-managed (auto-reload/prune); only user-set drift conflicts
            stale = {k: v for k, v in (current or {}).items() if k not in managed}
            if (current is None or stale != {k: v for k, v in provider.items() if k not in managed} or _secrets() != data
                    or _proxies_for_provider(provider, latest, data) != _proxies_for_provider(provider, cfg, data)):
                return 409, {"error": "Provider changed during discovery; try again"}
            prev_hash = _cfg_file_hash(config_path)
            prev_models = list(current.get("models") or [])
            existing = prev_models if body.get("keep_manual") is True else []
            new_models = list(dict.fromkeys(existing + result["models"]))
            if new_models or not body.get("keep_manual"):
                current["ignored_models"], result["pruned_ignored"] = prune_stale_ignored_models(
                    new_models, current.get("ignored_models") or [])
            current["models"] = new_models
            new_model_set = set(new_models)
            vanished = [m for m in prev_models if m not in new_model_set]
            active_set = set(active_models(current))
            stale_pool_models = set(vanished) | set(current.get("ignored_models") or []) | {
                m for m in _provider_pool_usage(latest, provider_id) if m not in active_set
            }
            removed, pool_changes = _remove_provider_models_from_pools(latest, provider_id, stale_pool_models)
            svc_common.write_json(config_path, latest)
            result["vanished_models"] = vanished
            result["removed_from_pools"] = removed
            result["pool_changes"] = pool_changes
            result["prev_config_hash"] = prev_hash
            result["config_hash"] = _cfg_file_hash(config_path)
            result["connected_harnesses"] = connected_harnesses(latest)
            result["provider"] = _public(current, data, latest)
            bump = [
                *(["ignore_list"] if result.get("pruned_ignored") else []),
                *(["cards"] if pool_changes else []),
            ]
            if bump:
                mesh_config_sync.trigger_sync_async(config_path=config_path, bump_sections=tuple(bump))
    return 200, result


def forward(handler, config_path, method, tail, query, local):
    provider_id, _, path = tail.partition("/")
    with svc_common.CONFIG_LOCK:
        data = _secrets()
        token = gateway_token(data)
        authorized = local or any(remote_access.matches(t, token) for t in (
            remote_access.bearer(handler.headers), handler.headers.get("X-Api-Key")))
        cfg = svc_common.read_json(config_path) if authorized else {}
        provider = next((p for p in _custom_providers(cfg)
                         if p["id"] == provider_id and p.get("enabled", True)), None)
    if not authorized:
        handler._json(401, {"error": "gateway token required"})
        return
    if provider is None:
        handler._json(404, {"error": "unknown or disabled provider"})
        return
    decoded = unquote(path)
    if (not path or any(s in (".", "..") for s in decoded.split("/"))
            or any(c in decoded for c in "\\%?#") or any(ord(c) < 32 for c in decoded)):
        handler._json(400, {"error": "invalid upstream path"})
        return
    if method not in ("GET", "POST"):
        handler._json(405, {"error": "gateway supports GET and POST"})
        return
    body = handler._raw_body() if method == "POST" else None
    proxies = _proxies_for_provider(provider, cfg, data)
    started = False
    for attempt, proxy in enumerate(proxies, 1):
        try:
            with httpx.Client(proxy=proxy, trust_env=False, timeout=httpx.Timeout(120.0, connect=15.0)) as client:
                with client.stream(method, _target(provider, path, query), content=body,
                                   headers=_upstream_headers(provider, data, handler.headers)) as upstream:
                    started = True
                    handler.send_response(upstream.status_code)
                    media = upstream.headers.get("Content-Type", "").partition(";")[0].strip().lower()
                    handler.send_header("Content-Type", media if media in ("application/json", "text/event-stream")
                                        else "application/octet-stream")
                    handler.send_header("X-Content-Type-Options", "nosniff")
                    handler.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
                    handler.send_header("X-Accel-Buffering", "no")
                    for header in ("Content-Length", "Content-Encoding", "Retry-After"):
                        if header in upstream.headers:
                            handler.send_header(header, upstream.headers[header])
                    handler.end_headers()
                    for chunk in upstream.iter_raw():
                        handler.wfile.write(chunk)
                        handler.wfile.flush()
            return
        except httpx.HTTPError as exc:
            if started:
                handler.close_connection = True
                return
            if not isinstance(exc, httpx.TransportError) or attempt == len(proxies):
                handler._json(502, {"error": "Upstream connection failed"})
                return
