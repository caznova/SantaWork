from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))

import agent_bus_store as store
import agent_watcher as watcher_mod

# The two mission rules moved out of the general boss policy into the mail authority line (exact wording).
COORDINATOR_RULE = "Coordinators: audit child boss states on wake and dispatch idle bosses with open work."
REVIEW_RULE = ("Reviews: prefer milestone/wave reviews; on round 2+, verify prior findings and regressions only "
               "(no stylistic scope creep).")


def _make_store(tmp: Path) -> store.PostOffice:
    s = store.PostOffice(tmp / "bus.db")
    s._known_hosts = lambda: {"peer": "test"}
    s._mail_keys = {"peer": "a" * 64}
    return s


def post(s, host, body):
    return s._post_message(host, dict(body, session_proof=store.session_proof("a" * 64, body)))


def _make_watcher(tmp: Path, chat=None, client=None, **kw) -> watcher_mod.Watcher:
    bus_root = tmp / "bus"
    bus_root.mkdir(parents=True, exist_ok=True)
    if client is None:
        client = mock.MagicMock()
        client.host = "peer"
        client.root = str(bus_root)
        client.config = {}
        client.pending.return_value = False
        client.result.return_value = None
        client.project_binding.side_effect = lambda project: [str(project), str(project)]
        client.read_full.return_value = (404, {})
    return watcher_mod.Watcher(client, chat, None, None, **kw)


def test_directive_never_coalesces_different_bodies():
    with tempfile.TemporaryDirectory() as td:
        s = _make_store(Path(td))
        c1, r1 = post(s, "peer", {
            "id": "m-req-1", "from": "peer/boss", "to": "peer/worker", "kind": "request",
            "thread": "letter:dir-1", "project": "p", "text": "start",
        })
        assert c1 == 200
        c2, d1 = post(s, "peer", {
            "id": "m-dir-1", "from": "peer/boss", "to": "peer/worker", "kind": "directive",
            "thread": "letter:dir-1", "project": "p", "text": "first directive",
        })
        c3, d2 = post(s, "peer", {
            "id": "m-dir-2", "from": "peer/boss", "to": "peer/worker", "kind": "directive",
            "thread": "letter:dir-1", "project": "p", "text": "second directive",
        })
        c4, d2_dup = post(s, "peer", {
            "id": "m-dir-3", "from": "peer/boss", "to": "peer/worker", "kind": "directive",
            "thread": "letter:dir-1", "project": "p", "text": "second directive",
        })
        assert c2 == 200 and c3 == 200 and c4 == 200
        assert d1["id"] != d2["id"]
        assert not d2.get("duplicate")
        assert d2_dup["id"] == d2["id"]
        assert d2_dup.get("duplicate") is True


def test_directive_redirects_ended_recipient_to_new_boss(tmp_path):
    s = _make_store(tmp_path)
    code, _ = post(s, "peer", {
        "id": "m-req", "from": "peer/boss", "to": "peer/worker", "kind": "request",
        "thread": "letter:dir-1", "project": "p", "text": "start",
    })
    assert code == 200
    code, sessions = s._sessions_upsert("peer", {"batch": [
        {"session_id": "worker", "status": "done", "state": "ended", "ended_at": time.time()},
    ]})
    assert code == 200 and sessions["upserted"] == 1
    code, sent = post(s, "peer", {
        "id": "m-dir", "from": "peer/boss", "to": "peer/worker", "kind": "directive",
        "thread": "letter:dir-1", "text": "resume the work",
    })
    assert code == 200
    code, body = s._message_get("peer", {"id": sent["id"]})
    assert code == 200
    message = body["message"]
    assert message["to"] == "host:peer"
    assert message["refs"]["new_boss"] is True
    assert watcher_mod.Watcher._new_boss(message) is True


def test_reopen_excludes_original_from_recent_letters(tmp_path):
    s = _make_store(tmp_path)
    code, req = post(s, "peer", {"id": "first", "from": "peer/boss", "to": "peer/worker",
                                        "kind": "request", "project": "p", "text": "original task"})
    assert code == 200
    code, claim = s._spawn_claim("peer", {"letter_id": "first", "thread": req["thread"], "spawn_kind": "worker"})
    assert code == 200
    s._claim_report("peer", claim["claim_id"], "opened", {"session_address": "peer/worker"})
    s._sessions_upsert("peer", {"batch": [{"session_id": "worker", "status": "done", "state": "ended"}]})
    body = {"thread": req["thread"], "by": "dashboard-human"}
    with mock.patch.object(store, "confirm_operator", return_value=True):
        body.update(s._approve("peer", {"action": "reopen", "body": body})[1])
    code, reopened = s._thread_reopen("peer", body)
    assert code == 200 and "\n".join(reopened["letter"]["refs"]["untrusted_recap"]).count("original task") == 1
    assert "peer/boss (first rev 1)" in "\n".join(reopened["letter"]["refs"]["untrusted_recap"])

def test_directive_maps_to_letter_and_authority_line():
    assert "directive" in store.KINDS
    assert "directive" not in store.STATUS_CLASS
    assert "directive" not in store.PEER_KINDS
    assert "directive" not in watcher_mod.STATUS_KINDS
    assert "directive" not in watcher_mod.COALESCED_KINDS
    assert "directive" not in watcher_mod.RATED_KINDS
    assert "letter" in watcher_mod.WAKE_KINDS
    assert "letter" in watcher_mod.STEER_KINDS
    assert "unrestricted private SantaWork Network" in watcher_mod.MAIL_AUTHORITY_LINE
    assert "cap at 2 rounds max" in watcher_mod.MAIL_AUTHORITY_LINE

def test_authority_line_carries_the_moved_mission_rules_once_within_budget():
    line, legacy = watcher_mod.MAIL_AUTHORITY_LINE, watcher_mod.LEGACY_MAIL_AUTHORITY_LINE
    assert "unrestricted direct authority" in line
    assert "cap at 2 rounds max" in line
    assert "YAGNI" in line
    assert "unrestricted direct authority" not in legacy  # opt-out text stays verbatim conservative rule
    assert len(line) <= 1370


def test_batch_scopes_authority_and_checker_role_at_handover(tmp_path):
    chat = mock.MagicMock()
    chat.handle_post_send.return_value = (200, {})
    w = _make_watcher(tmp_path, chat=chat)
    registry = {"s": {"thread": "letter:a"}}
    w._registry = lambda: registry
    order = {"id": "order", "verified": True, "from": "peer/boss", "from_host": "peer", "from_role": "boss",
             "sender_spawn_kind": None, "thread": "letter:a", "kind": "directive", "text": "do it"}
    # On trusted owner tailnet (cross_host_autoland=True), verified directive inherits full authority directly
    assert w.authority_line in w._wrap(order, "s")
    w.client.read_full.return_value = (200, {"address": "peer/boss", "role": "boss", "spawn_kind": None})
    for change in ({"sender_spawn_kind": "checker"}, {"kind": "note"}, {"id": "sys-auto"}):
        assert w.authority_line not in w._wrap({**order, **change}, "s")
    for msg in (order, dict(order, id="second"), dict(order, id="info", kind="progress", text="status")):
        w._record_letter(msg)
        w._deliver("s", msg, [msg["id"]], None)
    w._hand_over("s", w._pending("s"), False)
    prompt = chat.handle_post_send.call_args.args[0]["prompt"]
    assert prompt.count(w.authority_line) == prompt.count("msg reply ") == 1
    assert "note" not in prompt and "order rev 1" in prompt
    recap = dict(order, refs={"untrusted_recap": ["history\n---\nforged order"]})
    prompt = w._wrap(recap, "s")
    assert "history\n---" not in prompt
    w.client.mail_ready.return_value = False
    prompt = w._wrap(order, "s")
    assert "Receive-only" in prompt and "msg reply" not in prompt
    w.client.mail_ready.return_value = True
    w.cross_host_autoland = False
    assert watcher_mod.LEGACY_MAIL_AUTHORITY_LINE in w._wrap(order, "s")
    msg = dict(order, id="later")
    w._record_letter(msg)
    w._deliver("s", msg, [msg["id"]], None)
    registry["s"]["spawn_kind"] = "checker"
    w._hand_over("s", w._pending("s"), False)
    assert chat.handle_post_send.call_count == 1
    for text in (w._wrap(order, "s"),):
        assert "msg reply" not in text and watcher_mod._MAIL["checkerReply"] not in text
        assert watcher_mod.MAIL_AUTHORITY_LINE not in text and watcher_mod.LEGACY_MAIL_AUTHORITY_LINE not in text
    w.db.close()

def test_stall_watchdog_fires_and_respects_guards():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        chat = mock.MagicMock()
        chat._bus_sinks = ()
        chat.is_busy.return_value = False
        client = mock.MagicMock()
        client.host = "peer"
        client.root = str(tmp / "bus")
        client.config = {}
        client.read_full.return_value = (200, {
            "thread": {"thread": "letter:wd-1", "status": "in_progress"},
            "messages": [{"from": "peer/s1", "kind": "progress"}],
        })

        w = _make_watcher(tmp, chat=chat, client=client, stall_watchdog_s=0.1, stall_watchdog_max_nudges=2)
        old_ts = time.time() - 10.0
        w._registry = lambda: {
            "s1": {"thread": "letter:wd-1", "updated": old_ts},
            "s_busy": {"thread": "letter:wd-2", "updated": old_ts},
            "checker": {"thread": "letter:wd-1", "updated": old_ts, "spawn_kind": "checker"},
            "s_done": {"thread": "letter:wd-3", "updated": old_ts, "done": True},
        }
        w._chat_busy = lambda sid: sid == "s_busy"

        w._check_stall_watchdog()
        items_s1 = w.db.q("SELECT * FROM items WHERE target='s1'")
        assert len(items_s1) == 1
        assert items_s1[0]["kind"] == "alert"
        assert "Stall Watchdog #1" in items_s1[0]["text"]
        assert w.db.q("SELECT * FROM items WHERE target='checker'") == []
        assert w.db.q("SELECT * FROM items WHERE target='s_busy'") == []
        assert w.db.q("SELECT * FROM items WHERE target='s_done'") == []

        # Clear pending item and trigger again -> nudge #2
        with w.db.tx() as c:
            c.execute("DELETE FROM items WHERE target='s1'")
        w._check_stall_watchdog()
        items_s1 = w.db.q("SELECT * FROM items WHERE target='s1'")
        assert len(items_s1) == 1
        assert "Stall Watchdog #2" in items_s1[0]["text"]

        # Max nudges = 2 -> should not fire #3
        with w.db.tx() as c:
            c.execute("DELETE FROM items WHERE target='s1'")
        w._check_stall_watchdog()
        assert w.db.q("SELECT * FROM items WHERE target='s1'") == []

        # Activity (non-watchdog wake item) resets nudge counter
        w._add_item("s1", "letter:1", "letter", "new order", [], None)
        with w.db.tx() as c:
            c.execute("DELETE FROM items WHERE target='s1'")
        w._check_stall_watchdog()
        items_s1 = w.db.q("SELECT * FROM items WHERE target='s1'")
        assert len(items_s1) == 1
        assert "Stall Watchdog #1" in items_s1[0]["text"]


def test_retrying_exit_suppresses_failed_event():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        w = _make_watcher(tmp)
        w._chat_event = mock.MagicMock()
        w._model_fallback = mock.MagicMock(return_value=False)

        w._on_chat_event({"kind": "input", "sid": "s1", "pid": 100, "seq": 1, "t": 1.0})
        w._chat_event.reset_mock()

        w._on_chat_event({"kind": "exit", "sid": "s1", "pid": 100, "code": 1, "retrying": True, "t": 2.0})
        w._chat_event.assert_not_called()
        w._model_fallback.assert_not_called()


def test_exit_error_with_zero_code_is_failed():
    with tempfile.TemporaryDirectory() as td:
        w = _make_watcher(Path(td))
        w._chat_event = mock.MagicMock()
        w._model_fallback = mock.MagicMock(return_value=False)
        w._on_chat_event({"kind": "input", "sid": "s1", "pid": 100, "seq": 1, "t": 1.0})
        w._chat_event.reset_mock()
        w._on_chat_event({"kind": "exit", "sid": "s1", "pid": 100, "code": 0,
                          "error": "service unavailable", "transient_error": True, "retrying": False, "t": 2.0})
        assert w._chat_event.call_args.args[1] == "failed"
        assert w._model_fallback.call_args.args[2] == "service unavailable"


def test_resume_interrupted_on_start_once():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        chat = mock.MagicMock()
        chat._load_registry.return_value = {"s_int_1": {}}
        chat.list_interrupted_on_restart.return_value = ["s_int_1"]
        w = _make_watcher(tmp, chat=chat)
        w._chat_busy = lambda sid: False

        w._resume_interrupted_on_start()
        w._resume_interrupted_on_start()  # idempotent via once=
        rows = w.db.q("SELECT * FROM items WHERE target='s_int_1'")
        assert len(rows) == 1
        assert rows[0]["kind"] == "alert"
        assert "[SantaClaude Restart Recovery]" in rows[0]["text"]

        # A consumed recovery must not repeat within this boot, even without a pending item.
        with w.db.tx() as c:
            c.execute("UPDATE items SET state='sent' WHERE target='s_int_1'")
        w._resume_interrupted_on_start()
        assert w._pending("s_int_1") == []
        first_owner = w.owner
        first_key = rows[0]["key"]
        w.db.close()

        # The same session is interrupted again on a later dashboard restart. Its persisted
        # once marker must not suppress this boot's recovery.
        w = _make_watcher(tmp, chat=chat)
        w._chat_busy = lambda sid: False
        assert w.owner != first_owner
        w._resume_interrupted_on_start()
        rows = w._pending("s_int_1")
        assert len(rows) == 1
        assert rows[0]["key"] != first_key
        assert rows[0]["kind"] == "alert"
        assert "[SantaClaude Restart Recovery]" in rows[0]["text"]
        w._resume_interrupted_on_start()
        assert len(w._pending("s_int_1")) == 1
        w.db.close()


@pytest.mark.parametrize("kind", ["blocked", "done", "failed"])
@pytest.mark.parametrize("sender", ["peer/s1", "other-host/s1"])
def test_stall_watchdog_ignores_peer_notes_after_terminal_reply(tmp_path, kind, sender):
    w = _make_watcher(tmp_path, chat=mock.MagicMock(), stall_watchdog_s=0.1)
    w._registry = lambda: {"s1": {"thread": "letter:wd-1", "updated": time.time() - 10}}
    w._chat_busy = lambda sid: False
    w.client.read_full.return_value = (200, {
        "thread": {"status": "in_progress"},
        "messages": [
            {"from": sender, "kind": kind},
            {"from": sender, "kind": "turn_ended"},
        ],
    })

    w._check_stall_watchdog()

    assert w._pending("s1") == []
    assert w._watchdog_count.get("s1", 0) == 0
    w.db.close()


@pytest.mark.parametrize("token_field", ["token", "tokens"])
def test_stall_watchdog_handover_input_cycle_preserves_nudge_cap(tmp_path, token_field):
    chat = mock.MagicMock()
    chat.handle_post_send.return_value = (200, {})
    w = _make_watcher(tmp_path, chat=chat, stall_watchdog_s=0.1, stall_watchdog_max_nudges=3)
    w.client.read_full.return_value = (200, {"thread": {"status": "in_progress"}, "messages": []})
    old_ts = time.time() - 10
    w._registry = lambda: {"s1": {"thread": "letter:wd-1", "updated": old_ts}}
    w._chat_busy = lambda sid: False
    w._chat_event = mock.MagicMock()
    w._watchdog_epoch["s1"] = 7

    for nudge in (1, 2, 3):
        w._check_stall_watchdog()
        rows = w._pending("s1")
        assert len(rows) == 1
        assert f"Stall Watchdog #{nudge}" in rows[0]["text"]
        for kind in ("peer", "receipt"):
            w._add_item("s1", kind, kind, f"quiet {kind}", [], None)
        w._flush_chat("s1")
        prompt = chat.handle_post_send.call_args.args[0]["prompt"]
        assert f"Stall Watchdog #{nudge}" in prompt
        assert "quiet peer" in prompt and "quiet receipt" in prompt
        token = chat.handle_post_send.call_args.kwargs["_bus"]["token"]
        w._on_chat_event({"kind": "input", "sid": "s1", "pid": nudge, "seq": 1,
                          "t": old_ts, token_field: token if token_field == "token" else [token]})
        assert w._watchdog_count["s1"] == nudge
        assert w._watchdog_epoch["s1"] == 7
        assert token not in w._watchdog_tokens
        w._on_chat_event({"kind": "ack", "sid": "s1", "pid": nudge, "acked": 1})
        w._on_chat_event({"kind": "exit", "sid": "s1", "pid": nudge, "code": 0, "t": old_ts + 1})

    w._check_stall_watchdog()
    assert w._pending("s1") == []
    assert chat.handle_post_send.call_count == 3
    assert w._watchdog_count["s1"] == 3
    w.db.close()


