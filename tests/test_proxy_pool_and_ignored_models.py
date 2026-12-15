import io
import socket
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_providers_proxy_and_remote import proxy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dashboard import provider_gateway as gateway


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("SANTAWORK_HOME", str(tmp_path))
    return tmp_path / "config.json"


def test_proxy_credentials_and_deletion(config):
    body = {"id": "shared", "url": "socks5://proxy-user:proxy-pass@127.0.0.1:1080"}
    status, result = gateway.handle_proxy(config, "save", body)
    public = result["proxy"]
    assert status == 200 and public["has_credentials"] and public["url"] == "socks5://127.0.0.1:1080"
    assert gateway.list_proxies(config) == {"proxies": [public]}
    assert "proxy-pass" not in config.read_text()
    secret_path = config.with_name("provider-secrets.json")
    assert stat.S_IMODE(secret_path.stat().st_mode) == 0o600
    assert gateway._secrets()["proxies"]["shared"]["url_secret"] == body["url"]
    assert gateway.handle_proxy(config, "save", public)[1]["proxy"]["has_credentials"]
    assert not gateway.handle_proxy(config, "save", {**body, "clear_credentials": True})[1]["proxy"]["has_credentials"]
    gateway.handle_proxy(config, "save", body)
    assert gateway.handle(config, "save", {"id": "upstream", "base_url": "https://upstream.invalid",
                                            "proxy_ids": ["shared"]})[0] == 200
    assert gateway.handle_proxy(config, "delete", {"id": "shared"}) == (200, {"status": "ok"})
    assert gateway.list_proxies(config) == {"proxies": []}
    assert not gateway._secrets()["proxies"]
    assert gateway.list_providers(config)["providers"][0]["proxy_ids"] == []
    assert gateway.handle_proxy(config, "delete", {"id": "shared"})[0] == 404
    assert gateway.handle_proxy(config, "save", {**body, "id": "bad id"})[0] == 400
    with pytest.raises(ValueError, match="invalid proxy URL"):
        gateway.handle_proxy(config, "save", {**body, "url": "file:///tmp"})


def test_proxy_failover_and_model_refresh(config, proxy):
    port, calls, _, _, _ = proxy
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        gateway.handle_proxy(config, "save", {"id": "down", "url": f"http://127.0.0.1:{closed.getsockname()[1]}"})
        gateway.handle_proxy(config, "save", {"id": "up", "url": f"http://user:pass@127.0.0.1:{port}"})
        gateway.handle_proxy(config, "save", {"id": "skip", "url": f"http://127.0.0.1:{port}", "no_proxy": "upstream.invalid"})
        body = {"id": "upstream", "base_url": "http://upstream.invalid/v1", "proxy_ids": ["skip", "down", "up"],
                "models": ["manual"], "ignored_models": ["discovered/model"]}
        assert gateway.handle(config, "save", body)[0] == 200
        cfg = gateway.svc_common.read_json(config)
        assert gateway._proxies_for_provider(body, cfg, gateway._secrets()) == [
            f"http://127.0.0.1:{closed.getsockname()[1]}", f"http://user:pass@127.0.0.1:{port}"]
        assert gateway._proxies_for_provider({**body, "proxy_ids": ["skip"]}, cfg, {}) == [None]
        for proxy_id, expected in (("down", False), ("up", True)):
            status, result = gateway.handle_proxy(config, "test", {"id": proxy_id, "test_url": "http://127.0.0.1/v1/models"})
            assert status == 200 and result["ok"] is expected and result["latency_ms"] >= 0
            assert result["http_status"] == (200 if expected else None) and bool(result["error"]) is not expected
        assert calls.get(timeout=1)[0] == "http://127.0.0.1/v1/models"
        status, result = gateway.handle(config, "discover-models", {"id": "upstream", "save": True, "keep_manual": True})
        assert status == 200 and result["ok"] and result["proxy_used"]
        assert result["provider"]["models"] == ["manual", "discovered/model"]
        assert result["provider"]["active_models"] == ["manual"]
        gateway.handle(config, "discover-models", {"id": "upstream", "save": True})
        assert gateway.custom_providers(config)[0]["models"] == []
        assert gateway.list_providers(config)["providers"][0]["ignored_models"] == ["discovered/model"]
        assert gateway.handle(config, "set-ignored", {"id": "upstream", "model": "discovered/model", "ignored": False})[1][
            "provider"]["active_models"] == ["discovered/model"]
        status, result = gateway.handle(config, "set-ignored", {"id": "upstream", "ignored_models": ["discovered/model"]})
        assert status == 200 and result["provider"]["active_models"] == []
        with pytest.raises(ValueError, match="invalid model ID"):
            gateway.handle(config, "set-ignored", {"id": "upstream", "ignored_models": ["\n"]})
        statuses = []
        handler = SimpleNamespace(headers={}, wfile=io.BytesIO(), send_response=statuses.append,
                                  send_header=lambda *_: None, end_headers=lambda: None)
        gateway.forward(handler, config, "GET", "upstream/v1/models", "", True)
        assert statuses == [200] and b"discovered/model" in handler.wfile.getvalue()
