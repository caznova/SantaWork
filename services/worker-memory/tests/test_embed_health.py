"""Model-cache readiness regression; no MLX load or live services required."""
from __future__ import annotations

import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import embed_service


@pytest.mark.parametrize("state", ["missing", "empty", "broken-link", "present"])
def test_healthz_requires_model_cache(tmp_path, monkeypatch, state):
    monkeypatch.setenv("HF_HOME", str(tmp_path))
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    cache = tmp_path / "hub"
    snapshot = cache / ("models--" + embed_service.MODEL_ID.replace("/", "--")) / "snapshots" / "abc"
    if state != "missing":
        snapshot.mkdir(parents=True)
    if state == "present":
        (snapshot / "config.json").write_text("{}")
    elif state == "broken-link":
        (snapshot / "config.json").symlink_to(tmp_path / "absent-blob")
    response = TestClient(embed_service.app).get("/healthz")
    assert response.status_code == (200 if state == "present" else 503)
    expected = {"ok": state == "present", "model": embed_service.MODEL_ID,
                "family": embed_service.FAMILY}
    expected.update({"dims": embed_service.EMBED_DIMS} if state == "present" else
                    {"error": "model cache missing", "cache": str(cache)})
    assert response.json() == expected


def test_cache_location_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    assert embed_service.model_cache_dir() == tmp_path / ".cache/huggingface/hub"
    monkeypatch.setenv("HF_HOME", str(tmp_path / "home"))
    assert embed_service.model_cache_dir() == tmp_path / "home/hub"
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "override"))
    assert embed_service.model_cache_dir() == tmp_path / "override"


def test_embed_route_is_sync_and_does_not_block_loop():
    import inspect
    assert not inspect.iscoroutinefunction(embed_service.embed)


def test_broker_fail_open_only_on_connect_error_not_read_timeout(monkeypatch):
    import shutil
    import socket as _socket
    import tempfile
    import threading

    sock_dir = tempfile.mkdtemp(dir="/tmp", prefix="wm-b-")
    try:
        # 1) Missing Unix socket -> fail-open (daemon absent)
        missing = os.path.join(sock_dir, "absent.sock")
        monkeypatch.setattr(embed_service, "GPU_BROKER_SOCKET", missing)
        monkeypatch.setattr(embed_service, "GPU_BROKER_CONNECT_TIMEOUT_S", 0.2)
        monkeypatch.setattr(embed_service, "GPU_BROKER_READ_TIMEOUT_S", 0.25)
        granted, lease_id, reason = embed_service._gpu_broker_acquire(1)
        assert granted is True and lease_id is None and reason == "fail_open_connect"

        # 2) Socket accepts connection then stalls past read timeout -> DENIED (NOT fail-open)
        slow_sock = os.path.join(sock_dir, "slow.sock")
        srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        srv.bind(slow_sock)
        srv.listen(2)
        stop_evt = threading.Event()

        def _stall_server():
            try:
                conn, _ = srv.accept()
                conn.recv(4096)
                stop_evt.wait(2.0)
                conn.close()
            except OSError:
                pass

        t = threading.Thread(target=_stall_server, daemon=True)
        t.start()
        try:
            monkeypatch.setattr(embed_service, "GPU_BROKER_SOCKET", slow_sock)
            granted, lease_id, reason = embed_service._gpu_broker_acquire(1)
            assert granted is False and lease_id is None and reason == "broker_read_timeout"
        finally:
            stop_evt.set()
            srv.close()
            t.join(timeout=2.0)
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)


def test_embed_endpoint_releases_lease_even_when_embed_texts_raises(monkeypatch):
    import numpy as np

    released = []
    monkeypatch.setattr(embed_service, "SHARED_KEY", "")
    monkeypatch.setattr(embed_service, "_gpu_broker_acquire", lambda n: (True, "lease-xyz", "granted"))
    monkeypatch.setattr(embed_service, "_gpu_broker_release", lambda lid: released.append(lid))

    # Normal path
    monkeypatch.setattr(
        embed_service,
        "embed_texts",
        lambda texts, kind="query": np.ones((len(texts), embed_service.EMBED_DIMS), dtype=np.float32),
    )
    resp = TestClient(embed_service.app).post("/embed", json={"texts": ["hi"], "kind": "query"})
    assert resp.status_code == 200
    assert released == ["lease-xyz"]

    # Error path must still release
    def _boom(texts, kind="query"):
        raise RuntimeError("boom")

    monkeypatch.setattr(embed_service, "embed_texts", _boom)
    with pytest.raises(RuntimeError, match="boom"):
        TestClient(embed_service.app).post("/embed", json={"texts": ["hi"], "kind": "query"})
    assert released == ["lease-xyz", "lease-xyz"]

    # Broker denied -> 503 and no embed_texts call
    monkeypatch.setattr(embed_service, "_gpu_broker_acquire", lambda n: (False, None, "blocked_by:batch"))
    resp = TestClient(embed_service.app).post("/embed", json={"texts": ["hi"], "kind": "query"})
    assert resp.status_code == 503
    assert "blocked_by:batch" in resp.json()["detail"]


def test_broker_connect_timeout_fails_closed_not_open(monkeypatch):
    monkeypatch.setattr(embed_service, "GPU_BROKER_SOCKET", "/tmp/fake-timeout.sock")

    def _raise_timeout(self):
        raise TimeoutError("timed out")

    monkeypatch.setattr(embed_service._UnixBrokerHTTP, "connect", _raise_timeout)
    granted, lease_id, reason = embed_service._gpu_broker_acquire(1)
    assert granted is False and lease_id is None and reason == "broker_connect_timeout"