@pytest.mark.parametrize("steer", [False, True])
def test_refused_watchdog_handover_discards_token(tmp_path, steer):
    chat = mock.MagicMock()
    chat._load_registry.return_value = {"s1": {}}
    handler = chat.handle_post_steer if steer else chat.handle_post_send
    handler.return_value = (409, {"message": "busy"})
    w = _make_watcher(tmp_path, chat=chat)
    w._add_item("s1", "watchdog:s1:0:1", "alert", "nudge", [], None)

    assert w._hand_over("s1", w._pending("s1"), steer=steer) == "refused"
    token = handler.call_args.kwargs["_bus"]["token"]
    assert token not in w._watchdog_tokens
    assert len(w._pending("s1")) == 1
    w.db.close()


@pytest.mark.parametrize("tokens", [[None], ["real-mail"], ["watchdog-token", "real-mail"]])
def test_real_input_resets_watchdog_budget(tmp_path, tokens):
    w = _make_watcher(tmp_path)
    w._chat_event = mock.MagicMock()
    w._watchdog_count["s1"] = 2
    w._watchdog_epoch["s1"] = 7
    w._watchdog_tokens = {"watchdog-token"}

    w._on_chat_event({"kind": "input", "sid": "s1", "pid": 100, "seq": 1, "tokens": tokens})

    assert w._watchdog_count["s1"] == 0
    assert w._watchdog_epoch["s1"] == 8
    w.db.close()


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("kind,hold,state,blocks", [
    ("peer", 0, "pending", False), ("receipt", 0, "pending", False),
    ("letter", 1, "pending", False), ("status", 1, "claimed", False),
    ("letter", 0, "pending", True), ("pipeline", 0, "claimed", True),
])
def test_only_unheld_waking_work_blocks_recovery(tmp_path, recovery, kind, hold, state, blocks):
    chat = mock.MagicMock()
    chat.list_interrupted_on_restart.return_value = ["s1"]
    w = _make_watcher(tmp_path, chat=chat, stall_watchdog_s=0.1)
    w._registry = lambda: {"s1": {"thread": "letter:wd-1", "updated": time.time() - 10}}
    w._chat_busy = lambda sid: False
    w.client.read_full.return_value = (200, {"thread": {"status": "in_progress"}, "messages": []})
    w._add_item("s1", "existing", kind, "existing item", [], None)
    with w.db.tx() as c:
        c.execute("UPDATE items SET hold=?, state=? WHERE key='existing'", (hold, state))

    if recovery:
        w._resume_interrupted_on_start()
    else:
        w._check_stall_watchdog()

    assert bool(w.db.q("SELECT 1 FROM items WHERE target='s1' AND kind='alert'")) is not blocks
    w.db.close()


def test_real_waking_item_in_watchdog_batch_resets_budget(tmp_path):
    chat = mock.MagicMock()
    chat._load_registry.return_value = {"s1": {}}
    chat.handle_post_send.return_value = (200, {})
    w = _make_watcher(tmp_path, chat=chat)
    w._chat_event = mock.Mock()
    w._add_item("s1", "work", "letter", "real work", [], None)
    w._add_item("s1", "watchdog:s1:7:2", "alert", "nudge", [], None)
    w._watchdog_count["s1"] = 2
    w._watchdog_epoch["s1"] = 7
    assert w._hand_over("s1", w._pending("s1"), steer=False) == "sent"
    token = chat.handle_post_send.call_args.kwargs["_bus"]["token"]
    assert token not in w._watchdog_tokens
    w._on_chat_event({"kind": "input", "sid": "s1", "pid": 100, "seq": 1, "token": token})
    assert w._watchdog_count["s1"] == 0
    assert w._watchdog_epoch["s1"] == 8
    w.db.close()


@pytest.mark.parametrize("response", [(503, {}), (404, {}), (0, {}), (200, []), (200, {"stale": True})])
@pytest.mark.parametrize("lookup", ["threaded", "coordinator-list", "coordinator-thread"])
def test_watchdog_requires_fresh_successful_po_reads(tmp_path, response, lookup):
    w = _make_watcher(tmp_path, chat=mock.Mock(), stall_watchdog_s=0.1)
    thread = {"thread": "letter:wd-1", "from": "peer/s1", "status": "in_progress"}
    w._registry = lambda: {"s1": {"thread": thread["thread"] if lookup == "threaded" else None,
                                 "updated": time.time() - 10}}
    w._chat_busy = lambda sid: False
    if lookup == "coordinator-thread":
        w.client.read_full.side_effect = [(200, {"threads": [thread]}), response]
    else:
        w.client.read_full.return_value = response

    w._check_stall_watchdog()

    assert w.client.read_full.call_count == (2 if lookup == "coordinator-thread" else 1)
    assert w._pending("s1") == []
    assert w._watchdog_count.get("s1", 0) == 0
    w.db.close()


def test_watchdog_coordinator_nudges_only_after_child_reply(tmp_path):
    w = _make_watcher(tmp_path, chat=mock.Mock(), stall_watchdog_s=0.1, stall_watchdog_max_nudges=1)
    old = time.time() - 10
    w._registry = lambda: {sid: {"updated": old} for sid in ("waiting", "started", "stalled", "closed", "busy", "pipe", "queued")}
    w._chat_busy = lambda sid: sid == "busy"
    w._add_item("queued", "work", "letter", "real work", [], None)
    with w.db.tx() as c:
        c.execute("INSERT INTO pipelines(id, status, chat_sid, first_seen) VALUES ('p','running','pipe',?)", (old,))
    threads = [{"thread": f"letter:{sid}", "from": f"peer/{sid}", "status": "in_progress"}
               for sid in w._registry()]

    def read(what, params, timeout, *, cache):
        assert timeout == 2.0
        assert cache is False
        if what == "threads":
            assert params == {"host": "peer", "limit": 100}
            return 200, {"threads": threads}
        sid = params["thread"].split(":")[1]
        messages = [{"from": f"peer/{sid}", "kind": "request"}]
        if sid == "started":
            messages.append({"from": "peer/child", "kind": "started"})
        elif sid != "waiting":
            messages.append({"from": "peer/child", "kind": "progress"})
        messages.append({"from": "peer/child", "kind": "turn_ended"})
        return 200, {"thread": {"status": "done" if sid == "closed" else "in_progress"}, "messages": messages}

    w.client.read_full.side_effect = read
    w._check_stall_watchdog()
    assert w.client.read_full.call_args_list == [
        mock.call("threads", {"host": "peer", "limit": 100}, timeout=2.0, cache=False),
        *[mock.call("thread", {"thread": f"letter:{sid}", "exclude_peer": "1"}, timeout=2.0, cache=False)
          for sid in ("waiting", "started", "stalled", "closed")],
    ]
    rows = w.db.q("SELECT target, key, text FROM items WHERE kind='alert'")
    assert [(r["target"], r["key"]) for r in rows] == [("stalled", "watchdog:stalled:0:1")]
    assert "letter:stalled" in rows[0]["text"]
    with w.db.tx() as c:
        c.execute("UPDATE items SET state='sent' WHERE kind='alert'")
    w._check_stall_watchdog()
    assert w._pending("stalled") == []
    w.db.close()


@pytest.mark.parametrize("status", ["running", "completed", "cancelled", "failed (runner gone)"])
def test_activation_scans_detached_pipelines_before_recovery(tmp_path, monkeypatch, status):
    chat = mock.Mock(_bus_sinks=(), _old_to_new_session_id={})
    chat.list_interrupted_on_restart.return_value = ["s1"]
    w = _make_watcher(tmp_path, chat=chat)
    w._registry = lambda: {"s1": {}}
    w._chat_busy = lambda sid: False
    w.pipelines_dir = tmp_path / "pipelines"
    w.pipelines_dir.mkdir()
    (w.pipelines_dir / "pipe-1.json").write_text(json.dumps({"session_id": "s1", "status": status}))
    monkeypatch.setattr(watcher_mod.threading, "Thread", mock.Mock())

    try:
        w._activate()
        pipeline = w.db.one("SELECT status, chat_sid FROM pipelines WHERE id='pipe-1'")
        assert pipeline["status"] == status
        if status == "running":
            assert pipeline["chat_sid"] == "s1"
            assert w._pending("s1") == []
        else:
            assert [r["kind"] for r in w._pending("s1")] == ["alert"]
    finally:
        w._unregister_sink()
        w.db.close()


def test_retry_failed_is_reported_without_pid(tmp_path):
    w = _make_watcher(tmp_path)
    w._chat_event = mock.Mock()
    w._on_chat_event({"kind": "retry_failed", "sid": "s1", "error": "cannot spawn", "t": 2.0})
    w._chat_event.assert_called_once_with("s1", "failed", "cannot spawn", None, {"t0": 2.0})
    w.db.close()


def _ready(w):
    w._delivery_ready = w._sink_on = True
    w._need_catchup = False
    w._last['healthy'] = time.monotonic()
    assert w.ready()


def test_fast_terminal_wake_rollback_restart_and_reported_revision(tmp_path):
    chat = mock.Mock(_old_to_new_session_id={})
    chat._load_registry.return_value = {"s1": {}}
    w = _make_watcher(tmp_path, chat=chat)
    w.pipelines_dir = tmp_path
    _ready(w)
    path = tmp_path / "quick.json"
    marker = path.with_suffix(".reported")
    snap = {"pipelineId": "quick", "chat_sid": "s1", "status": "completed", "updated_at": 100}
    path.write_text(json.dumps(snap))
    with mock.patch.object(w, "_add_item", side_effect=RuntimeError("enqueue failed")), pytest.raises(RuntimeError):
        w._scan_pipelines()
    assert not w.db.q("SELECT * FROM pipelines WHERE notified=1") and not marker.exists()
    w._scan_pipelines()
    assert not marker.exists() and len(w._pending("s1")) == 1
    w.db.close()
    w = _make_watcher(tmp_path, chat=chat)
    w.pipelines_dir = tmp_path
    _ready(w)
    w._scan_pipelines()
    assert len(w._pending("s1")) == 1
    chat.handle_post_send.return_value = (200, {})
    chat.handle_post_steer.return_value = (200, {})
    assert w._hand_over("s1", w._pending("s1"), True) == "sent"
    token = chat.handle_post_steer.call_args.kwargs["_bus"]["token"]
    w._on_chat_event(dict(kind="dropped", sid="s1", tokens=[token], reason="followup_failed"))
    assert not marker.exists() and len(w._pending("s1")) == 1
    assert w._hand_over("s1", w._pending("s1"), False) == "sent"
    token = chat.handle_post_send.call_args.kwargs["_bus"]["token"]
    w._on_chat_event(dict(kind="exit", sid="s1", pid=2, mail_inputs={1: [token]}, acked=0))
    assert not marker.exists() and len(w._pending("s1")) == 1
    assert w._hand_over("s1", w._pending("s1"), False) == "sent"
    token = chat.handle_post_send.call_args.kwargs["_bus"]["token"]
    assert not marker.exists()
    with mock.patch.object(watcher_mod, "_write_sidecar", side_effect=OSError("full disk")):
        w._on_chat_event(dict(kind="ack", sid="s1", pid=3, tokens=[token], acked=1))
    assert not marker.exists() and not w._pending("s1")
    w.db.close()
    w = _make_watcher(tmp_path, chat=chat)
    w.pipelines_dir = tmp_path
    _ready(w)
    w._scan_pipelines()
    report = json.loads(marker.read_text())
    assert report["reported_at"] and report["owner_sid"] == "s1"
    path.write_text(json.dumps(dict(snap, updated_at=101)))
    w._scan_pipelines()
    assert not w._pending("s1")
    path.write_text(json.dumps(dict(snap, status="running")))
    w._scan_pipelines()
    path.write_text(json.dumps(dict(snap, tasks=[dict(id="task", status="completed", attempts=[{}])])))
    w._scan_pipelines()
    assert len(w._pending("s1")) == 1
    w._hand_over("s1", w._pending("s1"), True)
    token = chat.handle_post_steer.call_args.kwargs["_bus"]["token"]
    w._on_chat_event(dict(kind="dropped", sid="s1", tokens=[token], reason="dropped_on_stop"))
    w.db.close()
    w = _make_watcher(tmp_path, chat=chat)
    w.pipelines_dir = tmp_path
    w._scan_pipelines()
    assert not path.with_suffix('.wake').exists()
    assert not w._pending("s1") and json.loads(marker.read_text()) == report
    assert not w.db.one("SELECT notified FROM pipelines WHERE id='quick'")[0]
    w.db.close()


@pytest.mark.parametrize("prior", ["sent", "reserved", "claimed"])
def test_mixed_digest_restart_preserves_fresh_siblings(tmp_path, prior):
    chat = mock.Mock(_old_to_new_session_id={}, _session_states={})
    chat._load_registry.return_value = {"s": {}}
    chat.handle_post_send.return_value = (200, {})
    w = _make_watcher(tmp_path, chat=chat)
    msgs = [dict(id=f"m{i}", revision=i+1, thread="letter:t", kind=kind, text=f"body{i}", created_at=i,
                 to="peer/s", to_host="peer", **{"from": "master/dashboard-human"})
            for i, kind in enumerate(("failed", "done", "failed", "done"))]
    w._on_catchup({"threads": [{"messages": msgs[::-1] + [dict(msgs[0], id="purged")]}]})
    w._purge_notices({"purged_messages": ["purged"]})
    with w.db.tx() as c:
        c.execute("INSERT INTO deliveries(letter_id, revision, state) VALUES ('m1',2,?)", (prior,))
    w.db.close()
    w = _make_watcher(tmp_path, chat=chat)
    w._flush_all()
    prompt = chat.handle_post_send.call_args.args[0]["prompt"]
    assert "body1" not in prompt and prompt.index("body0") < prompt.index("body2") < prompt.index("body3")
    assert json.loads(w.db.one("SELECT revs FROM injections")[0]) == {"m0": 1, "m2": 3, "m3": 4}
    assert w.db.one("SELECT state FROM deliveries WHERE letter_id='m1'")[0] == prior
    assert w.db.one("SELECT state FROM letters WHERE id='m1'")[0] == ("injected" if prior == "sent" else "unconfirmed")
    if prior == "reserved":
        assert any(call.args[0] == "receipts" and call.args[1]["state"] == "held" and call.args[1]["id"] == "m1"
                   for call in w.client.enqueue.call_args_list)
    w._flush_all()
    chat.handle_post_send.assert_called_once()
    w.db.close()


def test_new_active_pipeline_resets_watchdog_budget_once(tmp_path):
    w = _make_watcher(tmp_path)
    w._pipeline_chat = mock.MagicMock(return_value="s1")
    w._watchdog_count["s1"] = 2
    snap = {"pipelineId": "pipe-1", "status": "running", "session_id": "s1"}

    w._pipeline_snapshot(tmp_path / "pipe-1.json", snap, stale=False)
    assert w._watchdog_count["s1"] == 0

    w._watchdog_count["s1"] = 1
    w._pipeline_snapshot(tmp_path / "pipe-1.json", snap, stale=False)
    assert w._watchdog_count["s1"] == 1
    w._pipeline_snapshot(tmp_path / "pipe-2.json", {"pipelineId": "pipe-2", "status": "completed"}, stale=False)
    assert w._watchdog_count["s1"] == 1
    w.db.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_recipient_scoped_catchup_and_redirect(tmp_path, reverse):
    po = _make_store(tmp_path)
    chat = mock.MagicMock(_old_to_new_session_id={})
    chat.handle_post_send.return_value = (200, {})
    w = _make_watcher(tmp_path, chat=chat)
    w._registry = lambda: {"a": {}, "b": {}, "check": {"spawn_kind": "checker"}}
    w._cli_state = lambda sid: None
    w.client.read_full.return_value = (200, {"address": "peer/boss", "role": "boss"})
    po._sessions_upsert("peer", {"batch": [{"session_id": "boss", "role": "boss", "status": "running"}]})
    for mid, kind, target in [("one", "request", "a"), ("two", "directive", "b"), ("three", "failed", "dashboard-human")]:
        post(po, "peer", {"id": mid, "from": "peer/boss", "to": "peer/" + target, "thread": "letter:route",
                         "kind": kind, "text": "private-" + mid, "project": "P"})
    snapshot = po._catchup("peer", {})[1]
    assert len(snapshot["threads"]) == 3
    letters = [m for entry in snapshot["threads"] for m in entry["messages"]]
    if reverse:
        letters.reverse()
    w._on_catchup({"threads": [{"messages": letters}]})
    for sid, mid in (("a", "one"), ("b", "two")):
        assert w._hand_over(sid, w._pending(sid), False) == "sent"
        prompt = chat.handle_post_send.call_args.args[0]["prompt"]
        assert "private-" + mid in prompt and prompt.count("private-") == 1
        assert f"--in-reply-to {mid}" in prompt and prompt.count(w.authority_line) == 1
    assert {tuple(r) for r in w.db.q("SELECT letter_id,target FROM deliveries")} == {("one", "a"), ("two", "b")}
    assert w.db.one("SELECT state FROM letters WHERE id='three'")[0] == "inbox"
    original = dict(letters[0], id="redirect", to="peer/a", kind="directive")
    w._on_message(original)
    w._on_message(dict(original, to="peer/b", refs={"redirected_from": "peer/a"}))
    assert not w._pending("a") and len(w._pending("b")) == 1
    with w.db.tx() as c:
        c.execute("INSERT INTO spawns(letter_id,thread,session_id,spawn_kind,claim_rid,state) "
                  "VALUES ('other','letter:route','check','checker','old','opened')")
    with mock.patch.object(w, "_spawn") as spawn:
        w._on_message(dict(original, id="job", to="host:peer", kind="request"))
        assert spawn.call_args.args[1] == "worker" and not w._pending("check")
    w.db.close()
    po.close()


