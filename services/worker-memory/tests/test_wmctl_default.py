from __future__ import annotations

import importlib.util
from pathlib import Path


WMCTL_PATH = Path(__file__).resolve().parents[1] / "scripts" / "wmctl.py"


def test_wmctl_defaults_to_live_gateway_port(monkeypatch):
    monkeypatch.delenv("WM_GATEWAY", raising=False)
    spec = importlib.util.spec_from_file_location("wmctl", WMCTL_PATH)
    assert spec is not None and spec.loader is not None
    wmctl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wmctl)

    assert wmctl.DEFAULT_BASE == "http://127.0.0.1:19642"
