#!/usr/bin/env python3
"""Pinned job category pick by Jev for the SantaClaude runner (mods/claude-mod/src/supervisor/jevJobPick.ts).

stdin : {"state_text": str, "options": {job: description}, "timeout_s": float}
stdout: {"job": str | null, "probability": float | null, "ms": int,
         "route": "opencode" | "9router" | "typesafe" | "custom", "ninerouter_error"?: str}   (null = Jev answered "none of these")
        {"error": "<short reason>", "ninerouter_error"?: str}         (Jev unavailable: the runner falls back)

Routes:
1. Primary: the `jev` block of the SantaWork config, read from $SANTAWORK_CONFIG, ~/.santawork/config.json or
   <repo>/config/santawork.json (first one that has it). Defaults to OpenCode Free: provider `opencode`,
   endpoint `https://opencode.ai/zen/v1/systemone`, model `jev-1.13-free`.
   - `opencode` / `custom`: endpoint + model from the config; key `providers.jev.api_key` in
     ~/.santawork/provider-secrets.json, else $OPENCODE_API_KEY, else "public" on opencode.ai.
   - `9router`: the gateway and Bearer key Claude workers use (`~/.claude/settings.json` env
     `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN`, inherited env, Keychain service `ninerouter`,
     `http://127.0.0.1:20128`), model `oc/jev-1.13-free`.
   - `typesafe`: no primary, direct TypeSafe only.
2. Fallback (`typesafe`): on any primary failure (missing key, unreachable, 4xx/5xx, unknown model,
   unparsable answer, choice outside options, timeout), direct TypeSafe (`https://api.typesafe.ai/v1/systemone`,
   model `jev-latest`, key from env `TYPESAFE_API_KEY` > Keychain `typesafe` > `~/.santawork/typesafe.key`).

Legacy test kwargs (ninerouter_* / typesafe_* / transport / key) keep the historical 9router -> TypeSafe chain
with everything injected, so no test reaches a gateway or the Keychain.

Reuses the skill resolver's jev_choice.py — loaded by FILE PATH (importlib spec_from_file_location), so the
multi_client_resolver package __init__ and its heavy dependencies are never imported.
Where it is looked for: $SANTA_JEV_CHOICE_PY (set by the runner from its config root), the checkout this script
sits in, $SANTAWORK_ROOT (or $SANTACLAUDE_ROOT), ~/projects/SantaWork.

Egress: only state_text (task title + first 500 prompt chars + optional hint, built by the runner) and the job
names/descriptions. Keys are never printed, logged or returned; errors carry short reasons only.
"""
from __future__ import annotations

import importlib.util
import json
import os
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional, Tuple
from urllib.parse import urlparse

QUESTION_ID = "job"
INSTRUCTIONS = ("A coding agent is about to work on the task described in `task`. Which job category fits this "
                "task best? The category decides which ordered list of models works on it.")
NONE_ID = "none_of_these"
NONE_CRITERION = "No listed category clearly fits this task."
MAX_STATE_CHARS = 2000  # the runner sends title + 500 prompt chars + hint; anything longer is cut, never sent
JEV_CHOICE_REL = Path("services", "skill-resolver", "app", "multi_client_resolver", "jev_choice.py")

NINEROUTER_DEFAULT_URL = "http://127.0.0.1:20128"
NINEROUTER_MODEL = "oc/jev-1.13-free"
NINEROUTER_KEYCHAIN_SERVICE = "ninerouter"
NINEROUTER_KEYCHAIN_ACCOUNT = "santawork"