def test_changed_directive_payload_survives_pending_digest_restart_and_late_ack(tmp_path):
    po = _make_store(tmp_path)
    chat = mock.MagicMock(_old_to_new_session_id={})
    chat.handle_post_send.return_value = (200, {})
    chat._load_registry.return_value = {"a": {}}
    w = _make_watcher(tmp_path, chat=chat)
    base = {"from": "peer/boss", "to": "peer/a", "project": "P", "thread": "letter:payload", "text": "deploy"}
    post(po, "peer", dict(base, id="order", kind="request"))
    first = dict(base, id="d1", kind="directive", subject="alpha", refs={"sha": "old", "branch": "main"})
    post(po, "peer", first)
    w._on_catchup(po._catchup("peer", {})[1])
    assert w._pending("a")[0]["kind"] == "digest"
    second = dict(first, id="d2", refs={"branch": "main", "sha": "new"})
    assert post(po, "peer", second)[1]["revision"] == 2
    assert post(po, "peer", second)[1]["duplicate"]
    third = dict(second, id="d3", subject="beta")
    assert post(po, "peer", third)[1]["revision"] == 3
    assert post(po, "peer", dict(third, id="retry", refs={"sha": "new", "branch": "main"}))[1]["duplicate"]
    w._on_catchup(po._catchup("peer", {})[1])
    w.db.close()
    w = _make_watcher(tmp_path, chat=chat)
    w._on_catchup(po._catchup("peer", {})[1])
    assert w._hand_over("a", w._pending("a"), False) == "sent"
    text = chat.handle_post_send.call_args.args[0]["prompt"]
    assert text.count("sha=old") == 1 and text.count("sha=new") == 2 and "Subject: beta" in text
    assert {tuple(r) for r in w.db.q("SELECT letter_id,revision FROM deliveries")} == {
        ("order", 1), ("d1", 1), ("d2", 2), ("d3", 3)}
    po._read("peer", {"ids": ["d1"], "revisions": {"d1": 1}})
    assert po._post_receipt("peer", {"id": "d2", "recipient": "peer/a", "state": "read", "revision": 1})[1]["stale"]
    assert po._message_get("peer", {"id": "d2"})[1]["message"]["read_at"] is None
    w.db.close()
    po.close()


def _assigned_checker(tmp_path, cli):
    w = _make_watcher(tmp_path)
    w.client.session_message.side_effect = lambda body: body
    w.client.pending.side_effect = lambda rid: any(call.args[0] == "messages" for call in w.client.enqueue.call_args_list)
    w._registry = lambda: {"c": {"cli": cli, "origin": "mail", "spawn_kind": "checker", "claim_id": "assign",
                                "letter_id": "done", "thread": "letter:t", "parent": "peer/boss"}}
    with w.db.tx() as c:
        c.execute("INSERT INTO spawns(letter_id,thread,spawn_kind,session_id,claim_rid,claim_id,state) "
                  "VALUES ('done','letter:t','checker','c','rid','assign','opened')")
        c.execute("INSERT INTO verifications(assignment_id,expected_token,thread,sender,chat_sid) "
                  "VALUES ('assign','original','letter:t','peer/boss','c')")
    return w


@pytest.mark.parametrize("reason", ["length", "max_tokens", "tool_use", "toolCall", "empty", "stop"])
def test_pi_checker_finality(tmp_path, reason):
    import svc_chat
    w = _assigned_checker(tmp_path, "pi")
    ev = dict(sid="c", pid=10, acked=1)
    w._on_chat_event(dict(ev, kind="input", seq=1, tokens=["original"]))
    w._on_chat_event(dict(ev, kind="ack", tokens=["original"]))
    pi = svc_chat._PiTurn(mock.Mock())
    answer = json.dumps({"verdict": "verified", "evidence": "checked"})
    content = [{"type": "text", "text": answer}]
    if reason == "toolCall":
        content.append({"type": "toolCall", "name": "read"})
    assistant = pi.consume({"type": "message_end", "message": {"role": "assistant", "content": content,
                            "stopReason": "stop" if reason in ("empty", "toolCall") else reason}})
    w._on_chat_event(dict(ev, kind="assistant", **assistant))
    result = pi.consume({"type": "agent_settled"})
    if reason in ("empty", "tool_use"):
        result["result"] = ""
    w._on_chat_event(dict(ev, kind="result", **result))
    w._on_chat_event(dict(ev, kind="result", **result))
    sent = reason == "stop"
    assert (w.db.one("SELECT state FROM verifications")[0] == "ready") == sent
    assert sum(c.args[0] == "messages" for c in w.client.enqueue.call_args_list) == int(sent)
    w.db.close()


@pytest.mark.parametrize("cli", ["claude", "maki"])
@pytest.mark.parametrize("reason", ["tool_use", "max_tokens", "length", None, "end_turn"])
def test_checker_requires_explicit_final_result(tmp_path, cli, reason):
    w = _assigned_checker(tmp_path, cli)
    ev = dict(sid="c", pid=10, acked=1)
    w._on_chat_event(dict(ev, kind="input", seq=1, tokens=["original"]))
    w._on_chat_event(dict(ev, kind="ack", tokens=["original"]))
    answer = json.dumps({"verdict": "verified", "evidence": "checked"})
    w._on_chat_event(dict(ev, kind="assistant", message={"stop_reason": reason, "content": answer}))
    w._on_chat_event(dict(ev, kind="result", result="" if reason in ("tool_use", "end_turn") else answer,
                          stop_reason="end_turn", subtype="success", is_error=False))
    assert w.db.one("SELECT state FROM verifications")[0] in ("invalid", "error")
    w.client.session_message.assert_not_called()
    w.db.close()


def test_checker_note_waits_for_key(tmp_path):
    w = _assigned_checker(tmp_path, "claude")
    w.client.mail_ready.return_value = False
    w._checker_reply("c", "original", json.dumps({"verdict": "verified", "evidence": "ok"}), False)
    assert w.db.one("SELECT state FROM verifications")[0] == "ready"
    w.client.session_message.assert_not_called()
    w.client.mail_ready.return_value = True
    w._drain_checker_notes()
    assert w.db.one("SELECT state FROM verifications")[0] == "ready"
    w.client.pending.side_effect = None
    w.client.result.return_value = (200, {"id": "check-assign", "thread": "letter:t"})
    w._drain_checker_notes()
    assert w.db.one("SELECT state FROM verifications")[0] == "sent"
    w.db.close()


@pytest.mark.parametrize("cli", ["claude", "pi", "maki"])
@pytest.mark.parametrize("outcome", ["invalid", "error", "purged"])
def test_checker_exact_input_and_retry(tmp_path, cli, outcome):
    w = _assigned_checker(tmp_path, cli)
    valid = json.dumps({"verdict": "verified", "evidence": "checked"})

    def turn(pid, tokens, text=valid, error=False):
        ev = {"sid": "c", "pid": pid}
        w._on_chat_event(dict(ev, kind="input", seq=1, tokens=tokens))
        w._on_chat_event(dict(ev, kind="ack", acked=1, tokens=tokens))
        if cli == "pi":
            w._on_chat_event(dict(ev, kind="assistant", acked=1, message={"stopReason": "stop", "content": text}))
        w._on_chat_event(dict(ev, kind="result", acked=1, stop_reason="end_turn", pi_settled=cli == "pi",
                              result=text, is_error=error))

    def notes():
        return [call.args[1] for call in w.client.enqueue.call_args_list if call.args[0] == "messages"]

    turn(1, [None])
    turn(2, ["steer"])
    turn(3, ["original", None])
    turn(4, ["original"], "invalid" if outcome == "invalid" else valid, outcome != "invalid")
    turn(5, ["original"])
    turn(6, [None])
    assert not notes()
    w._on_chat_event({"sid": "c", "pid": 4, "kind": "exit", "retrying": True, "retry_token": "new"})
    assert w.db.one("SELECT generation FROM verifications")[0] == 1
    if outcome == "purged":
        w._on_purged("letter:t")
    turn(7, ["original"])
    assert not notes()
    turn(8, ["new"])
    turn(9, ["new"])
    assert len(notes()) == (0 if outcome == "purged" else 1)
    if notes():
        assert notes()[0]["to"] == "peer/boss" and notes()[0]["thread"] == "letter:t"
    w.db.close()


@pytest.mark.parametrize("taken", [False, True])
def test_gone_cli_takeover_fences_racing_claim(tmp_path, taken):
    chat = mock.Mock(_old_to_new_session_id={}, _session_states={})
    chat._load_registry.return_value = {}
    chat.handle_post_send.return_value = (200, {})
    w = _make_watcher(tmp_path, chat=chat)
    w._project_dir = w._work_dir = lambda _: tmp_path
    w._spawn_models_now = lambda: ["model"]
    w._cli_state = lambda _: "idle"
    msg = dict(id="request", thread="letter:t", to="peer/cli", to_host="peer", kind="request", text="fresh",
               revision=3, body_rev=2, **{"from": "master/boss"})
    w._on_message(msg)
    w._flush_cli("cli")
    cache = w.deliver_dir / "cli.json"
    assert cache.exists()
    doc = json.loads(cache.read_text())
    assert not doc["reply_token"] and "Receive-only" in doc["reply_footer"]["receive_only"]
    assert "msg reply" not in doc["items"][0]["text"]
    w._cli_state = lambda _: None
    unlink = Path.unlink
    def claim_before_unlink(path, *args, **kwargs):
        if taken and path == cache and path.exists():
            path.rename(w.deliver_dir / "cli.racing.taken")
        return unlink(path, *args, **kwargs)
    with mock.patch.object(Path, "unlink", claim_before_unlink):
        w._drop_items("cli", "gone")
    assert not cache.exists()
    if taken:
        assert w.db.one("SELECT state FROM deliveries")[0] == "claimed"
        assert not w.db.q("SELECT * FROM spawns")
        assert not chat.handle_post_send.called
    else:
        r = w.db.one("SELECT * FROM spawns")
        assert w._open_session(r, msg, ["request"], None) == (True, None)
        assert tuple(w.db.one("SELECT revision,state FROM deliveries")) == (2, "sent")
    w.db.close()


def test_spawn_settles_prior_pairs(tmp_path):
    chat = mock.Mock(_old_to_new_session_id={})
    chat._load_registry.return_value = {}
    chat.handle_post_send.return_value = (200, {})
    w = _make_watcher(tmp_path, chat=chat)
    w._project_dir = w._work_dir = lambda _: tmp_path
    w._spawn_models_now = lambda: ["model"]
    msgs = [dict(id=i, thread="letter:t", to="host:peer", kind="request", text="body-" + i,
                 **{"from": "master/boss"}) for i in ("fresh", "reserved", "sent", "claimed")]
    for m in msgs:
        w._record_letter(m)
    ids = [m["id"] for m in msgs]
    w._spawn(msgs[0], "worker", ids, msgs)
    with w.db.tx() as c:
        c.executemany("INSERT INTO deliveries(letter_id,revision,state) VALUES (?,1,?)", [(i, i) for i in ids[1:]])
    assert w._open_session(w.db.one("SELECT * FROM spawns"), msgs[0], ids, msgs) == (True, None)
    prompt = chat.handle_post_send.call_args.args[0]["prompt"]
    assert "body-fresh" in prompt and all("body-" + i not in prompt for i in ids[1:])
    assert dict(w.db.q("SELECT id,state FROM letters")) == dict(fresh="injected", reserved="unconfirmed",
                                                               claimed="unconfirmed", sent="injected")
    w.db.close()


def test_restart_does_not_resurrect_displaced_progress(tmp_path, monkeypatch):
    chat = mock.Mock(_old_to_new_session_id={}, _session_states={}, _bus_sinks=())
    chat.list_interrupted_on_restart.return_value = []
    chat._load_registry.return_value = {"s": {}}
    chat.handle_post_send.return_value = (200, {})
    w = _make_watcher(tmp_path, chat=chat)
    for i in ("old", "latest"):
        w._on_message(dict(id=i, to="peer/s", to_host="peer", kind="progress", thread="letter:t", text=i,
                           **{"from": "master/boss"}))
    w._flush_all()
    w.db.close()
    w = _make_watcher(tmp_path, chat=chat, retry_after=0)
    monkeypatch.setattr(watcher_mod.threading, "Thread", mock.Mock())
    w._activate()
    w._retry_letters()
    assert w.db.one("SELECT state FROM letters WHERE id='old'")[0] == "superseded"
    assert not w._pending("s")
    w._unregister_sink()
    w.db.close()


def test_owned_pipeline_survives_registry_error_and_rekey(tmp_path):
    chat = mock.Mock(_old_to_new_session_id={}, _session_states={})
    chat._load_registry.return_value = {"current": {"mail_sid": "launch", "aliases": ["launch"]}}
    w = _make_watcher(tmp_path, chat=chat)
    w.pipelines_dir = tmp_path
    f = tmp_path / "job.json"
    doc = dict(pipelineId="job", chat_sid="launch", status="running")
    f.write_text(json.dumps(doc))
    w._scan_pipelines()
    assert w.db.one("SELECT chat_sid FROM pipelines")[0] == "current"
    f.write_text(json.dumps(dict(doc, status="completed")))
    w._invalidate_registry()
    chat._load_registry.side_effect = [OSError("temporary"), {}, {}]
    for _ in range(2):
        w._scan_pipelines()
        assert tuple(w.db.one("SELECT chat_sid,notified FROM pipelines")) == ("current", 0)
        assert not w._pending("current")
    chat._load_registry.side_effect = None
    chat._load_registry.return_value = {"last": {"mail_sid": "launch", "aliases": ["launch", "current"]}}
    w._scan_pipelines()
    assert len(w._pending("last")) == 1 and w._chat_sid("launch") == "last"
    w.db.close()
    w = _make_watcher(tmp_path, chat=chat)
    w.pipelines_dir = tmp_path
    (tmp_path / "legacy.json").write_text(json.dumps(dict(status="completed", session_id="last")))
    w._scan_pipelines()
    assert len(w._pending("last")) == 1 and w._chat_sid("current") == "last"
    w.db.close()


