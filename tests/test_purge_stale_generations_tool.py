"""Tests for purge_stale_generations.py as a THIN client of the in-service
admin endpoint: the real CLI code over real HTTP; only the service side is
faked. The CLI must never touch Qdrant and never delete by itself — its
single side effect is one authenticated POST to
/api/v1/admin/purge_stale."""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

APP_DIR = Path(__file__).resolve().parents[1] / "services" / "code-index" / "app"

spec = importlib.util.spec_from_file_location(
    "purge_stale_generations_tool", APP_DIR / "purge_stale_generations.py")
tool = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = tool
spec.loader.exec_module(tool)

ADMIN_TOKEN = "super-secret-admin-token-do-not-print"


class RecordingService:
    """Fake code-index service: records every request the CLI makes and
    answers with a canned JSON response."""

    def __init__(self, response: dict, status: int = 200) -> None:
        self.response = response
        self.status = status
        self.requests: list[tuple[str, dict, str]] = []
        handler = self._handler()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def _handler(self):
        rec = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):    # silence test noise
                pass

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                rec.requests.append(
                    (self.path, body, self.headers.get("Authorization", "")))
                data = json.dumps(rec.response).encode("utf-8")
                self.send_response(rec.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return Handler

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def cfg(tmp_path):
    """server.json (raw — the CLI must not need the secrets file) plus an
    admin token file in the repo's established location shape."""
    server = tmp_path / "server.json"
    server.write_text(json.dumps({
        "port": 19631,
        # If the CLI ever regressed into talking to Qdrant directly, this
        # unroutable address would make it fail — it must never be used.
        "qdrant_url": "http://127.0.0.1:1",
        "projects": [
            {"project_id": "alpha", "worktree_id": "main",
             "collection": "alpha__main"},
            {"project_id": "beta", "worktree_id": "remote-main",
             "collection": "beta__remote_main"},
        ]}), encoding="utf-8")
    token_file = tmp_path / "admin.token"
    token_file.write_text(ADMIN_TOKEN + "\n", encoding="utf-8")
    return server, token_file


def run_cli(argv: list[str]) -> int:
    with patch.object(sys, "argv", ["purge_stale_generations.py"] + argv):
        return tool.main()


def test_dry_run_is_default_and_posts_dry_run_true(cfg, capsys):
    server, token_file = cfg
    svc = RecordingService({"dry_run": True, "projects": [{
        "project_id": "alpha", "worktree_id": "main",
        "collection": "alpha__main", "status": "dry_run",
        "serving": "G1", "stale": {"G0-OLD": 10}}]})
    try:
        code = run_cli(["--server-json", str(server), "--url", svc.url,
                        "--token-file", str(token_file)])
    finally:
        svc.close()
    assert code == 0
    assert len(svc.requests) == 1, svc.requests
    path, body, auth = svc.requests[0]
    assert path == "/api/v1/admin/purge_stale"
    assert body["dry_run"] is True            # default: report only
    assert "project" not in body              # all projects
    assert auth == f"Bearer {ADMIN_TOKEN}"
    out = capsys.readouterr().out
    assert ADMIN_TOKEN not in out, "admin token leaked to stdout"
    assert "dry-run complete" in out
    assert "G0-OLD" in out
    # The CLI is a pure client: no Qdrant client, no delete machinery.
    assert not hasattr(tool, "Qdrant")
    src = (APP_DIR / "purge_stale_generations.py").read_text(encoding="utf-8")
    assert "delete_by_filter" not in src
    assert "import indexer" not in src


def test_apply_posts_dry_run_false(cfg, capsys):
    server, token_file = cfg
    svc = RecordingService({"dry_run": False, "projects": [{
        "project_id": "alpha", "worktree_id": "main",
        "collection": "alpha__main", "status": "purged",
        "serving": "G1", "stale": {"G0-OLD": 10},
        "deleted_points": 10, "patched": True}]})
    try:
        code = run_cli(["--server-json", str(server), "--url", svc.url,
                        "--token-file", str(token_file), "--apply"])
    finally:
        svc.close()
    assert code == 0
    path, body, auth = svc.requests[0]
    assert body["dry_run"] is False
    assert auth == f"Bearer {ADMIN_TOKEN}"
    out = capsys.readouterr().out
    assert ADMIN_TOKEN not in out
    assert "dry-run complete" not in out
    assert "deleted 10" in out and "patched on-disk: True" in out


def test_refused_response_exits_nonzero(cfg, capsys):
    server, token_file = cfg
    svc = RecordingService({"dry_run": False, "projects": [{
        "project_id": "alpha", "worktree_id": "main",
        "collection": "alpha__main", "status": "refused",
        "reason": "cannot read semantic head: unable to open database file"}]})
    try:
        code = run_cli(["--server-json", str(server), "--url", svc.url,
                        "--token-file", str(token_file), "--apply"])
    finally:
        svc.close()
    assert code == 1
    out = capsys.readouterr().out
    assert "REFUSED" in out
    assert "cannot read semantic head" in out
    assert ADMIN_TOKEN not in out


def test_missing_token_exits_without_any_request(cfg, capsys):
    server, token_file = cfg
    token_file.unlink()
    svc = RecordingService({"dry_run": True, "projects": []})
    try:
        code = run_cli(["--server-json", str(server), "--url", svc.url,
                        "--token-file", str(token_file)])
    finally:
        svc.close()
    assert code == 2
    assert svc.requests == [], \
        "a client without credentials must not call the endpoint"
    out = capsys.readouterr().out
    assert "admin token missing" in out
    assert ADMIN_TOKEN not in out


def test_collection_flag_maps_to_project_key(cfg, capsys):
    server, token_file = cfg
    svc = RecordingService({"dry_run": True, "projects": []})
    try:
        code = run_cli(["--server-json", str(server), "--url", svc.url,
                        "--token-file", str(token_file),
                        "--collection", "beta__remote_main"])
    finally:
        svc.close()
    assert code == 0
    _, body, _ = svc.requests[0]
    assert body["project"] == "beta::remote-main"
    assert body["dry_run"] is True


def test_default_url_comes_from_server_json_port(cfg, monkeypatch, capsys):
    server, token_file = cfg
    captured: dict = {}

    def fake_post(url, body, token, timeout=300.0):
        captured["url"] = url
        captured["body"] = body
        captured["token"] = token
        return {"dry_run": True, "projects": []}

    monkeypatch.setattr(tool, "post_json", fake_post)
    code = run_cli(["--server-json", str(server),
                    "--token-file", str(token_file)])
    assert code == 0
    assert captured["url"] == ("http://127.0.0.1:19631"
                               "/api/v1/admin/purge_stale")
    assert captured["token"] == ADMIN_TOKEN
    assert ADMIN_TOKEN not in capsys.readouterr().out
