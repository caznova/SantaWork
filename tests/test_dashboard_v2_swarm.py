"""Regression: Swarm highlight never filters; thinking/replies merge with tool logs."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "dashboard" / "v2" / "static"
HARNESS = Path(__file__).with_name("dashboard_v2_swarm_harness.js")


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
def test_swarm_highlight_thinking_and_focus() -> None:
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), SWARMJS_PATH=str(STATIC / "tabs" / "swarm.js"))
    run = subprocess.run(["node", str(HARNESS)], capture_output=True, text=True, env=env, timeout=15)
    assert run.returncode == 0, run.stderr or run.stdout
    report = json.loads(run.stdout)
    assert report["errors"] == [], report
    assert report["checks"]["initial_cards"] == report["checks"]["linked_cards"] == 2, report
    assert report["checks"]["selected_card"] == "session-boss|worker-a", report
    assert report["checks"]["selected_row"] == "session-boss|worker-a", report
    assert report["checks"]["highlighted_lane"], report
    assert report["checks"]["thinking_line"], report
    assert report["checks"]["reply_line"], report
    assert report["checks"]["thinking_params"], report
    assert report["checks"]["drawer_entries"], report
    assert report["checks"]["drawer_filter"], report
    assert report["checks"]["drawer_toggle"], report
    assert report["checks"]["throttle"], report
    assert report["checks"]["per_card_toggle"], report
    assert report["checks"]["focus_restored"], report
    assert report["checks"]["cleared_on_escape"], report
    assert report["checks"]["no_topology_or_focus_bar"], report
    for check in ("boss_harness", "maki_boss", "pi_identity", "pipeline_origin", "pi_poll", "runner_summary",
                  "runner_request", "runner_stream", "expand_runner", "runner_filter", "runner_raw",
                  "runner_throttle", "runner_refresh"):
        assert report["checks"][check], (check, report)
    # The Diff tab is gone: no perf-table row action, worker-card button or drawer link may lead to it.
    assert report["checks"]["no_diff_controls"], report
    # A: default table order is the server's; sort only after a user click / ?sort=.
    assert report["checks"]["default_sort_none"], report
    assert report["checks"]["default_order_server"], report
    assert report["checks"]["click_sort_applies"], report
    # B: a hierarchy refresh keeps scroll, highlight, drawer and focus in place.
    assert report["checks"]["worker_key_before_merge"], report
    assert report["checks"]["scroll_restored"], report
    assert report["checks"]["highlight_survives_key_change"], report
    assert report["checks"]["drawer_follows_key_change"], report
    assert report["checks"]["focus_survives_key_change"], report
    assert report["checks"]["no_scroll_into_view_on_refresh"], report
    # C: agy/muse workers get an honest message and no transcript polling.
    assert report["checks"]["agy_no_poll"], report
    assert report["checks"]["muse_no_poll"], report
    assert report["checks"]["claude_still_polls"], report
    assert report["checks"]["agy_message"], report
    assert report["checks"]["muse_message"], report
    assert report["checks"]["claude_message"], report
    # D: truncated previews stay lazy and detail displays both complete payloads.
    for check in ("preview_listed", "no_prefetch", "detail_fetch", "detail_full_payload"):
        assert report["checks"][check], report
    # E: v3 disclosure — live cards stay outside the analytical panels, which start closed and persist.
    for check in ("cards_outside_analytics", "analytics_disclosure", "analytics_persisted", "live_empty_note"):
        assert report["checks"][check], (check, report)