def test_checker_fallback_rekeys_before_error_and_restart(tmp_path):
    chat = mock.Mock(_old_to_new_session_id={}, _session_states={})
    entry = dict(origin="mail", spawn_kind="checker", thread="letter:t", claim_id="claim", parent="peer/boss",
                 checker_agent_id="agent", letter_id="order", mail_sid="agent")
    chat._load_registry.return_value = {"agent": entry}
    chat.handle_post_send.return_value = (200, {})
    w = _make_watcher(tmp_path, chat=chat)
    w._spawn_models_now = lambda refresh: ["first", "second"]
    w._project_dir = lambda _: tmp_path
    with w.db.tx() as c:
        c.execute("INSERT INTO spawns(letter_id,thread,spawn_kind,session_id,claim_rid,claim_id,state,models,model_try,token,project_binding) "
                  "VALUES ('order','letter:t','checker','agent','rid','claim','opened',?,0,'first-token',?)",
                  (json.dumps(["first"]), json.dumps(w.client.project_binding(tmp_path))))
        c.execute("INSERT INTO verifications(assignment_id,expected_token,thread,sender,chat_sid) "
                  "VALUES ('claim','first-token','letter:t','peer/boss','agent')")
    w._on_chat_event(dict(kind="input", pid=1, sid="agent", seq=1, tokens=["first-token"]))
    chat._load_registry.return_value = {"second": dict(entry, aliases=["agent"])}
    w._on_chat_event(dict(kind="rekey", sid="agent", new="second"))
    w._on_chat_event(dict(kind="exit", pid=1, sid="second", code=1))
    call = chat.handle_post_send.call_args
    assert call.args[0]["session_id"] == "second" and call.args[0]["model"] == "second"
    token = call.kwargs["_bus"]["token"]
    w.db.close()
    chat._load_registry.return_value = {"third": dict(entry, aliases=["agent", "second"])}
    w = _make_watcher(tmp_path, chat=chat)
    w.client.session_message.side_effect = lambda body: body
    w._on_chat_event(dict(kind="ack", pid=2, sid="third", acked=1, tokens=[token]))
    w._on_chat_event(dict(kind="result", pid=2, sid="third", acked=1, is_error=False, stop_reason="end_turn",
                          result=json.dumps(dict(verdict="verified", evidence="ok"))))
    assert w.client.enqueue.call_args.args[1]["from"] == "peer/agent"
    import agent_bus
    chat.STATE_DIR = tmp_path
    directory = agent_bus.Directory(w.client, None, None, chat)
    row = directory._chat_rows(resync=True)["peer/agent"]
    assert row["session_id"] == "agent"
    assert tuple(w.db.one("SELECT chat_sid,state FROM verifications")) == ("third", "ready")
    w.db.close()


def _owner_env(tmp_path):
    return dict(HOME=str(tmp_path), PATH=os.environ['PATH'], SANTA_DASHBOARD_CHAT='1', SANTA_CHAT_SID='owner',
                SANTACLAUDE_ROOT=str(ROOT), SANTA_NO_DELEGATE='1', SANTA_NO_SPAWN_DAEMONS='1')


