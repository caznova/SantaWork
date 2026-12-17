"""Job decision-model config (stdlib-only; runs under /usr/bin/python3 and .venv).

cfg["jev"] lives in svc_common.config_path(); the API key stays in
~/.santawork/provider-secrets.json under providers.jev.api_key / jev.api_key (0600).
Default is OpenCode Free (jev-1.13-free); Gemini Decision 2 is available via PRESETS['gemini'].
"""
from __future__ import annotations

import os
import time
import urllib.parse

import httpx

if __package__:
    from . import svc_common
else:
    import svc_common

GEMINI_DECISIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
GEMINI_DECISIONS_MODEL = "gemini-decision-2"

DEFAULT = {"provider": "opencode", "endpoint": "https://opencode.ai/zen/v1/systemone",
           "model": "jev-1.13-free", "timeout_ms": 5000, "proxy_ids": []}

PRESETS = {
    "gemini": {"endpoint": GEMINI_DECISIONS_ENDPOINT, "model": GEMINI_DECISIONS_MODEL},
    "opencode": {"endpoint": "https://opencode.ai/zen/v1/systemone", "model": "jev-1.13-free"},
    "typesafe": {"endpoint": "https://api.typesafe.ai/v1/systemone", "model": "jev-latest"},
    "vercel": {"endpoint": "https://ai-gateway.vercel.sh/typesafe/v1/systemone", "model": "typesafe-ai/jev"},
}

VALID_PROVIDERS = ("gemini", "opencode", "typesafe", "vercel", "custom")

CHOICE_QUESTIONS = {
    "job": {
        "type": "choice",
        "instructions": "Pick best category",
        "criteria": {
            "code": "Software coding and debugging",
            "general": "General discussion",
        },
    }
}


def is_gemini_decisions_endpoint(provider: str, endpoint: str) -> bool:
    if provider == "gemini":
        return True
    host = (urllib.parse.urlsplit(endpoint or "").hostname or "").lower()
    path = (urllib.parse.urlsplit(endpoint or "").path or "").rstrip("/")
    return host.endswith("googleapis.com") or path.endswith("/decisions")


def _secrets_path():
    return svc_common.santawork_home() / "provider-secrets.json"


def _read_jev(config_path) -> dict:
    data = svc_common.read_json(config_path)
    jev = data.get("jev") if isinstance(data, dict) else None
    cfg = dict(DEFAULT)
    if isinstance(jev, dict):
        prov = str(jev.get("provider") or "").strip().lower()
        if prov in PRESETS:
            cfg.update(provider=prov, **PRESETS[prov])
        elif prov == "custom":
            cfg["provider"] = "custom"
        for k in ("endpoint", "model"):
            val = str(jev.get(k) or "").strip()
            if val:
                cfg[k] = val
        if "timeout_ms" in jev:
            cfg["timeout_ms"] = jev["timeout_ms"]
        if "proxy_ids" in jev:
            cfg["proxy_ids"] = jev["proxy_ids"]
    if not isinstance(cfg.get("proxy_ids"), list):
        cfg["proxy_ids"] = []
    try:
        cfg["timeout_ms"] = max(500, min(int(cfg.get("timeout_ms") or 5000), 120000))
    except (TypeError, ValueError):
        cfg["timeout_ms"] = DEFAULT["timeout_ms"]
    return cfg


def _stored_key(provider: str | None = None) -> str:
    try:
        data = svc_common.read_json(_secrets_path())
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    providers = data.get("providers") if isinstance(data.get("providers"), dict) else {}
    if provider == "gemini":
        g = providers.get("gemini_decision") or data.get("gemini_decision")
        if isinstance(g, dict) and str(g.get("api_key") or "").strip():
            return str(g["api_key"]).strip()
    for candidate in (providers.get("jev"), data.get("jev")):
        if isinstance(candidate, dict) and str(candidate.get("api_key") or "").strip():
            return str(candidate["api_key"]).strip()
    return ""


def _store_key(key: str, provider: str | None = None) -> None:
    path = _secrets_path()
    data = svc_common.read_json(path)
    if not isinstance(data, dict):
        data = {}
    jev = data.get("jev") if isinstance(data.get("jev"), dict) else {}
    jev["api_key"] = key
    data["jev"] = jev
    providers = dict(data.get("providers")) if isinstance(data.get("providers"), dict) else {}
    p_jev = dict(providers.get("jev")) if isinstance(providers.get("jev"), dict) else {}
    p_jev["api_key"] = key
    providers["jev"] = p_jev
    if provider == "gemini":
        providers["gemini_decision"] = {"api_key": key}
    data["providers"] = providers
    svc_common.write_json(path, data, mode=0o600)


