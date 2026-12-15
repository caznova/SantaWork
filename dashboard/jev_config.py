"""Jev decision-model config: provider preset, endpoint, model, timeout, proxies.

cfg["jev"] lives in svc_common.config_path(); the API key stays in
~/.santawork/provider-secrets.json under data["jev"]["api_key"].
Default is OpenCode Free (jev-1.13-free); the OpenCode Zen free tier accepts `Bearer public`.
"""
from __future__ import annotations

import os
import time

import httpx

import svc_common

DEFAULT = {"provider": "opencode", "endpoint": "https://opencode.ai/zen/v1/systemone",
           "model": "jev-1.13-free", "timeout_ms": 5000, "proxy_ids": []}

PRESETS = {
    "opencode": {"endpoint": "https://opencode.ai/zen/v1/systemone", "model": "jev-1.13-free"},
    "typesafe": {"endpoint": "https://api.typesafe.ai/v1/systemone", "model": "jev-latest"},
    "vercel": {"endpoint": "https://ai-gateway.vercel.sh/typesafe/v1/systemone", "model": "typesafe-ai/jev"},
}

CHOICE_PROBE = {
    "state": {"task": "fix failing python unit test"},
    "questions": {"job": {"type": "choice", "instructions": "Pick best category",
                          "criteria": {"code": "Software coding and debugging",
                                       "general": "General discussion"}}},
}


def _secrets_path():
    return svc_common.santawork_home() / "provider-secrets.json"


def _read_jev(config_path) -> dict:
    data = svc_common.read_json(config_path)
    jev = data.get("jev") if isinstance(data, dict) else None
    cfg = dict(DEFAULT)
    if isinstance(jev, dict):
        cfg.update({k: v for k, v in jev.items() if k in DEFAULT})
    if not isinstance(cfg.get("proxy_ids"), list):
        cfg["proxy_ids"] = []
    try:
        cfg["timeout_ms"] = max(500, min(int(cfg.get("timeout_ms") or 5000), 120000))
    except (TypeError, ValueError):
        cfg["timeout_ms"] = DEFAULT["timeout_ms"]
    return cfg


def _stored_key() -> str:
    data = svc_common.read_json(_secrets_path())
    jev = data.get("jev") if isinstance(data, dict) else None
    key = jev.get("api_key") if isinstance(jev, dict) else None
    return str(key or "")


def _store_key(key: str) -> None:
    path = _secrets_path()
    data = svc_common.read_json(path)
    if not isinstance(data, dict):
        data = {}
    jev = data.get("jev") if isinstance(data.get("jev"), dict) else {}
    jev["api_key"] = key
    data["jev"] = jev
    svc_common.write_json(path, data)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def effective_key(cfg: dict) -> str:
    stored = _stored_key()
    if cfg.get("provider") == "opencode":
        return stored or os.environ.get("OPENCODE_API_KEY") or "public"
    return stored


def get_jev_public(config_path) -> dict:
    cfg = _read_jev(config_path)
    return {**cfg, "has_api_key": bool(_stored_key())}


def save_jev_config(config_path, body: dict) -> dict:
    body = body if isinstance(body, dict) else {}
    provider = str(body.get("provider") or "").strip()
    if provider not in ("opencode", "typesafe", "vercel", "custom"):
        raise ValueError("provider must be opencode, typesafe, vercel or custom")
    cur = _read_jev(config_path)
    if provider == "custom":
        endpoint = str(body.get("endpoint") or "").strip()
        model = str(body.get("model") or "").strip()
        if not endpoint.startswith(("http://", "https://")):
            raise ValueError("endpoint must be an http(s):// URL")
        if not model:
            raise ValueError("model required for a custom endpoint")
    else:
        endpoint, model = PRESETS[provider]["endpoint"], PRESETS[provider]["model"]
    timeout_ms = body.get("timeout_ms", cur.get("timeout_ms"))
    try:
        timeout_ms = max(500, min(int(timeout_ms), 120000))
    except (TypeError, ValueError):
        raise ValueError("timeout_ms must be an integer")
    proxy_ids = body.get("proxy_ids", cur.get("proxy_ids") or [])
    if not isinstance(proxy_ids, list) or not all(isinstance(p, str) for p in proxy_ids):
        raise ValueError("proxy_ids must be a list of proxy ids")
    if "api_key" in body and str(body.get("api_key") or "").strip():
        _store_key(str(body["api_key"]).strip())
    cfg = {"provider": provider, "endpoint": endpoint, "model": model,
           "timeout_ms": timeout_ms, "proxy_ids": proxy_ids}
    data = svc_common.read_json(config_path)
    if not isinstance(data, dict):
        data = {}
    data["jev"] = cfg
    svc_common.write_json(config_path, data)
    return get_jev_public(config_path)


def _mapped_proxy(config_path, cfg: dict):
    """First enabled proxy among the provider ids in cfg["proxy_ids"].
    ponytail: secret-backed proxy URLs via provider_gateway._secrets() — add when users map them."""
    ids = {str(p) for p in (cfg.get("proxy_ids") or [])}
    if not ids:
        return None
    data = svc_common.read_json(config_path)
    for p in (data.get("providers") or []) if isinstance(data, dict) else []:
        if isinstance(p, dict) and str(p.get("id")) in ids:
            proxy = p.get("proxy") if isinstance(p.get("proxy"), dict) else {}
            if proxy.get("enabled") and proxy.get("url"):
                return proxy["url"]
    return None


def test_jev(config_path) -> dict:
    cfg = _read_jev(config_path)
    out = {"ok": False, "choice": None, "probability": None, "latency_ms": None,
           "model": cfg["model"], "endpoint": cfg["endpoint"], "error": None}
    payload = {"model": cfg["model"], **CHOICE_PROBE}
    headers = {"Authorization": "Bearer " + effective_key(cfg), "Content-Type": "application/json"}
    t0 = time.time()
    try:
        with httpx.Client(proxy=_mapped_proxy(config_path, cfg), trust_env=False,
                          timeout=cfg["timeout_ms"] / 1000.0) as client:
            res = client.post(cfg["endpoint"], json=payload, headers=headers)
            res.raise_for_status()
            data = res.json()
    except (httpx.HTTPError, ValueError) as e:
        out["error"] = str(e) or type(e).__name__
        out["latency_ms"] = round((time.time() - t0) * 1000)
        return out
    out["latency_ms"] = round((time.time() - t0) * 1000)
    job = data.get("job") if isinstance(data.get("job"), dict) else {}
    choice = job.get("choice") or data.get("choice") or data.get("selection")
    if isinstance(choice, dict):
        choice = choice.get("answer") or choice.get("value") or choice.get("choice")
    prob = job.get("probability", data.get("probability"))
    out.update(ok=True, choice=choice, probability=prob if isinstance(prob, (int, float)) else None)
    return out
