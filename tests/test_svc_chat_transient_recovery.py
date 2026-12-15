"""Transient recovery and durable interruption coverage."""
from __future__ import annotations

import io
import json
import sys
import time
import threading
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import svc_chat as chat
import pytest

SID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "STATE_DIR", tmp_path)
    monkeypatch.setattr(chat, "TRANSIENT_RETRY_MAX", 3)
    monkeypatch.setattr(chat, "TRANSIENT_RETRY_DELAYS", (0.01,))
    chat._reset_memory_state()
    threads = []

    def startable_thread(*args, **kwargs):
        thread = threading.Thread(*args, **kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(chat, "threading", mock.Mock(wraps=threading, Thread=startable_thread))
    yield threads
    with chat._turn_lock:
        for state in chat._session_states.values():
            chat._cancel_retry_locked(state)
    for thread in threads:
        thread.join(2)
        assert not thread.is_alive()
    chat._reset_memory_state()

class Process:
    pid = 123
    returncode = 0
    def __init__(self, error=None, hold=None, events=None):
        if events is None:
            events = [{"type": "agent_settled"}]
            if error:
                events.insert(0, {"type": "message_end", "message": {
                    "role": "assistant", "stopReason": "error", "errorMessage": error,
                }})
        self.stdout = io.BytesIO(b"".join((json.dumps(e) + "\n").encode() for e in events))
        self.stderr = io.BytesIO()
        self.hold = hold
    def wait(self, timeout=None):
        if self.hold:
            self.hold.wait(timeout)
        return 0

def run_turn(state, error=None, hold=None):
    state.cli = "pi"
    state.busy = True
    state.result = None
    state.flight_id = "flight"
    proc = Process(error, hold)
    state.process = proc
    chat._turn_worker(SID, proc, state)

def wait_for(predicate):
    deadline = time.monotonic() + 2
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert predicate()

def test_bounded_retry_and_clean_reset(monkeypatch):
    state = chat.SessionState()
    chat._session_states[SID] = state
    calls = []
    monkeypatch.setattr(chat, "handle_post_send", lambda body, **kw: calls.append(body))
    for attempt in range(1, 4):
        run_turn(state, "upstream connection lost")
        wait_for(lambda: len(calls) == attempt)
        assert f"attempt {attempt}/3" in calls[-1]["prompt"]
    run_turn(state, "upstream connection lost")
    time.sleep(0.04)
    assert len(calls) == 3
    run_turn(state)
    assert state.transient_retries == 0

@pytest.mark.parametrize("error", ["credit balance: fetch failed", "invalid_api_key", "model_not_found", "stopped_by_user"])
def test_nontransient(error, monkeypatch):
    state = chat.SessionState()
    send = mock.Mock()
    monkeypatch.setattr(chat, "handle_post_send", send)
    run_turn(state, error)
    time.sleep(0.03)
    send.assert_not_called()
    assert state.transient_retries == 0

def test_stop_and_human_send_cancel(monkeypatch):
    monkeypatch.setattr(chat, "TRANSIENT_RETRY_DELAYS", (0.2,))
    state = chat.SessionState()
    chat._session_states[SID] = state
    run_turn(state, "ENETUNREACH")
    cancel = state.retry_cancel
    chat.handle_post_stop({"session_id": SID})
    assert cancel.is_set()
    assert state.stopped_by_user
    state.stopped_by_user = False
    run_turn(state, "ENETUNREACH")
    cancel = state.retry_cancel
    chat.handle_post_send({"session_id": SID, "prompt": "human"})
    assert cancel.is_set()
    assert state.transient_retries == 0

def test_exit_telemetry(monkeypatch):
    events = []
    monkeypatch.setattr(chat, "_bus_sinks", (events,))
    state = chat.SessionState()
    run_turn(state, "Body Timeout Error (UND_ERR_BODY_TIMEOUT)")
    event = next(e for e in events if e["kind"] == "exit")
    assert event["error"] == "Body Timeout Error (UND_ERR_BODY_TIMEOUT)"
    assert event["stop_reason"] == "error"
    assert event["transient_error"] is True
    assert event["retrying"] is True
    with chat._turn_lock:
        chat._cancel_retry_locked(state)

@pytest.mark.parametrize("is_error", [False, True])
def test_claude_result_exit_telemetry(monkeypatch, is_error):
    events = []
    monkeypatch.setattr(chat, "_bus_sinks", (events,))
    state = chat.SessionState()
    state.cli = "claude"
    state.busy = True
    text = "The response contains the words 'fetch failed'."
    proc = Process(events=[{"type": "result", "is_error": is_error, "result": text}])
    state.process = proc
    monkeypatch.setattr(chat, "TRANSIENT_RETRY_MAX", 0)

    chat._turn_worker(SID, proc, state)

    event = next(e for e in events if e["kind"] == "exit")
    assert event["code"] == 0
    assert event["error"] == (text if is_error else None)
    assert event["transient_error"] is is_error
    assert event["retrying"] is False


def save_flight(tmp_path):
    chat._save_registry({SID: {"session_id": SID, "cli": "pi", "cwd": str(tmp_path),
                               "in_flight_turn": True, "_flight_id": "flight"}})
    state = chat.SessionState()
    chat._session_states[SID] = state
    return state


@pytest.mark.parametrize("action", ["restart", "stop", "cancel"])
def test_retry_backoff_keeps_flight_until_cancel_or_restart(tmp_path, monkeypatch, action):
    monkeypatch.setattr(chat, "TRANSIENT_RETRY_DELAYS", (60.0,))
    state = save_flight(tmp_path)
    run_turn(state, "ENETUNREACH")
    assert state.retry_cancel is not None
    assert chat._load_registry()[SID]["in_flight_turn"] is True

    if action == "restart":
        assert chat.list_interrupted_on_restart() == [SID]
        assert chat.list_interrupted_on_restart() == []
    elif action == "stop":
        code, result = chat.handle_post_stop({"session_id": SID})
        assert code == 200 and result["stopped"] is False
    else:
        with chat._turn_lock:
            chat._cancel_retry_locked(state)
        wait_for(lambda: not chat._load_registry()[SID]["in_flight_turn"])
    assert chat._load_registry()[SID]["in_flight_turn"] is False
    assert "_flight_id" not in chat._load_registry()[SID]


@pytest.mark.parametrize("status,message", [(500, "broken executable"), (404, "missing session")])
def test_retry_send_failure_clears_flight_and_reports_error(tmp_path, monkeypatch, caplog, status, message):
    state = save_flight(tmp_path)
    events = []
    monkeypatch.setattr(chat, "_bus_sinks", (events,))
    if status == 500:
        # Use the real send path: it claims a new in-memory flight ID before Popen fails.
        monkeypatch.setattr(chat, "_cli_bin", lambda cli: "/fake/pi")
        fail = mock.Mock(side_effect=OSError(message))
        monkeypatch.setattr(chat, "_popen_turn", fail)
    else:
        fail = mock.Mock(return_value=(status, {"message": message}))
        monkeypatch.setattr(chat, "handle_post_send", fail)
    run_turn(state, "ENETUNREACH")
    wait_for(lambda: any(e["kind"] == "retry_failed" for e in events))
    error = next(e["error"] for e in events if e["kind"] == "retry_failed")
    assert str(status) in error and message in error
    assert error in caplog.text
    assert chat._load_registry()[SID]["in_flight_turn"] is False
    assert "_flight_id" not in chat._load_registry()[SID]
    assert state.retry_cancel is None
    fail.assert_called_once()


def test_retry_409_does_not_clear_superseding_flight(tmp_path, monkeypatch, isolated):
    state = save_flight(tmp_path)
    events = []
    monkeypatch.setattr(chat, "_bus_sinks", (events,))

    def supersede(*args, **kwargs):
        with chat._registry_lock:
            reg = chat._load_registry()
            reg[SID]["_flight_id"] = "new-flight"
            chat._save_registry(reg)
        return 409, {"message": "another turn started"}

    monkeypatch.setattr(chat, "handle_post_send", supersede)
    run_turn(state, "ENETUNREACH")
    retry = isolated[-1]
    retry.join(2)
    assert not retry.is_alive()
    assert chat._load_registry()[SID]["in_flight_turn"] is True
    assert chat._load_registry()[SID]["_flight_id"] == "new-flight"
    assert not any(e["kind"] == "retry_failed" for e in events)


def test_followup_exception_clears_flight(tmp_path, monkeypatch):
    state = save_flight(tmp_path)
    chat._queue_followup_locked(state, "follow up", [], None, {})
    monkeypatch.setattr(chat, "_run_followup", mock.Mock(side_effect=RuntimeError("handoff broke")))
    run_turn(state)
    assert not state.busy and not state.handoff
    assert "handoff broke" in state.error
    assert chat._load_registry()[SID]["in_flight_turn"] is False
    assert "_flight_id" not in chat._load_registry()[SID]


def test_flight_registry_and_claim_once():
    state = chat.SessionState()
    chat._save_registry({SID: {"session_id": SID, "in_flight_turn": True, "_flight_id": "flight"}})
    hold = threading.Event()
    thread = threading.Thread(target=run_turn, args=(state, None, hold))
    thread.start()
    wait_for(lambda: state.process is not None)
    assert chat._load_registry()[SID]["in_flight_turn"] is True
    hold.set()
    thread.join(2)
    assert chat._load_registry()[SID]["in_flight_turn"] is False
    reg = chat._load_registry()
    reg[SID]["in_flight_turn"] = True
    chat._save_registry(reg)
    assert chat.list_interrupted_on_restart() == [SID]
    assert chat.list_interrupted_on_restart() == []