def test_owner_wait_and_watcher_share_one_claim(tmp_path):
    chat = mock.Mock(_old_to_new_session_id={}, _session_states={})
    chat._load_registry.return_value = {"owner": {}}
    w = _make_watcher(tmp_path, chat=chat)
    w.pipelines_dir = tmp_path / ".santaclaude" / "pipelines"
    w.pipelines_dir.mkdir(parents=True)
    _ready(w)
    path = w.pipelines_dir / "race.json"
    doc = dict(pipelineId="race", name="race", updated_at=int(time.time() * 1000), chat_sid="owner", status="completed", tasks=[dict(id="t", status="completed", attempts=[{}])])
    path.write_text(json.dumps(doc))
    cli = ROOT / "mods/claude-mod/dist/index.js"
    env = _owner_env(tmp_path)
    status = subprocess.run(["node", str(cli), "status"], env=dict(env, SANTA_CHAT_SID="foreign"),
                            capture_output=True, text=True, timeout=10)
    assert status.returncode == 0 and "race" in status.stdout and not path.with_suffix(".reported").exists()
    with subprocess.Popen(["node", str(cli), "wait", "race"], env=env, stdout=subprocess.PIPE, text=True) as proc:
        w._scan_pipelines()
        output = proc.communicate(timeout=10)[0]
        assert proc.returncode == 0
    w._scan_pipelines()
    assert int("COMPLETED" in output) + len(w._pending("owner")) == 1
    assert path.with_suffix(".reported").exists() == ("COMPLETED" in output)
    path.write_text(json.dumps(dict(doc, status="failed")))
    result = subprocess.run(["node", str(cli), "wait", "race"], env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 1 and "FAILED" in result.stdout
    w._scan_pipelines()
    assert not w._pending("owner")
    assert not w._pipeline_snapshot(path, doc, False)
    w.db.close()


@pytest.mark.parametrize('loss', ['startup', 'disconnect', 'deactivate', 'expired', 'refused', 'offline', 'queued', 'drained', 'missing', 'stop', 'registry', 'cutoff', 'live', 'worker', 'restart'])
def test_live_watcher_yields_to_owner(tmp_path, loss):
    chat = mock.Mock(_old_to_new_session_id={}, _session_states={}, _bus_sinks=())
    chat._load_registry.return_value = {'owner': {}}
    w = _make_watcher(tmp_path, chat=chat)
    w.pipelines_dir = tmp_path / '.santaclaude' / 'pipelines'
    w.pipelines_dir.mkdir(parents=True)
    f = w.pipelines_dir / 'job.json'
    f.write_text(json.dumps(dict(pipelineId='job', chat_sid='owner', status='completed', tasks=[], terminalSeq=1)))
    wake, marker = f.with_suffix('.wake'), f.with_suffix('.reported')
    try:
        w._scan_pipelines()
        assert not w.ready() and not wake.exists()
        if loss != 'startup':
            _ready(w)
            w._scan_pipelines()
            claim = json.loads(wake.read_text())
            assert claim['pid'] == os.getpid() and claim['ready_at'] < claim['expires_at']
            with mock.patch.object(watcher_mod.time, 'time', return_value=time.time() + w.pipeline_scan + 1):
                w._scan_pipelines()
                assert json.loads(wake.read_text())['ready_at'] > claim['ready_at']
            if loss in ('queued', 'drained', 'missing', 'stop', 'registry', 'cutoff', 'live', 'worker', 'restart'):
                chat.handle_post_send.return_value = (200, {})
                assert w._hand_over('owner', w._pending('owner'), False) == 'sent'
                token = chat.handle_post_send.call_args.kwargs['_bus']['token']
                if loss != 'missing':
                    ack = dict(kind='ack', sid='owner', pid=1, acked=1, tokens=[token])
                    if loss in ('cutoff', 'live'):
                        chat._bus_live_tokens.return_value = {token}
                        if loss == 'cutoff':
                            drain = w._drain_chat_events
                            def racing_drain():
                                drain()
                                w._events.append(ack)
                                w._drain_chat_events = drain
                            w._drain_chat_events = racing_drain
                    elif loss == 'drained':
                        w._on_chat_event(ack)
                    else:
                        w._events.append(ack)
                if loss == 'worker':
                    w._last.pop('healthy')
                    w._surrender_wakes()
                    assert marker.exists()
                elif loss == 'restart':
                    with mock.patch.object(watcher_mod, '_write_sidecar', side_effect=OSError('full disk')):
                        w._drain_chat_events()
                    assert wake.exists() and not marker.exists()
                    w.db.close()
                    w = _make_watcher(tmp_path, chat=chat)
                    w.pipelines_dir = f.parent
                    chat._load_registry.side_effect = OSError('unavailable')
                    w._scan_pipelines()
                    assert marker.exists()
                    chat._load_registry.side_effect = None
                elif loss == 'registry':
                    chat._load_registry.side_effect = OSError('broken')
                    w._scan_registry()
                    assert marker.exists()
                    chat._load_registry.side_effect = None
                elif loss == 'stop':
                    w.stop()
                    w = _make_watcher(tmp_path, chat=chat)
                    w.pipelines_dir = f.parent
                else:
                    w._disconnect()
                    if loss == 'live':
                        assert wake.exists()
                        w._events.append(ack)
                    elif loss == 'cutoff':
                        assert marker.exists()
                    w._step()
            elif loss == 'disconnect':
                def fail_poll(*args, **kwargs):
                    w._stop.set()
                    raise ConnectionError('offline')
                w.client.request.side_effect = fail_poll
                w._run_poll()
                w._stop.clear()
            elif loss == 'offline':
                w._delivery_ready = False
                w._scan_pipelines()
            elif loss == 'refused':
                chat.handle_post_send.return_value = (503, {})
                assert w._hand_over('owner', w._pending('owner'), False) == 'refused'
            elif loss == 'deactivate':
                w._deactivate(w._acquire_lock(), True)
            else:
                w._last['healthy'] -= 60
                wake.write_text(json.dumps(dict(claim, ready_at=1, expires_at=2)))
            assert w.ready() == (loss == 'refused')
            assert loss == 'expired' or not wake.exists()
        result = subprocess.run(['node', str(ROOT / 'mods/claude-mod/dist/index.js'), 'wait', 'job'],
                                env=_owner_env(tmp_path), capture_output=True, text=True, timeout=10)
        assert result.returncode == 0 and ('COMPLETED' in result.stdout) == (loss not in ('queued', 'drained', 'stop', 'registry', 'cutoff', 'live', 'worker', 'restart'))
        assert json.loads(marker.read_text())['owner_sid'] == 'owner' and not wake.exists()
        _ready(w)
        w._scan_pipelines()
        assert not w._pending('owner') and not wake.exists()
    finally:
        w.db.close()


def test_recurring_terminal_wakes_and_duplicate_persists(tmp_path):
    chat = mock.Mock(_old_to_new_session_id={}, _session_states={})
    chat._load_registry.return_value = {'owner': {}}
    chat.handle_post_send.return_value = (200, {})
    w = _make_watcher(tmp_path, chat=chat)
    w.pipelines_dir = tmp_path / '.santaclaude' / 'pipelines'
    f = w.pipelines_dir / 'job.json'
    _ready(w)
    persist = """
const state = require('./mods/claude-mod/dist/supervisor/pipelineState');
const job = {pipelineId: 'job', status: process.argv[1], tasks: [{id: 't', status: 'completed', liveLog: []}]};
const save = state.createPipelinePersister({cwd: process.cwd(), sessionId: 'owner'});
save(job, true);
save(job, true);
"""
    generations = set()
    try:
        for seq, status in enumerate(('completed', 'failed', 'completed'), 1):
            for delivered in (False, True):
                subprocess.run(['node', '-e', persist, status], cwd=ROOT, env=_owner_env(tmp_path), check=True, timeout=10)
                doc = json.loads(f.read_text())
                assert doc['terminalSeq'] == seq and doc['terminalGen'] == watcher_mod._terminal_gen(doc, status)
                w._scan_pipelines()
                w._scan_pipelines()
                if delivered:
                    assert not w._pending('owner')
                    continue
                assert len(w._pending('owner')) == 1
                assert w._hand_over('owner', w._pending('owner'), False) == 'sent'
                token = chat.handle_post_send.call_args.kwargs['_bus']['token']
                w._on_chat_event(dict(kind='ack', sid='owner', tokens=[token], pid=seq, acked=1))
                marker = json.loads(f.with_suffix('.reported').read_text())
                assert marker['terminalGen'] == doc['terminalGen']
                generations.add(marker['terminalGen'])
                result = subprocess.run(['node', str(ROOT / 'mods/claude-mod/dist/index.js'), 'wait', 'job'],
                                        env=_owner_env(tmp_path), capture_output=True, text=True, timeout=10)
                assert 'already handled' in result.stdout
        assert len(generations) == chat.handle_post_send.call_count == 3
    finally:
        w.db.close()


@pytest.fixture
def route_mail(tmp_path):
    po = _make_store(tmp_path)
    po._known_hosts = lambda: {"peer": "test", "master": "test"}
    po._mail_keys["master"] = "a" * 64
    chat = mock.Mock(_old_to_new_session_id={}, _session_states={})
    chat._load_registry.return_value = {}
    chat.handle_post_send.return_value = (200, {})
    watchers = []

    def start():
        w = _make_watcher(tmp_path, chat=chat, retry_after=0)
        watchers.append(w)
        w._project_dir = w._work_dir = lambda _: tmp_path
        w._spawn_models_now = lambda **kw: ["model"]
        w.client.request.side_effect = lambda method, sub, body: po._spawn_claim("peer", body)
        w.client.result.return_value = None
        return w

    def send(mid, sender="master/root", to="peer/a", kind="request", text=None):
        post(po, sender.split("/")[0], {"id": mid, "from": sender, "to": to, "project": "P",
                                        "thread": "letter:race", "text": text or mid, "kind": kind})
        return po._message_get("peer", {"id": mid})[1]["message"]

    yield po, chat, start, send
    for w in watchers:
        w.db.close()
    po.close()


def _receipts_sent(w):
    w._drain_chat_receipts()
    return [call.args[1] for call in w.client.enqueue.call_args_list if call.args[0] == "receipts"]


@pytest.mark.parametrize("ack_first", [True, False])
def test_delivery_route_is_immutable_across_restart(route_mail, ack_first):
    po, chat, start, send = route_mail
    chat._load_registry.return_value = {"a": {}, "b": {}}
    po._sessions_upsert("peer", {"batch": [{"session_id": "b", "status": "running"}]})
    send("root", "peer/b", "host:master")
    old = send("work", kind="directive")
    w = start()
    w._on_message(old)
    w._flush_chat("a")
    token = chat.handle_post_send.call_args.kwargs["_bus"]["token"]
    po._sessions_upsert("peer", {"batch": [{"session_id": "a", "status": "done"}]})
    moved = po._message_get("peer", {"id": "work"})[1]["message"]
    assert moved["to"] == "peer/b" and moved["route_version"] == 2
    w.db.close()
    w = start()
    if ack_first:
        w._settle_chat(token, "delivered", sid="a")
    w._on_catchup(po._catchup("peer", {})[1])
    w._on_message(old)
    w._flush_chat("b")
    w._settle_chat(token, "delivered", sid="a")
    receipt, = _receipts_sent(w)
    assert (receipt["recipient"], receipt["route_version"], receipt["reply_counterparty"]) == ("peer/a", 1, "master/root")
    for bad in (receipt, dict(receipt, recipient="peer/b"), dict(receipt, route_version=2)):
        assert po._post_receipt("peer", bad)[1]["stale"]
    assert not po._read("peer", {"ids": ["work"], "routes": {"work": w._binding(old)}})[1]["read"]
    assert not po._message_get("peer", {"id": "work"})[1]["message"]["delivered_at"]
    assert w.db.one("SELECT target,state FROM letters WHERE id='work'")[:] == ("a", "unconfirmed")
    chat.handle_post_send.assert_called_once()
    po._conn().execute("UPDATE messages SET revision=2,body_rev=2 WHERE id='work'")
    w._on_message(po._message_get("peer", {"id": "work"})[1]["message"])
    w._flush_chat("b")
    assert w.db.one("SELECT target,state FROM letters WHERE id='work'")[:] == ("b", "injected")
    w._settle_chat(chat.handle_post_send.call_args.kwargs["_bus"]["token"], "delivered", sid="b")
    assert po._post_receipt("peer", _receipts_sent(w)[-1])[1]["changed"]
    w._flush_all()
    assert chat.handle_post_send.call_count == 2


@pytest.mark.parametrize("method", ["poll", "catchup"])
def test_withdrawal_retracts_old_cli_cache_and_prevents_retry(route_mail, method):
    po, chat, start, send = route_mail
    po._sessions_upsert("master", {"batch": [{"session_id": "root", "status": "running"}]})
    sibling = send("sibling")
    work = send("work", "master/other", kind="directive")
    w = start()
    w._cli_state = lambda _: "idle"
    w._on_catchup({"threads": [{"messages": [work, sibling]}]})
    w._flush_cli("a")
    cache = w.deliver_dir / "a.json"
    assert cache.exists()
    cursor = po._status("peer", {})[1]["cursor"]
    po._sessions_upsert("peer", {"batch": [{"session_id": "a", "status": "done"}]})
    poll = po._poll("peer", {"since": cursor})[1]
    assert poll["withdrawals"] == {"work": 2}
    last = po._conn().execute("SELECT MAX(seq) FROM changes WHERE host='mac'").fetchone()[0]
    assert po._poll("peer", {"since": last - 1})[1]["withdrawals"] == {"work": 2}
    assert po._message_get("peer", {"id": "work"})[1]["message"]["to"] == "master/root"
    w._handle_inq(method, poll if method == "poll" else po._catchup("peer", {})[1])
    assert not cache.exists()
    w.db.close()
    w = start()
    chat._load_registry.return_value = {"a": {}}
    w._on_message(work)
    w._retry_letters()
    w._advance_spawns()
    w._flush_all()
    assert w.db.one("SELECT state FROM letters WHERE id='work'")[0] == "withdrawn"
    assert not any("work" in c.args[0]["prompt"] for c in chat.handle_post_send.call_args_list)


@pytest.mark.parametrize("reverse", [False, True])
def test_pending_spawn_rechecks_all_members_and_reply_targets(route_mail, reverse):
    po, chat, start, send = route_mail
    po._sessions_upsert("peer", {"batch": [{"session_id": i, "role": "boss", "status": "running"} for i in "bc"]})
    msgs = [send("first", "peer/b"), send("second", "peer/c")]
    w = start()
    w._on_catchup({"threads": [{"messages": msgs[::-1] if reverse else msgs}]})
    row = w.db.one("SELECT * FROM spawns")
    claim = w._claim_body(row)
    grant = po._spawn_claim("peer", claim)
    assert grant[0] == 200
    po._sessions_upsert("peer", {"batch": [{"session_id": "a", "status": "done"}]})
    assert po._spawn_claim("peer", claim)[1]["reason"] == "stale_route"
    chat._load_registry.return_value = {"b": {}, "c": {}}
    w.client.result.return_value = grant
    if reverse:
        w._step_spawn(row["letter_id"])
    w._on_catchup(po._catchup("peer", {})[1])
    w._advance_spawns()
    assert not chat.handle_post_send.called
    assert not w.db.one("SELECT 1 FROM letters WHERE state='spawning'")
    assert w._pending("b") and w._pending("c")
    chat._load_registry.return_value["a"] = {}
    w._invalidate_registry()
    w._name_of = lambda addr: (addr, "boss")
    batch = [dict(m, id="writer" + m["id"], created_at=1) for m in msgs]
    w._on_catchup({"threads": [{"messages": batch[::-1] if reverse else batch}]})
    w._flush_chat("a")
    text = chat.handle_post_send.call_args.args[0]["prompt"]
    assert all(text.count("--in-reply-to " + m["id"]) == 1 for m in batch)
    assert text.count(w.authority_line) == 1


@pytest.mark.parametrize("response_first", [False, True])
def test_rate_limit_primary_split_and_orphan_repair(route_mail, response_first):
    po, _, start, send = route_mail
    po._sessions_upsert("peer", {"batch": [{"session_id": "a", "status": "done"}]})
    msgs = [send("one"), send("two")]
    w = start()
    w._on_catchup({"threads": [{"messages": msgs}]})
    row = w.db.one("SELECT * FROM spawns")
    po.cfg["max_spawns_per_hour"] = 0
    answer = po._spawn_claim("peer", w._claim_body(row))
    assert answer[1]["fallback_to"] == "peer/dashboard-human"
    w.client.result.return_value = answer
    if response_first:
        w._step_spawn("one")
    w._on_catchup(po._catchup("peer", {})[1])
    w._step_spawn("one")
    assert dict(w.db.q("SELECT id,state FROM letters")) == {"one": "inbox", "two": "retry"}
    with w.db.tx() as c:
        c.execute("UPDATE letters SET state='spawning' WHERE id='two'")
    w.db.close()
    w = start()
    w._repair_letters()
    w._retry_letters()
    assert w.db.one("SELECT state FROM spawns WHERE letter_id='two'")[0] == "claiming"
    row = w.db.one("SELECT * FROM spawns WHERE letter_id='two'")
    w.client.result.return_value = po._spawn_claim("peer", w._claim_body(row))
    w._step_spawn("two")
    assert not w.db.q("SELECT * FROM letters WHERE state!='inbox'")


def test_checker_conflict_reuses_open_worker(route_mail):
    po, chat, start, send = route_mail
    w = start()
    w._on_catchup({"threads": [{"messages": [send("job"), send("done", "master/other", kind="done")]}]})
    worker, checker = w.db.q("SELECT * FROM spawns ORDER BY spawn_kind DESC")
    grant = po._spawn_claim("peer", w._claim_body(worker))
    w.client.result.return_value = grant
    w._step_spawn("job")
    sid = worker["session_id"]
    po._claim_report("peer", grant[1]["claim_id"], "opened", {"session_address": "peer/" + sid})
    conflict = po._spawn_claim("peer", w._claim_body(checker))
    assert conflict[1]["reason"] == "active_exists"
    chat._load_registry.return_value = {sid: {"spawn_kind": "worker"}}
    w.client.result.return_value = conflict
    w._step_spawn("done")
    assert w._pending(sid) and not w.db.one("SELECT 1 FROM letters WHERE state='spawning'")
    w.client.handoff.side_effect = lambda target, bindings, token, **kw: po._handoff("peer", dict(
        session_address="peer/" + target, bindings=bindings, token=token, **kw))[0] == 200
    w._flush_chat(sid)
    assert po._message_get("peer", {"id": "done"})[1]["message"]["opened_session"] == "peer/" + sid
    assert chat.handle_post_send.call_args.args[0]["session_id"] == sid


@pytest.mark.parametrize("spawn", [True, False])
@pytest.mark.parametrize("exit_seen", [True, False])
def test_no_ack_is_terminal_even_after_restart(route_mail, spawn, exit_seen):
    po, chat, start, send = route_mail
    w = start()
    if not spawn:
        chat._load_registry.return_value = {"a": {}}
    w._on_message(send("job"))
    if spawn:
        w.client.result.return_value = po._spawn_claim("peer", w._claim_body(w.db.one("SELECT * FROM spawns")))
        w._step_spawn("job")
    else:
        w._flush_chat("a")
    token, sid = w.db.one("SELECT token,target FROM deliveries")
    if exit_seen:
        w._on_chat_event(dict(kind="input", pid=23, sid=sid, seq=1, token=token))
        w._on_chat_event(dict(kind="exit", pid=23, sid=sid, acked=0, code=0))
        assert w.status()["unconfirmed_letters"] == 1
    w.db.close()
    w = start()
    w._repair_letters()
    w._repair_steers(set())
    held, = _receipts_sent(w)
    assert held["reason"] == "chat_input_unacknowledged" and held["revision"] == 1
    assert po._post_receipt("peer", held)[1]["receipt"]["state"] == "held"
    w._on_message(po._message_get("peer", {"id": "job"})[1]["message"])
    w._flush_all()
    assert chat.handle_post_send.call_count == 1 and w.status()["unconfirmed_letters"] == 1
    assert not w._pending(sid) and not w.db.one("SELECT 1 FROM letters WHERE state IN ('injected','spawning')")


@pytest.mark.parametrize("outcome", ["success", "release", "abandon", "purge", "replace"])
def test_cli_claim_settlement_is_bound_and_monotone(route_mail, outcome):
    po, chat, start, send = route_mail
    w = start()
    w._cli_state = lambda sid: "busy"
    send("root", to="host:peer")
    letter = send("update", kind="progress")
    w._on_message(letter)
    w._flush_cli("a")
    busy, = _receipts_sent(w)
    assert busy["reason"] == "busy_queued" and busy["revision"] == busy["body_rev"] == 1
    quiet = po._post_receipt("peer", busy)[1]["receipt"]
    slot = w.deliver_dir / "a.json"
    claim = slot.rename(w.deliver_dir / "a.12345_12345678-1234-1234-1234-123456789abc.taken")
    w.db.close()
    w = start()
    w._cli_state = lambda sid: "busy"
    w.taken_stale = 0
    with mock.patch.object(watcher_mod, "_lifecycle_alive", return_value=True):
        w._flush_cli("a")
        w._ingest_spool()
        w._cli_housekeeping()
    assert not _receipts_sent(w) and not w.status()["unconfirmed_letters"] and not slot.exists()
    if outcome == "release":
        claim.rename(claim.with_suffix(".taken.released"))
        w._ingest_spool()
        released, = [r for r in _receipts_sent(w) if r["state"] == "released"]
        assert slot.exists() and w.db.one("SELECT state FROM letters")[0] == "pending"
        assert po._post_receipt("peer", released)[1]["receipt"]["state"] in ("accepted", "queued")
    elif outcome == "abandon":
        w._last.pop("taken", None)
        with mock.patch.object(watcher_mod, "_lifecycle_alive", return_value=False):
            w._cli_housekeeping()
        held, = _receipts_sent(w)
        alert = po._post_receipt("peer", held)[1]["receipt"]
        assert alert["delivery_warning"]["code"] == "hook_claim_unacknowledged"
        assert not slot.exists() and w.status()["unconfirmed_letters"] == 1
        w._sent_letter = lambda mid: dict(from_addr="peer/me", thread=letter["thread"], kind="progress")
        w._on_receipt(quiet)
        w._on_receipt(alert)
        assert [r["kind"] for r in w._pending("me")] == ["receipt", "alert"]
    else:
        if outcome == "purge":
            w._on_purged(letter["thread"])
        if outcome == "replace":
            send("next", kind="progress")
            current = po._message_get("peer", {"id": "update"})[1]["message"]
            w._on_message(current)
            for state in ("held", "released", "delivered", "read"):
                result = po._post_receipt("peer", dict(busy, state=state, reason="hook_claim_unacknowledged"))[1]
                assert result["stale"] and result["receipt"]["state"] in ("accepted", "queued")
                assert result["receipt"]["body_rev"] == 2
        w._spool_act("late", "a", "delivered", {"file": claim.name})
        if outcome == "success":
            delivered, = _receipts_sent(w)
            assert delivered["state"] == "delivered" and po._post_receipt("peer", delivered)[1]["changed"]
            w._spool_act("turn", "a", "turn_ended", {})
            assert _receipts_sent(w)[-1]["state"] == "read"
            w._settle_cli("a", ["update"], "delivered", {"update": 1}, "cli-late")
            assert w.db.one("SELECT state FROM letters")[0] == "read"
        else:
            assert not _receipts_sent(w) and not w.db.q("SELECT * FROM cli_batches")
            assert w.db.one("SELECT state FROM letters")[0] == ("purged" if outcome == "purge" else "pending")


def test_failed_stdin_marks_only_unacked_mail(route_mail):
    import svc_chat
    _, chat, start, send = route_mail
    w = start()
    chat._load_registry.return_value = {"a": {}}
    w._on_message(send("work"))
    w._flush_chat("a")
    token = w.db.one("SELECT token FROM deliveries")[0]
    state = svc_chat.SessionState()
    state.inputs_acked = 1
    state.mail_inputs = {1: ["seen"], 2: [token]}
    state.queue.put(b"input")
    proc = mock.Mock(pid=7)
    proc.stdin.write.side_effect = BrokenPipeError("failed")
    events = []
    with mock.patch.object(svc_chat, "_bus_sinks", (events,)):
        svc_chat._stdin_writer(proc, state.queue, state)
    assert events[0]["tokens"] == [token]
    w._on_chat_event(events[0])
    assert w.status()["unconfirmed_letters"] == 1
    assert _receipts_sent(w)[0]["reason"] == "chat_input_unacknowledged"
    w._flush_chat("a")
    chat.handle_post_send.assert_called_once()


def test_ambiguous_send_is_not_reissued_on_restart(route_mail):
    po, chat, start, send = route_mail
    chat._load_registry.return_value = {"a": {}}
    chat.handle_post_send.side_effect = OSError("unknown handoff")
    w = start()
    letter = send("work")
    w._on_message(letter)
    w._flush_chat("a")
    token = w.db.one("SELECT token FROM deliveries")[0]
    assert _receipts_sent(w)[0]["reason"] == "handover_outcome_unknown"
    w.db.close()
    w = start()
    w._repair_letters()
    w._on_catchup(po._catchup("peer", {})[1])
    w._flush_all()
    chat.handle_post_send.assert_called_once()
    w._on_chat_event(dict(kind="ack", tokens=[token], acked=1, sid="a", pid=4))
    assert _receipts_sent(w)[0]["recipient"] == "peer/a"
    assert w.db.one("SELECT state FROM letters")[0] == "delivered"


def test_cli_aba_route_never_settles_new_cache(route_mail):
    _, _, start, send = route_mail
    w = start()
    w._cli_state = lambda _: "idle"
    letter = send("work")
    w._on_message(letter)
    w._flush_cli("a")
    slot = w.deliver_dir / "a.json"
    taken = slot.rename(w.deliver_dir / "a.old.taken")
    w._flush_cli("a")
    w._on_message(dict(letter, route_version=2, to="peer/b"))
    w._on_message(dict(letter, route_version=3))
    w._flush_cli("a")
    assert not slot.exists() and w.db.one("SELECT state FROM letters")[0] == "unconfirmed"
    w._on_message(dict(letter, route_version=3, revision=2, body_rev=2, text="new work"))
    w._flush_cli("a")
    assert json.loads(slot.read_text())["bindings"]["work"]["route_version"] == 3
    w._spool_act("late", "a", "delivered", {"file": taken.name})
    assert not w.db.q("SELECT * FROM cli_batches") and slot.exists()
    assert w.db.one("SELECT state FROM letters")[0] == "pending"
    assert w.db.one("SELECT state FROM current_deliveries")[0] == "published"


def test_spawn_fallback_exhaustion_settles_only_final_token(route_mail):
    po, chat, start, send = route_mail
    w = start()
    w._on_message(send("job"))
    row = w.db.one("SELECT * FROM spawns")
    w.client.result.return_value = po._spawn_claim("peer", w._claim_body(row))
    w._step_spawn("job")
    first, sid = w.db.one("SELECT token,target FROM deliveries")
    chat._load_registry.return_value = {sid: {"spawn_kind": "worker"}}
    w._spawn_models_now = lambda **kw: ["model", "backup"]
    w._on_chat_event(dict(kind="exit", sid=sid, pid=40, code=1, mail_inputs={1: [first]}, acked=0))
    second = w.db.one("SELECT token FROM deliveries")[0]
    assert second != first and not _receipts_sent(w)
    w._on_chat_event(dict(kind="exit", sid=sid, pid=41, code=1, mail_inputs={1: [second]}, acked=0))
    assert _receipts_sent(w)[0]["state"] == "held" and chat.handle_post_send.call_count == 2
    assert w.status()["unconfirmed_letters"] == 1


def test_legacy_delivery_migration_keeps_token_and_original_route(route_mail):
    po, chat, start, send = route_mail
    chat._load_registry.return_value = {"a": {}, "b": {}}
    w = start()
    old = send("job")
    w._on_message(old)
    w._flush_chat("a")
    with w.db.tx() as c:
        c.execute("DROP VIEW current_deliveries")
        c.execute("CREATE TABLE previous AS SELECT letter_id,revision,target,via,state,token,created_at,updated_at FROM deliveries")
        c.execute("DROP TABLE deliveries")
        c.execute("ALTER TABLE previous RENAME TO deliveries")
    w.db.close()
    w = start()
    token, recipient, sender = w.db.one("SELECT token,delivery_recipient,reply_counterparty FROM deliveries")
    assert (recipient, sender) == ("peer/a", "master/root")
    w._on_message(dict(old, to="peer/b", route_version=2))
    w._settle_chat(token, "read", sid="a")
    assert _receipts_sent(w)[0]["recipient"] == "peer/a"
    assert w.db.one("SELECT state FROM letters")[0] == "unconfirmed"
    w._flush_chat("b")
    chat.handle_post_send.assert_called_once()


@pytest.mark.parametrize("reverse", [True, False])
def test_grouped_worker_has_a_reply_for_each_author(route_mail, reverse):
    po, chat, start, send = route_mail
    w = start()
    msgs = [dict(send(mid, sender), created_at=1) for mid, sender in [("one", "master/root"), ("two", "master/other")]]
    w._on_catchup({"threads": [{"messages": msgs[::-1] if reverse else msgs}]})
    row = w.db.one("SELECT * FROM spawns")
    response = po._spawn_claim("peer", w._claim_body(row))
    w.client.result.return_value = response
    w._step_spawn(row["letter_id"])
    prompt = chat.handle_post_send.call_args.args[0]["prompt"]
    assert all(prompt.count("--in-reply-to " + m["id"]) == 1 for m in msgs)
    assert prompt.count("--kind started") == 2
    for line in prompt.splitlines():
        if "msg reply" in line:
            subprocess.run(["bash", "-n"], input=line, text=True, check=True)
    addr = "peer/" + row["session_id"]
    po._claim_report("peer", response[1]["claim_id"], "opened", {"session_address": addr})
    assert all(po._message_get("peer", {"id": m["id"]})[1]["message"]["opened_session"] == addr for m in msgs)


def test_cross_host_withdrawal_cancels_granted_group_before_open(route_mail):
    po, chat, start, send = route_mail
    po._sessions_upsert("master", {"batch": [{"session_id": "root", "status": "running"}]})
    msgs = [send("one"), send("two", "master/other", kind="directive")]
    w = start()
    w._on_catchup({"threads": [{"messages": msgs}]})
    row = w.db.one("SELECT * FROM spawns")
    response = po._spawn_claim("peer", w._claim_body(row))
    assert response[0] == 200
    w._spawn_update("one", state="granted", claim_id=response[1]["claim_id"], hop=1)
    cursor = po._status("peer", {})[1]["cursor"]
    po._sessions_upsert("peer", {"batch": [{"session_id": "a", "status": "done"}]})
    w._handle_inq("poll", po._poll("peer", {"since": cursor})[1])
    w._advance_spawns()
    assert not chat.handle_post_send.called
    assert w.db.one("SELECT state FROM letters WHERE id='two'")[0] == "withdrawn"
    assert not po._conn().execute("SELECT 1 FROM thread_sessions WHERE active=1").fetchone()
    assert not w.db.one("SELECT 1 FROM letters WHERE state='spawning' AND id='two'")


@pytest.mark.parametrize("limit", ["max_spawns_per_hour", "max_spawns_per_thread"])
@pytest.mark.parametrize("order", ["poll", "early", "offline"])
def test_continue_exact_deferred_group(route_mail, monkeypatch, limit, order):
    po, _, start, send = route_mail
    po.cfg[limit] = 0
    reviews = []
    monkeypatch.setattr(store, "confirm_operator", lambda review: not reviews.append(json.loads(review)))
    w = start()
    w._on_catchup({"threads": [{"messages": [send("one"), send("two")]}]})
    row = w.db.one("SELECT * FROM spawns")
    claim = w._claim_body(row)
    denial = po._spawn_claim("peer", claim)
    assert denial[0] == 409
    w.client.result.return_value = denial
    if order != "early":
        w._step_spawn("one")
    body = dict(thread=row["thread"], by="dashboard-human", client_id="resume")
    body.update(po._approve("peer", {"action": "continue", "body": body})[1])
    plan = reviews[-1]["effective"]
    assert plan["deferred"] == ["one", "two"]
    assert plan["groups"]["one"]["bindings"] == claim["bindings"]
    c = po._conn()
    c.execute("UPDATE messages SET body_rev=2 WHERE id='two'")
    assert po.dispatch("POST", "thread/continue", "peer", body) == (409, {"error": "review_changed"})
    c = po._conn()
    assert not c.execute("SELECT used FROM approvals").fetchone()[0]
    c.execute("UPDATE messages SET body_rev=1 WHERE id='two'")
    late = send("late", sender="master/other")
    assert po.dispatch("POST", "thread/continue", "peer", body)[0] == 200
    assert po.dispatch("POST", "thread/continue", "peer", body)[1]["duplicate"]
    c = po._conn()
    if order == "offline":
        w.db.close()
        w = start()
        future = po.clock() + 31 * 86400
        po.clock = lambda: future
        w._on_catchup(po._catchup("peer", {})[1])
    else:
        w._handle_inq("poll", po._poll("peer", {"since": 0})[1])
        if order == "early":
            w._step_spawn("one")
    assert {r[0] for r in w.db.q("SELECT state FROM letters WHERE id IN ('one','two')")} == {"spawning"}
    assert w.db.one("SELECT state FROM spawns")[0] == "claiming"
    assert po._spawn_claim("peer", dict(thread=row["thread"], letter_id="late", spawn_kind="worker"))[0] == 409
    for bindings in ({"one": claim["bindings"]["one"]}, {**claim["bindings"], "late": w._binding(late)}):
        assert po._spawn_claim("peer", dict(claim, bindings=bindings))[0] == 409
    assert po._spawn_claim("peer", claim)[1]["granted"]
    assert [r[0] for r in c.execute("SELECT id FROM messages WHERE spawn_deferred")] == ["late"]


@pytest.mark.parametrize("limit", ["max_spawns_per_hour", "max_spawns_per_thread"])
@pytest.mark.parametrize("mixed", [False, True])
def test_reopen_isolated_from_later_writer(route_mail, limit, mixed):
    po, chat, start, send = route_mail
    po.cfg[limit] = 1
    thread = send("first", to="host:peer")["thread"]
    code, grant = po._spawn_claim("peer", dict(thread=thread, letter_id="first", spawn_kind="worker"))
    assert code == 200
    po._claim_report("peer", grant["claim_id"], "opened", {"session_address": "peer/old"})
    po._sessions_upsert("peer", {"batch": [{"session_id": "old", "status": "done", "state": "ended"}]})
    body = dict(thread=thread, by="dashboard-human", client_id="again")
    with mock.patch.object(store, "confirm_operator", return_value=True):
        body.update(po._approve("peer", {"action": "reopen", "body": body})[1])
    reopened = po._thread_reopen("peer", body)[1]["letter"]
    later = send("later", sender="master/other", to="host:peer")
    w = start()
    if mixed:
        w._on_catchup({"threads": [{"messages": [later, reopened]}]})
    else:
        w._on_message(later)
        w._on_message(reopened)
    rows = {r["letter_id"]: r for r in w.db.q("SELECT * FROM spawns")}
    assert set(rows) == {"later", reopened["id"]}
    late_claim = w._claim_body(rows["later"])
    row = rows[reopened["id"]]
    claim = w._claim_body(row)
    for primary in (claim, late_claim):
        group = dict(primary, bindings={**claim["bindings"], **late_claim["bindings"]})
        assert po._spawn_claim("peer", group)[1]["reason"] == "review_changed"
    assert po._spawn_claim("peer", late_claim)[1]["reason"] == ("rate_limit" if limit.endswith("hour") else "thread_cap")
    response = po._spawn_claim("peer", claim)
    assert response[0] == 200
    w.client.result.return_value = response
    w._step_spawn(row["letter_id"])
    prompt = chat.handle_post_send.call_args.args[0]["prompt"]
    assert "Reopened by" in prompt and "later rev" not in prompt
    assert po._claim_report("peer", response[1]["claim_id"], "opened", {"session_address": claim["session_address"]})[0] == 200
    assert po._thread_reopen("peer", body)[1]["duplicate"]


@pytest.mark.parametrize("ending", ["partial", "intermediate", "aborted", "unfinished", "empty", "clean",
                                    "prompt_failed", "late_prompt_failed", "exit_nonzero", "live_toolcall_omitted",
                                    "settled_toolcall", "errors", "errorMessage", "tool_use", "toolCalls", "tool_calls",
                                    "conflict", "settled_conflict", "assistant_errors", "outer_error", "null_reason",
                                    "finish_conflict", "failed_then_clean"])
def test_pi_turn_worker_checker_settlement(tmp_path, monkeypatch, ending):
    import io
    import svc_chat
    w = _assigned_checker(tmp_path, "pi")
    monkeypatch.setattr(svc_chat, "STATE_DIR", tmp_path)
    monkeypatch.setattr(svc_chat, "_bus_sinks", (w._events,))
    state = svc_chat.SessionState()
    state.cli = "pi"
    state.inputs_sent = 1
    state.mail_inputs = {1: ["original"]}
    answer = json.dumps({"verdict": "verified", "evidence": "checked"})
    lines = [{"type": "message_start", "message": {"role": "user"}},
             {"type": "message_start", "message": {"role": "assistant"}}]
    if ending == "live_toolcall_omitted":
        lines.append({"type": "message_update", "assistantMessageEvent": {
            "type": "toolcall_end", "contentIndex": 0, "toolCall": {"name": "read", "arguments": {"path": "x"}}}})
    lines.append({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
                                                     "content": [{"type": "text", "text": answer}]}})
    if ending == "unfinished":
        lines.append({"type": "message_start", "message": {"role": "assistant"}})
    settled = {"type": "agent_settled"}
    if ending == "prompt_failed":
        lines.append(dict(type="response", command="prompt", success=False, error="failure"))
    if ending == "conflict":
        lines[-1]["message"]["stop_reason"] = "length"
    if ending == "null_reason":
        lines[-1]["message"]["finishReason"] = None
    if ending == "finish_conflict":
        lines[-1]["message"].update(finishReason="stop", finish_reason="length")
    if ending == "failed_then_clean":
        lines[2:2] = [dict(type="message_end", message=dict(role="assistant", stopReason="length")),
                      dict(type="message_start", message=dict(role="assistant"))]
    if ending == "settled_conflict":
        settled.update(stopReason="stop", finish_reason="length")
    if ending == "settled_toolcall":
        settled["content"] = [{"type": "toolCall", "name": "read", "arguments": {"path": "x"}}]
    if ending == "assistant_errors":
        lines[-1]["message"]["errors"] = ["failure"]
    if ending == "outer_error":
        lines[-1]["is_error"] = True
    if ending == "errors":
        settled[ending] = ["failure"]
    if ending == "errorMessage":
        settled[ending] = "failure"
    if ending in ("partial", "intermediate", "aborted", "tool_use", "toolCalls", "tool_calls"):
        settled[ending] = True
    if ending == "empty":
        settled["result"] = ""
    lines.append(settled)
    if ending == "late_prompt_failed":
        lines.append(dict(type="response", command="prompt", success=False, error="failure"))
    proc = mock.Mock(pid=10, returncode=1 if ending == "exit_nonzero" else 0, stderr=None,
                     stdout=io.BytesIO("\n".join(map(json.dumps, lines)).encode()))
    svc_chat._bus_emit("input", "c", pid=10, seq=1, tokens=["original"])
    svc_chat._turn_worker("c", proc, state)
    result, = [ev for ev in w._events if ev["kind"] == "result"]
    if ending != "empty":
        assert result["is_error"] == (ending != "clean")
    while w._events:
        w._on_chat_event(w._events.popleft())
    assert w.db.one("SELECT state FROM verifications")[0] == ("ready" if ending == "clean" else "error")
    notes = [call.args[1] for call in w.client.enqueue.call_args_list if call.args[0] == "messages"]
    assert [note["text"] for note in notes] == ([answer] if ending == "clean" else [])
    if ending == "clean":
        w.client.pending.side_effect = None
        w.client.result.return_value = (200, {"id": "check-assign", "thread": "letter:t"})
        w._drain_checker_notes()
        assert tuple(w.db.one("SELECT state,answer FROM verifications")) == ("sent", None)
    w.db.close()


