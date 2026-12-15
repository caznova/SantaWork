from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("dashboard_bootstrap_test", ROOT / "dashboard" / "server.py")
assert spec and spec.loader
server = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = server
# server.py creates events.db and imports home-bound svc_* modules during collection.
_tmp_home = tempfile.TemporaryDirectory()
with mock.patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec.loader.exec_module(server)


def test_dashboard_bootstraps_missing_config_and_preserves_existing(tmp_path: Path, monkeypatch) -> None:
    live = tmp_path / "santaclaude.json"
    template = tmp_path / "santaclaude-example.json"
    template.write_text('{"mode_routes": {}}', encoding="utf-8")
    monkeypatch.setattr(server, "CONFIG_PATH", live)
    server.read_pool_config()
    assert live.read_text(encoding="utf-8") == template.read_text(encoding="utf-8")
    live.write_text('{"mode_routes": {}, "local": true}', encoding="utf-8")
    server.bootstrap_config(live)
    assert live.read_text(encoding="utf-8") == '{"mode_routes": {}, "local": true}'
