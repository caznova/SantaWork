#!/usr/bin/env python3
"""Re-check 9router chat-model availability and optionally update hidden models.

The gateway URL and token are read only from ``~/.claude/settings.json``. They are
never printed. Run this manually from the SantaWork checkout:

    .venv/bin/python scripts/check-chat-models.py
    .venv/bin/python scripts/check-chat-models.py --apply
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_DIR = ROOT / "dashboard"
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

from svc_chat import NON_CHAT_MODELS  # noqa: E402

SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
HIDDEN_MODELS_PATH = ROOT / "config" / "chat_hidden_models.json"
PROMPT = "Reply with exactly OK"
MODELS_TIMEOUT_S = 20.0
MESSAGE_TIMEOUT_S = 60.0
MAX_WORKERS = 6


class GatewayUnreachable(RuntimeError):
    """The gateway could not be contacted, so no configuration may be changed."""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: str
    elapsed_s: float
    network_error: str | None = None


@dataclass(frozen=True)
class ModelResult:
    model_id: str
    alive: bool
    status: int
    attempts: int
    response_text: str
    error: str | None = None


def gateway_settings(settings_path: Path = SETTINGS_PATH) -> tuple[str, str]:
    """Return normalised gateway root URL and token from Claude's settings file."""
    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GatewayUnreachable(f"cannot read gateway settings: {exc}") from exc
    env = raw.get("env")
    if not isinstance(env, dict):
        raise GatewayUnreachable("gateway settings have no env object")
    base_url = env.get("ANTHROPIC_BASE_URL")
    token = env.get("ANTHROPIC_AUTH_TOKEN")
    if not isinstance(base_url, str) or not base_url.strip():
        raise GatewayUnreachable("ANTHROPIC_BASE_URL is not configured")
    if not isinstance(token, str) or not token:
        raise GatewayUnreachable("ANTHROPIC_AUTH_TOKEN is not configured")
    root = base_url.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    return root, token


def request_json(
    method: str,
    url: str,
    token: str,
    body: dict[str, Any] | None = None,
    timeout_s: float = MESSAGE_TIMEOUT_S,
) -> HttpResponse:
    """Send one gateway request, retaining HTTP errors as responses."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
    }
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            return HttpResponse(response.status, response.read().decode("utf-8", "replace"), time.monotonic() - started)
    except urllib.error.HTTPError as exc:
        return HttpResponse(exc.code, exc.read().decode("utf-8", "replace"), time.monotonic() - started)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return HttpResponse(0, "", time.monotonic() - started, f"{type(exc).__name__}: {exc}")


def extract_text(response_body: str) -> str:
    """Extract assistant text from Anthropic JSON or SSE content-block events."""
    decoder = json.JSONDecoder()
    try:
        payload, _ = decoder.raw_decode(response_body.lstrip())
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        return "".join(_text_from_content(payload.get("content")))

    text_parts: list[str] = []
    for line in response_body.splitlines():
        if not line.startswith("data:"):
            continue
        try:
            event = json.loads(line.removeprefix("data:").strip())
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type == "content_block_start":
            content_block = event.get("content_block")
            text_parts.extend(_text_from_content([content_block]))
        elif event_type == "content_block_delta":
            delta = event.get("delta")
            if isinstance(delta, dict) and delta.get("type") == "text_delta":
                text = delta.get("text")
                if isinstance(text, str):
                    text_parts.append(text)
    return "".join(text_parts)


def _text_from_content(content: object) -> list[str]:
    if not isinstance(content, list):
        return []
    return [
        block["text"]
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ]


def redact(value: str, token: str) -> str:
    """Prevent the configured gateway token from reaching terminal output."""
    return value.replace(token, "<token>") if token else value


def check_model(model_id: str, root_url: str, token: str) -> ModelResult:
    """Ping a model at most twice; it is alive only when its text is exactly OK."""
    last_response = HttpResponse(0, "", 0.0, "no response")
    last_text = ""
    for attempt in range(1, 3):
        response = request_json(
            "POST",
            f"{root_url}/v1/messages",
            token,
            {"model": model_id, "max_tokens": 512, "messages": [{"role": "user", "content": PROMPT}]},
        )
        text = extract_text(response.body)
        if response.status == 200 and text.strip() == "OK":
            return ModelResult(model_id, True, response.status, attempt, text.strip())
        last_response = response
        last_text = text.strip()
    error = redact(last_response.network_error, token) if last_response.network_error else None
    if error is None and last_response.status != 200:
        error = f"HTTP {last_response.status}"
    elif error is None:
        error = "response was not exactly OK"
    return ModelResult(model_id, False, last_response.status, 2, last_text, error)


def catalog_chat_models(root_url: str, token: str) -> list[str]:
    """Return unique chat-capable ids or raise only when the gateway is unreachable."""
    response = request_json("GET", f"{root_url}/v1/models", token, timeout_s=MODELS_TIMEOUT_S)
    if response.status == 0:
        raise GatewayUnreachable(response.network_error or "gateway did not respond")
    if response.status != 200:
        raise RuntimeError(f"/v1/models returned HTTP {response.status}")
    try:
        payload = json.loads(response.body)
    except json.JSONDecodeError as exc:
        raise RuntimeError("/v1/models returned invalid JSON") from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise RuntimeError("/v1/models response has no data list")
    return sorted({item["id"] for item in data if isinstance(item, dict) and isinstance(item.get("id"), str) and not NON_CHAT_MODELS.search(item["id"])})


def read_hidden_models(path: Path) -> tuple[str, list[str]]:
    """Load the static hidden-model configuration with strict shape validation."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"cannot read hidden-model config: {exc}") from exc
    hidden = payload.get("hidden") if isinstance(payload, dict) else None
    if not isinstance(hidden, list) or not all(isinstance(model_id, str) for model_id in hidden):
        raise RuntimeError("hidden-model config has no string hidden list")
    note = payload.get("note", "")
    return note if isinstance(note, str) else "", hidden