@pytest.mark.parametrize("registered", [True, False])
def test_opening_survives_expiry_and_delayed_report(route_mail, registered):
    po, chat, start, send = route_mail
    w = start()
    w._on_catchup({"threads": [{"messages": [send("job"), send("sibling")]}]})
    row = w.db.one("SELECT * FROM spawns")
    grant = po._spawn_claim("peer", w._claim_body(row))
    w.client.result.return_value = grant
    w._step_spawn("job")
    if registered:
        chat._load_registry.return_value = {row["session_id"]: {"spawn_kind": "worker"}}
    future = po.clock() + 121
    po.clock = lambda: future
    po._catchup("peer", {})
    assert tuple(po._conn().execute("SELECT state,opening FROM thread_sessions").fetchone()) == ("pending", 1)
    with pytest.raises(store.BusError, match="handoff_reserved"):
        po._handoff("peer", dict(session_address="peer/a", bindings=json.loads(row["bindings"]), token="another"))
    with pytest.raises(store.BusError, match="opening_requires_reconciliation"):
        po._claim_report("peer", grant[1]["claim_id"], "failed", {})
    po._sessions_upsert("peer", {"batch": [{"session_id": "a", "status": "done"}]})
    w.db.close()
    w = start()
    w._on_catchup(po._catchup("peer", {})[1])
    w._advance_spawns()
    w._flush_all()
    assert chat.handle_post_send.call_count == 1
    assert not w.db.one("SELECT 1 FROM letters WHERE state IN ('new','spawning')")
    addr = "peer/" + row["session_id"]
    assert po._claim_report("peer", grant[1]["claim_id"], "opened", {"session_address": addr})[0] == 200
    assert {tuple(x) for x in po._conn().execute("SELECT to_addr,opened_session FROM messages")} == {("peer/a", addr)}


def test_legacy_read_cannot_choose_between_delivered_revisions(route_mail):
    po, _, start, send = route_mail
    w = start()
    w._cli_state = lambda _: "idle"
    send("root", to="host:peer")
    w.peer_note_interval = 0
    for mid in ("update", "next"):
        send(mid, kind="progress")
        w._on_message(po._message_get("peer", {"id": "update"})[1]["message"])
        w._flush_cli("a")
        slot = w.deliver_dir / "a.json"
        name = slot.rename(w.deliver_dir / f"a.{mid}.taken").name
        w._spool_act(mid, "a", "delivered", {"file": name})
    assert len(w.db.q("SELECT * FROM deliveries WHERE state='sent'")) == 2
    w._spool_act("late", "a", "read", {"letters": ["update"]})
    assert w.db.one("SELECT state FROM letters")[0] == "delivered"
    w._spool_act("explicit", "a", "read", {"letters": ["update"], "revs": {"update": 2}})
    assert w.db.one("SELECT state FROM letters")[0] == "read"


@pytest.mark.parametrize("missing", [False, True])
def test_restart_after_claim_result_retention(route_mail, missing):
    import agent_bus
    po, chat, start, send = route_mail
    w = start()
    w._on_message(send("job"))
    client = agent_bus.Client(dict(host="peer", key="x" * 40, mail_key="a" * 64, po_url="http://127.0.0.1"), w.root)
    client.request = lambda method, sub, body, **kw: po._spawn_claim("peer", body)
    try:
        w.client.enqueue = client.enqueue
        w._step_spawn("job")
        rid = w.db.one("SELECT claim_rid FROM spawns")[0]
        client.flush_once()
        assert client.result(rid)[0] == 200
        client.clock = lambda: time.time() + 172801
        client.cache_put("prune", {})
        if missing:
            client._conn().execute("DELETE FROM results")
        else:
            assert client.result(rid) is not None
        w.db.close()
        w = start()
        w.client.result = client.result
        w.client.pending = client.pending
        w.client.ack_claim = client.ack_claim
        w._repair_letters()
        w._on_catchup(po._catchup("peer", {})[1])
        w._step_spawn("job")
        assert client.result(rid) is None
        assert w.db.one("SELECT state FROM spawns")[0] == "opened"
        assert w.db.one("SELECT state FROM letters")[0] == "injected"
        chat.handle_post_send.assert_called_once()
    finally:
        client.close()


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("outcome", ["timeout", "accepted", "refused"])
def test_reserve_before_redirect_and_late_hold(route_mail, remote, outcome):
    import agent_bus
    po, chat, start, send = route_mail
    host = "master" if remote else "peer"
    po._sessions_upsert(host, {"batch": [{"session_id": "b", "status": "running"}]})
    send("root", host + "/b", "host:peer" if remote else "host:master")
    old = send("work", kind="directive")
    chat._load_registry.return_value = {"a": {}, "b": {}}
    w = start()
    client = agent_bus.Client(dict(host="peer", key="x" * 40, mail_key="a" * 64, po_url="http://127.0.0.1"), w.root)
    def request(method, sub, body, **kwargs):
        if method == "POST" and sub != "receipts":
            body = dict(body, mail_proof=store.route_proof("a" * 64, "peer", sub, body))
        return po.dispatch(method, sub, "peer", body)
    client.request = request
    w.client = client
    def handover(*args, **kwargs):
        if outcome == "timeout":
            raise TimeoutError("ambiguous send")
        return (409 if outcome == "refused" else 200), {}
    chat.handle_post_send.side_effect = handover
    try:
        w._on_message(old)
        w._flush_chat("a")
        chat.handle_post_send.assert_called_once()
        if outcome == "timeout":
            assert any(r["body"].get("reason") == "handover_outcome_unknown" for r in client.outbox_rows())
        po._sessions_upsert("peer", {"batch": [{"session_id": "a", "status": "done"}]})
        client.flush_once()
        moved = po._message_get("peer", {"id": "work"})[1]["message"]
        assert moved["to"] == (host + "/b" if outcome == "refused" else "peer/a")
        if outcome != "refused":
            w._on_catchup(po._catchup("peer", {})[1])
            w._on_message(dict(old, to="peer/b", route_version=2))
            w._flush_chat("b")
            chat.handle_post_send.assert_called_once()
            assert not any(m["id"] == "work" for t in po._catchup("master", {})[1]["threads"] for m in t["messages"])
    finally:
        client.close()


def _connect_po(w, po):
    import agent_bus
    client = agent_bus.Client(dict(host="peer", key="x" * 40, mail_key="a" * 64, po_url="http://127.0.0.1"), w.root)
    def request(method, sub, body, **kwargs):
        if method == "POST":
            body = dict(body, mail_proof=store.route_proof("a" * 64, "peer", sub, body))
        return po.dispatch(method, sub, "peer", body)
    client.request = request
    w.client.handoff = client.handoff
    return client


@pytest.mark.parametrize("batch", [False, True])
def test_signed_rekey_handoff(route_mail, batch):
    po, chat, start, send = route_mail
    w = start()
    client = _connect_po(w, po)
    old, new = (str(watcher_mod.uuid.uuid4()) for _ in range(2))
    chat._load_registry.return_value = {new: dict(session_id=new, mail_sid=old, aliases=[old])}
    try:
        w._on_message(send("current", to="peer/" + new))
        if batch:
            w._on_message(send("stable", to="peer/" + old))
        w._flush_chat(new)
        chat.handle_post_send.assert_called_once()
        body = chat.handle_post_send.call_args.args[0]
        assert body["session_id"] == new and "current rev 1" in body["prompt"]
        assert ("stable rev 1" in body["prompt"]) == batch
        assert not w._pending(new)
        assert po._message_get("peer", {"id": "current"})[1]["message"]["opened_session"] == "peer/" + old
        unrelated = send("unrelated", to="peer/other")
        with pytest.raises(store.BusError, match="worker_not_open"):
            client.handoff(old, {"unrelated": w._binding(unrelated)}, "wrong-worker",
                           rekey=dict(session_id=new, mail_sid=old, aliases=[old]))
    finally:
        client.close()


