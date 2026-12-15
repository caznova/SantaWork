"""Verification tests for Mission Control v2 Project Goal UI (Chat + Overview tabs)."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TABS = ROOT / "dashboard" / "v2" / "static" / "tabs"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_goal_ui_scripts_pass_node_syntax_check():
    for name in ("chat.js", "overview.js"):
        res = subprocess.run(["node", "--check", str(TABS / name)], capture_output=True, text=True)
        assert res.returncode == 0, f"{name} syntax error: {res.stderr}"


def test_goal_ui_api_contracts_and_safe_dom_rendering():
    chat_js = (TABS / "chat.js").read_text(encoding="utf-8")
    overview_js = (TABS / "overview.js").read_text(encoding="utf-8")
    chat_css = (TABS / "chat.css").read_text(encoding="utf-8")
    overview_css = (TABS / "overview.css").read_text(encoding="utf-8")

    # API routes match backend svc_goals.py
    assert 'GOALS_API = "/api/svc/goals/"' in chat_js
    assert '"for-session"' in chat_js
    assert '"nudge"' in chat_js
    assert '"/api/svc/goals/list"' in overview_js
    assert '"/api/svc/goals/nudge"' in overview_js
    assert '"/api/svc/goals/status"' in overview_js
    assert '"/api/svc/goals/delete"' in overview_js

    # Zero innerHTML inside goal renderers (XSS safe)
    chat_goal_block = chat_js[chat_js.index("function goalStatusTone"):chat_js.index("function mount(host, ctx)")]
    assert "innerHTML" not in chat_goal_block
    ov_goal_block = overview_js[overview_js.index("function renderGoals"):overview_js.index("function render(snapshot")]
    assert "innerHTML" not in ov_goal_block

    # Matching CSS selectors exist
    for cls in (".chat-goal-banner", ".chat-goal-bar", ".chat-goal-fill", ".chat-goal-milestones"):
        assert cls in chat_css
    for cls in (".ov-goal-list", ".ov-goal-card", ".ov-goal-bar", ".ov-goal-fill", ".ov-goal-actions"):
        assert cls in overview_css