def write_hidden_models(path: Path, hidden: Iterable[str]) -> None:
    """Atomically replace the hidden-model config after all checks complete."""
    payload = {
        "note": f"9router ids hidden from the dashboard chat list and pool catalog; verified dead/non-chat on {date.today().isoformat()} — re-check before removing",
        "hidden": list(hidden),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False) as output:
        json.dump(payload, output, indent=2, ensure_ascii=False)
        output.write("\n")
        temporary_path = Path(output.name)
    try:
        os.replace(temporary_path, path)
    except OSError:
        temporary_path.unlink(missing_ok=True)
        raise


def updated_hidden_models(existing: list[str], results: Iterable[ModelResult]) -> list[str]:
    """Change only ids that were checked; skipped or absent ids retain their state."""
    outcomes = {result.model_id: result.alive for result in results}
    retained = [model_id for model_id in existing if not outcomes.get(model_id, False)]
    additions = sorted(model_id for model_id, alive in outcomes.items() if not alive and model_id not in retained)
    return retained + additions


def print_table(results: Iterable[ModelResult], skipped: Iterable[str], emit: Callable[[str], None]) -> None:
    """Print a human-readable result table without gateway credentials."""
    emit(f"{'MODEL':<58} {'STATE':<5} {'HTTP':<4} {'TRY':<3} DETAIL")
    for result in results:
        state = "OK" if result.alive else "DEAD"
        detail = result.response_text or result.error or ""
        emit(f"{result.model_id:<58} {state:<5} {result.status:<4} {result.attempts:<3} {detail}")
    for model_id in skipped:
        emit(f"{model_id:<58} {'SKIP':<5} {'-':<4} {'-':<3} vercel excluded (use --include-vercel)")


def run_check(
    *,
    settings_path: Path | None = None,
    hidden_path: Path | None = None,
    include_vercel: bool = False,
    apply: bool = False,
    emit: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Check the live catalog and optionally apply the precisely scoped hidden-list update."""
    settings_path = SETTINGS_PATH if settings_path is None else settings_path
    hidden_path = HIDDEN_MODELS_PATH if hidden_path is None else hidden_path
    root_url, token = gateway_settings(settings_path)
    existing_note, existing_hidden = read_hidden_models(hidden_path)
    del existing_note
    chat_models = catalog_chat_models(root_url, token)
    skipped = [model_id for model_id in chat_models if model_id.startswith("vercel/") and not include_vercel]
    targets = [model_id for model_id in chat_models if model_id not in skipped]
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        results = list(executor.map(lambda model_id: check_model(model_id, root_url, token), targets))
    print_table(results, skipped, emit)
    next_hidden = updated_hidden_models(existing_hidden, results)
    applied = False
    if apply:
        write_hidden_models(hidden_path, next_hidden)
        applied = True
    summary = {
        "catalog_models": len(chat_models),
        "checked_models": len(results),
        "alive": sorted(result.model_id for result in results if result.alive),
        "dead": sorted(result.model_id for result in results if not result.alive),
        "skipped": skipped,
        "applied": applied,
        "hidden_before": existing_hidden,
        "hidden_after": next_hidden if apply else existing_hidden,
    }
    emit(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Check 9router chat models and maintain hidden models.")
    parser.add_argument("--apply", action="store_true", help="atomically update config/chat_hidden_models.json")
    parser.add_argument("--include-vercel", action="store_true", help="also ping vercel/* models (uses gateway credit)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        run_check(include_vercel=args.include_vercel, apply=args.apply)
    except GatewayUnreachable as exc:
        print(f"gateway unreachable: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"check not applied: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