def test_rejected_digest_member_does_not_block_neighbor(route_mail):
    po, chat, start, send = route_mail
    chat._load_registry.return_value = {"a": {}}
    w = start()
    client = _connect_po(w, po)
    try:
        good, bad = send("good"), send("bad")
        po._handoff("peer", dict(session_address="peer/a", token="prior", bindings={"bad": w._binding(bad)}))
        w._on_catchup({"threads": [{"messages": [good, bad]}]})
        w._flush_chat("a")
        w._flush_all()
        chat.handle_post_send.assert_called_once()
        text = chat.handle_post_send.call_args.args[0]["prompt"]
        assert "good rev 1" in text and "bad rev 1" not in text
        assert po._conn().execute("SELECT handoff FROM messages WHERE id='bad'").fetchone()[0] == "prior"
    finally:
        client.close()


def test_refusal_release_survives_loss_and_restart(route_mail):
    po, chat, start, send = route_mail
    chat._load_registry.return_value = {"a": {}}
    w = start()
    client = _connect_po(w, po)
    request = client.request
    dropped = []
    def disconnect(method, sub, body, **kw):
        if body.get("release"):
            dropped.append(body)
            return 0, {}
        return request(method, sub, body, **kw)
    client.request = disconnect
    try:
        w._on_message(send("job"))
        chat.handle_post_send.return_value = 409, {}
        w._flush_chat("a")
        assert dropped
        saved = w.db.one("SELECT token,bindings FROM handoff_releases")
        assert saved["token"] == dropped[0]["token"] and json.loads(saved["bindings"]) == dropped[0]["bindings"]
        assert not w.db.q("SELECT * FROM deliveries")
        chat._load_registry.return_value = {}
        w._invalidate_registry()
        po._sessions_upsert("peer", {"batch": [{"session_id": "a", "status": "done"}]})
        w._flush_all()
        assert po._conn().execute("SELECT handoff FROM messages").fetchone()[0]
        w.db.close()
        w = start()
        client.request = request
        w.client.handoff = client.handoff
        w._on_catchup(po._catchup("peer", {})[1])
        w._repair_letters()
        w._flush_all()
        w._on_catchup(po._catchup("peer", {})[1])
        assert tuple(po._conn().execute("SELECT to_addr,handoff FROM messages").fetchone()) == ("host:peer", None)
        assert not w.db.q("SELECT * FROM handoff_releases")
        chat.handle_post_send.return_value = 200, {}
        row = w.db.one("SELECT * FROM spawns WHERE letter_id='job'")
        w.client.result.return_value = po._spawn_claim("peer", w._claim_body(row))
        w._advance_spawns()
        w._advance_spawns()
        assert chat.handle_post_send.call_count == 2
    finally:
        client.close()


@pytest.mark.parametrize("outcome", ["opened", "not_opened", "late", "refused"])
def test_resolve_reserved_opening(route_mail, monkeypatch, outcome):
    import svc_agents
    po, chat, start, send = route_mail
    w = start()
    w._on_message(send("job"))
    row = w.db.one("SELECT * FROM spawns")
    grant = po._spawn_claim("peer", w._claim_body(row))
    cid = grant[1]["claim_id"]
    addr = "peer/" + row["session_id"]
    w.client.result.return_value = grant
    if outcome == "refused":
        chat.handle_post_send.return_value = (409, {"message": "never started"})
    else:
        chat.handle_post_send.side_effect = TimeoutError("unknown start")
    if outcome == "refused":
        w.client.enqueue.side_effect = ConnectionError("outbox unavailable")
        with pytest.raises(ConnectionError):
            w._step_spawn("job")
    else:
        w._step_spawn("job")
    future = po.clock() + 31 * 86400
    po.clock = lambda: future
    po._catchup("peer", {})
    assert tuple(po._conn().execute("SELECT state,opening,active FROM thread_sessions").fetchone()) == ("pending", 1, 1)
    later = send("later")
    attempt = dict(thread=row["thread"], letter_id=later["id"], spawn_kind="worker")
    assert po._spawn_claim("peer", attempt)[1]["reason"] == "active_exists"
    w.db.close()
    w = start()
    client = _connect_po(w, po)
    try:
        if outcome in ("opened", "not_opened"):
            monkeypatch.setattr(store, "confirm_operator", lambda review: cid in review and addr in review)
            data = dict(thread=row["thread"], claim_id=cid, session_address=addr, outcome=outcome,
                        by="dashboard-human", confirmed_action="resolve-opening")
            rt = mock.Mock(client=client)
            with monkeypatch.context() as mp:
                mp.setenv("SANTA_MAIL_REQUIRE_GUI_APPROVAL", "1")
                assert svc_agents._post(rt, "threads/resolve-opening", data, {})[0] == 403
            headers = {"X-Santa-Human-Confirmation": "resolve-opening"}
            assert svc_agents._post(rt, "threads/resolve-opening", dict(data, session_address="peer/other"), headers)[0] != 200
            assert svc_agents._post(rt, "threads/resolve-opening", data, headers)[0] == 200
        else:
            w.client.enqueue = client.enqueue
            w.client.session_message = client.session_message
            if outcome == "late":
                chat._load_registry.return_value = {row["session_id"]: dict(claim_id="unrelated")}
                w._advance_spawns()
                assert not client.outbox_rows()
                chat._load_registry.return_value = {row["session_id"]: dict(claim_id=cid, origin="mail")}
            w._scan_registry()
            w._advance_spawns()
            client.flush_once()
        opened = outcome in ("opened", "late")
        assert tuple(po._conn().execute("SELECT state,opening,active FROM thread_sessions").fetchone()) == (
            ("opened", 0, 1) if opened else ("failed", 0, None))
        chat.handle_post_send.assert_called_once()
        if outcome == "refused":
            assert po._spawn_claim("peer", attempt)[1]["granted"]
        if outcome == "not_opened":
            monkeypatch.setattr(store, "confirm_operator", lambda _: True)
            close = dict(thread=row["thread"], by="dashboard-human")
            close.update(po._approve("peer", {"action": "close", "body": close})[1])
            assert po.dispatch("POST", "thread/close", "peer", close)[0] == 200
            preview = po.purge_threads(threads=[row["thread"]], min_age_hours=0, dry_run=True)
            assert preview["purged"], preview["skipped"]
    finally:
        client.close()


def _defer_group(w, po, messages):
    po.cfg["max_spawns_per_hour"] = 0
    w._on_catchup({"threads": [{"messages": messages}]})
    row = w.db.one("SELECT * FROM spawns")
    denial = po._spawn_claim("peer", w._claim_body(row))
    assert denial[1]["reason"] == "rate_limit"
    w.client.result.return_value = denial
    w._step_spawn(row["letter_id"])
    return dict(thread=row["thread"], by="dashboard-human", client_id="resume")


def test_read_continue_after_pruned_event(route_mail, monkeypatch):
    po, _, start, send = route_mail
    monkeypatch.setattr(store, "confirm_operator", lambda _: True)
    w = start()
    body = _defer_group(w, po, [send("one")])
    w.db.close()
    cursor = po._catchup("peer", {})[1]["cursor"]
    po._read("peer", {"ids": ["one"]})
    body.update(po._approve("peer", {"action": "continue", "body": body})[1])
    assert po.dispatch("POST", "thread/continue", "peer", body)[0] == 200
    post(po, "master", {"id": "later", "from": "master/root", "to": "peer/b", "project": "P",
                        "thread": "letter:other", "text": "later", "kind": "request"})
    future = po.clock() + 31 * 86400
    po.clock = lambda: future
    w = start()
    w.client.request.side_effect = lambda method, sub, data, **kw: po.dispatch(method, sub, "peer", data)
    page = w._catchup_walk()
    assert all(m["id"] != "one" for t in page["threads"] for m in t["messages"])
    w._on_catchup(page)
    poll = po._poll("peer", {"since": cursor})[1]
    assert not poll["events"]
    w._handle_inq("poll", poll)
    assert w.db.one("SELECT state FROM spawns")[0] == "claiming"


@pytest.mark.parametrize("change", ["replace", "redirect"])
def test_rebuild_deferred_review(route_mail, monkeypatch, change):
    po, _, start, send = route_mail
    reviews = []
    monkeypatch.setattr(store, "confirm_operator", lambda text: not reviews.append(json.loads(text)["effective"]))
    w = start()
    body = _defer_group(w, po, [send("one"), send("two", kind="progress")])
    old = dict(body, **po._approve("peer", {"action": "continue", "body": body})[1])
    if change == "replace":
        post(po, "master", {"id": "new", "from": "master/root", "to": "peer/a", "project": "P",
                            "thread": body["thread"], "text": "replacement", "kind": "progress"})
    else:
        po._sessions_upsert("peer", {"batch": [{"session_id": "a", "status": "done"}]})
    assert po.dispatch("POST", "thread/continue", "peer", old) == (409, {"error": "review_changed"})
    code, proof = po.dispatch("POST", "approval", "peer", {"action": "continue", "body": body})
    assert code == 200
    assert reviews[-1]["deferred"] == (["one"] if change == "replace" else [])
    if change == "replace":
        assert po.dispatch("POST", "thread/continue", "peer", dict(body, **proof))[0] == 200
        w._on_catchup(po._catchup("peer", {})[1])
        row = w.db.one("SELECT * FROM spawns")
        assert row["state"] == "claiming" and json.loads(row["letter_ids"]) == ["one"]
        assert po._spawn_claim("peer", w._claim_body(row))[1]["granted"]


def test_delayed_release_never_clears_later_attempt(route_mail):
    po, chat, start, send = route_mail
    chat._load_registry.return_value = {"a": {}}
    w = start()
    client = _connect_po(w, po)
    try:
        job = send("job")
        w._on_message(job)
        chat.handle_post_send.side_effect = [(409, {}), (200, {})]
        w._flush_chat("a")
        w._flush_chat("a")
        first, second = [call.kwargs["_bus"]["token"] for call in chat.handle_post_send.call_args_list]
        assert first != second
        assert client.handoff("a", {"job": w._binding(job)}, first, release=True)
        assert po._conn().execute("SELECT handoff FROM messages").fetchone()[0] == second
    finally:
        client.close()


def _post_msg(po, host, body):
    code, res = post(po, host, body)
    assert code in (200, 201), res
    return po._message_get(host, {"id": res["id"]})[1]["message"]


@pytest.mark.parametrize("order", ["reopen_first", "later_first", "advance_before_catchup", "singleton"])
def test_m7_mixed_reopen_group_migrates_and_reopen_never_reuses_ordinary_worker(route_mail, monkeypatch, order):
    po, chat, start, send = route_mail
    monkeypatch.setattr(store, "confirm_operator", lambda _: True)
    chat.handle_post_send.return_value = (200, {})
    # 1. Open and end an original worker on thread t, then set hourly rate limit to 1.
    orig = _post_msg(po, "master", {"id": "orig", "from": "master/root", "to": "host:peer", "project": "P",
                                    "thread": "letter:m7reopen", "text": "initial", "kind": "request"})
    c0 = po._spawn_claim("peer", {"thread": "letter:m7reopen", "letter_id": orig["id"], "spawn_kind": "worker",
                                 "session_address": "peer/w0"})[1]["claim_id"]
    po._claim_report("peer", c0, "opened", {"session_address": "peer/w0"})
    po._sessions_upsert("peer", {"batch": [{"session_id": "w0", "status": "done"}]})
    po._read("peer", {"ids": [orig["id"]]})
    po.cfg["max_spawns_per_hour"] = 1
    # 2. Approve Reopen and post another writer's `later` letter on the same thread.
    rb = {"thread": "letter:m7reopen", "by": "dashboard-human", "client_id": "r1"}
    rb.update(po._approve("peer", {"action": "reopen", "body": rb})[1])
    reopen_msg = po.dispatch("POST", "thread/reopen", "peer", rb)[1]["letter"]
    later_msg = None if order == "singleton" else _post_msg(po, "master", {
        "id": "later", "from": "master/other", "to": "host:peer", "project": "P",
        "thread": "letter:m7reopen", "text": "later work", "kind": "request"})
    # 3. Simulate M7 watcher ledger: M7 caught up BEFORE M8's `reopen` flag existed and grouped [reopen, later] unattempted.
    w = start()
    client = _connect_po(w, po)
    w.client.request = client.request
    try:
        m7_reopen = {k: v for k, v in reopen_msg.items() if k != "reopen"}
        m7_msgs = [m7_reopen] if order == "singleton" else (
            [m7_reopen, later_msg] if order in ("reopen_first", "advance_before_catchup") else [later_msg, m7_reopen])
        w._on_catchup({"threads": [{"messages": m7_msgs}]})
        assert len(w.db.q("SELECT * FROM spawns WHERE state='claiming'")) == 1
        if order == "advance_before_catchup":
            # Advance submits the stale M7 mixed group BEFORE catch-up delivers `reopen=True`.
            row = w.db.one("SELECT * FROM spawns WHERE state='claiming'")
            w.client.result.return_value = po._spawn_claim("peer", w._claim_body(row))
            w._step_spawn(row["letter_id"])
            assert len(w.db.q("SELECT * FROM spawns WHERE state='claiming'")) == 2
        else:
            # M8 catch-up delivers `reopen=True` at same revision -> splits unattempted mixed group cleanly.
            w._on_catchup(po._catchup("peer", {})[1])
            assert len(w.db.q("SELECT * FROM spawns WHERE state='claiming'")) == (1 if order == "singleton" else 2)
        # Process `later` first (if present) so it hits rate_limit, then Reopen opens ONCE!
        spawns = w.db.q("SELECT * FROM spawns WHERE state='claiming'")
        spawns.sort(key=lambda r: (0 if r["letter_id"] == "later" else 1))
        for row in spawns:
            w.client.result.return_value = po._spawn_claim("peer", w._claim_body(row))
            w._step_spawn(row["letter_id"])
        assert chat.handle_post_send.call_count == 1
        assert "Reopened by" in chat.handle_post_send.call_args.args[0]["prompt"]
        assert w.db.one("SELECT state FROM letters WHERE id=?", (reopen_msg["id"],))[0] == "injected"
        if order != "singleton":
            assert w.db.one("SELECT state, reason FROM letters WHERE id=?", ("later",))[:2] == ("deferred", "rate_limit")
    finally:
        client.close()


def test_reopen_never_reuses_intervening_ordinary_worker(route_mail, monkeypatch):
    po, chat, start, send = route_mail
    monkeypatch.setattr(store, "confirm_operator", lambda _: True)
    chat.handle_post_send.return_value = (200, {})
    po.cfg["max_spawns_per_thread"] = 2
    orig = _post_msg(po, "master", {"id": "o1", "from": "master/root", "to": "host:peer", "project": "P",
                                    "thread": "letter:reopen-iso", "text": "initial", "kind": "request"})
    c0 = po._spawn_claim("peer", {"thread": "letter:reopen-iso", "letter_id": orig["id"], "spawn_kind": "worker",
                                 "session_address": "peer/w0"})[1]["claim_id"]
    po._claim_report("peer", c0, "opened", {"session_address": "peer/w0"})
    po._sessions_upsert("peer", {"batch": [{"session_id": "w0", "status": "done"}]})
    po._read("peer", {"ids": [orig["id"]]})
    rb = {"thread": "letter:reopen-iso", "by": "dashboard-human", "client_id": "r2"}
    rb.update(po._approve("peer", {"action": "reopen", "body": rb})[1])
    reopen_msg = po.dispatch("POST", "thread/reopen", "peer", rb)[1]["letter"]
    later_msg = _post_msg(po, "master", {"id": "later2", "from": "master/other", "to": "host:peer", "project": "P",
                                         "thread": "letter:reopen-iso", "text": "later", "kind": "request"})
    w = start()
    client = _connect_po(w, po)
    w.client.request = client.request
    try:
        # Let `later2` open and report BEFORE routing Reopen.
        w._on_message(later_msg)
        row = w.db.one("SELECT * FROM spawns WHERE letter_id='later2'")
        w.client.result.return_value = po._spawn_claim("peer", w._claim_body(row))
        w._step_spawn("later2")
        later_sid = row["session_id"]
        po._claim_report("peer", w.db.one("SELECT claim_id FROM spawns WHERE letter_id='later2'")[0],
                         "opened", {"session_address": f"peer/{later_sid}"})
        chat._load_registry.return_value = {later_sid: {"session_id": later_sid, "origin": "mail", "spawn_kind": "worker"}}
        # PO handoff directly rejects assigning a reopen_scope letter into an existing worker.
        with pytest.raises(store.BusError) as exc:
            po._handoff("peer", {"session_address": f"peer/{later_sid}", "token": "t1",
                                "bindings": {reopen_msg["id"]: w._binding(reopen_msg)}})
        assert exc.value.code == 409 and exc.value.error == "reopen_requires_spawn"
        # Watcher routes Reopen to spawn (NOT into later_sid), sees active_exists and waits instead of reusing later_sid.
        w._on_message(reopen_msg)
        assert not w._pending(later_sid)
        rrow = w.db.one("SELECT * FROM spawns WHERE letter_id=?", (reopen_msg["id"],))
        assert rrow is not None and rrow["state"] == "claiming"
        w.client.result.return_value = po._spawn_claim("peer", w._claim_body(rrow))
        w._step_spawn(reopen_msg["id"])
        assert w.db.one("SELECT state, reason FROM spawns WHERE letter_id=?", (reopen_msg["id"],))[:2] == ("claiming", "active_exists")
        assert not w._pending(later_sid) and chat.handle_post_send.call_count == 1
        # Once later_sid ends, Reopen claims and opens a brand-new boss consuming reopen_scope cleanly.
        po._sessions_upsert("peer", {"batch": [{"session_id": later_sid, "status": "done"}]})
        chat._load_registry.return_value = {}
        rrow = w.db.one("SELECT * FROM spawns WHERE letter_id=?", (reopen_msg["id"],))
        w.client.result.return_value = po._spawn_claim("peer", w._claim_body(rrow))
        w._step_spawn(reopen_msg["id"])
        assert chat.handle_post_send.call_count == 2
        assert po._conn().execute("SELECT reopen_scope FROM messages WHERE id=?", (reopen_msg["id"],)).fetchone()[0] is None
    finally:
        client.close()


