"""Tests for SantaClaude Project Goal & Auto-Continue Engine (0% -> 100%)."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))

import agent_watcher
import server
import svc_goals
from svc_common import ServiceError


@pytest.fixture
def goals_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / ".santaclaude" / "goals.db"
    monkeypatch.setenv("SANTA_GOALS_DB", str(db))
    monkeypatch.setenv("SANTA_GOAL_ALLOW_FAST_GRACE", "1")
    svc_goals.set_watcher_hooks(active=False)
    svc_goals.configure_runtime(chat=None, pipelines_dir=tmp_path / "pipelines")
    return db


def _sample_milestones():
    return [
        {"id": "M1", "title": "Build API", "kind": "work", "acceptance": "unit tests green"},
        {"id": "M2", "title": "Add UI", "kind": "work", "depends_on": ["M1"], "acceptance": "render green"},
        {"id": "M3", "title": "Independent review", "kind": "review", "depends_on": ["M2"], "acceptance": "MUST-FIX=0"},
    ]


def test_create_dag_validation_and_progress_math(tmp_path: Path, goals_db: Path):
    proj = tmp_path / "projects" / "Demo"
    proj.mkdir(parents=True)

    # Reject unknown dep and cycles cleanly
    with pytest.raises(ServiceError) as exc_unknown:
        svc_goals.create_goal({
            "title": "Bad dep",
            "cwd": str(proj),
            "milestones": [{"id": "M1", "title": "A", "depends_on": ["M99"]}],
        })
    assert exc_unknown.value.status == 400

    with pytest.raises(ServiceError) as exc_cycle:
        svc_goals.create_goal({
            "title": "Cycle",
            "cwd": str(proj),
            "milestones": [
                {"id": "M1", "title": "A", "depends_on": ["M2"]},
                {"id": "M2", "title": "B", "depends_on": ["M1"]},
            ],
        })
    assert exc_cycle.value.status == 400 and "cycle" in exc_cycle.value.message.lower()

    goal = svc_goals.create_goal({
        "id": "goal_demo",
        "title": "Ship Demo 1.0",
        "cwd": str(proj),
        "owner_chat_sid": "boss-1",
        "require_review": True,
        "milestones": _sample_milestones(),
    })
    assert goal["id"] == "goal_demo"
    assert goal["project"] == "Demo"
    assert goal["progress"]["percent"] == 0
    assert goal["progress"]["unblocked_ids"] == ["M1"]
    assert goal["progress"]["can_complete"] is False

    # Premature completion fails closed (409)
    with pytest.raises(ServiceError) as exc_premature:
        svc_goals.update_goal_status("goal_demo", "complete")
    assert exc_premature.value.status == 409
    assert "M1" in exc_premature.value.message

    # Complete M1 -> unlocks M2
    goal, ready = svc_goals.update_milestone("goal_demo", "M1", {"status": "done", "evidence": "commit abc123"})
    assert ready is False
    assert goal["progress"]["percent"] == 33
    assert goal["progress"]["unblocked_ids"] == ["M2"]

    # Skip M2 -> unlocks M3, total becomes 2 (M1, M3) -> 50%
    goal, ready = svc_goals.update_milestone("goal_demo", "M2", {"status": "skipped"})
    assert ready is False
    assert goal["progress"]["total"] == 2
    assert goal["progress"]["completed"] == 1
    assert goal["progress"]["percent"] == 50
    assert goal["progress"]["unblocked_ids"] == ["M3"]

    # Complete M3 (review) -> 100%, can_complete=True
    goal, ready = svc_goals.update_milestone("goal_demo", "M3", {"status": "verified", "evidence": "Astra 0 must-fix"})
    assert ready is True
    assert goal["progress"]["percent"] == 100
    assert goal["progress"]["can_complete"] is True

    # Now complete succeeds
    done = svc_goals.update_goal_status("goal_demo", "complete")
    assert done["status"] == "done"
    assert done["completed_at"] is not None

    # Cannot mutate milestones after done
    with pytest.raises(ServiceError) as exc_done:
        svc_goals.add_milestone("goal_demo", {"id": "M4", "title": "Late"})
    assert exc_done.value.status == 409


def test_require_review_gate_blocks_completion_without_review_milestone(tmp_path: Path, goals_db: Path):
    proj = tmp_path / "projects" / "NoRev"
    proj.mkdir(parents=True)
    svc_goals.create_goal({
        "id": "goal_rev",
        "title": "Need Review",
        "cwd": str(proj),
        "require_review": True,
        "milestones": [{"id": "M1", "title": "Code", "kind": "work"}],
    })
    goal, ready = svc_goals.update_milestone("goal_rev", "M1", {"status": "done"})
    assert goal["progress"]["percent"] == 100
    assert ready is False  # require_review=True needs a kind='review' milestone done
    with pytest.raises(ServiceError) as exc:
        svc_goals.update_goal_status("goal_rev", "complete")
    assert exc.value.status == 409 and "review" in exc.value.message.lower()

    # Adding and completing a review milestone satisfies the gate
    svc_goals.add_milestone("goal_rev", {"id": "REV", "title": "Audit", "kind": "review", "depends_on": ["M1"]})
    _, ready2 = svc_goals.update_milestone("goal_rev", "REV", {"status": "verified"})
    assert ready2 is True
    closed = svc_goals.update_goal_status("goal_rev", "complete")
    assert closed["status"] == "done"


def test_goal_watchdog_auto_continue_without_mail_thread_and_circuit_breaker(tmp_path: Path, goals_db: Path):
    proj = tmp_path / "projects" / "AutoProj"
    proj.mkdir(parents=True)
    goal = svc_goals.create_goal({
        "id": "goal_auto",
        "title": "Autonomous Feature",
        "cwd": str(proj),
        "owner_chat_sid": "chat-human-1",
        "grace_seconds": 60,
        "max_nudges": 2,
        "milestones": _sample_milestones(),
    })
    t0 = goal["last_progress_at"]

    def eval_at(ts, *, busy=False, stopped=False, checker=False, pipe=False, waking=False, exists=True, last_ts=t0):
        return svc_goals.evaluate_goal_nudges(
            ts,
            is_busy=lambda _s: busy,
            is_stopped=lambda _s: stopped,
            is_checker=lambda _s: checker,
            has_active_pipeline=lambda _s: pipe,
            has_waking_item=lambda _s: waking,
            session_last_ts=lambda _s: last_ts,
            session_exists=lambda _s: exists,
        )

    # Inside grace window -> no nudge
    assert eval_at(t0 + 30) == []
    # Safety skips: busy / human stopped / active pipeline / already waking / checker / missing session
    assert eval_at(t0 + 120, busy=True) == []
    assert eval_at(t0 + 120, stopped=True) == []
    assert eval_at(t0 + 120, pipe=True) == []
    assert eval_at(t0 + 120, waking=True) == []
    assert eval_at(t0 + 120, checker=True) == []
    assert eval_at(t0 + 120, exists=False) == []

    # Idle past grace -> nudge #1 (even with ZERO Agent Mail thread!)
    due1 = eval_at(t0 + 70)
    assert len(due1) == 1
    assert due1[0]["nudge_num"] == 1
    assert "[Project Goal Progress: Autonomous Feature (goal_auto)" in due1[0]["text"]
    assert "Next unblocked: M1" in due1[0]["text"]

    # Immediately after nudge #1 -> respects grace again
    assert eval_at(t0 + 90) == []

    # Idle past grace again -> nudge #2
    due2 = eval_at(t0 + 140)
    assert len(due2) == 1 and due2[0]["nudge_num"] == 2

    # Still idle with no milestone/pipeline/human progress -> circuit breaker trips to blocked!
    due3 = eval_at(t0 + 210)
    assert due3 == []
    g_after, events = svc_goals.get_goal("goal_auto")
    assert g_after["status"] == "blocked"
    assert "auto_continue_circuit_breaker" in (g_after["blocked_reason"] or "")
    assert any(e["kind"] == "circuit_break" for e in events)

    # Resume resets nudges_sent=0 and allows continuation again
    resumed = svc_goals.update_goal_status("goal_auto", "resume")
    assert resumed["status"] == "active" and resumed["nudges_sent"] == 0 and resumed["blocked_reason"] is None


def test_nudge_counter_resets_on_milestone_pipeline_and_human_activity(tmp_path: Path, goals_db: Path):
    proj = tmp_path / "projects" / "ResetProj"
    proj.mkdir(parents=True)
    goal = svc_goals.create_goal({
        "id": "goal_reset",
        "title": "Reset Counter",
        "cwd": str(proj),
        "owner_chat_sid": "chat-r1",
        "grace_seconds": 30,
        "max_nudges": 3,
        "milestones": _sample_milestones(),
    })
    t0 = goal["last_progress_at"]
    due = svc_goals.evaluate_goal_nudges(
        t0 + 40,
        is_busy=lambda _s: False, is_stopped=lambda _s: False, is_checker=lambda _s: False,
        has_active_pipeline=lambda _s: False, has_waking_item=lambda _s: False,
        session_last_ts=lambda _s: t0, session_exists=lambda _s: True,
    )
    assert len(due) == 1
    assert svc_goals.get_goal("goal_reset")[0]["nudges_sent"] == 1

    # Human activity resets nudges_sent
    assert svc_goals.note_session_activity("chat-r1") == 1
    assert svc_goals.get_goal("goal_reset")[0]["nudges_sent"] == 0

    # Rekey preserves owner_chat_sid
    assert svc_goals.rekey_owner("chat-r1", "chat-r2") == 1
    assert svc_goals.active_goal_for_session("chat-r2")["id"] == "goal_reset"
    assert svc_goals.active_goal_for_session("chat-r1") is None


def test_watcher_pipeline_wake_injects_progress_and_goal_watchdog_runs(tmp_path: Path):
    home = tmp_path / "home"
    bus_root = home / ".santaclaude" / "agent-bus"
    bus_root.mkdir(parents=True)
    pipes = home / ".santaclaude" / "pipelines"
    pipes.mkdir(parents=True)
    proj = home / "projects" / "Demo"
    proj.mkdir(parents=True)
    db_path = home / ".santaclaude" / "goals.db"

    client = MagicMock()
    client.host = "mac"
    client.root = bus_root
    client.config = {"accept_requests": True}

    sid = "sess-human-boss"
    chat = SimpleNamespace(
        _session_states={},
        _load_registry=lambda: {sid: {"session_id": sid, "cwd": str(proj), "updated": time.time() - 600}},
        _old_to_new_session_id={},
    )
    w = agent_watcher.Watcher(client, chat, None, pipes, stall_watchdog_s=900.0)
    w._last["healthy"] = time.monotonic()

    # 1. Without any goal, _pipeline_text stays clean (no goal block)
    snap = {
        "pipelineId": "pipe_no_goal",
        "name": "wave-0",
        "status": "completed",
        "chat_sid": sid,
        "cwd": str(proj),
        "tasks": [{"id": "t1", "status": "completed", "model": "test"}],
    }
    pfile0 = pipes / "pipe_no_goal.json"
    pfile0.write_text(json.dumps(snap))
    w._pipeline_snapshot(pfile0, snap, stale=False)
    item0 = w.db.one("SELECT text FROM items WHERE kind='pipeline' ORDER BY n DESC LIMIT 1")
    assert item0 is not None
    assert "[Project Goal Progress:" not in item0["text"]

    # 2. With an active goal owned by sid, pipeline completion injects progress snapshot
    goal = svc_goals.create_goal({
        "id": "goal_pipe",
        "title": "Build Engine",
        "cwd": str(proj),
        "owner_chat_sid": sid,
        "grace_seconds": 30,
        "max_nudges": 3,
        "milestones": _sample_milestones(),
    }, db_path=db_path)
    svc_goals.update_milestone("goal_pipe", "M1", {"status": "done", "evidence": "sha1"}, db_path=db_path)

    snap2 = {
        "pipelineId": "pipe_with_goal",
        "name": "wave-1",
        "status": "completed",
        "chat_sid": sid,
        "cwd": str(proj),
        "tasks": [{"id": "t1", "status": "completed", "model": "test"}],
    }
    pfile1 = pipes / "pipe_with_goal.json"
    pfile1.write_text(json.dumps(snap2))
    w._pipeline_snapshot(pfile1, snap2, stale=False)
    item1 = w.db.one("SELECT text FROM items WHERE kind='pipeline' ORDER BY n DESC LIMIT 1")
    assert item1 is not None
    assert "[Project Goal Progress: Build Engine (goal_pipe) — 33% (1/3)]" in item1["text"]
    assert "Next unblocked: M2" in item1["text"]

    # Mark pending pipeline items sent so _has_waking_item becomes False, then test Watcher's _check_goal_watchdog
    with w.db.tx() as c:
        c.execute("UPDATE items SET state='sent'")
    # Backdate last_progress_at past grace_seconds
    with svc_goals._connect(db_path, write=True) as conn:
        conn.execute("UPDATE goals SET last_progress_at=? WHERE id='goal_pipe'", (time.time() - 120,))
    w._check_goal_watchdog()
    alert = w.db.one("SELECT key, text FROM items WHERE kind='alert' AND target=? ORDER BY n DESC LIMIT 1", (sid,))
    assert alert is not None
    assert alert["key"].startswith("goal_watchdog:goal_pipe:")
    assert "SantaClaude Goal Auto-Continue #1/3" in alert["text"]
    assert "Next unblocked: M2" in alert["text"]

    # Rekey chat migrates goal owner too
    w._migrate_chat(sid, "sess-rekeyed")
    assert svc_goals.active_goal_for_session("sess-rekeyed", db_path=db_path)["id"] == "goal_pipe"


def test_http_svc_dispatch_and_standalone_watchdog(tmp_path: Path, goals_db: Path):
    proj = tmp_path / "projects" / "HttpProj"
    proj.mkdir(parents=True)

    code, body = server.svc_dispatch("POST", "/api/svc/goals/create", {
        "id": "goal_http",
        "title": "HTTP Goal",
        "cwd": str(proj),
        "owner_chat_sid": "chat-solo",
        "grace_seconds": 30,
        "milestones": _sample_milestones(),
    })
    assert code == 201 and body["goal"]["id"] == "goal_http"

    code, listed = server.svc_dispatch("GET", "/api/svc/goals/list", {"status": ["open"]})
    assert code == 200 and len(listed["goals"]) == 1

    code, for_sess = server.svc_dispatch("GET", "/api/svc/goals/for-session", {"session_id": ["chat-solo"]})
    assert code == 200 and for_sess["goal"]["id"] == "goal_http"

    # Standalone watchdog dispatches directly via chat.handle_post_send when agent_watcher is off
    sent: list[dict] = []
    fake_chat = SimpleNamespace(
        _session_states={},
        _load_registry=lambda: {"chat-solo": {"session_id": "chat-solo", "cwd": str(proj), "updated": time.time() - 300}},
        handle_post_send=lambda payload: (sent.append(payload) or (200, {"status": "ok"})),
    )
    svc_goals.configure_runtime(chat=fake_chat, pipelines_dir=tmp_path / "pipelines")
    with svc_goals._connect(goals_db, write=True) as conn:
        conn.execute("UPDATE goals SET last_progress_at=? WHERE id='goal_http'", (time.time() - 120,))
    dispatched = svc_goals.run_standalone_watchdog_once(chat=fake_chat, pipelines_dir=tmp_path / "pipelines")
    assert len(dispatched) == 1 and len(sent) == 1
    assert sent[0]["session_id"] == "chat-solo"
    assert "HTTP Goal" in sent[0]["prompt"]

    # Manual nudge via HTTP API works too
    code, nudged = server.svc_dispatch("POST", "/api/svc/goals/nudge", {"goal_id": "goal_http"})
    assert code == 200 and nudged["woken"] is True and len(sent) == 2


def test_http_delete_paused_goal_only(tmp_path: Path, goals_db: Path):
    proj = tmp_path / "projects" / "DelProj"
    proj.mkdir(parents=True)
    for gid in ("goal_del", "goal_keep"):
        code, _ = server.svc_dispatch("POST", "/api/svc/goals/create", {
            "id": gid, "title": gid, "cwd": str(proj), "owner_chat_sid": "chat-del",
            "grace_seconds": 30, "milestones": _sample_milestones(),
        })
        assert code == 201
        server.svc_dispatch("POST", "/api/svc/goals/link-pipeline",
                            {"goal_id": gid, "pipeline_id": f"pipe-{gid}", "milestone_id": "M1"})
    pipe_file = tmp_path / "pipelines" / "pipe-goal_del.json"
    pipe_file.parent.mkdir(parents=True)
    pipe_file.write_text("{}")

    def post(body):
        return server.svc_dispatch("POST", "/api/svc/goals/delete", body)

    for bad in ({}, {"goal_id": ""}, {"goal_id": 5}, {"goal_id": "../x"}):
        assert post(bad)[0] == 400
    assert post({"goal_id": "goal_missing"})[0] == 404

    assert post({"goal_id": "goal_del"})[0] == 409
    for action in ("pause", "resume", "block", "cancel"):
        server.svc_dispatch("POST", "/api/svc/goals/status",
                            {"goal_id": "goal_del", "action": action, "reason": "r"})
        if action != "pause":
            assert post({"goal_id": "goal_del"})[0] == 409
    with svc_goals._connect(goals_db, write=True) as conn:
        conn.execute("UPDATE goals SET status='paused' WHERE id='goal_del'")

    assert post({"goal_id": "goal_del"}) == (200, {"ok": True, "goal_id": "goal_del"})
    assert post({"goal_id": "goal_del"})[0] == 404
    with svc_goals._connect(goals_db) as conn:
        for table, col in (("goals", "id"), ("milestones", "goal_id"), ("goal_events", "goal_id")):
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {col}='goal_del'").fetchone()[0] == 0
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {col}='goal_keep'").fetchone()[0] > 0
    keep, _ = svc_goals.get_goal("goal_keep")
    assert keep["status"] == "active" and keep["owner_chat_sid"] == "chat-del"
    assert pipe_file.exists()

    with svc_goals._connect(goals_db, write=True) as conn:
        conn.execute("UPDATE goals SET last_progress_at=? WHERE id='goal_keep'", (time.time() - 120,))
    svc_goals.run_standalone_watchdog_once(chat=None, pipelines_dir=tmp_path / "pipelines")
    svc_goals.record_pipeline_event("chat-del", "pipe-goal_del", "completed", cwd=str(proj))
    with svc_goals._connect(goals_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM goals WHERE id='goal_del'").fetchone()[0] == 0


def test_goal_prompts_parallel_dispatch_and_isolated_test_resources(tmp_path: Path, goals_db: Path, monkeypatch: pytest.MonkeyPatch):
    ssot = json.loads((ROOT / "templates" / "prompts.json").read_text(encoding="utf-8"))["goal"]
    with monkeypatch.context() as mp:
        mp.setattr(svc_goals, "_load_prompts", None)
        fallback = svc_goals._goal_prompts()
    for key in ("watchdogHeader", "watchdogAction", "progressAction"):
        assert fallback[key] == ssot[key], key
    assert os.environ.get("SANTA_GOALS_DB") == str(goals_db)
    for key in ("watchdogAction", "progressAction"):
        assert "in parallel whenever possible" in ssot[key]
        assert "isolated per-task test resources" in ssot[key]

    svc_goals.set_watcher_hooks(active=False)
    proj = tmp_path / "projects" / "Par"
    proj.mkdir(parents=True)
    goal = svc_goals.create_goal({
        "id": "goal_par",
        "title": "Parallel",
        "cwd": str(proj),
        "owner_chat_sid": "chat-par",
        "grace_seconds": 30,
        "milestones": [
            {"id": "M1", "title": "Core " + "x" * 70, "acceptance": "a" * 100},
            {"id": "M2a", "title": "UI " + "y" * 70, "acceptance": "b" * 100},
            {"id": "M2b", "title": "CLI " + "z" * 70, "acceptance": "c" * 100},
            {"id": "M3", "title": "Review", "kind": "review", "depends_on": ["M2a", "M2b"]},
        ],
    })
    assert goal["progress"]["unblocked_ids"] == ["M1", "M2a", "M2b"]
    block = svc_goals.format_progress_block(goal)
    nxt = [ln for ln in block.splitlines() if ln.startswith("Next unblocked: ")][0]
    assert all(mid in nxt for mid in ("M1 (", "M2a (", "M2b ("))
    action = block.splitlines()[-1]
    assert action == "Action: " + ssot["progressAction"].format(goal_id="goal_par")
    assert not block.endswith("…")

    due = svc_goals.evaluate_goal_nudges(
        goal["last_progress_at"] + 60,
        is_busy=lambda _s: False, is_stopped=lambda _s: False, is_checker=lambda _s: False,
        has_active_pipeline=lambda _s: False, has_waking_item=lambda _s: False,
        session_last_ts=lambda _s: None, session_exists=lambda _s: True,
    )
    assert len(due) == 1
    text = due[0]["text"]
    assert ssot["watchdogAction"] in text and action in text
    assert "in parallel whenever possible" in text and "isolated per-task test resources" in text


def test_goal_v2_fields_dag_enforcement_reopen_delete_and_watchdog_hardening(tmp_path: Path, goals_db: Path):
    proj = tmp_path / "projects" / "V2Proj"
    proj.mkdir(parents=True)

    code, created = server.svc_dispatch("POST", "/api/svc/goals/create", {
        "id": "goal_v2",
        "title": "Goal V2",
        "description": "Detailed design context for V2 goal.",
        "mail_thread": "letter:t-99",
        "cwd": str(proj),
        "owner_chat_sid": "chat-v2",
        "grace_seconds": 30,
        "milestones": [
            {"id": "M1", "title": "Core", "scope": ["src/core.py"], "verify_cmd": "pytest -q", "weight": 3, "target_host": "mac"},
            {"id": "M2", "title": "Deploy", "acceptance": "live on remote", "depends_on": ["M1"], "weight": 1, "target_host": "remote"},
            {"id": "M3", "title": "Cleanup", "acceptance": "cleaned", "depends_on": ["M2"], "weight": 1},
        ],
    })
    assert code == 201
    goal = created["goal"]
    assert goal["mail_thread"] == "letter:t-99"
    # M1 missing acceptance -> quality_warnings populated
    assert any("M1" in w and "acceptance" in w for w in goal["progress"]["quality_warnings"])

    # format_progress_block surfaces description & verify_cmd
    block = svc_goals.format_progress_block(goal)
    assert "Detailed design context for V2 goal." in block
    assert "verify: pytest -q" in block

    # update_goal modifies description/title
    code, updated = server.svc_dispatch("POST", "/api/svc/goals/update", {
        "goal_id": "goal_v2", "title": "Goal V2 Updated", "description": "Updated context",
    })
    assert code == 200 and updated["goal"]["title"] == "Goal V2 Updated"
    assert updated["goal"]["description"] == "Updated context"

    # delete_milestone removes M3 and cleans refs cleanly
    code, after_del = server.svc_dispatch("POST", "/api/svc/goals/delete-milestone", {
        "goal_id": "goal_v2", "milestone_id": "M3",
    })
    assert code == 200 and [m["id"] for m in after_del["goal"]["milestones"]] == ["M1", "M2"]

    # DAG enforcement: cannot mark M2 done while M1 is pending (409), unless force=True
    code, _ = server.svc_dispatch("POST", "/api/svc/goals/milestone", {
        "goal_id": "goal_v2", "milestone_id": "M2", "status": "done", "evidence": "premature",
    })
    assert code == 409

    # Passing pipeline_id without status auto-promotes M1 pending -> in_progress
    code, m1_prog = server.svc_dispatch("POST", "/api/svc/goals/milestone", {
        "goal_id": "goal_v2", "milestone_id": "M1", "pipeline_id": "pipe_v2_1",
    })
    assert code == 200
    assert m1_prog["goal"]["milestones"][0]["status"] == "in_progress"
    assert "pipe_v2_1" in m1_prog["goal"]["milestones"][0]["pipeline_ids"]

    # Set nudges_sent=2; no-op in_progress -> in_progress and failed pipeline must NOT reset nudges_sent
    with svc_goals._connect(goals_db, write=True) as conn:
        conn.execute("UPDATE goals SET nudges_sent=2 WHERE id='goal_v2'")
    svc_goals.update_milestone("goal_v2", "M1", {"status": "in_progress", "evidence": "still running"})
    g_after_noop, _ = svc_goals.get_goal("goal_v2")
    assert g_after_noop["nudges_sent"] == 2
    svc_goals.record_pipeline_event("chat-v2", "pipe_v2_1", "failed", cwd=str(proj))
    g_after_fail, _ = svc_goals.get_goal("goal_v2")
    assert g_after_fail["nudges_sent"] == 2

    # Weighted progress: M1 (weight 3) done -> 3 / (3 + 1) = 75%
    code, m1_done = server.svc_dispatch("POST", "/api/svc/goals/milestone", {
        "goal_id": "goal_v2", "milestone_id": "M1", "status": "done", "evidence": "pytest ok",
    })
    assert code == 200 and m1_done["goal"]["progress"]["percent"] == 75
    assert m1_done["goal"]["nudges_sent"] == 0  # real transition resets nudges

    # Standalone watchdog rolls back nudges_sent when delivery fails
    fail_chat = SimpleNamespace(
        _session_states={},
        _load_registry=lambda: {"chat-v2": {"session_id": "chat-v2", "cwd": str(proj), "updated": time.time() - 300}},
        handle_post_send=lambda _payload: (500, {"status": "error", "message": "boom"}),
    )
    with svc_goals._connect(goals_db, write=True) as conn:
        conn.execute("UPDATE goals SET last_progress_at=? WHERE id='goal_v2'", (time.time() - 120,))
    dispatched = svc_goals.run_standalone_watchdog_once(chat=fail_chat, pipelines_dir=tmp_path / "pipelines")
    assert dispatched == []
    g_rolled, _ = svc_goals.get_goal("goal_v2")
    assert g_rolled["nudges_sent"] == 0

    # All remaining milestones blocked -> watchdog auto-blocks the goal instead of burning nudges
    svc_goals.update_milestone("goal_v2", "M2", {"status": "blocked", "blocked_reason": "waiting on external cert"})
    with svc_goals._connect(goals_db, write=True) as conn:
        conn.execute("UPDATE goals SET last_progress_at=? WHERE id='goal_v2'", (time.time() - 120,))
    due = svc_goals.evaluate_goal_nudges(
        time.time(),
        is_busy=lambda _s: False, is_stopped=lambda _s: False, is_checker=lambda _s: False,
        has_active_pipeline=lambda _s: False, has_waking_item=lambda _s: False,
        session_last_ts=lambda _s: None, session_exists=lambda _s: True,
    )
    assert due == []
    g_blocked, _ = svc_goals.get_goal("goal_v2")
    assert g_blocked["status"] == "blocked"

    # Reopen works after completion/cancel
    svc_goals.update_goal_status("goal_v2", "cancel", reason="testing reopen")
    code, reopened = server.svc_dispatch("POST", "/api/svc/goals/status", {"goal_id": "goal_v2", "action": "reopen"})
    assert code == 200 and reopened["goal"]["status"] == "active"

    # 2+ unowned goals in same cwd: active_goal_for_session returns latest active instead of None
    proj2 = tmp_path / "projects" / "MultiUnowned"
    proj2.mkdir(parents=True)
    svc_goals.create_goal({"id": "g_u1", "title": "U1", "cwd": str(proj2), "milestones": [{"id": "M1", "title": "T1"}]})
    svc_goals.create_goal({"id": "g_u2", "title": "U2", "cwd": str(proj2), "milestones": [{"id": "M1", "title": "T1"}]})
    picked = svc_goals.active_goal_for_session("unknown-sid", cwd=str(proj2))
    assert picked is not None and picked["id"] in ("g_u1", "g_u2")
