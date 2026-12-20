"""Watcher core fixes (dashboard/agent_watcher.py) over the REAL watcher, REAL chat module, REAL HTTP, temp HOMEs.

Reuses test_agent_bus_live's two-host fixture: master is the post office (its real listener on a loopback port),
mac talks to it through its real Client, `claude` is the stub script. Covered here:
  - spawn models: exact, then base name (provider prefix and `[...]` suffix stripped), ccd/* only when configured,
    default order only from the LIVE catalogue, no live model -> no claim / no spawn (safe retry), the one API-error
    retry re-validates the catalogue
  - one exclusive flock(watcher.lock) per bus root: second watcher (same process or another process) is passive
  - durable delivery ledger keyed (letter id, revision): crash between send and mark never injects a duplicate;
    failed steer 409 releases its reservation, an unknown outcome keeps it (at most once)
  - CLI cache: revisions per item, reservation before publication, a claimed (`.taken`) revision is never
    republished, stale `.taken` recovery goes through the same ledger
  - peer events are ordinary status letters (wrapper, shared pending key, latest wins, rate per peer)
  - catch-up walks opaque `next_page` tokens (never offsets) and restarts an expired snapshot
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_agent_bus_live import (CATALOG, FAST, PROJECT, _events_db, agent_bus, agent_watcher,  # noqa: E402,F401
                                 http_json, pair, stub, thread_view, until)

DASH = Path(agent_watcher.__file__).resolve().parent


def test_watcher_requires_authoritative_registry_removal(pair):
    mac, _ = pair()
    mac.start(watcher=False)
    w = watcher(mac)
    path = mac.chat.STATE_DIR / 'chats.json'
    backup = path.with_suffix('.backup')
    sid, mail = str(uuid.uuid4()), str(uuid.uuid4())
    try:
        with mock.patch.object(w.client, 'enqueue') as enqueue:
            w._scan_registry()
            assert w._reg_known == set()
            mac.chat._save_registry({sid: dict(session_id=sid, mail_sid=mail, aliases=[mail])})
            w._scan_registry()
            other = str(uuid.uuid4())
            for corrupt in (None, '{broken', {sid: {'session_id': other}}, {'!': {}}, {sid: {'mail_sid': None}},
                            {sid: {'aliases': [mail]}}, {sid: {'aliases': [mail], 'mail_sid': other}},
                            {other: {'aliases': [mail]}},
                            {sid: {'mail_sid': mail}, other: {'mail_sid': mail}},
                            {sid: {'aliases': [mail]}, other: {'mail_sid': mail}}, {sid: {'aliases': ['!']}}):
                path.rename(backup)
                if corrupt is not None:
                    path.write_text(corrupt if isinstance(corrupt, str) else json.dumps({'sessions': corrupt}))
                w._scan_registry()
                assert w.status()['last_error_where'] == 'chat registry'
                assert w._reg_known == {mail} and w._target('peer/' + mail) == ('chat', sid)
                backup.replace(path)
                w._scan_registry()
                assert w._reg_known == {mail}
                enqueue.assert_not_called()
            mac.chat._save_registry({other: dict(session_id=other, mail_sid=mail, aliases=[sid], origin='mail')})
            w._scan_registry()
            assert w._reg_known == {mail} and w._target('peer/' + mail) == ('chat', other)
            enqueue.assert_not_called()
            mac.chat._save_registry({})
            w._scan_registry()
            w._scan_registry()
            enqueue.assert_called_once()
            route, event = enqueue.call_args.args
            assert route == 'events' and event['event'] == 'session_ended'
            assert event['session_address'] == 'peer/' + mail and w._reg_known == set()
            mac.chat._save_registry({sid: {'session_id': sid}})
            w._scan_registry()
            assert w._reg_known == {sid} and w._target('peer/' + sid) == ('chat', sid)
            enqueue.assert_called_once()
            # Multi-rekey chain O -> N -> K: previous alias N must stay bound to owner O until explicit retirement.
            o, n, k, x = (str(uuid.uuid4()) for _ in range(4))
            mac.chat._save_registry({o: dict(session_id=o)})
            w._scan_registry()
            enqueue.reset_mock()
            mac.chat._save_registry({n: dict(session_id=n, mail_sid=o, aliases=[o])})
            w._scan_registry()
            mac.chat._save_registry({k: dict(session_id=k, mail_sid=o, aliases=[o, n])})
            w._scan_registry()
            assert w._target('peer/' + n) == ('chat', k) and w._target('peer/' + o) == ('chat', k)
            for steal in (
                {x: dict(session_id=x, mail_sid=x, aliases=[n])},
                {k: dict(session_id=k, mail_sid=o, aliases=[o]), x: dict(session_id=x, mail_sid=x, aliases=[n])},
            ):
                path.rename(backup)
                path.write_text(json.dumps({'sessions': steal}))
                w._scan_registry()
                assert w.status()['last_error_where'] == 'chat registry'
                assert w._target('peer/' + n) == ('chat', k)
                with pytest.raises(OSError):
                    w._target('peer/' + x)
                backup.replace(path)
                w._scan_registry()
                assert w._reg_known == {o}
            enqueue.assert_not_called()
            mac.chat._save_registry({})
            w._scan_registry()
            enqueue.assert_called_once()
            assert enqueue.call_args.args[1]['session_address'] == 'peer/' + o
    finally:
        w.db.close()


class Crash(BaseException):
    """What a dying process looks like to the code under test: nothing after it runs, nothing is caught."""


def watcher(host, **kw):
    return agent_watcher.Watcher(host.rt.client, host.chat, host.rt.events_db, host.rt.pipelines_dir, **{**FAST, **kw})


@pytest.mark.parametrize("poll_error", [True, False], ids=["poll-recovers", "route-persists"])
def test_poll_recovery_clears_only_poll_error(pair, poll_error):
    mac, _master = pair()
    mac.start(watcher=False)
    w = watcher(mac)
    polls = 0
    before = time.time()
    if not poll_error:
        w._err("route x", RuntimeError("route failed"))

    def request(method, path, *args, **kwargs):
        nonlocal polls
        if path == "catchup":
            return 200, {"cursor": 0, "threads": []}
        assert method == "GET" and path == "poll"
        polls += 1
        if poll_error and polls == 1:
            raise ConnectionError("po_unreachable")
        if poll_error:
            assert w.status()["last_error"] == "poll: ConnectionError: po_unreachable"
        w._stop.set()  # finish this successful iteration, then exit the real loop
        return 200, {"cursor": 1}

    try:
        with mock.patch.object(w.client, "request", side_effect=request):
            w._run_poll()
        st = w.status()
        assert st["online"] is True and st["last_poll"] >= before
        assert polls == (2 if poll_error else 1)
        if poll_error:
            assert st["last_error"] is None
            assert st["last_error_at"] is None
            assert st["last_error_where"] is None
        else:
            assert st["last_error"] == "route x: RuntimeError: route failed"
            assert isinstance(st["last_error_at"], float)
            assert before <= st["last_error_at"] <= st["last_poll"]
            assert st["last_error_where"] == "route x"
    finally:
        w.stop()


def stub_cfg(host, **upd):
    p = host.home / "stub.json"
    cfg = json.loads(p.read_text())
    cfg.update(upd)
    p.write_text(json.dumps(cfg))


def deliveries(w, letter_id):
    return [dict(r) for r in w.db.q("SELECT * FROM deliveries WHERE letter_id=? ORDER BY revision", (letter_id,))]


def letter_msg(host, letter_id):
    code, body = host.rt.client.read_full("messages", {"id": letter_id})
    assert code == 200, body
    return {**body["message"], "to_host": host.name}


def inbox(host):
    code, body = host.rt.client.read_full("inbox", {"agent": f"host:{host.name}"})
    assert code == 200, body
    return body["messages"]


def peer_letter(host, peer):
    got = [m for m in inbox(host) if m["from"] == peer]
    assert len(got) == 1, got
    return {**got[0], "to_host": host.name}


def real_letter(sender, sid, text):
    """A real letter (a new request from `sender`'s human dashboard) to the mac chat `sid`: the kind of mail that
    wakes a session; waiting peer-event notes ride along with it."""
    code, res = sender.rt.client.write("messages", {"to": f"peer/{sid}", "kind": "request", "project": PROJECT,
                                                    "text": text})
    assert code == 200, res
    return res["id"]


def test_digest_handover_reserves_only_rendered_revisions(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    sid = mac.new_session()
    w = watcher(mac)
    kinds = ["request", "directive", "request", "directive", "failed", "done"]
    msgs = [{"id": f"mid{i}", "from": "master/boss", "to": f"peer/{sid}", "to_host": "peer",
             "kind": k, "thread": "letter:catchup", "created_at": i, "revision": i + 1, "text": f"body{i}"}
            for i, k in enumerate(kinds)]
    w._on_catchup({"threads": [{"messages": msgs[::-1]}]})
    with mock.patch.object(mac.chat, "handle_post_send", return_value=(200, {})) as send, mock.patch.object(w.client, "handoff", return_value=True):
        w._flush_chat(sid)
    prompt = send.call_args.args[0]["prompt"]
    shown = range(len(msgs))
    assert [prompt.index(f"body{i}") for i in shown] == sorted(prompt.index(f"body{i}") for i in shown)
    assert prompt.count("body4") == 1 and prompt.count("msg reply ") == 1
    assert {tuple(r) for r in w.db.q("SELECT letter_id, revision FROM deliveries")} == {(f"mid{i}", i + 1) for i in shown}
    assert json.loads(w.db.one("SELECT revs FROM injections")[0]) == {f"mid{i}": i + 1 for i in shown}
    with mock.patch.object(w.client, "read_full", return_value=(200, {"messages": msgs + msgs})):
        history = w._new_boss_context(msgs[1], "letter:catchup", msgs[:2])
    assert "body0" not in history and "body1" not in history and history.count("body5") == 1
    w.db.close()

def test_partial_purge_rebuild_and_cli_batch_preserve_only_shown_pairs(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    w = watcher(mac)
    base = {"thread": "letter:batch", "verified": True, "from": "master/dashboard-human", "from_role": "human",
            "from_host": "master", "sender_spawn_kind": None, "to": "peer/cli", "to_host": "peer"}
    msgs = [dict(base, id=f"id{i}", kind=k, text=f"body{i}", revision=i + 1)
            for i, k in enumerate(("request", "failed", "done", "answer", "directive"))]
    for m in msgs:
        w._record_letter(m, state="pending")
    w._add_item("cli", "digest:letter:batch", "digest", "legacy", [m["id"] for m in msgs[:4]], None)
    w._on_purged(base["thread"], only_ids={"id3"})
    w._deliver("cli", msgs[4], ["id4"], None)
    with mock.patch.object(w, "_cli_state", return_value="idle"), mock.patch.object(w.client, "handoff", return_value=True):
        w._flush_cli("cli")
    doc = json.loads((w.deliver_dir / "cli.json").read_text())
    items = doc["items"]
    assert [it["revs"] for it in items] == [{"id0": 1, "id1": 2, "id2": 3}, {"id4": 5}]
    text = "\n".join(it["text"] for it in items)
    assert "body1" in text and "body3" not in text
    assert text.count(w.authority_line) == doc["reply_footer"]["authenticated"].count("msg reply ") == 1
    assert "msg reply " not in text
    assert deliveries(w, "id1") and not deliveries(w, "id3")
    w.db.close()

def test_same_revision_redirect_routes_to_new_local_recipient_once(pair):
    mac, master = pair()
    mac.start(watcher=False)
    master.start(watcher=False)
    w = watcher(mac)
    try:
        old = mac.new_session()
        new = mac.new_session()
        mid = real_letter(master, old, "redirect this work")
        original = letter_msg(mac, mid)
        assert w._record_letter(original)
        moved = {**original, "to": f"peer/{new}", "refs": {"redirected_from": f"peer/{old}"}}
        assert w._record_letter(moved), "same revision must reroute when PO changes the recipient"
        row = w.db.q("SELECT * FROM letters WHERE id=?", (mid,))[0]
        assert row["to_addr"] == f"peer/{new}" and json.loads(row["data"])["to"] == f"peer/{new}"
        assert not w._record_letter(moved), "replaying the redirect must not route twice"
    finally:
        w.db.close()


@pytest.mark.parametrize("now", [0.0, 0.1, -1.0])
@pytest.mark.parametrize("cache", ["initial", "miss", "invalidated"])
def test_registry_cache_near_clock_origin_never_routes_live_chat_as_gone(pair, now, cache):
    mac, master = pair()
    mac.start(watcher=False)
    w = watcher(mac)
    try:
        with mock.patch.object(agent_watcher.time, "monotonic", return_value=now):
            if cache != "initial":
                assert w._registry() == {}  # prime a genuinely empty cache before the chat exists
        sid = mac.new_session()
        # Count only this thread's loads: the chat module's turn thread does its own end-of-turn registry
        # write (svc_chat) right after it sets busy=False, so its `_load_registry` can land inside this
        # window under load. That is not the watcher's cache re-loading and must not count.
        test_thread = threading.current_thread()
        loads: list[int] = []
        real_load = mac.chat._load_registry

        def counted_load():
            if threading.current_thread() is test_thread:
                loads.append(1)
            return real_load()

        with mock.patch.object(agent_watcher.time, "monotonic", return_value=now), \
                mock.patch.object(mac.chat, "_load_registry", counted_load):
            if cache == "invalidated":
                w._invalidate_registry()
            # Routing done to 'gone' would open a checker instead of delivering to this real chat.
            assert w._target(f"peer/{sid}") == ("chat", sid)
            assert len(loads) == 1
            assert w._target(f"peer/{sid}") == ("chat", sid)
            assert len(loads) == 1  # a valid cache still works even at timestamp zero
    finally:
        w.stop()


# ------------------------------------------------------------------------------------------ 5. spawn models
def test_models_exact_then_base_name_explicit_ccd_defaults_only_from_live_catalogue(pair):
    mac, master = pair()
    master.start(watcher=False)
    w = watcher(master)  # never started: only its model resolution is exercised

    def resolve(catalogue, *wanted):
        master.dash.models = list(catalogue)
        master.chat._reset_models_cache()
        w.spawn_models = tuple(wanted) if wanted else agent_watcher.DEFAULT_SPAWN_MODELS
        return w._spawn_models_now()

    cat = ["ccd/claude-fable-5-1", "cc/claude-opus-5", "cx/gpt-6-astra[1m]", "gw/gpt-6.1-terra[1m]",
           "mm/mimo-v2.6-pro"]
    # Explicit ccd configuration is allowed; cc/claude-* models run on Maki/Pi without Claude CLI deny-list.
    assert resolve(cat, "claude-opus-5", "ccd/claude-fable-5-1", "cc/claude-opus-5", "gpt-6-astra") == \
        ["cc/claude-opus-5", "ccd/claude-fable-5-1", "cx/gpt-6-astra[1m]"]
    assert resolve(cat, "claude-fable-5-1") == ["cx/gpt-6-astra[1m]", "mm/mimo-v2.6-pro"]
    assert resolve(["ccd/claude-fable-5-1[1m]"], "ccd/claude-fable-5-1") == ["ccd/claude-fable-5-1[1m]"]
    # exact beats base name; a base name with the suffix beats the suffix-less match
    assert resolve(["a/gpt-x", "gpt-x", "b/gpt-x[1m]"], "gpt-x") == ["gpt-x"]
    assert resolve(["a/gpt-x", "b/gpt-x[1m]"], "gpt-x[1m]") == ["b/gpt-x[1m]"]
    assert resolve(["a/gpt-x[1m]"], "gpt-x") == ["a/gpt-x[1m]"]
    # configured names the catalogue lacks: defaults (never gpt-6.1-terra) in default order from the live catalogue only
    assert resolve(["gw/gpt-6.1-terra[1m]", "mm/mimo-v2.6-pro", "cx/gpt-6-astra[1m]"], "no-such-model") == \
        ["cx/gpt-6-astra[1m]", "mm/mimo-v2.6-pro"]
    # nothing live: no model at all (the old code answered with the configured/default names verbatim)
    assert resolve(["ccd/claude-fable-5-1", "glm-5.3-flash"]) == []
    assert w._st["spawn_models_resolved"] is False
    assert resolve([], "gpt-6-astra[1m]") == []


def test_no_live_model_means_no_claim_no_spawn_and_it_spawns_once_the_catalogue_recovers(pair):
    mac, master = pair()
    master.dash.models = ["ccd/claude-fable-5-1", "glm-5.3-flash"]
    master.chat._reset_models_cache()
    master.start()
    mac.start()
    sent = mac.ok("POST", "messages", {"from_session_id": "boss-1", "to": "host:master", "kind": "request",
                                       "project": PROJECT, "subject": "no model", "text": "work"})
    until(lambda: master.rt.watcher.db.one("SELECT 1 FROM spawns"), what="local spawn row")
    time.sleep(1.5)  # several retries
    assert master.mail_sessions() == []
    assert thread_view(mac, sent["thread"])["spawns"] == []  # nothing claimed at the PO: no budget burnt
    row = master.rt.watcher.db.one("SELECT state, reason FROM spawns")
    assert (row["state"], row["reason"]) == ("claiming", "no_model")
    assert master.rt.watcher.status()["spawn_models_resolved"] is False
    master.dash.models = list(CATALOG)
    master.chat._reset_models_cache()
    w = until(lambda: master.mail_sessions("worker"), timeout=15, what="spawn after recovery")
    time.sleep(1.0)
    assert len(master.mail_sessions()) == 1 and master.registry()[w[0]]["model"] == "cx/gpt-6-astra[1m]"
    assert [s["state"] for s in thread_view(mac, sent["thread"])["spawns"]] == ["opened"]


def test_api_error_retry_revalidates_the_catalogue_instead_of_using_the_recorded_second_model(pair):
    mac, master = pair()
    stub_cfg(master, fail_models=["cx/gpt-6-astra[1m]"])
    real = master.chat.handle_post_send
    sends = []

    def send(body, **kw):
        res = real(body, **kw)
        sends.append(body.get("model"))
        if len(sends) == 1:  # the spawn went out with the full catalogue; then the gateway drops terra
            master.dash.models = [m for m in CATALOG if "terra" not in m]
            master.chat._reset_models_cache()
        return res

    with mock.patch.object(master.chat, "handle_post_send", send):
        master.start()
        mac.start()
        sent = mac.ok("POST", "messages", {"from_session_id": "boss-1", "to": "host:master", "kind": "request",
                                           "project": PROJECT, "subject": "revalidate", "text": "work"})
        w = until(lambda: master.mail_sessions("worker"), what="worker")[0]
        log = until(lambda: (lambda lg: lg if len([r for r in lg if r["ev"] == "input"]) >= 2 else None)(
            master.log(w)), what="retry")
    assert [r["model"] for r in log if r["ev"] == "input"] == ["cx/gpt-6-astra[1m]", "mm/mimo-v2.6-pro"]
    ev = until(lambda: [e for e in thread_view(mac, sent["thread"])["events"] if e["name"] == "model_fallback"],
               what="model_fallback")
    assert ev[0]["data"]["to_model"] == "mm/mimo-v2.6-pro"
    time.sleep(1.0)
    assert len([r for r in master.log(w) if r["ev"] == "input"]) == 2  # exactly one retry


# ------------------------------------------------------------------------------------------ 8. flock
def test_second_watcher_in_the_same_process_is_passive_until_the_writer_has_ended(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    w1, w2, w3 = watcher(mac), watcher(mac), watcher(mac)
    w1.start()
    until(lambda: w1.status().get("lock") == "held" and w1._st["last_poll"], what="w1 active")
    w2.start()
    time.sleep(1.5)
    st = w2.status()
    assert st["lock"] == "waiting" and st["last_poll"] is None
    assert all(s is not w2._events for s in mac.chat._bus_sinks) and any(s is w1._events for s in mac.chat._bus_sinks)
    # the lock lives under the bus root, as one file
    assert (mac.bus / "watcher.lock").is_file()
    # a writer that does not end in time keeps the lock: stop() gives up waiting, the next watcher stays passive
    gate = threading.Event()
    orig = w2._step
    w1.stop()
    until(lambda: w2.status().get("lock") == "held" and w2._st["last_poll"], what="w2 takes over")
    entered = threading.Event()

    def blocked():
        entered.set()
        gate.wait(30)
        orig()

    w2._step = blocked
    until(entered.is_set, what="worker inside a step")
    w3.start()
    w2.stop(timeout=0.5)  # the worker is mid-step: not released
    assert w2._threads[1].is_alive()
    time.sleep(1.5)
    assert w3.status()["lock"] == "waiting" and w3._st["last_poll"] is None
    gate.set()  # the writer ends, then (and only then) the lock goes
    until(lambda: w3.status().get("lock") == "held" and w3._st["last_poll"], what="w3 takes over")
    assert not w2._threads[1].is_alive()
    w3.stop()


WATCHER_PROC = '''
import sys, time
sys.path.insert(0, sys.argv[1])
import agent_bus, agent_watcher
home = sys.argv[2]
client = agent_bus.Client(agent_bus.load_client_config(home), agent_bus.bus_dir(home))
w = agent_watcher.Watcher(client, None, None, None, poll_timeout=1.0, tick=0.05)
w.start()
deadline = time.time() + 8
while time.time() < deadline and w.status().get("lock") != "held":
    time.sleep(0.1)
print(w.status().get("lock"), flush=True)
sys.stdin.read()
'''


def test_second_process_is_passive_and_takes_over_after_the_first_one_is_killed(pair, tmp_path):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    script = tmp_path / "scripts" / "watcher_proc.py"
    script.parent.mkdir()
    script.write_text(WATCHER_PROC)
    proc = subprocess.Popen([sys.executable, str(script), str(DASH), str(mac.home)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "held"  # the other process owns the lock
        w = watcher(mac)
        w.start()
        time.sleep(1.5)
        assert w.status()["lock"] == "waiting" and w._st["last_poll"] is None
        assert all(s is not w._events for s in mac.chat._bus_sinks)
        proc.kill()  # a crash: the kernel drops the flock
        proc.wait(10)
        until(lambda: w.status().get("lock") == "held" and w._st["last_poll"], timeout=10, what="takeover")
        w.stop()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(10)


# ------------------------------------------------------------------------------------------ 8. delivery ledger
def test_restart_repairs_only_orphan_steers_and_replays_held_receipt_intent(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    sid = mac.new_session('recipient')
    w = watcher(mac)
    letters = []
    with mock.patch.object(mac.chat, 'handle_post_steer', return_value=(200, {'steered': True})) as steer:
        for text in ('already consumed', 'unknown'):
            mid = real_letter(master, sid, text)
            w._on_message(letter_msg(mac, mid))
            assert w._hand_over(sid, w._pending(sid), steer=True) == 'sent'
            letters.append((mid, steer.call_args.kwargs['_bus']['token']))
    (good, t1), (lost, t2) = letters
    for kind in ('input', 'ack', 'assistant', 'exit'):
        w._on_chat_event(dict(kind=kind, sid=sid, pid=41, seq=2, token=t1, acked=2))
    w._drain_chat_receipts()
    w.stop()
    w = watcher(mac)  # no process/seq mapping after restart
    w._repair_steers({t2})  # same dashboard, still live: not an orphan
    assert w.db.one('SELECT state FROM letters WHERE id=?', (lost,))[0] == 'injected'
    w._repair_steers(set())
    with mock.patch.object(w.client, 'enqueue', side_effect=Crash()):
        with pytest.raises(Crash):
            w._drain_chat_receipts()
    w.stop()
    w = watcher(mac)
    try:
        w._repair_steers(set())
        w._drain_chat_receipts()
        for mid, expected in ((good, 'read'), (lost, 'held')):
            until(lambda: master.rt.client.read_full('receipts', {'id': mid})[1]['receipts'][0]['state'] == expected)
            w._on_message(letter_msg(mac, mid))
            assert deliveries(w, mid)[0]['state'] == 'sent'
        assert not w._pending(sid) and not w.db.q('SELECT * FROM chat_receipts')
        assert w.status()['unconfirmed_letters'] == 1
    finally:
        w.stop()


def test_crash_between_send_and_mark_never_injects_the_same_letter_again(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    s = mac.new_session("mac boss")
    w = master.new_session("master side")
    sent = mac.ok("POST", "messages", {"from_session_id": s, "to": f"master/{w}", "kind": "request",
                                       "project": PROJECT, "text": "crash me once"})
    real = master.chat.handle_post_send

    def send_then_die(body, **kw):
        real(body, **kw)  # the input really reached the session ...
        raise Crash()     # ... and the process dies before it can mark anything

    w1 = watcher(master)
    w1._on_message(letter_msg(master, sent["id"]))
    with mock.patch.object(master.chat, "handle_post_send", send_then_die):
        with pytest.raises(Crash):
            w1._flush_chat(w)
    w1.db.close()
    until(lambda: master.inputs(w) and not master.busy(w), what="the stub received the letter")
    assert sum("crash me once" in t for t in master.inputs(w)) == 1
    w2 = watcher(master)
    w2.start()
    master.extra = [w2]
    until(lambda: w2.status().get("lock") == "held" and w2._st["last_poll"], what="restarted watcher")
    time.sleep(3.0)  # the abandoned claim's lease runs out; the item comes back as pending
    assert sum("crash me once" in t for t in master.inputs(w)) == 1  # never twice
    rows = deliveries(w2, sent["id"])
    assert [(r["revision"], r["state"]) for r in rows] == [(1, "reserved")]
    assert w2.db.one("SELECT state FROM letters WHERE id=?", (sent["id"],))["state"] == "unconfirmed"
    assert w2.status()["unconfirmed_total"] == 1


def test_crash_replay_delivers_a_newer_revision_once_and_the_crashed_revision_never_again(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    s = mac.new_session("subscriber")
    peer = "master/peer-boss-1"
    master.rt.client.write("sessions/upsert", {"batch": [{"address": peer, "role": "boss", "origin": "chat",
                                                          "status": "idle", "name": "peer boss"}]})
    mac.ok("POST", "watch", {"address": peer, "as_session_id": s})
    assert master.rt.client.write("events", {"session_address": peer, "event": "turn_ended",
                                             "recap": "step one done"})[0] == 200
    first = peer_letter(mac, peer)
    assert first["kind"] == "turn_ended" and first["revision"] == 1
    real = mac.chat.handle_post_send

    def send_then_die(body, **kw):
        real(body, **kw)
        raise Crash()

    w1 = watcher(mac)
    w1._on_message(first)
    w1._flush_chat(s)
    assert len(mac.inputs(s)) == 1  # a peer note alone never wakes: it rides along with the next real letter
    w1._on_message(letter_msg(mac, real_letter(master, s, "wake one")))
    with mock.patch.object(mac.chat, "handle_post_send", send_then_die):
        with pytest.raises(Crash):
            w1._flush_chat(s)
    w1.db.close()
    until(lambda: any("step one done" in t for t in mac.inputs(s)) and not mac.busy(s), what="rev 1 injected")
    # the peer moves on while the watcher is down: the unread letter is coalesced into revision 2
    assert master.rt.client.write("events", {"session_address": peer, "event": "waiting_on_user",
                                             "recap": "needs an answer"})[0] == 200
    assert peer_letter(mac, peer)["revision"] == 2
    w2 = watcher(mac)
    w2.start()
    mac.extra = [w2]
    until(lambda: w2.db.one("SELECT 1 FROM items WHERE target=? AND kind='peer' AND state='pending'", (s,)),
          what="rev 2 waits")
    real_letter(master, s, "wake two")
    until(lambda: any("needs an answer" in t for t in mac.inputs(s)), timeout=20, what="rev 2 injected")
    mac.wait_idle(s)
    time.sleep(2.0)
    texts = mac.inputs(s)
    assert sum("step one done" in t for t in texts) == 1       # revision 1: only the pre-crash injection
    assert sum("needs an answer" in t for t in texts) == 1     # revision 2: exactly once
    assert all("[Agent mail peer event] master/peer-boss-1" in t for t in texts[1:])
    assert [(r["revision"], r["state"]) for r in deliveries(w2, first["id"])] == [(1, "reserved"), (2, "sent")]


def test_failed_steer_409_releases_the_reservation_and_the_letter_is_delivered_exactly_once(pair):
    mac, master = pair()
    master.start()
    mac.start()
    s = mac.new_session("hello")
    w = master.new_session("master")
    codes = []
    real = master.chat.handle_post_steer

    def steer(body, **kw):
        res = real(body, **kw)
        codes.append(res[0])
        return res

    with mock.patch.object(master.chat, "handle_post_steer", steer):
        # the human pressed Stop but the process is slow to die: busy, and a stopped turn takes no input (409).
        # (A turn that merely lingers after its result now queues the steer for a follow-up turn instead.)
        http_json("POST", f"{master.dash.url}/api/svc/chat/send",
                  {"session_id": w, "prompt": "finish @@orphan=8@@ @@sleep=10@@"})
        until(lambda: any("finish" in t for t in master.inputs(w)), what="turn running")
        assert http_json("POST", f"{master.dash.url}/api/svc/chat/stop", {"session_id": w})[1]["stopped"] is True
        until(lambda: master.chat._session_states[w].stopped_by_user and master.busy(w), what="stopped but busy")
        sent = mac.ok("POST", "messages", {"from_session_id": s, "to": f"master/{w}", "kind": "request",
                                           "project": PROJECT, "text": "late letter"})
        until(lambda: 409 in codes, what="refused steer")
        dw = master.rt.watcher
        # a 409 means no side effect: the reservation is released, nothing is left behind as `reserved`
        until(lambda: not [r for r in deliveries(dw, sent["id"]) if r["state"] == "reserved"], timeout=3,
              what="reservation released")
        assert sum("late letter" in t for t in master.inputs(w)) == 0
        until(lambda: sum("late letter" in t for t in master.inputs(w)) == 1, what="delivered at the turn end")
    time.sleep(1.0)
    assert sum("late letter" in t for t in master.inputs(w)) == 1
    assert [(r["revision"], r["state"]) for r in deliveries(dw, sent["id"])] == [(1, "sent")]


def test_steer_with_an_unknown_outcome_keeps_the_reservation_at_most_once(pair):
    mac, master = pair()
    master.start()
    mac.start()
    s = mac.new_session("hello")
    w = master.new_session("master")
    real = master.chat.handle_post_steer
    raised = []

    def steer_then_raise(body, **kw):
        res = real(body, **kw)  # the input is in the process' queue ...
        raised.append(res[0])
        raise RuntimeError("connection reset after the write")  # ... but the caller cannot know

    with mock.patch.object(master.chat, "handle_post_steer", steer_then_raise):
        http_json("POST", f"{master.dash.url}/api/svc/chat/send", {"session_id": w, "prompt": "long @@sleep=2@@"})
        until(lambda: master.busy(w) and any("long" in t for t in master.inputs(w)), what="long turn")
        sent = mac.ok("POST", "messages", {"from_session_id": s, "to": f"master/{w}", "kind": "request",
                                           "project": PROJECT, "text": "maybe delivered"})
        until(lambda: raised, what="steer attempted")
    master.wait_idle(w)
    time.sleep(2.0)
    assert raised == [200]
    assert sum("maybe delivered" in t for t in master.inputs(w)) == 1  # not retried
    dw = master.rt.watcher
    # the revision is final in the ledger (reserved before the hand-over; the stream's ack of that very input
    # upgrades it to sent): no second attempt was made even though the caller saw an exception
    assert [(r["revision"], r["state"]) for r in deliveries(dw, sent["id"])] == [(1, "sent")]
    live = dw.db.q("SELECT * FROM items WHERE state IN ('pending','claimed')")
    # nothing for the request itself remains; only a quiet peer note (never wakes on its own) may stay pending
    assert [i for i in live if sent["id"] in (i["letter_ids"] or "")] == []
    assert all(i["kind"] == "peer" for i in live)


def test_spawn_reserves_revision_before_process_handover_and_does_not_retry_unknown_outcome(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    sent = mac.ok("POST", "messages", {"to": "host:master", "kind": "request", "project": PROJECT,
                                       "text": "spawn reservation"})
    w = watcher(master)
    msg = letter_msg(master, sent["id"])
    w._on_message(msg)
    w._advance_spawns()
    row = w.db.one("SELECT * FROM spawns WHERE letter_id=?", (sent["id"],))
    code, claim = until(lambda: master.rt.client.result(row["claim_rid"]), what="spawn claim")
    assert code == 200 and claim["granted"]
    w._spawn_update(sent["id"], state="granted", claim_id=claim["claim_id"], hop=claim["hop"])
    row = w.db.one("SELECT * FROM spawns WHERE letter_id=?", (sent["id"],))
    calls = []

    def die_during_send(body, **kw):
        calls.append(body)
        assert [(r["revision"], r["state"]) for r in deliveries(w, sent["id"])] == [(1, "reserved")]
        raise Crash()

    with mock.patch.object(master.chat, "handle_post_send", die_during_send):
        with pytest.raises(Crash):
            w._open_session(row, msg, [sent["id"]], None)
        ok, reason = w._open_session(row, msg, [sent["id"]], None)
    assert not ok and reason == "handover_outcome_unknown" and len(calls) == 1
    assert w.db.one("SELECT state FROM letters WHERE id=?", (sent["id"],))["state"] == "unconfirmed"
    w.db.close()


# ------------------------------------------------------------------------------------------ 8. CLI cache
@pytest.mark.parametrize("failure", ["builder", "pipe", "success"])
def test_real_hook_publication_controls_cli_settlement(pair, failure):
    mac, master = pair()
    cli = str(uuid.uuid4())
    _events_db(mac.home, cli, age=300)
    master.start(watcher=False)
    mac.start(watcher=False)
    sent = master.ok("POST", "messages", {"to": f"peer/{cli}", "kind": "request", "project": PROJECT,
                                          "text": "real publication test"})
    w = watcher(mac)
    w._on_message(letter_msg(mac, sent["id"]))
    w._flush_cli(cli)
    slot = w.deliver_dir / f"{cli}.json"
    assert slot.is_file()
    script = r"""
const runtime = require('./harness/harnessRuntime');
const mail = require('./hooks/agentMailHook');
const [sid, failure] = process.argv.slice(1);
runtime.firstTurnHook('codex', sid, async (first, text) => {
  if (!text) throw Error('no mail');
  if (failure) {
    process.stderr.write('claimed\n');
    await new Promise(resolve => process.stdin.once('data', resolve));
    if (failure === 'builder') throw Error('construction failed');
  }
  return {first, text};
}, true, {mail}).catch(err => { console.error(err); process.exit(2); });
"""
    opts = dict(cwd=DASH.parent / "mods/claude-mod/dist", env={"HOME": str(mac.home), "PATH": os.environ["PATH"]})
    cmd = ["node", "-e", script, cli]
    with subprocess.Popen(cmd + [failure], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, **opts) as child:
        claimed = child.stderr.readline()
        if claimed != b"claimed\n":
            child.stdin.close()
            pytest.fail(f"Unexpected hook output: {claimed!r}")
        w.taken_stale = 0
        w._cli_housekeeping()
        w._last.pop("taken", None)
        w._cli_housekeeping()
        assert list(w.deliver_dir.glob("*.taken"))
        w._ingest_spool()
        w._flush_cli(cli)
        assert deliveries(w, sent["id"])[0]["state"] == "claimed"
        assert not w.db.q("SELECT * FROM cli_batches")
        if failure == "success":
            child.stdin.write(b"resume")
            child.stdin.close()
            assert child.wait(timeout=5) == 0 and w.spool.exists()
            w._last.pop("taken", None)
            w._cli_housekeeping()
            w._ingest_spool()
            assert w.db.one("SELECT state FROM letters WHERE id=?", (sent["id"],))[0] == "delivered"
            assert len(w.db.q("SELECT * FROM cli_batches")) == 1
            w.db.close()
            return
        child.stdout.close()
        child.stdin.write(b"resume")
        child.stdin.flush()
        assert child.wait(timeout=5) == (2 if failure == "builder" else 1)
        assert (b"construction failed" if failure == "builder" else b"EPIPE") in child.stderr.read()
    w._ingest_spool()
    assert not w.db.q("SELECT * FROM cli_batches")
    if failure == "builder":
        assert slot.is_file() and deliveries(w, sent["id"])[0]["state"] == "published"
        assert b"real publication test" in subprocess.check_output(cmd, timeout=5, **opts)
        w._ingest_spool()
        assert deliveries(w, sent["id"])[0]["state"] == "sent"
        assert w.db.one("SELECT state FROM letters WHERE id=?", (sent["id"],))[0] == "delivered"
        assert not list(w.deliver_dir.glob("*.taken"))
    else:
        assert not slot.exists() and list(w.deliver_dir.glob("*.taken"))
        assert deliveries(w, sent["id"])[0]["state"] == "claimed"
        assert w.db.one("SELECT state FROM letters WHERE id=?", (sent["id"],))[0] == "unconfirmed"
    w.db.close()


def test_cli_cache_carries_revisions_reserved_before_publication_and_a_stale_claim_is_never_republished(pair):
    mac, master = pair()
    cli = str(uuid.uuid4())
    _events_db(mac.home, cli, age=300)  # live CLI session, idle
    master.start(watcher=False)
    mac.start()
    sent = master.ok("POST", "messages", {"to": f"peer/{cli}", "kind": "request", "project": PROJECT,
                                          "text": "for the cli session"})
    deliver = mac.bus / "deliver" / f"{cli}.json"
    doc = until(lambda: json.loads(deliver.read_text()) if deliver.exists() else None, what="delivery file")
    item = [i for i in doc["items"] if i["kind"] == "letter"][0]
    assert item["letter_ids"] == [sent["id"]] and item["revs"] == {sent["id"]: 1}
    dw = mac.rt.watcher
    assert [(r["revision"], r["state"], r["target"]) for r in deliveries(dw, sent["id"])] == \
        [(1, "published", cli)]
    # the hook claims the file by rename, then dies before it acknowledges anything in the spool
    taken = deliver.parent / f"{cli}.{uuid.uuid4().hex[:8]}.taken"
    os.rename(deliver, taken)
    until(lambda: deliveries(dw, sent["id"])[0]["state"] == "claimed", what="claim noticed")
    time.sleep(FAST["taken_stale"] + 2.5)  # stale recovery runs
    assert not deliver.exists()            # the claimed revision is never published again
    assert [r["state"] for r in deliveries(dw, sent["id"])] == ["claimed"]
    assert dw.db.one("SELECT hold FROM items WHERE target=?", (cli,))["hold"] == 1
    assert dw.status()["pending_items"] == 0


def test_cli_hook_claim_between_taken_scan_and_cache_read_is_not_republished(pair):
    mac, master = pair()
    cli = str(uuid.uuid4())
    _events_db(mac.home, cli, age=300)
    master.start(watcher=False)
    mac.start(watcher=False)
    sent = master.ok("POST", "messages", {"to": f"peer/{cli}", "kind": "request", "project": PROJECT,
                                          "text": "claim race"})
    w = watcher(mac)
    w._on_message(letter_msg(mac, sent["id"]))
    w._flush_cli(cli)
    deliver = mac.bus / "deliver" / f"{cli}.json"
    taken = deliver.with_name(f"{cli}.racing.taken")
    read_text = Path.read_text

    def hook_claim_before_read(path, *args, **kwargs):
        if path == deliver and deliver.exists():
            os.rename(deliver, taken)  # actual hook claim primitive, between the watcher's two file reads
        return read_text(path, *args, **kwargs)

    with mock.patch.object(Path, "read_text", hook_claim_before_read):
        w._flush_cli(cli)
    assert taken.exists() and not deliver.exists()
    assert [r["state"] for r in deliveries(w, sent["id"])] == ["claimed"]
    w.db.close()


def test_cli_crash_between_reservation_and_publication_loses_nothing_a_claimed_revision_is_final(pair):
    mac, master = pair()
    cli = str(uuid.uuid4())
    _events_db(mac.home, cli, age=300)
    master.start(watcher=False)
    mac.start(watcher=False)
    sent = master.ok("POST", "messages", {"to": f"peer/{cli}", "kind": "request", "project": PROJECT,
                                          "text": "for the cli session"})
    deliver = mac.bus / "deliver" / f"{cli}.json"
    w1 = watcher(mac)
    w1._on_message(letter_msg(mac, sent["id"]))
    with mock.patch("os.link", side_effect=Crash()):
        with pytest.raises(Crash):
            w1._flush_cli(cli)
    assert not deliver.exists()
    assert [r["state"] for r in deliveries(w1, sent["id"])] == ["published"]  # reserved first
    w1.db.close()
    w2 = watcher(mac)  # restart: the reservation was never claimed by a hook, so the letter is published now
    w2._flush_cli(cli)
    assert deliver.exists() and json.loads(deliver.read_text())["items"][0]["revs"] == {sent["id"]: 1}
    taken = deliver.parent / f"{cli}.{uuid.uuid4().hex[:8]}.taken"
    os.rename(deliver, taken)  # a hook claims it ...
    w2._flush_cli(cli)
    assert [r["state"] for r in deliveries(w2, sent["id"])] == ["claimed"]
    w2.taken_stale = 0.0       # ... and dies without acknowledging: stale recovery
    w2._cli_housekeeping()
    w2._last.pop("taken", None)
    time.sleep(0.05)
    w2._cli_housekeeping()
    w2._flush_cli(cli)
    assert not deliver.exists() and not taken.exists()
    w2.db.close()
    w3 = watcher(mac)  # another restart: same ledger, still nothing published
    w3._flush_cli(cli)
    assert not deliver.exists()
    # a NEWER revision of the same letter is a different ledger key and can still be published
    assert deliveries(w3, sent["id"])[0]["revision"] == 1
    w3.db.close()


# ------------------------------------------------------------------------------------------ 2/3. peer events
def test_peer_event_letters_use_the_status_wrapper_share_one_pending_key_latest_wins_and_rate_per_peer(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    s = mac.new_session("subscriber")
    pa, pb = "master/peer-a", "master/peer-b"
    master.rt.client.write("sessions/upsert", {"batch": [
        {"address": a, "role": "boss", "origin": "chat", "status": "idle", "name": a.split("/")[1]} for a in (pa, pb)]})
    for a in (pa, pb):
        mac.ok("POST", "watch", {"address": a, "as_session_id": s})

    def event(peer, kind, recap=None):
        code, _ = master.rt.client.write("events", {"session_address": peer, "event": kind,
                                                    **({"recap": recap} if recap else {})})
        assert code == 200

    w = watcher(mac, peer_note_interval=60.0)
    # the poll no longer carries peer events: a stray event record makes no note
    w._on_event({"event": "turn_ended", "session_address": pa, "subscribers": [f"peer/{s}"], "id": "x",
                 "created_at": time.time(), "recap": "should not matter"})
    assert w.db.q("SELECT * FROM items") == []
    event(pa, "turn_ended", "first")
    event(pa, "waiting_on_user", "second")
    w._on_message(peer_letter(mac, pa))
    items = w.db.q("SELECT * FROM items WHERE target=?", (s,))
    assert len(items) == 1 and items[0]["kind"] == "peer" and items[0]["peer"] == pa
    assert items[0]["key"].startswith("peer:") and json.loads(items[0]["revs"]) == {items[0]["letter_ids"][2:-2]: 2}
    assert "[Agent mail peer event] master/peer-a (peer-a) waiting_on_user: second" in items[0]["text"]
    # the current revision always wins (same pending key): turn_started is now the delivered state
    event(pa, "turn_started")
    w._on_message(peer_letter(mac, pa))
    again = w.db.q("SELECT * FROM items WHERE target=?", (s,))
    assert len(again) == 1 and again[0]["key"] == items[0]["key"] and "turn_started" in again[0]["text"]
    event(pa, "turn_ended", "third")
    w._on_message(peer_letter(mac, pa))
    again = w.db.q("SELECT * FROM items WHERE target=?", (s,))
    assert len(again) == 1 and again[0]["text"].endswith("turn_ended: third") and again[0]["n"] == items[0]["n"]
    # a peer note alone never wakes the session (no ping-pong between two chats)
    before = len(mac.inputs(s))
    w._flush_chat(s)
    time.sleep(0.5)
    assert len(mac.inputs(s)) == before
    # it rides along with the next real wake, in ONE input
    w._on_message(letter_msg(mac, real_letter(master, s, "real wake one")))
    w._flush_chat(s)
    until(lambda: len(mac.inputs(s)) == before + 1, what="note delivered with the real letter")
    mac.wait_idle(s)
    assert mac.inputs(s)[-1].startswith("[Agent mail peer event] master/peer-a") and \
        "real wake one" in mac.inputs(s)[-1]
    # a second status from the same peer inside the interval is held even when a real letter wakes (rate per peer)
    event(pa, "stopped", "died")                      # same unread letter -> revision 4, a new peer item
    w._on_message(peer_letter(mac, pa))
    event(pb, "turn_ended", "other peer")             # another peer is not held by it
    w._on_message(peer_letter(mac, pb))
    w._on_message(letter_msg(mac, real_letter(master, s, "real wake two")))
    w._flush_chat(s)
    until(lambda: len(mac.inputs(s)) == before + 2, what="second real wake")
    mac.wait_idle(s)
    last = mac.inputs(s)[-1]
    assert "real wake two" in last and "turn_ended: other peer" in last and "stopped: died" not in last
    w.peer_note_interval = 0.0
    w._flush_chat(s)
    time.sleep(0.5)
    assert len(mac.inputs(s)) == before + 2           # released from the rate, still waits for a real wake
    w._on_message(letter_msg(mac, real_letter(master, s, "real wake three")))
    w._flush_chat(s)
    until(lambda: any("stopped: died" in t and "real wake three" in t for t in mac.inputs(s)), what="held note")


# ------------------------------------------------------------------------------------------ catch-up pages
def test_catchup_walks_opaque_page_tokens_never_offsets_and_restarts_an_expired_snapshot(pair):
    mac, master = pair()
    master.start()
    mac.start(watcher=False)
    s = mac.new_session("mac boss")
    threads = [master.ok("POST", "messages", {"to": f"peer/{s}", "kind": "request", "project": PROJECT,
                                              "text": f"paged request {i}"})["thread"] for i in range(5)]
    before = len(mac.inputs(s))
    calls: list[dict] = []
    real = mac.rt.client.request
    expired = []

    def request(method, sub, data=None, timeout=None):
        if sub == "catchup":
            calls.append(dict(data or {}))
            if (data or {}).get("page") and not expired:  # the snapshot expired while the host walked it
                expired.append(1)
                return 410, {"error": "page_expired"}
        return real(method, sub, data, timeout=timeout)

    with mock.patch.object(mac.rt.client, "request", request):
        w = watcher(mac, catchup_page=2)
        w.start()
        mac.extra = [w]
        until(lambda: len(mac.inputs(s)) > before, what="catch-up delivered")
        time.sleep(1.5)
    assert all("offset" not in c for c in calls), calls
    assert calls[0] == {"limit": 2}
    assert [("page" in c) for c in calls] == [False, True, False, True, True]  # 410 -> a fresh snapshot
    new = mac.inputs(s)[before:]
    assert len(new) == 1 and all(f"paged request {i}" in new[0] for i in range(5))  # one wake, nothing twice
    heads = [new[0].index(f"thread {t}, kind request") for t in threads]
    assert heads == sorted(heads)