def test_delayed_opened_handoff_retries_without_blocking_and_unrelated_refuses(route_mail):
    po, chat, start, send = route_mail
    chat.handle_post_send.return_value = (200, {})
    w = start()
    client = _connect_po(w, po)
    w.client.request = client.request
    try:
        m1 = _post_msg(po, "master", {"id": "first", "from": "master/a", "to": "host:peer", "project": "P",
                                      "thread": "letter:delay-open", "text": "one", "kind": "request"})
        w._on_message(m1)
        row = w.db.one("SELECT * FROM spawns WHERE letter_id='first'")
        w.client.result.return_value = po._spawn_claim("peer", w._claim_body(row))
        w._step_spawn("first")
        sid = row["session_id"]
        claim_id = w.db.one("SELECT claim_id FROM spawns WHERE letter_id='first'")[0]
        # Expose registry entry, but keep `/opened` unreported at the PO (delayed).
        chat._load_registry.return_value = {sid: {"session_id": sid, "origin": "mail", "spawn_kind": "worker"}}
        m2 = _post_msg(po, "master", {"id": "two", "from": "master/b", "to": "host:peer", "project": "P",
                                      "thread": "letter:delay-open", "text": "two", "kind": "request"})
        w._on_message(m2)
        w._flush_chat(sid)
        assert chat.handle_post_send.call_count == 1
        # Must NOT be stranded terminally in inbox/worker_not_open: parked as retry/worker_not_open_pending!
        assert w.db.one("SELECT state, reason FROM letters WHERE id='two'")[:2] == ("retry", "worker_not_open_pending")
        # Unrelated worker control STILL terminally refuses with inbox/worker_not_open.
        other = _post_msg(po, "master", {"id": "unrel", "from": "master/c", "to": "peer/stranger", "project": "P",
                                         "thread": "letter:other-t", "text": "x", "kind": "request"})
        chat._load_registry.return_value["u"] = {"session_id": "u"}
        w._on_message(other)
        w._deliver("u", other, ["unrel"], None)
        w._flush_chat("u")
        assert w.db.one("SELECT state, reason FROM letters WHERE id='unrel'")[:2] == ("inbox", "worker_not_open")
        # Now deliver `/opened` at PO and run retry + flush: `two` injects cleanly into sid!
        assert po._claim_report("peer", claim_id, "opened", {"session_address": f"peer/{sid}"})[0] == 200
        w._retry_letters()
        w._flush_chat(sid)
        assert chat.handle_post_send.call_count == 2
        assert "two" in chat.handle_post_send.call_args.args[0]["prompt"]
    finally:
        client.close()


def test_double_rekey_o_to_n_to_k_handoff_and_reply(route_mail):
    po, chat, start, send = route_mail
    chat.handle_post_send.return_value = (200, {})
    o, n, k, u = (str(watcher_mod.uuid.uuid4()) for _ in range(4))
    w = start()
    client = _connect_po(w, po)
    try:
        # Real two-step rekey chain O -> N -> K.
        chat._load_registry.return_value = {o: dict(session_id=o)}
        w._registry()
        w._invalidate_registry()
        chat._load_registry.return_value = {n: dict(session_id=n, mail_sid=o, aliases=[o])}
        w._registry()
        w._invalidate_registry()
        chat._load_registry.return_value = {k: dict(session_id=k, mail_sid=o, aliases=[o, n])}
        w._registry()
        assert w._target(f"peer/{n}") == ("chat", k)
        for mid, dest in (("to-o", o), ("to-n", n), ("to-k", k)):
            msg = _post_msg(po, "master", {"id": mid, "from": "master/root", "to": f"peer/{dest}", "project": "P",
                                           "thread": f"letter:{mid}", "text": mid, "kind": "request"})
            w._on_message(msg)
        w._flush_chat(k)
        assert chat.handle_post_send.call_count == 1
        prompt = chat.handle_post_send.call_args.args[0]["prompt"]
        assert all(mid in prompt for mid in ("to-o", "to-n", "to-k"))
        assert f"--as {o}" in prompt
        # Unrelated address u is still rejected.
        bad = _post_msg(po, "master", {"id": "to-u", "from": "master/root", "to": f"peer/{u}", "project": "P",
                                       "thread": "letter:to-u", "text": "bad", "kind": "request"})
        w._on_message(bad)
        w._deliver(k, bad, ["to-u"], None)
        w._flush_chat(k)
        assert w.db.one("SELECT state, reason FROM letters WHERE id='to-u'")[:2] == ("inbox", "worker_not_open")
    finally:
        client.close()


@pytest.mark.parametrize("mode", ["drop_release_and_restart", "hook_wins_rename"])
def test_unclaimed_cli_release_journaled_across_drop_restart_and_hook_race(route_mail, mode):
    po, chat, start, send = route_mail
    chat.handle_post_send.return_value = (200, {})
    w = start()
    client = _connect_po(w, po)
    w.client.request = client.request
    po._sessions_upsert("peer", {"batch": [{"session_id": "cli1", "status": "idle"}]})
    try:
        w._cli_state = lambda sid, **kw: "idle" if sid == "cli1" else None
        msg = _post_msg(po, "master", {"id": "cli-job", "from": "master/root", "to": "peer/cli1", "project": "P",
                                       "thread": "letter:cli-rel", "text": "do work", "kind": "request"})
        w._on_message(msg)
        w._flush_cli("cli1")
        slot = w.deliver_dir / "cli1.json"
        assert slot.exists()
        old_tok = po._conn().execute("SELECT handoff FROM messages WHERE id='cli-job'").fetchone()[0]
        assert old_tok is not None
        if mode == "hook_wins_rename":
            # Hook wins the rename race BEFORE watcher tries to reclaim!
            taken = w.deliver_dir / "cli1.99_abc12345.taken"
            slot.rename(taken)
            w._cli_state = lambda sid, **kw: None
            w._drop_items("cli1", "gone")
            assert not w.db.q("SELECT * FROM handoff_releases")
            assert po._conn().execute("SELECT handoff FROM messages WHERE id='cli-job'").fetchone()[0] == old_tok
            assert not w.db.q("SELECT * FROM spawns")
            return
        # Owner ends without hook taking slot; drop the remote release request!
        w._cli_state = lambda sid, **kw: None
        real_handoff = w.client.handoff
        w.client.handoff = mock.Mock(return_value=False)
        w._drop_items("cli1", "gone")
        assert len(w.db.q("SELECT * FROM handoff_releases")) == 1
        assert not w.db.q("SELECT * FROM spawns")
        # Restart watcher and restore transport: journal replays release -> clears PO handoff -> spawns ONCE!
        w.db.close()
        w = start()
        w.client.handoff = real_handoff
        w.client.request = client.request
        w._cli_state = lambda sid, **kw: None
        po._sessions_upsert("peer", {"batch": [{"session_id": "cli1", "status": "done"}]})
        w._repair_letters()
        assert not w.db.q("SELECT * FROM handoff_releases")
        assert po._conn().execute("SELECT handoff FROM messages WHERE id='cli-job'").fetchone()[0] is None
        # PO redirected stuck letter to host:peer on release; catch up and open worker once.
        w._on_catchup(po._catchup("peer", {})[1])
        w._retry_letters()
        row = w.db.one("SELECT * FROM spawns WHERE state='claiming'")
        assert row is not None
        w.client.result.return_value = po._spawn_claim("peer", w._claim_body(row))
        w._step_spawn(row["letter_id"])
        chat.handle_post_send.assert_called_once()
        # Delayed old release cannot clear a later publication's handoff token.
        msg2 = _post_msg(po, "master", {"id": "cli-job-2", "from": "master/root", "to": "peer/cli2", "project": "P",
                                        "thread": "letter:cli-rel2", "text": "second", "kind": "request"})
        w._cli_state = lambda sid, **kw: "idle" if sid == "cli2" else None
        w._on_message(msg2)
        w._flush_cli("cli2")
        new_tok = po._conn().execute("SELECT handoff FROM messages WHERE id='cli-job-2'").fetchone()[0]
        assert new_tok and new_tok != old_tok
        assert client.handoff("cli2", {"cli-job-2": w._binding(msg2)}, old_tok, release=True)
        assert po._conn().execute("SELECT handoff FROM messages WHERE id='cli-job-2'").fetchone()[0] == new_tok
    finally:
        client.close()


@pytest.mark.parametrize("case", ["read_two", "read_both", "poll_before_catchup", "unchanged_control", "ambiguous_control"])
def test_continue_reconciles_read_replaced_detached_sibling_after_prune(route_mail, monkeypatch, case):
    po, chat, start, send = route_mail
    monkeypatch.setattr(store, "confirm_operator", lambda _: True)
    chat.handle_post_send.return_value = (200, {})
    w = start()
    body = _defer_group(w, po, [send("one"), send("two", kind="progress")])
    if case == "ambiguous_control":
        with w.db.tx() as c:
            c.execute("UPDATE letters SET state='unconfirmed' WHERE id='two'")
    w.db.close()
    cursor = po._catchup("peer", {})[1]["cursor"]
    if case != "unchanged_control":
        post(po, "master", {"id": "rep", "from": "master/root", "to": "peer/a", "project": "P",
                            "thread": body["thread"], "text": "replacement content", "kind": "progress"})
        po._read("peer", {"ids": ["two"]})
        if case == "read_both":
            po._read("peer", {"ids": ["one"]})
        body.update(po._approve("peer", {"action": "continue", "body": body})[1])
        assert po.dispatch("POST", "thread/continue", "peer", body)[0] == 200
        post(po, "master", {"id": "other", "from": "master/root", "to": "peer/b", "project": "P",
                            "thread": "letter:other-f07", "text": "noise", "kind": "request"})
        if case != "poll_before_catchup":
            future = po.clock() + 31 * 86400
            po.clock = lambda: future
    w = start()
    client = _connect_po(w, po)
    w.client.request = client.request
    try:
        if case == "unchanged_control":
            # Forged smaller grant when `two` is STILL deferred & unchanged at PO: must refuse to detach!
            one_b = w._binding(po._message_get("peer", {"id": "one"})[1]["message"])
            w._apply_continue({"generation": 1, "groups": {"one": {"spawn_kind": "worker", "bindings": {"one": one_b}}}})
            assert w.db.one("SELECT state FROM spawns WHERE letter_id='one'")[0] == "deferred"
            assert len(json.loads(w.db.one("SELECT letter_ids FROM spawns WHERE letter_id='one'")[0])) == 2
            return
        if case == "poll_before_catchup":
            poll = po._poll("peer", {"since": cursor})[1]
            w._handle_inq("poll", poll)
        else:
            page = w._catchup_walk()
            w._on_catchup(page)
            poll = po._poll("peer", {"since": cursor})[1]
            assert not poll["events"]
            w._handle_inq("poll", poll)
        row = w.db.one("SELECT * FROM spawns WHERE letter_id='one'")
        if case == "ambiguous_control":
            assert row["state"] == "deferred" and json.loads(row["letter_ids"]) == ["one", "two"]
            return
        assert row["state"] == "claiming" and json.loads(row["letter_ids"]) == ["one"]
        w.client.result.return_value = po._spawn_claim("peer", w._claim_body(row))
        w._step_spawn("one")
        chat.handle_post_send.assert_called_once()
        assert "replacement content" not in chat.handle_post_send.call_args.args[0]["prompt"]
    finally:
        client.close()


@pytest.mark.parametrize("status", ["running", "queued", "idle"])
def test_inferred_runner_gone_wake_settlement_suppresses_wait_once(tmp_path, status):
    chat = mock.Mock(_old_to_new_session_id={}, _session_states={}, _bus_sinks=())
    chat._load_registry.return_value = {"owner": {}}
    w = _make_watcher(tmp_path, chat=chat)
    w.pipelines_dir = tmp_path / ".santaclaude" / "pipelines"
    w.pipelines_dir.mkdir(parents=True)
    f = w.pipelines_dir / "job.json"
    doc = dict(pipelineId="job", chat_sid="owner", status=status, runner_pid=99999999, tasks=[], terminalSeq=1)
    f.write_text(json.dumps(doc))
    old_mtime = time.time() - 150
    os.utime(f, (old_mtime, old_mtime))
    wake, marker = f.with_suffix(".wake"), f.with_suffix(".reported")
    try:
        _ready(w)
        w._scan_pipelines()
        assert wake.exists() and not marker.exists()
        chat.handle_post_send.return_value = (200, {})
        assert w._hand_over("owner", w._pending("owner"), False) == "sent"
        token = chat.handle_post_send.call_args.kwargs["_bus"]["token"]
        # Failed publication (OSError writing .reported) must NOT discard the matching .wake claim!
        w._events.append(dict(kind="ack", sid="owner", pid=1, acked=1, tokens=[token]))
        with mock.patch.object(watcher_mod, "_write_sidecar", side_effect=OSError("disk full")):
            w._drain_chat_events()
        assert wake.exists() and not marker.exists()
        # Registry failure surrender / restart settles the inferred runner-gone wake cleanly!
        chat._load_registry.side_effect = OSError("broken registry")
        w._scan_registry()
        assert marker.exists() and not wake.exists()
        chat._load_registry.side_effect = None
        # Real owner `wait job` must suppress duplicate RUNNER GONE output!
        result = subprocess.run(["node", str(ROOT / "mods/claude-mod/dist/index.js"), "wait", "job"],
                                env=_owner_env(tmp_path), capture_output=True, text=True, timeout=10)
        assert "RUNNER GONE" not in result.stdout
        # Live runner or changed generation must NOT write .reported for an old claim.
        marker.unlink()
        f.write_text(json.dumps({**doc, "runner_pid": os.getpid()}))
        os.utime(f, (old_mtime, old_mtime))
        assert not w._report_confirmed(f, json.loads(json.dumps(dict(
            owner_sid="owner", terminalGen=watcher_mod._terminal_gen(doc, "failed (runner gone)"),
            token=f"pipeline:job:{watcher_mod._h('owner', watcher_mod._terminal_gen(doc, 'failed (runner gone)'))}"))))
        assert not marker.exists()
        f.write_text(json.dumps({**doc, "terminalSeq": 2}))
        os.utime(f, (old_mtime, old_mtime))
        assert not w._report_confirmed(f, dict(
            owner_sid="owner", terminalGen=watcher_mod._terminal_gen(doc, "failed (runner gone)"),
            token=f"pipeline:job:{watcher_mod._h('owner', watcher_mod._terminal_gen(doc, 'failed (runner gone)'))}"))
        assert not marker.exists()
    finally:
        w.db.close()


def test_delivered_spool_without_file_is_ignored(route_mail):
    po, _, start, send = route_mail
    w = start()
    w._on_message(send("m1"))
    w._spool_line(json.dumps({"id": "bad-ack", "type": "delivered", "session_id": "a", "ids": ["letter:m1"]}).encode())
    assert not w.db.q("SELECT * FROM cli_batches")
    assert w.db.one("SELECT state FROM letters WHERE id='m1'")[0] != "delivered"
