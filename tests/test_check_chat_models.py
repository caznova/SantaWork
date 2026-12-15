"""Regression tests for scripts/check-chat-models.py using a real local HTTP server."""
from __future__ import annotations

import importlib.util
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-chat-models.py"
spec = importlib.util.spec_from_file_location("check_chat_models", SCRIPT)
assert spec is not None and spec.loader is not None
checker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = checker
spec.loader.exec_module(checker)


class GatewayServer:
    def __init__(self, responses: dict[str, tuple[int, str]]) -> None:
        self.responses = responses
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path != "/v1/models":
                    self.send_error(404)
                    return
                self._send_json(200, {"data": [{"id": model_id} for model_id in outer.responses]})

            def do_POST(self) -> None:  # noqa: N802
                content_length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(content_length))
                model_id = payload["model"]
                status, kind = outer.responses[model_id]
                if kind == "sse":
                    body = (
                        'event: content_block_start\n'
                        'data: {"type":"content_block_start","content_block":{"type":"thinking","thinking":"ignore"}}\n\n'
                        'event: content_block_delta\n'
                        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"O"}}\n\n'
                        'event: content_block_delta\n'
                        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"K"}}\n\n'
                    ).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if kind == "ok":
                    result: dict[str, Any] = {"content": [{"type": "thinking", "thinking": "ignore"}, {"type": "text", "text": "OK"}]}
                else:
                    result = {"content": [{"type": "text", "text": kind}]}
                self._send_json(status, result)

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever)

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}/v1"

    def __enter__(self) -> GatewayServer:
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()


def write_config(tmp_path: Path, base_url: str, hidden: list[str]) -> tuple[Path, Path]:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": base_url, "ANTHROPIC_AUTH_TOKEN": "test-token"}}), encoding="utf-8")
    hidden_path = tmp_path / "chat_hidden_models.json"
    hidden_path.write_text(json.dumps({"note": "old", "hidden": hidden}, indent=2) + "\n", encoding="utf-8")
    return settings, hidden_path


def test_apply_adds_dead_removes_recovered_and_preserves_skipped_vercel(tmp_path: Path) -> None:
    responses = {
        "recovered/model": (200, "ok"),
        "new/dead": (503, "unavailable"),
        "stream/model": (200, "sse"),
        "vercel/skip": (200, "ok"),
    }
    with GatewayServer(responses) as gateway:
        settings, hidden_path = write_config(
            tmp_path,
            gateway.base_url,
            ["recovered/model", "vercel/skip", "oc/jev-1.13-free"],
        )
        summary = checker.run_check(settings_path=settings, hidden_path=hidden_path, apply=True, emit=lambda _: None)

    updated = json.loads(hidden_path.read_text(encoding="utf-8"))
    assert "recovered/model" not in updated["hidden"]
    assert "new/dead" in updated["hidden"]
    assert "stream/model" not in updated["hidden"]
    assert "vercel/skip" in updated["hidden"]
    assert "oc/jev-1.13-free" in updated["hidden"]
    assert summary["skipped"] == ["vercel/skip"]
    assert updated["note"].endswith("re-check before removing")


def test_unreachable_gateway_returns_exit_two_and_leaves_config_untouched(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    unused_socket = socket.socket()
    unused_socket.bind(("127.0.0.1", 0))
    _, port = unused_socket.getsockname()
    unused_socket.close()
    settings, hidden_path = write_config(tmp_path, f"http://127.0.0.1:{port}/v1", ["stay/hidden"])
    before = hidden_path.read_bytes()

    original_settings = checker.SETTINGS_PATH
    try:
        checker.SETTINGS_PATH = settings
        exit_code = checker.main(["--apply"])
    finally:
        checker.SETTINGS_PATH = original_settings

    assert exit_code == 2
    assert hidden_path.read_bytes() == before
    assert "gateway unreachable" in capsys.readouterr().err


def test_sse_text_delta_and_json_thinking_blocks_only_accept_exact_ok() -> None:
    assert checker.extract_text('{"content":[{"type":"thinking","thinking":"ignored"},{"type":"text","text":"OK"}]}data: [DONE]\n') == "OK"
    assert checker.extract_text('data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"OK"}}\n') == "OK"