DEFAULT_JEV_PROVIDER = "opencode"
GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
GEMINI_MODEL = "gemini-decision-2"
OPENCODE_ENDPOINT = "https://opencode.ai/zen/v1/systemone"
OPENCODE_MODEL = "jev-1.13-free"
# Per jev.provider defaults; the config's jev.endpoint / jev.model override them.
JEV_ROUTE_DEFAULTS = {
    "gemini": {"endpoint": GEMINI_ENDPOINT, "model": GEMINI_MODEL},
    "opencode": {"endpoint": OPENCODE_ENDPOINT, "model": OPENCODE_MODEL},
    "9router": {"endpoint": "", "model": NINEROUTER_MODEL},  # endpoint and key are discovered, see below
    "typesafe": {"endpoint": "https://api.typesafe.ai/v1/systemone", "model": "jev-latest"},
    "vercel": {"endpoint": "https://ai-gateway.vercel.sh/typesafe/v1/systemone", "model": "typesafe-ai/jev"},
    "custom": {"endpoint": "", "model": ""},
}


def jev_choice_candidates() -> list:
    cands = []
    if os.environ.get("SANTA_JEV_CHOICE_PY"):
        cands.append(Path(os.environ["SANTA_JEV_CHOICE_PY"]))
    cands.append(Path(__file__).resolve().parents[3] / JEV_CHOICE_REL)  # mods/claude-mod/scripts → root
    cands.append(Path(__file__).resolve().parents[2] / JEV_CHOICE_REL)  # legacy checkout
    root = os.environ.get("SANTAWORK_ROOT") or os.environ.get("SANTACLAUDE_ROOT")
    if root:
        cands.append(Path(root) / JEV_CHOICE_REL)
    cands.append(Path.home() / "projects" / "SantaWork" / JEV_CHOICE_REL)
    return cands


def load_jev_choice(path: Optional[str] = None) -> Any:
    """Import jev_choice.py from a file path, without its package."""
    for p in ([Path(path)] if path else jev_choice_candidates()):
        if p.is_file():
            spec = importlib.util.spec_from_file_location("santa_jev_choice", p)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = mod  # dataclasses look the module up while the class body runs
            spec.loader.exec_module(mod)
            return mod
    raise FileNotFoundError("jev_choice.py not found")


def _normalise_ninerouter_url(raw: str) -> str:
    url = (raw or "").strip().rstrip("/") or NINEROUTER_DEFAULT_URL
    if url.endswith("/v1/systemone"):
        url = url[:-len("/v1/systemone")]
    elif url.endswith("/v1"):
        url = url[:-3]
    return url.rstrip("/")


def _normalise_ninerouter_endpoint(raw: str) -> str:
    return f"{_normalise_ninerouter_url(raw)}/v1/systemone"


def ninerouter_keychain_key(service: str = NINEROUTER_KEYCHAIN_SERVICE,
                            account: str = NINEROUTER_KEYCHAIN_ACCOUNT) -> Optional[str]:
    """Read the 9router Bearer key from the login Keychain (service `ninerouter`, account `santawork`)."""
    security = os.environ.get("SANTA_NINEROUTER_SECURITY", "security")
    for cmd in (
        [security, "find-generic-password", "-s", service, "-a", account, "-w"],
        [security, "find-generic-password", "-s", service, "-w"],
    ):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
        key = r.stdout.strip()
        if r.returncode == 0 and key:
            return key
    return None


def claude_settings_env(settings_path: Optional[Path] = None) -> dict:
    """Read the `env` block of ~/.claude/settings.json (respecting $HOME)."""
    home = Path(os.environ.get("HOME") or Path.home())
    p = Path(settings_path) if settings_path else (home / ".claude" / "settings.json")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    env = data.get("env") if isinstance(data, dict) else None
    return env if isinstance(env, dict) else {}


