from __future__ import annotations

import ipaddress
import os
import re
import secrets
import time
from urllib.parse import unquote

import httpx

if __package__:
    from . import remote_access, svc_common
else:
    import remote_access
    import svc_common

SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
NATIVE_PROVIDERS = ("agy", "muse", "claude")
CLAUDE_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "opus", "sonnet", "fable", "haiku")
API_FORMATS = {"openai-completions": "openai-completions", "openai-responses": "openai-responses",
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
            "has_api_key": bool(key), "api_key_masked": ("sk-…" + key[-4:] if len(key) > 7 else "••••") if key else "",
            "proxy": {"enabled": bool(proxy.get("enabled")), "url": proxy_url, "no_proxy": proxy.get("no_proxy", ""),
                      "has_credentials": has_credentials}}


def list_providers(config_path) -> dict:
    with svc_common.CONFIG_LOCK:
        cfg = svc_common.read_json(config_path)
        data = _secrets()
        return {"providers": [_public(provider, data, cfg) for provider in _custom_providers(cfg)],
                "gateway": {"enabled": True, "path": "/api/provider-gateway", "has_token": bool(gateway_token(data))}}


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
        if body is None:
            if old is None:
                return 404, {"error": "unknown provider"}
            items = [p for p in items if p.get("id") != provider_id]
            data["providers"].pop(provider_id, None)
        else:
            record = dict(data["providers"].get(provider_id, {}))
            provider = _provider_input(body, old or {}, record, cfg)
            data["providers"][provider_id] = record
            if old is None:
                items.append(provider)
            else:
                items[items.index(old)] = provider
            if not data.get("gateway_token"):
                data["gateway_token"] = secrets.token_urlsafe(32)
        cfg["custom_providers"] = items
        _write_config(config_path, cfg, data, old_data)
        return 200, {"status": "ok", **({"provider": _public(provider, data, cfg)} if provider else {})}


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


def _discover(provider, data, start, cfg):
    proxies = _proxies_for_provider(provider, cfg, data)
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


def handle(config_path, action, body):
    if action not in ("save", "delete", "test", "discover-models", "set-ignored"):
        return 404, {"error": "unknown provider action"}
    provider_id = body.get("id")
    if not isinstance(provider_id, str) or not SLUG.fullmatch(provider_id) or provider_id in NATIVE_PROVIDERS:
        return 400, {"error": "invalid or reserved provider ID"}
    if action in ("save", "delete"):
        return _update(config_path, provider_id, body if action == "save" else None)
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
            provider["ignored_models"] = ignored
            svc_common.write_json(config_path, cfg)
            return 200, {"status": "ok", "provider": _public(provider, data, cfg)}
    start = time.monotonic()
    try:
        result = _discover(provider, data, start, cfg)
    except httpx.HTTPError:
        return 502, {"error": "Could not reach upstream through the configured connection", "ok": False,
                     "http_status": None, "models": [], "latency_ms": round((time.monotonic() - start) * 1000)}
    if result["ok"] and action == "discover-models" and body.get("save") is True:
        with svc_common.CONFIG_LOCK:
            latest = svc_common.read_json(config_path)
            current = next((p for p in _custom_providers(latest) if p["id"] == provider_id), None)
            if (current != provider or _secrets() != data
                    or _proxies_for_provider(provider, latest, data) != _proxies_for_provider(provider, cfg, data)):
                return 409, {"error": "Provider changed during discovery; try again"}
            existing = current.get("models", []) if body.get("keep_manual") is True else []
            current["models"] = list(dict.fromkeys(existing + result["models"]))
            svc_common.write_json(config_path, latest)
            result["provider"] = _public(current, data, latest)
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