def effective_key(cfg: dict) -> str:
    provider = str(cfg.get("provider") or "").lower()
    stored = _stored_key(provider)
    if stored:
        return stored
    if provider == "gemini" or is_gemini_decisions_endpoint(provider, str(cfg.get("endpoint") or "")):
        return (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if provider == "opencode":
        return os.environ.get("OPENCODE_API_KEY") or "public"
    if provider == "typesafe":
        if os.environ.get("TYPESAFE_API_KEY"):
            return os.environ["TYPESAFE_API_KEY"]
        key_file = svc_common.santaclaude_home() / "typesafe.key"
        try:
            return key_file.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return ""


def get_jev_public(config_path) -> dict:
    cfg = _read_jev(config_path)
    return {**cfg, "has_api_key": bool(_stored_key(cfg.get("provider")))}


def save_jev_config(config_path, body: dict) -> dict:
    body = body if isinstance(body, dict) else {}
    provider = str(body.get("provider") or "").strip().lower()
    if provider not in VALID_PROVIDERS:
        raise ValueError("provider must be gemini, opencode, typesafe, vercel or custom")
    with svc_common.CONFIG_LOCK:
        cur = _read_jev(config_path)
        if provider == "custom":
            endpoint = str(body.get("endpoint") or "").strip()
            model = str(body.get("model") or "").strip()
            if not endpoint.startswith(("http://", "https://")):
                raise ValueError("endpoint must be an http(s):// URL")
            if not model:
                raise ValueError("model required for a custom endpoint")
        else:
            endpoint = str(body.get("endpoint") or "").strip() or PRESETS[provider]["endpoint"]
            model = str(body.get("model") or "").strip() or PRESETS[provider]["model"]
            if provider in PRESETS and not body.get("allow_custom_preset_override"):
                endpoint, model = PRESETS[provider]["endpoint"], PRESETS[provider]["model"]
        timeout_ms = body.get("timeout_ms", cur.get("timeout_ms"))
        try:
            timeout_ms = max(500, min(int(timeout_ms), 120000))
        except (TypeError, ValueError) as exc:
            raise ValueError("timeout_ms must be an integer") from exc
        proxy_ids = body.get("proxy_ids", cur.get("proxy_ids") or [])
        if not isinstance(proxy_ids, list) or not all(isinstance(p, str) for p in proxy_ids):
            raise ValueError("proxy_ids must be a list of proxy ids")
        if "api_key" in body and str(body.get("api_key") or "").strip():
            _store_key(str(body["api_key"]).strip(), provider=provider)
        cfg = {
            "provider": provider,
            "endpoint": endpoint,
            "model": model,
            "timeout_ms": timeout_ms,
            "proxy_ids": proxy_ids,
        }
        data = svc_common.read_json(config_path)
        if not isinstance(data, dict):
            data = {}
        data["jev"] = cfg
        svc_common.write_json(config_path, data)
        return get_jev_public(config_path)


def _mapped_proxy(config_path, cfg: dict):
    """First enabled proxy among the provider ids in cfg["proxy_ids"]."""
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
    out = {
        "ok": False,
        "choice": None,
        "probability": None,
        "latency_ms": None,
        "provider": cfg["provider"],
        "model": cfg["model"],
        "endpoint": cfg["endpoint"],
        "error": None,
    }
    key = effective_key(cfg)
    use_gemini = is_gemini_decisions_endpoint(cfg["provider"], cfg["endpoint"])
    if use_gemini:
        if not key:
            out["error"] = "Missing Google API key for Gemini Decision 2"
            return out
        payload = {
            "model": cfg["model"],
            "input": "fix failing python unit test",
            "questions": CHOICE_QUESTIONS,
        }
        headers = {
            "x-goog-api-key": key,
            "Content-Type": "application/json",
            "User-Agent": "SantaWorkDecision/1.0",
        }
    else:
        payload = {
            "model": cfg["model"],
            "state": {"task": "fix failing python unit test"},
            "questions": CHOICE_QUESTIONS,
        }
        headers = {
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
        }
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
    answers = data.get("answers") if isinstance(data.get("answers"), dict) else {}
    job = answers.get("job") if isinstance(answers.get("job"), dict) else (
        data.get("job") if isinstance(data.get("job"), dict) else {})
    choice = job.get("choice") or data.get("decision") or data.get("choice") or data.get("selection")
    if isinstance(choice, dict):
        choice = choice.get("answer") or choice.get("value") or choice.get("choice")
    probs = job.get("probabilities") if isinstance(job.get("probabilities"), dict) else (
        data.get("probabilities") if isinstance(data.get("probabilities"), dict) else {})
    prob = job.get("probability", probs.get(choice, job.get("confidence", data.get("probability"))))
    out.update(ok=True, choice=choice, probability=prob if isinstance(prob, (int, float)) else None)
    return out