def lookup_ninerouter_base(settings_path: Optional[Path] = None) -> Tuple[str, Optional[str]]:
    """Resolve 9router's gateway base URL and Bearer key from the sources Claude workers use."""
    s_env = claude_settings_env(settings_path)
    s_base = str(s_env.get("ANTHROPIC_BASE_URL") or "").strip()
    if s_base:
        base_url = s_base
        key = str(s_env.get("ANTHROPIC_AUTH_TOKEN") or "").strip() or None
    else:
        env_base = os.environ.get("ANTHROPIC_BASE_URL", "").strip()
        if env_base and not env_base.rstrip("/").endswith("api.anthropic.com"):
            base_url = env_base
            key = os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip() or None
        else:
            base_url = NINEROUTER_DEFAULT_URL
            key = None
    if not key:
        key = ninerouter_keychain_key()
    return _normalise_ninerouter_url(base_url), key


def lookup_ninerouter(settings_path: Optional[Path] = None) -> Tuple[str, Optional[str]]:
    """Resolve 9router's /v1/systemone endpoint and Bearer key for the Jev transport."""
    base_url, key = lookup_ninerouter_base(settings_path)
    return _normalise_ninerouter_endpoint(base_url), key


def _state_dir() -> Path:
    return Path(os.environ.get("SANTAWORK_HOME") or Path.home() / ".santawork")


def jev_config() -> dict:
    """The `jev` block of the first SantaWork config that has one ($SANTAWORK_CONFIG, ~/.santawork/config.json,
    <repo>/config/santawork.json) over the per-provider defaults; OpenCode Free when no config says otherwise.
    An unknown provider is treated as `custom`."""
    cfg = {"provider": DEFAULT_JEV_PROVIDER, **JEV_ROUTE_DEFAULTS[DEFAULT_JEV_PROVIDER]}
    repo = os.environ.get("SANTAWORK_ROOT") or os.environ.get("SANTACLAUDE_ROOT") or Path(__file__).resolve().parents[3]
    candidates = ([Path(os.environ["SANTAWORK_CONFIG"])] if os.environ.get("SANTAWORK_CONFIG") else [])
    candidates += [_state_dir() / "config.json", Path(repo) / "config" / "santawork.json"]
    for path in candidates:
        try:
            block = json.loads(path.read_text(encoding="utf-8")).get("jev")
        except (OSError, ValueError, AttributeError):
            continue
        if not isinstance(block, dict):
            continue
        provider = str(block.get("provider") or "").strip().lower() or cfg["provider"]
        provider = provider if provider in JEV_ROUTE_DEFAULTS else "custom"
        cfg = {"provider": provider, **JEV_ROUTE_DEFAULTS[provider]}
        cfg.update({k: str(block[k]).strip() for k in ("endpoint", "model") if str(block.get(k) or "").strip()})
        break
    return cfg


def _provider_secrets(gemini: bool = False) -> dict:
    """Prefer gemini_decision for Gemini routes, otherwise use jev in provider-secrets.json."""
    try:
        data = json.loads((_state_dir() / "provider-secrets.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}

    if not isinstance(data, dict):
        return {}
    providers = data.get("providers")
    for name in (("gemini_decision", "jev") if gemini else ("jev",)):
        for records in (providers, data):
            record = records.get(name) if isinstance(records, dict) else None
            if isinstance(record, dict) and isinstance(record.get("api_key"), str) and record["api_key"].strip():
                return record
    return {}


def _is_gemini_decisions(route: str, endpoint: Optional[str]) -> bool:
    if route == "gemini":
        return True
    try:
        parsed = urlparse(endpoint or "")
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    path = (parsed.path or "").rstrip("/")
    return (host == "googleapis.com" or host.endswith(".googleapis.com")) or path.endswith("/decisions")


def _configured_route(jev: Any) -> Tuple[Optional[str], str, Optional[str], str, bool]:
    """(endpoint, model, key, route, enabled) of the primary pick, from jev_config().
    Key: jev.api_key in provider-secrets.json > $OPENCODE_API_KEY > "public" on OpenCode. `typesafe` is the
    fallback route itself, and `custom` without an endpoint has nothing to call: both report enabled=False."""
    cfg = jev_config()
    provider = cfg["provider"]
    if provider == "typesafe":
        return None, "", None, provider, False
    endpoint, model = cfg["endpoint"], cfg["model"]
    gemini = _is_gemini_decisions(provider, endpoint)
    key = str(_provider_secrets(gemini).get("api_key") or "").strip() or None
    if provider == "9router":
        discovered = jev.lookup_ninerouter() if hasattr(jev, "lookup_ninerouter") else lookup_ninerouter()
        return (endpoint or discovered[0]), model, key or discovered[1], provider, True
    if not endpoint:
        return None, model, None, provider, False
    try:
        parsed = urlparse(endpoint)
        host = parsed.hostname or ""
        if parsed.scheme not in ("http", "https") or not host:
            return None, model, None, provider, False
    except ValueError:
        return None, model, None, provider, False
    if not key and gemini:
        key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip() or None
    elif key is None and (provider == "opencode" or host == "opencode.ai" or host.endswith(".opencode.ai")):
        key = os.environ.get("OPENCODE_API_KEY", "").strip() or "public"
    return endpoint, model, key, provider, True


def _valid_options(options: Any) -> bool:
    return (isinstance(options, dict) and bool(options)
            and all(isinstance(k, str) and k and isinstance(v, str) for k, v in options.items()))


def _pick_gemini_once(
    jev: Any,
    state_text: str,
    options: dict,
    timeout_s: float,
    *,
    key: Optional[str],
    endpoint: Optional[str],
    model: Optional[str],
    transport: Optional[Callable] = None,
    clock: Callable[[], float] = time.monotonic,
) -> Tuple[Optional[Tuple[Optional[str], Optional[float], int]], Optional[str]]:
    if not key:
        return None, "no_key"
    if not endpoint:
        return None, "jev_endpoint_missing"
    body_obj = {
        "model": model or GEMINI_MODEL,
        "input": state_text[:MAX_STATE_CHARS],
        "questions": {
            QUESTION_ID: {
                "type": "choice",
                "instructions": INSTRUCTIONS,
                "criteria": {**options, NONE_ID: NONE_CRITERION},
            }
        },
    }
    body_bytes = json.dumps(body_obj).encode("utf-8")
    headers = {
        "x-goog-api-key": key,
        "Content-Type": "application/json",
    }
    started = clock()
    try:
        if transport is not None:
            res = transport(endpoint, body_bytes, headers, timeout_s)
        else:
            ca_path = getattr(jev, "SYSTEM_CA_FILE", "")
            ctx = ssl.create_default_context(cafile=ca_path if ca_path and os.path.exists(ca_path) else None) \
                if endpoint.startswith("https://") else None
            req = urllib.request.Request(endpoint, data=body_bytes, method="POST")
            for name, value in headers.items():
                req.add_unredirected_header(name, value)
            with urllib.request.urlopen(req, timeout=timeout_s, context=ctx) as resp:
                res = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        return None, f"http_{e.code}"
    except TimeoutError:
        return None, "timeout"
    except Exception as e:
        if hasattr(jev, "JevUnavailable") and isinstance(e, jev.JevUnavailable):
            return None, str(e) or "jev_unavailable"
        return None, f"transport_{type(e).__name__}"
    ms = round((clock() - started) * 1000)
    if not isinstance(res, dict) or not isinstance(res.get("answers"), dict):
        return None, "malformed_response"
    ans = res["answers"].get(QUESTION_ID)
    if not isinstance(ans, dict) or not isinstance(ans.get("choice"), str):
        return None, "malformed_response"
    raw_choice = ans["choice"]
    if raw_choice != NONE_ID and raw_choice not in options:
        return None, "choice_outside_options"
    probs = ans.get("probabilities") if isinstance(ans.get("probabilities"), dict) else {}
    raw_prob = probs.get(raw_choice, ans.get("confidence"))
    prob = float(raw_prob) if isinstance(raw_prob, (int, float)) else None
    choice = None if raw_choice == NONE_ID else raw_choice
    return (choice, prob, ms), None


def _pick_once(
    jev: Any,
    state_text: str,
    options: dict,
    timeout_s: float,
    *,
    key: Optional[str],
    endpoint: Optional[str] = None,
    model: Optional[str] = None,
    transport: Optional[Callable] = None,
    allow_null_prob: bool = False,
    clock: Callable[[], float] = time.monotonic,
) -> Tuple[Optional[Tuple[Optional[str], Optional[float], int]], Optional[str]]:
    if not key:
        return None, "no_key"
    kwargs: dict = {"timeout_s": timeout_s}
    if endpoint is not None:
        kwargs["endpoint"] = endpoint
    if model is not None:
        kwargs["model"] = model
    if transport is not None:
        kwargs["transport"] = transport
    else:
        kwargs["ca_file"] = jev.SYSTEM_CA_FILE if os.path.exists(jev.SYSTEM_CA_FILE) else None
    try:
        sel = jev.JevChoiceSelector(key, **kwargs)
        missing_prob = False
        if allow_null_prob and hasattr(sel, "_transport"):
            orig_transport = sel._transport

            def _wrapped_transport(url: str, body: bytes, headers: Any, t: float) -> Any:
                nonlocal missing_prob
                res = orig_transport(url, body, headers, t)
                if isinstance(res, dict) and isinstance(res.get("answers"), dict):
                    ans = res["answers"].get(QUESTION_ID)
                    if isinstance(ans, dict) and isinstance(ans.get("choice"), str):
                        probs = ans.get("probabilities")
                        if probs is None or (isinstance(probs, dict) and ans["choice"] not in probs):
                            missing_prob = True
                            res = {
                                **res,
                                "answers": {
                                    **res["answers"],
                                    QUESTION_ID: {**ans, "probabilities": {ans["choice"]: 0.0}},
                                },
                            }
                return res

            sel._transport = _wrapped_transport
        started = clock()
        pick = sel.choose(
            {"task": state_text[:MAX_STATE_CHARS]},
            QUESTION_ID,
            INSTRUCTIONS,
            options,
            (NONE_ID, NONE_CRITERION),
        )
        ms = round((clock() - started) * 1000)
        prob = None if (allow_null_prob and (missing_prob or pick.probability is None)) else pick.probability
        return (pick.choice, prob, ms), None
    except jev.JevUnavailable as e:
        return None, str(e) or "jev_unavailable"
    except (OSError, ssl.SSLError, ValueError) as e:
        return None, f"setup_{type(e).__name__}"


def run(
    payload: Any,
    *,
    jev: Any = None,
    key: Optional[str] = None,
    transport: Optional[Callable] = None,
    ninerouter_key: Optional[str] = None,
    ninerouter_endpoint: Optional[str] = None,
    ninerouter_model: str = NINEROUTER_MODEL,
    ninerouter_transport: Optional[Callable] = None,
    typesafe_key: Optional[str] = None,
    typesafe_transport: Optional[Callable] = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """One job pick: the configured route first (OpenCode Free unless the config says otherwise), falls back to
    direct TypeSafe on any primary failure. jev / keys / transports are injectable so tests never reach the
    network or Keychain."""
    if not isinstance(payload, dict) or not isinstance(payload.get("state_text"), str) \
            or not _valid_options(payload.get("options")):
        return {"error": "bad_input"}
    try:
        timeout_s = min(max(float(payload.get("timeout_s", 4.0)), 0.5), 10.0)
    except (TypeError, ValueError):
        return {"error": "bad_input"}
    options = payload["options"]
    if NONE_ID in options:
        return {"error": "option_collides_with_none_option"}
    if jev is None:
        try:
            jev = load_jev_choice()
        except Exception:  # missing file or a broken module: Jev is simply unavailable
            return {"error": "jev_choice_unavailable"}
    if len(options) + 1 > getattr(jev, "MAX_OPTIONS", 255):
        return {"error": "too_many_options"}

    test_injected = any(x is not None for x in (
        ninerouter_transport, typesafe_transport, transport,
        ninerouter_key, typesafe_key, key,
    ))
    ts_transport = typesafe_transport if typesafe_transport is not None else transport
    ts_key_arg = typesafe_key if typesafe_key is not None else key

    # 1. Primary: the legacy injected 9router chain, else the configured route
    primary: Optional[Tuple[Optional[str], str, Optional[str], str]] = None
    nr_error: Optional[str] = None
    if test_injected:
        if ninerouter_transport is not None or ninerouter_key is not None:
            nr_ep = _normalise_ninerouter_endpoint(ninerouter_endpoint or NINEROUTER_DEFAULT_URL)
            nr_k = ("test-ninerouter-key" if ninerouter_transport is not None else "") \
                if ninerouter_key is None else ninerouter_key
            primary = (nr_ep, ninerouter_model, nr_k, "9router")
    else:
        endpoint, model, key, route, enabled = _configured_route(jev)
        if not enabled and route != "typesafe":
            return {"error": "jev_endpoint_missing"}
        primary = (endpoint, model, key, route) if enabled else None
    if primary is not None:
        nr_ep, model, nr_k, route = primary
        picker = _pick_gemini_once if _is_gemini_decisions(route, nr_ep) else _pick_once
        nr_res, nr_error = picker(jev, payload["state_text"], options, timeout_s, key=nr_k,
                                  endpoint=nr_ep, model=model, transport=ninerouter_transport, clock=clock,
                                  **({"allow_null_prob": True} if picker is _pick_once else {}))
        if nr_res is not None:
            choice, prob, ms = nr_res
            return {"job": choice, "probability": prob, "ms": ms, "route": route}

    # 2. Fall back to direct TypeSafe
    if test_injected:
        if ts_transport is None and ts_key_arg is None:
            ts_k: Optional[str] = ""
        else:
            ts_k = ("test-typesafe-key" if ts_transport is not None else "") if ts_key_arg is None else ts_key_arg
    else:
        ts_k = jev.lookup_key(key_file=str(_state_dir() / "typesafe.key")) if ts_key_arg is None else ts_key_arg

    ts_res, ts_error = _pick_once(
        jev,
        payload["state_text"],
        options,
        timeout_s,
        key=ts_k,
        transport=ts_transport,
        allow_null_prob=False,
        clock=clock,
    )
    if ts_res is not None:
        choice, prob, ms = ts_res
        out: dict = {"job": choice, "probability": prob, "ms": ms, "route": "typesafe"}
        if nr_error:
            out["ninerouter_error"] = nr_error
        return out

    err_out: dict = {"error": ts_error or "jev_unavailable"}
    if nr_error:
        err_out["ninerouter_error"] = nr_error
    return err_out


def print_ninerouter_env(stdout=None) -> int:
    """Emit the resolved gateway credentials only over stdout for the local supervisor pipe."""
    stdout = stdout or sys.stdout
    try:
        url, key = lookup_ninerouter_base()
        out = {"ok": True, "url": url, "key": key} if key else {"ok": False, "reason": "key unavailable"}
    except Exception as e:  # never a traceback (it could quote credentials or environment data)
        out = {"ok": False, "reason": f"resolver_{type(e).__name__}"}
    stdout.write(json.dumps(out) + "\n")
    stdout.flush()
    return 0


def main(stdin=None, stdout=None) -> int:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    try:
        payload = json.loads(stdin.read() or "null")
    except ValueError:
        payload = None
    try:
        out = run(payload)
    except Exception as e:  # never a traceback (it could quote request data); a short reason only
        out = {"error": f"internal_{type(e).__name__}"}
    stdout.write(json.dumps(out) + "\n")
    stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(print_ninerouter_env() if "--print-env" in sys.argv[1:] else main())

