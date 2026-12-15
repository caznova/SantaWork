"""Post office store (dashboard/agent_bus_store.py): real SQLite files, real threads, only the clock is faked."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

MOD_PATH = Path(__file__).resolve().parents[1] / "dashboard" / "agent_bus_store.py"
spec = importlib.util.spec_from_file_location("agent_bus_store_under_test", MOD_PATH)
abs_ = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = abs_
spec.loader.exec_module(abs_)

KEYS = {"peer": "peer-secret-key-0123456789", "master": "master-secret-key-0123456789"}
T0 = 1_800_000_000.0


class Clock:
    def __init__(self, t: float = T0) -> None:
        self.t = t
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.t

    def advance(self, s: float) -> None:
        with self._lock:
            self.t += s


def write_keys(path: Path, keys: dict[str, str] = KEYS) -> None:
    path.write_text(json.dumps({"mail_keys": {h: "a" * 64 for h in keys}, "hosts": {h: hashlib.sha256(k.encode()).hexdigest() for h, k in keys.items()}}))
    path.chmod(0o600)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(abs_, "confirm_operator", lambda review: True)
    keys = tmp_path / "po-keys.json"
    write_keys(keys)
    clock = Clock()
    made = []

    def make(config=None, **kw):
        po = abs_.PostOffice(tmp_path / "po.db", keys_path=keys, config=config, clock=clock, **kw)
        made.append(po)
        return po

    make.clock, make.tmp, make.keys = clock, tmp_path, keys
    yield make
    for po in made:
        po.close()


@pytest.fixture
def po(env):
    return env()


def call(po, method, sub, host, data=None):
    if sub in ("thread/reopen", "thread/continue", "thread/close"):
        data = {"by": "dashboard-human", **data}
        data.update(po._approve(host, {"action": sub.split("/")[1], "body": data})[1])
    if method == "POST" and sub.startswith("spawn-claim"):
        data = dict(data or {}, mail_proof=abs_.route_proof("a" * 64, host, sub, data or {}))
    if method == "POST" and sub == "messages" and data and "human_proof" not in data:
        data = dict(data, session_proof=abs_.session_proof("a" * 64, data))
    return po.dispatch(method, sub, host, data or {})


def ok(res):
    code, body = res
    assert code == 200, body
    return body


_n = [0]


def letter(po, host, *, to, kind="request", text="do the thing", thread=None, frm=None, project="SantaClaude",
           subject="work", lid=None, **extra):
    _n[0] += 1
    d = {"id": lid or f"c{_n[0]}-{time.monotonic_ns()}", "to": to, "kind": kind, "text": text,
         "subject": subject, **extra}
    if thread:
        d["thread"] = thread
    else:
        d["project"] = project
    if frm:
        d["from"] = frm
    if not frm and not d.get("from_session_id"):
        d.update({"from": f"{host}/dashboard-human", "by": "dashboard-human"})
        code, result = po.dispatch("POST", "approval", host, {"action": "messages", "body": d})
        if code != 200:
            return code, result
        d.update(result)
    return call(po, "POST", "messages", host, d)


def upsert(po, host, *entries):
    return ok(call(po, "POST", "sessions/upsert", host, {"batch": list(entries)}))


def claim(po, host, thread, letter_id, kind="worker"):
    msg = po._resolve_msg(po._conn(), letter_id)
    route = {"route_version": msg["route_version"], "recipient": msg["to_addr"]} if msg else {}
    return call(po, "POST", "spawn-claim", host, {"thread": thread, "letter_id": letter_id, "spawn_kind": kind, **route})


def open_claim(po, host, claim_id, session):
    return ok(call(po, "POST", f"spawn-claim/{claim_id}/opened", host, {"session_address": session}))


def thread_view(po, host, thread):
    return ok(call(po, "GET", "thread", host, {"thread": thread}))


@pytest.mark.parametrize("terminal", ["done", "failed"])
@pytest.mark.parametrize("followup", ["answer", "progress"])
@pytest.mark.parametrize("coalesced", [False, True])
def test_followup_letters_do_not_reopen_finished_work(po, terminal, followup, coalesced):
    req = ok(letter(po, "peer", frm="peer/boss", to="master/worker"))
    thread = req["thread"]
    reply = dict(frm="master/worker", to="peer/boss", thread=thread)
    if coalesced:
        first = ok(letter(po, "master", kind=followup, text="update", **reply))
    ok(letter(po, "master", kind=terminal, text="work finished", **reply))
    after = ok(letter(po, "master", kind=followup, text="update", **reply))
    if coalesced:
        assert after["id"] == first["id"] and after["revision"] == 2
    view = thread_view(po, "peer", thread)
    assert any(m["id"] == after["id"] and m["kind"] == followup for m in view["messages"])
    assert view["thread"]["status"] == terminal

    # An explicit new work request still starts a new cycle on the same thread.
    ok(letter(po, "peer", kind="request", frm="peer/boss", to="master/worker", thread=thread))
    assert thread_view(po, "peer", thread)["thread"]["status"] == "requested"


def deliver(po, message, recipient):
    return ok(call(po, "POST", "receipts", recipient.split("/", 1)[0],
                   {"id": message["id"], "recipient": recipient, "state": "delivered"}))


def system_reasons(po, thread):
    return [e["data"].get("reason") for e in thread_view(po, "peer", thread)["events"] if e["event"] == "system"]


@pytest.mark.parametrize("route", ["requester", "human", "counterpart", "root"])
def test_deposit_redirects_ended_recipient(po, route):
    upsert(po, "peer", {"session_id": "boss", "status": "running"},
           {"session_id": "gone", "status": "done"})
    upsert(po, "master", {"session_id": "worker", "status": "running"},
           {"session_id": "helper", "status": "running"})
    req = ok(letter(po, "peer", to="master/worker", frm="peer/boss"))
    t = req["thread"]
    if route in ("human", "counterpart"):
        upsert(po, "peer", {"session_id": "boss", "status": "done"})
        ok(letter(po, "master", to="host:peer", frm="master/worker", thread=t))
    if route == "root":
        ok(letter(po, "master", to="host:peer", frm="master/worker", thread=t))
    if route == "counterpart":
        ok(letter(po, "master", to="master/worker", frm="master/helper", thread=t, kind="progress"))
    out = ok(letter(po, "master", to="peer/gone", frm="master/worker", thread=t, kind="progress"))
    expected = {"requester": "peer/boss", "root": "peer/boss", "human": "peer/dashboard-human",
                "counterpart": "master/helper"}[route]
    view = thread_view(po, "peer", t)
    msg = next(m for m in view["messages"] if m["id"] == out["id"])
    assert msg["to"] == expected
    assert out["to"] == expected and out["redirected_from"] == "peer/gone"
    assert msg["refs"]["redirected_from"] == "peer/gone" and msg["refs"]["redirected_at"] == T0
    receipt = next(r for r in view["receipts"] if r["id"] == out["id"])
    assert receipt["recipient"] == expected and receipt["reason"] == "redirected from peer/gone"
    assert "redirected" in system_reasons(po, t)
    assert view["thread"]["to"] == "master/worker"
    untouched = ok(letter(po, "master", to="master/helper", frm="master/worker", thread=t, kind="done"))
    m = ok(call(po, "GET", "messages", "peer", {"id": untouched["id"]}))["message"]
    assert m["to"] == "master/helper" and "redirected_from" not in m["refs"]
    ok(call(po, "POST", "watch", "peer", {"subscriber": "peer/gone", "peer": "master/worker"}))
    peer = ok(call(po, "POST", "events", "master", {"id": "peer-end", "session_address": "master/worker",
                                                      "thread": t, "event": "turn_ended"}))
    for sent in peer["letters"]:
        m = ok(call(po, "GET", "messages", "peer", {"id": sent["id"]}))["message"]
        assert "redirected_from" not in m["refs"]
    assert any(sent["to"] == "peer/gone" for sent in peer["letters"])


@pytest.mark.parametrize("end_via", ["event", "upsert", "restart"])
def test_redirect_stuck_only_accepted_once(env, end_via):
    po = env()
    upsert(po, "peer", {"session_id": "boss", "status": "running"})
    upsert(po, "master", {"session_id": "worker", "status": "running"})
    t = ok(letter(po, "peer", to="master/worker", frm="peer/boss"))["thread"]
    ids = {}
    peer = ok(call(po, "POST", "events", "master", {"id": "worker-turn", "session_address": "master/worker",
                                                      "thread": t, "event": "turn_ended"}))
    ids["peer"] = peer["letters"][0]["id"]
    for state, kind in (("accepted", "started"), ("delivered", "progress"), ("read", "done")):
        msg = ok(letter(po, "master", to="peer/boss", frm="master/worker", thread=t, kind=kind))
        ids[state] = msg["id"]
        if state in ("delivered", "read"):
            ok(call(po, "POST", "receipts", "peer", {"id": msg["id"], "recipient": "peer/boss", "state": state}))
    if end_via == "event":
        ok(call(po, "POST", "events", "peer", {"id": "boss-ended", "session_address": "peer/boss",
                                                 "event": "session_ended"}))
    elif end_via == "upsert":
        upsert(po, "peer", {"session_id": "boss", "status": "done"})
    else:
        # Simulate a pre-upgrade DB, without invoking the new end-session sweep.
        with po._tx() as c:
            c.execute("UPDATE sessions SET status='done', ended_at=? WHERE address='peer/boss'", (T0,))
        po.close()
        po = env()
    view = thread_view(po, "peer", t)
    for state, mid in ids.items():
        msg = next(m for m in view["messages"] if m["id"] == mid)
        recs = [r for r in view["receipts"] if r["id"] == mid]
        expected = "peer/dashboard-human" if state == "accepted" else "peer/boss"
        assert msg["to"] == expected
        assert [r["recipient"] for r in recs] == [expected]
    assert system_reasons(po, t).count("redirected") == 1
    po.close()
    po = env()
    assert system_reasons(po, t).count("redirected") == 1


def test_redirect_sweep_does_not_reissue_spawned_request(po):
    upsert(po, "master", {"session_id": "original", "status": "running"})
    req = ok(letter(po, "peer", to="master/original"))
    _worker_opened(po, req["thread"], req["id"])
    upsert(po, "master", {"session_id": "original", "status": "done"})
    msg = ok(call(po, "GET", "messages", "peer", {"id": req["id"]}))["message"]
    assert msg["to"] == "master/original" and msg["opened_session"] == "master/w1"
    assert "redirected_from" not in msg["refs"]


def test_undelivered_warning_is_advisory_and_includes_earlier_letters(env):
    po = env({"undelivered_after": 5})
    req = ok(letter(po, "peer", to="master/worker"))
    thread = req["thread"]
    ok(call(po, "GET", "poll", "master"))

    def receipt():
        return ok(call(po, "GET", "receipts", "peer", {"id": req["id"]}))["receipts"][0]

    env.clock.advance(4)
    before = receipt()
    assert before['state'] == 'accepted' and 'delivery_warning' not in before
    ok(letter(po, "peer", to="master/worker", thread=thread))  # same body does not reset its age
    env.clock.advance(1)
    later = ok(letter(po, "peer", to="master/worker", thread=thread, text="other work"))
    deliver(po, later, 'master/worker')
    after = receipt()
    assert after['state'] == 'accepted' and after['history'] == before['history']
    assert after['delivery_warning'] == {'code': 'confirmation_overdue', 'since': T0, 'threshold_s': 5}
    summary = ok(call(po, 'GET', 'threads', 'peer'))['threads'][0]
    assert summary['delivery_attention']['count'] == 1 and summary['delivery_attention']['id'] == req['id']
    ok(call(po, 'POST', 'read', 'master', {'ids': [req['id']]}))
    assert 'delivery_warning' not in receipt()
    assert not thread_view(po, 'peer', thread)['thread']['delivery_attention']


def test_thread_summary_query_budget(po, env):
    parties = [f"{'peer' if i % 2 == 0 else 'master'}/party{i}" for i in range(6)]
    for address in parties:
        upsert(po, address.split('/')[0], {"address": address, "status": "running"})
    for i in range(60):
        t = None
        for j in range(12):
            env.clock.advance(1)
            sender, target = parties[j % 6], parties[(j + 1) % 6]
            msg = ok(letter(po, sender.split('/')[0], frm=sender, to=target, thread=t,
                            kind="request" if j == 0 else "progress" if j == 11 else "answer",
                            text=f"thread {i} letter {j}"))
            t = msg["thread"]
    # End half the parties without sweeping: include legacy parked mail in the summary workload.
    with po._tx() as c:
        c.executemany("UPDATE sessions SET status='done', ended_at=? WHERE address=?",
                      [(T0, a) for a in parties[:3]])
        assert c.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 60 * 12
    statements = []
    connection = po._conn()
    connection.set_trace_callback(statements.append)
    start = time.perf_counter()
    result = ok(call(po, "GET", "threads", "peer", {"limit": 40}))["threads"]
    elapsed = time.perf_counter() - start
    # dispatch closes this thread's connection, including its trace callback.
    count = len(statements)
    print(f"summary SQL: {count} total / {len(result)} threads = {(count - 3) / len(result):g} per thread; {elapsed:.6f}s")
    assert len(result) == 40
    assert all(s["count"] == 12 and s["ended_parties"] == sorted(parties[:3]) for s in result)
    assert all(s["status"] == "recipient-gone" and s["requester"] == parties[0] for s in result)
    assert count <= 5 * len(result) + 3, f"{count} SQL statements for {len(result)} summaries"
    assert elapsed < 0.5


def test_reopen_grants_fresh_hourly_allowance(env):
    po = env(config={"max_spawns_per_hour": 1})
    req = ok(letter(po, "peer", to="host:master"))
    t = req["thread"]
    _worker_opened(po, t, req["id"])
    upsert(po, "master", {"session_id": "w1", "status": "done"})
    with po._ro() as c:
        before = c.execute("SELECT rate_grants, waiting_human FROM threads WHERE thread=?", (t,)).fetchone()
        assert tuple(before) == (0, 0)
    reopened = ok(call(po, "POST", "thread/reopen", "peer", {"thread": t}))
    with po._ro() as c:
        assert c.execute("SELECT rate_grants FROM threads WHERE thread=?", (t,)).fetchone()[0] == 0
    mid = reopened["id"]
    assert claim(po, "master", t, mid, "checker")[0] == 409
    original = po._resolve_msg(po._conn(), mid)
    for field, value in (("route_version", 2), ("body_rev", 2), ("text", "changed"), ("refs", "{}")):
        po._conn().execute(f"UPDATE messages SET {field}=? WHERE id=?", (value, mid))
        assert claim(po, "master", t, mid)[1]["reason"] == "review_changed"
        po._conn().execute(f"UPDATE messages SET {field}=? WHERE id=?", (original[field], mid))
    assert ok(claim(po, "master", t, mid))["granted"]
    assert po._resolve_msg(po._conn(), mid)["reopen_scope"] is None


def test_legacy_pending_reopen_is_scoped_on_upgrade(env):
    po = env(config={"max_spawns_per_thread": 1})
    req = ok(letter(po, "peer", to="host:master"))
    thread = req["thread"]
    _worker_opened(po, thread, req["id"])
    upsert(po, "master", {"session_id": "w1", "status": "done"})
    reopened = ok(call(po, "POST", "thread/reopen", "peer", {"thread": thread}))
    po.close()
    with sqlite3.connect(env.tmp / "po.db") as c:
        c.execute("UPDATE messages SET reopen_scope=NULL")
        c.execute("UPDATE threads SET spawn_budget=2, rate_grants=1")
        c.execute("PRAGMA user_version=12")
    po = env()
    later = ok(letter(po, "peer", to="host:master", thread=thread, frm="peer/other", text="later"))
    assert claim(po, "master", thread, later["id"])[1]["reason"] == "thread_cap"
    assert ok(claim(po, "master", thread, reopened["id"]))["granted"]


def test_reopen_does_not_reserve_independent_capacity(env):
    po = env(config={"max_spawns_per_hour": 2, "max_spawns_per_thread": 2})
    req = ok(letter(po, "peer", to="host:master"))
    thread = req["thread"]
    _worker_opened(po, thread, req["id"])
    upsert(po, "master", {"session_id": "w1", "status": "done"})
    reopened = ok(call(po, "POST", "thread/reopen", "peer", {"thread": thread}))
    later = ok(letter(po, "peer", to="host:master", thread=thread, frm="peer/other", text="later"))
    grant = ok(claim(po, "master", thread, later["id"]))
    ok(call(po, "POST", f"spawn-claim/{grant['claim_id']}/failed", "master", {}))
    assert ok(claim(po, "master", thread, reopened["id"]))["granted"]


# ---------------------------------------------------------------- new boss for actionable mail to an ended session
def _ended_boss_thread(po):
    """peer/boss asked host:master, master/w1 (hop 1) was opened for it, then peer/boss ended."""
    upsert(po, "peer", {"session_id": "boss", "role": "boss", "status": "running"})
    req = ok(letter(po, "peer", to="host:master", frm="peer/boss", text="original work order"))
    _worker_opened(po, req["thread"], req["id"])
    upsert(po, "peer", {"session_id": "boss", "status": "done"})
    return req["thread"]


def _receipt(po, thread, letter_id):
    return next(r for r in thread_view(po, "peer", thread)["receipts"] if r["id"] == letter_id)


def _thread_limits(po, thread):
    with po._ro() as c:
        return tuple(c.execute("SELECT spawn_budget, rate_grants FROM threads WHERE thread=?", (thread,)).fetchone())


@pytest.mark.parametrize("kind", ["answer", "question", "blocked"])
def test_actionable_reply_to_ended_parties_opens_new_boss_on_that_host(po, kind):
    t = _ended_boss_thread(po)
    limits = _thread_limits(po, t)
    out = ok(letter(po, "master", to="peer/boss", frm="master/w1", thread=t, kind=kind, text=f"{kind} for the boss"))
    assert out["to"] == "host:peer" and out["redirected_from"] == "peer/boss"
    msg = ok(call(po, "GET", "messages", "peer", {"id": out["id"]}))["message"]
    assert msg["kind"] == kind and msg["to_host"] == "peer" and msg["hop"] == 1
    assert msg["refs"]["redirected_from"] == "peer/boss" and msg["refs"]["new_boss"] is True
    receipt = _receipt(po, t, out["id"])
    assert receipt["recipient"] == "host:peer" and receipt["reason"] == "redirected from peer/boss (new boss)"
    # a new-boss letter opens a worker only, never a read-only checker (question/blocked included)
    assert claim(po, "peer", t, out["id"], "checker")[1]["reason"] == "not_spawnable"
    g = ok(claim(po, "peer", t, out["id"], "worker"))
    assert g["granted"] and g["hop"] == 2
    open_claim(po, "peer", g["claim_id"], "peer/nb")
    assert _receipt(po, t, out["id"])["reason"] == "redirected from peer/boss (new boss)"
    assert _thread_limits(po, t) == limits  # no budget or rate grant was added
    assert "redirected" in system_reasons(po, t)


def test_request_to_ended_session_opens_new_boss(po):
    upsert(po, "master", {"session_id": "gone", "status": "done"})
    out = ok(letter(po, "peer", to="master/gone", text="new work for a gone session"))
    assert out["to"] == "host:master" and out["redirected_from"] == "master/gone"
    assert _receipt(po, out["thread"], out["id"])["reason"] == "redirected from master/gone (new boss)"
    assert ok(claim(po, "master", out["thread"], out["id"]))["granted"]


@pytest.mark.parametrize("kind", ["done", "progress", "started"])
def test_informational_reply_to_ended_parties_still_goes_to_human(po, kind):
    t = _ended_boss_thread(po)
    out = ok(letter(po, "master", to="peer/boss", frm="master/w1", thread=t, kind=kind, text=f"{kind} report"))
    assert out["to"] == "peer/dashboard-human" and out["redirected_from"] == "peer/boss"
    msg = ok(call(po, "GET", "messages", "peer", {"id": out["id"]}))["message"]
    assert "new_boss" not in msg["refs"]
    assert _receipt(po, t, out["id"])["reason"] == "redirected from peer/boss"
    assert claim(po, "peer", t, out["id"], "worker")[1]["reason"] == "not_spawnable"


@pytest.mark.parametrize("limit", ["thread_cap", "rate_limit"])
def test_new_boss_with_exhausted_limit_falls_back_to_human_waiting(env, limit):
    po = env(config={"max_spawns_per_thread": 1} if limit == "thread_cap" else {"max_spawns_per_hour": 1})
    t = _ended_boss_thread(po)
    if limit == "rate_limit":  # one spawn on mac this hour already
        other = ok(letter(po, "master", to="host:peer", text="other job"))
        ok(claim(po, "peer", other["thread"], other["id"]))
    limits = _thread_limits(po, t)
    out = ok(letter(po, "master", to="peer/boss", frm="master/w1", thread=t, kind="answer", text="the answer"))
    assert out["to"] == "peer/dashboard-human" and out["redirected_from"] == "peer/boss"
    assert _receipt(po, t, out["id"])["reason"] == f"redirected from peer/boss (no new boss: {limit})"
    summary = thread_view(po, "peer", t)["thread"]
    assert summary["status"] == "waiting-human" and summary["waiting_human"] is True
    assert _thread_limits(po, t) == limits
    assert claim(po, "peer", t, out["id"])[1]["reason"] == "not_spawnable"


def test_new_boss_limit_exhausted_between_redirect_and_claim_defers_safely(env):
    po = env(config={"max_spawns_per_hour": 1})
    t = _ended_boss_thread(po)
    out = ok(letter(po, "master", to="peer/boss", frm="master/w1", thread=t, kind="answer", text="the answer"))
    assert out["to"] == "host:peer"
    other = ok(letter(po, "master", to="host:peer", text="other job"))
    ok(claim(po, "peer", other["thread"], other["id"]))  # the hourly allowance is gone before our claim
    code, body = claim(po, "peer", t, out["id"])
    assert (code, body["reason"]) == (409, "rate_limit")
    view = thread_view(po, "peer", t)
    assert view["thread"]["status"] == "waiting-human"
    moved = next(m for m in view["messages"] if m["id"] == out["id"])
    assert moved["to"] == "peer/dashboard-human" and not moved["spawn_deferred"]
    assert body["fallback_to"] == moved["to"]
    assert _receipt(po, t, out["id"])["recipient"] == moved["to"]
    assert claim(po, "peer", t, out["id"])[1]["reason"] == "not_spawnable"


@pytest.mark.parametrize("end_via", ["upsert", "restart"])
def test_stuck_answer_moves_to_new_boss_and_done_to_human(env, end_via):
    po = env()
    upsert(po, "peer", {"session_id": "boss", "role": "boss", "status": "running"})
    req = ok(letter(po, "peer", to="host:master", frm="peer/boss"))
    t = req["thread"]
    _worker_opened(po, t, req["id"])
    answer = ok(letter(po, "master", to="peer/boss", frm="master/w1", thread=t, kind="answer", text="answer"))
    done = ok(letter(po, "master", to="peer/boss", frm="master/w1", thread=t, kind="done", text="done"))
    assert answer["to"] == done["to"] == "peer/boss"
    if end_via == "upsert":
        upsert(po, "peer", {"session_id": "boss", "status": "done"})
    else:  # a pre-upgrade DB: ended without the end-session sweep, repaired when the PO opens
        with po._tx() as c:
            c.execute("UPDATE sessions SET status='done', ended_at=? WHERE address='peer/boss'", (T0,))
        po.close()
        po = env()
    moved = ok(call(po, "GET", "messages", "peer", {"id": answer["id"]}))["message"]
    assert moved["to"] == "host:peer" and moved["kind"] == "answer" and moved["refs"]["new_boss"] is True
    assert _receipt(po, t, answer["id"])["reason"] == "redirected from peer/boss (new boss)"
    assert ok(call(po, "GET", "messages", "peer", {"id": done["id"]}))["message"]["to"] == "peer/dashboard-human"
    assert ok(claim(po, "peer", t, answer["id"]))["granted"]


def test_spawned_new_boss_reply_to_ended_worker_is_hop_capped(env):
    po = env(config={"max_hop": 2})
    t = _ended_boss_thread(po)
    out = ok(letter(po, "master", to="peer/boss", frm="master/w1", thread=t, kind="question", text="which way?"))
    _worker_opened(po, t, out["id"], host="peer", session="peer/nb")
    upsert(po, "master", {"address": "master/w1", "status": "done"})
    back = ok(letter(po, "peer", to="master/w1", frm="peer/nb", thread=t, kind="answer", text="left"))
    assert back["hop"] == 2 and back["to"] == "master/dashboard-human"
    assert _receipt(po, t, back["id"])["reason"] == "redirected from master/w1 (no new boss: hop_limit)"
    assert claim(po, "master", t, back["id"])[1]["reason"] == "not_spawnable"


def test_new_boss_tags_do_not_leak_or_come_from_clients(po):
    t = _ended_boss_thread(po)
    base = dict(frm="master/w1", thread=t, kind="directive", text="same")
    out = ok(letter(po, "master", to="peer/boss", refs={"sha": "old"}, **base))
    again = ok(letter(po, "master", to="host:peer", refs={"sha": "new"}, **base))
    assert again["id"] != out["id"] and not again.get("duplicate")
    msg = ok(call(po, "GET", "messages", "peer", {"id": again["id"]}))["message"]
    assert msg["refs"] == {"sha": "new"} and msg["original_to"] == "host:peer"
    assert claim(po, "peer", t, again["id"])[1]["reason"] == "not_spawnable"
    for refs in ({"new_boss": True, "redirected_from": "peer/boss"}, {"tag": "one"}, {"tag": "two"}):
        assert letter(po, "master", to="host:peer", refs=refs, **base) == (400, {"error": "invalid_ref_key"})


def test_ended_request_identity_includes_original_recipient(po):
    upsert(po, "peer", *({"session_id": sid, "status": "done"} for sid in "ab"))
    thread = ok(letter(po, "master", frm="master/root", to="host:peer", text="initial"))["thread"]
    def send(sid):
        return ok(letter(po, "master", frm="master/root", to="peer/" + sid, thread=thread))
    a, b = send("a"), send("b")
    assert a["to"] == b["to"] == "host:peer" and a["id"] != b["id"]
    assert send("a")["id"] == a["id"]
    assert [m["refs"]["redirected_from"] for m in thread_view(po, "peer", a["thread"])["messages"][1:]] == ["peer/a", "peer/b"]


def test_closed_thread_never_opens_a_new_boss(po):
    t = _ended_boss_thread(po)
    ok(call(po, "POST", "thread/close", "peer", {"thread": t}))
    out = ok(letter(po, "master", to="peer/boss", frm="master/w1", thread=t, kind="blocked", text="stuck"))
    assert out["to"] == "peer/dashboard-human"
    assert _receipt(po, t, out["id"])["reason"] == "redirected from peer/boss (no new boss: closed)"


def test_worker_question_loop_to_ended_boss_is_bounded_by_thread_budget(env):
    po = env(config={"max_spawns_per_thread": 3, "max_hop": 20})
    t = _ended_boss_thread(po)
    spawned, routes = [], []
    for i in range(10):
        out = ok(letter(po, "master", to="peer/boss", frm="master/w1", thread=t, kind="question", text=f"q{i}"))
        routes.append(out["to"])
        if out["to"] != "host:peer":
            break
        sess = f"peer/nb{i}"
        _worker_opened(po, t, out["id"], host="peer", session=sess)
        # while that new boss lives, the next question goes to it: no second new boss
        again = ok(letter(po, "master", to="peer/boss", frm="master/w1", thread=t, kind="question", text=f"q{i}+"))
        assert again["to"] == sess and again["redirected_from"] == "peer/boss"
        deliver(po, again, sess)
        upsert(po, "peer", {"address": sess, "status": "done"})
        spawned.append(sess)
    assert spawned == ["peer/nb0", "peer/nb1"] and routes[-1] == "peer/dashboard-human"
    summary = thread_view(po, "peer", t)["thread"]
    assert summary["spawns"] == 3 and summary["status"] == "waiting-human"


# ---------------------------------------------------------------- migrations, storage, auth
def test_migrations_create_wal_schema_and_reopen_is_idempotent(env):
    po1 = env()
    db = env.tmp / "po.db"
    c = sqlite3.connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == abs_.SCHEMA_VERSION == len(abs_.MIGRATIONS)
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"sessions", "threads", "messages", "message_ids", "receipts", "events", "watches",
            "thread_sessions", "changes", "presence"} <= tables
    c.close()
    assert (db.stat().st_mode & 0o777) == 0o600
    ok(letter(po1, "peer", to="host:master"))
    po1.close()
    po2 = env()  # restart: no re-migration, data kept
    assert ok(call(po2, "GET", "status", "peer"))["counts"]["messages"] == 1
    assert ok(call(po2, "GET", "status", "peer"))["schema_version"] == abs_.SCHEMA_VERSION


def test_upgrade_preserves_started_as_distinct_lifecycle_letter(env):
    po = env()
    thread = ok(letter(po, "peer", to="host:master"))["thread"]
    started = ok(letter(po, "master", to="peer/dashboard-human", kind="started", thread=thread, text="began"))
    po.close()
    with sqlite3.connect(env.tmp / "po.db") as c:
        c.execute("UPDATE messages SET kclass='status' WHERE kind='started'")
        c.execute("PRAGMA user_version=3")
    po = env()
    duplicate = ok(letter(po, "master", to="peer/dashboard-human", kind="started", thread=thread, text="began"))
    progress = ok(letter(po, "master", to="peer/dashboard-human", kind="progress", thread=thread, text="working"))
    assert duplicate["id"] == started["id"] and duplicate["revision"] == 2
    assert progress["id"] != started["id"] and progress["revision"] == 1
    changed = ok(letter(po, "master", to="peer/dashboard-human", kind="started", thread=thread, text="began again"))
    assert changed["id"] != started["id"]  # lifecycle bodies never replace a different body


def test_upgrade_v5_reclassifies_legacy_peer_rows_and_keeps_receipts(env):
    po = env()
    upsert(po, "peer", {"session_id": "boss1", "role": "boss", "status": "running"})
    upsert(po, "master", {"session_id": "s1", "role": "boss", "status": "running"})
    ok(call(po, "POST", "watch", "peer", {"subscriber": "peer/boss1", "peer": "master/s1"}))
    ok(call(po, "POST", "events", "master", {"session_address": "master/s1", "id": "e1", "event": "turn_ended",
                                             "recap": "done turn"}))
    po.close()
    with sqlite3.connect(env.tmp / "po.db") as c:
        c.execute("UPDATE messages SET kclass='status' WHERE kind='turn_ended'")
        c.execute("PRAGMA user_version=4")
        before = c.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
    po = env()
    with sqlite3.connect(env.tmp / "po.db") as c:
        assert c.execute("SELECT kclass FROM messages WHERE kind='turn_ended'").fetchone()[0] == "peer"
        assert c.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == before
        assert c.execute("PRAGMA user_version").fetchone()[0] == abs_.SCHEMA_VERSION
    # after the upgrade a progress letter on the same thread no longer joins the peer row
    msgs = ok(call(po, "GET", "inbox", "peer", {}))["messages"]
    peer = [m for m in msgs if m["kind"] == "turn_ended"][0]
    ok(letter(po, "master", to="peer/boss1", kind="progress", thread=peer["thread"], frm="master/s1", text="work"))
    again = [m for m in ok(call(po, "GET", "inbox", "peer", {}))["messages"] if m["thread"] == peer["thread"]]
    assert sorted(m["kind_class"] for m in again) == ["peer", "status"]

def test_peer_and_progress_are_independent_slots_and_not_duplicates(po):
    upsert(po, "peer", {"session_id": "boss1", "role": "boss", "status": "running"})
    upsert(po, "master", {"session_id": "s1", "role": "boss", "status": "running"})
    ok(call(po, "POST", "watch", "peer", {"subscriber": "peer/boss1", "peer": "master/s1"}))
    t = ok(letter(po, "peer", to="master/s1", frm="peer/boss1"))["thread"]
    ok(call(po, "POST", "events", "master", {"session_address": "master/s1", "id": "p1", "event": "turn_started",
                                             "thread": t}))
    r1 = ok(letter(po, "master", to="peer/boss1", kind="progress", thread=t, frm="master/s1", text="step 1"))
    ok(call(po, "POST", "events", "master", {"session_address": "master/s1", "id": "p2", "event": "turn_ended",
                                             "recap": "ended", "thread": t}))
    r2 = ok(letter(po, "master", to="peer/boss1", kind="progress", thread=t, frm="master/s1", text="step 2"))
    assert r2["id"] == r1["id"] and r2["coalesced"] and not r2["duplicate"] and r2["revision"] == 2
    msgs = {m["kind_class"]: m for m in thread_view(po, "peer", t)["messages"] if m["kind_class"] in ("status", "peer")}
    assert msgs["status"]["text"] == "step 2" and msgs["status"]["kind"] == "progress"
    assert msgs["peer"]["text"] == "ended" and msgs["peer"]["kind"] == "turn_ended" and msgs["peer"]["revision"] == 2
    full = thread_view(po, "peer", t)
    filtered = ok(call(po, "GET", "thread", "peer", {"thread": t, "exclude_peer": "1"}))
    assert filtered == {**full,
                        "messages": [m for m in full["messages"] if m["id"] != msgs["peer"]["id"]],
                        "receipts": [r for r in full["receipts"] if r["id"] != msgs["peer"]["id"]],
                        "events": [e for e in full["events"] if e["event"] == "system"]}
    assert {e["id"] for e in full["events"]} >= {"p1", "p2"}
    cu = ok(call(po, "GET", "catchup", "peer", {}))
    got = [m["kind_class"] for x in cu["threads"] if x["thread"]["thread"] == t for m in x["messages"]]
    assert "status" in got and "peer" in got

def test_newer_schema_version_refuses_to_open(env):
    env().close()
    c = sqlite3.connect(env.tmp / "po.db")
    c.execute(f"PRAGMA user_version={abs_.SCHEMA_VERSION + 1}")
    c.commit()
    c.close()
    with pytest.raises(RuntimeError, match="newer"):
        abs_.PostOffice(env.tmp / "po.db", keys_path=env.keys, clock=env.clock)


def test_failed_migration_rolls_back_whole_step(env, monkeypatch):
    bad = (abs_.MIGRATIONS[0] + ("CREATE TABLE broken (",),)
    monkeypatch.setattr(abs_, "MIGRATIONS", bad)
    monkeypatch.setattr(abs_, "SCHEMA_VERSION", 1)
    with pytest.raises(sqlite3.Error):
        abs_.PostOffice(env.tmp / "po.db", keys_path=env.keys, clock=env.clock)
    c = sqlite3.connect(env.tmp / "po.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='messages'").fetchone()[0] == 0
    c.close()


def test_authenticate_derives_host_from_key_only(po, env):
    assert po.authenticate(f"Bearer {KEYS['peer']}") == "peer"
    assert po.authenticate(f"bearer   {KEYS['master']}  ") == "master"
    for bad in (None, "", "Bearer", "Bearer ", f"Basic {KEYS['peer']}", "Bearer wrong", KEYS["peer"],
                "Bearer " + "x" * 2000, 12345, f"Bearer {KEYS['peer']}x"):
        assert po.authenticate(bad) is None
    # dispatch re-checks the host it is given
    assert call(po, "GET", "status", None) == (401, {"error": "unauthorized"})
    assert call(po, "GET", "status", "evil")[0] == 401
    # key rotation is picked up without restart; a removed host is locked out
    write_keys(env.keys, {"peer": "rotated-key-abcdefghijklmnop"})
    import os
    os.utime(env.keys, ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))
    assert po.authenticate(f"Bearer {KEYS['peer']}") is None
    assert po.authenticate("Bearer rotated-key-abcdefghijklmnop") == "peer"
    assert call(po, "GET", "status", "master")[0] == 401


@pytest.mark.parametrize("content", ["not json", "[]", '{"hosts": 3}', '{"hosts": {"mac": "short"}}'])
def test_malformed_keys_file_means_nobody_authenticates(env, content):
    env.keys.write_text(content)
    po = env()
    assert po.authenticate(f"Bearer {KEYS['peer']}") is None
    assert call(po, "GET", "status", "peer")[0] == 401


def test_missing_keys_file_and_no_keys_path(env):
    env.keys.unlink()
    po = env()
    assert po.authenticate(f"Bearer {KEYS['peer']}") is None
    po2 = abs_.PostOffice(env.tmp / "po2.db", clock=env.clock)
    assert po2.authenticate(f"Bearer {KEYS['peer']}") is None
    po2.close()


def test_key_material_never_returned(po):
    blob = json.dumps(ok(call(po, "GET", "status", "peer")))
    assert KEYS["peer"] not in blob and hashlib.sha256(KEYS["peer"].encode()).hexdigest() not in blob


def test_bad_config_rejected(env):
    with pytest.raises(ValueError):
        env(config={"max_hop": -1})
    with pytest.raises(ValueError):
        env(config={"max_hop": "2"})


# ---------------------------------------------------------------- routing and malformed input
def test_routing_errors(po):
    assert call(po, "GET", "nope", "peer")[0] == 404
    assert call(po, "DELETE", "messages", "peer")[0] == 405
    assert call(po, "GET", "spawn-claim/abc/opened", "peer")[0] == 405
    assert call(po, "POST", "spawn-claim/abc/explode", "peer")[0] == 404
    assert po.dispatch("POST", "messages", "peer", ["not", "a", "dict"]) == (400, {"error": "invalid:body"})


@pytest.mark.parametrize("patch,err", [
    ({"id": None}, "missing:id"), ({"id": "../x"}, "invalid:id"), ({"id": 5}, "invalid:id"),
    ({"kind": "explode"}, "invalid:kind"), ({"text": ""}, "missing:text"), ({"text": "x" * 64001}, "too_long:text"),
    ({"text": 7}, "invalid:text"), ({"thread": "nope"}, "invalid:thread"), ({"to": "peer/../../x"}, "invalid:to"),
    ({"to": "host:BAD HOST"}, "invalid:to"), ({"refs": "x"}, "invalid:refs"),
    ({"refs": {"paths": "a"}}, "invalid:refs.paths"), ({"refs": {"branch": 3}}, "invalid:branch"),
    ({"project": "../etc"}, "invalid:project"), ({"from_role": "god"}, "invalid:from_role"),
    ({"subject": "a\x00b"}, "invalid:subject"),
])
def test_malformed_letters_rejected_without_writes(po, patch, err):
    d = {"id": "m1", "to": "host:master", "kind": "request", "text": "hi", "project": "P"}
    d.update(patch)
    d = {k: v for k, v in d.items() if v is not None}
    code, body = call(po, "POST", "messages", "peer", d)
    assert (code, body["error"]) == (400, err)
    assert ok(call(po, "GET", "status", "peer"))["counts"]["messages"] == 0


def test_long_subject_truncated_and_multiline_text_kept(po):
    r = ok(letter(po, "peer", to="host:master", subject="s" * 500, text="line1\nline2\ttab"))
    m = ok(call(po, "GET", "messages", "peer", {"id": r["id"]}))["message"]
    assert len(m["subject"]) == 120 and m["text"] == "line1\nline2\ttab"


def test_sender_host_comes_from_auth_not_body(po):
    code, body = letter(po, "peer", to="host:master", frm="master/s1")
    assert (code, body["error"]) == (403, "sender_host_mismatch")
    r = ok(letter(po, "peer", to="host:master", from_host="master"))  # body host ignored
    m = ok(call(po, "GET", "messages", "peer", {"id": r["id"]}))["message"]
    assert m["from"] == "peer/dashboard-human" and m["from_host"] == "peer" and m["from_role"] == "human"


def test_unknown_target_host_and_thread(po):
    assert letter(po, "peer", to="host:venus")[1]["error"] == "unknown_target"
    assert letter(po, "peer", to="host:master", kind="progress", thread="letter:missing")[1]["error"] == "unknown_thread"
    assert letter(po, "peer", to="ghost-name")[1]["error"] == "unknown_target"


def test_query_values_from_http_strings(po):
    ok(letter(po, "peer", to="host:master"))
    assert len(ok(call(po, "GET", "inbox", "master", {"unread": "1", "limit": "5"}))["messages"]) == 1
    assert call(po, "GET", "inbox", "master", {"limit": "abc"})[0] == 400
    assert call(po, "GET", "poll", "master", {"since": "x"})[0] == 400
    assert call(po, "GET", "poll", "master", {"timeout": "nan"})[0] == 400
    assert call(po, "GET", "threads", "peer", {"status": "weird"})[0] == 400
    assert call(po, "GET", "sessions", "peer", {"role": "x"})[0] == 400


# ---------------------------------------------------------------- sessions registry
def test_session_upsert_host_auth_rename_history_and_alias_addressing(po, env):
    r = upsert(po, "master", {"session_id": "s1", "name": "alpha", "role": "boss", "origin": "chat",
                              "status": "idle", "project": "P", "last_seen": T0, "hop": 9, "spawn_kind": "checker"},
               {"address": "peer/x", "name": "forged"}, {"session_id": "bad id!"}, "junk")
    assert r["upserted"] == 1 and [e["error"] for e in r["errors"]] == ["host_mismatch", "invalid:session_id",
                                                                         "invalid:entry"]
    upsert(po, "master", {"session_id": "s1", "name": "beta", "last_seen": T0 + 1})
    upsert(po, "master", {"session_id": "s1", "name": "gamma", "last_seen": T0 + 2})
    s = ok(call(po, "GET", "session", "peer", {"address": "master/s1"}))
    assert s["name"] == "gamma" and s["renamed_from"] == ["alpha", "beta"]
    assert s["hop"] == 0 and s["spawn_kind"] is None  # caller-supplied markers ignored
    assert s["state"] == "idle" and s["children"] == [] and s["letters"] == []
    # addressing by session id, current name, and old name
    for to in ("s1", "gamma", "alpha"):
        res = ok(letter(po, "peer", to=to))
        assert ok(call(po, "GET", "messages", "peer", {"id": res["id"]}))["message"]["to"] == "master/s1"
    # ambiguity -> 409 with candidates
    upsert(po, "peer", {"session_id": "m9", "name": "gamma", "status": "running", "last_seen": T0})
    code, body = letter(po, "peer", to="gamma")
    assert code == 409 and body["error"] == "ambiguous_target" and set(body["candidates"]) == {"master/s1", "peer/m9"}
    # list filters
    assert [x["address"] for x in ok(call(po, "GET", "sessions", "peer", {"host": "master"}))["sessions"]] == ["master/s1"]
    assert ok(call(po, "GET", "sessions", "peer", {"q": "%"}))["sessions"] == []
    upsert(po, "master", {"session_id": "s1", "status": "done", "ended_at": T0 + 5})
    assert [x["address"] for x in ok(call(po, "GET", "sessions", "peer", {"active": "1"}))["sessions"]] == ["peer/m9"]


# ---------------------------------------------------------------- coalescing
def test_500_progress_updates_over_three_days_offline_collapse_into_one_letter(po, env):
    req = ok(letter(po, "peer", to="host:master", subject="build"))
    thread = req["thread"]
    ids = []
    for i in range(500):
        env.clock.advance(3 * 86400 / 500)
        kind = "progress"
        r = ok(letter(po, "master", to="peer/dashboard-human", kind=kind, thread=thread, frm="master/w1",
                      text=f"step {i}"))
        ids.append(r["id"])
    assert len(set(ids)) == 1
    msgs = thread_view(po, "peer", thread)["messages"]
    status = [m for m in msgs if m["kind_class"] == "status"]
    assert len(status) == 1 and status[0]["revision"] == 500 and status[0]["text"] == "step 499"
    assert status[0]["kind"] == "progress" and len(status[0]["changelog"]) == 5
    assert status[0]["changelog"][-1]["summary"] == "step 499" and status[0]["display"].startswith("updated 499x")
    # the mac inbox has exactly one unread status letter for that thread
    inbox = ok(call(po, "GET", "inbox", "peer", {"unread": "1"}))["messages"]
    assert [m["id"] for m in inbox] == [ids[0]]


def test_idempotency_survives_coalesced_aliases(po):
    t = ok(letter(po, "peer", to="host:master"))["thread"]
    a = ok(letter(po, "master", to="peer/dashboard-human", kind="progress", thread=t, text="one", lid="cid-a"))
    b = ok(letter(po, "master", to="peer/dashboard-human", kind="progress", thread=t, text="two", lid="cid-b"))
    assert b["id"] == a["id"] == "cid-a" and b["revision"] == 2
    # retry of the coalesced client id: no new revision, canonical id returned
    again = ok(letter(po, "master", to="peer/dashboard-human", kind="progress", thread=t, text="two", lid="cid-b"))
    assert again == {"id": "cid-a", "thread": t, "duplicate": True, "revision": 2,
                     "to": "peer/dashboard-human", "redirected_from": None}
    # the alias resolves for reads and receipts
    assert ok(call(po, "GET", "messages", "peer", {"id": "cid-b"}))["message"]["text"] == "two"
    ok(call(po, "POST", "read", "peer", {"ids": ["cid-b"]}))
    assert ok(call(po, "GET", "messages", "peer", {"id": "cid-a"}))["message"]["read_at"] is not None
    # same client id from another host is a conflict, not a hijack
    code, body = letter(po, "peer", to="host:master", lid="cid-a")
    assert (code, body["error"]) == (409, "id_conflict")


def test_read_starts_a_new_chain_and_done_stays_separate(po):
    t = ok(letter(po, "peer", to="host:master"))["thread"]
    for i in range(5):
        p = ok(letter(po, "master", to="peer/dashboard-human", kind="progress", thread=t, text=f"p{i}"))
    ok(call(po, "POST", "read", "peer", {"ids": [p["id"]]}))
    p2 = ok(letter(po, "master", to="peer/dashboard-human", kind="progress", thread=t, text="after read"))
    assert p2["id"] != p["id"] and p2["revision"] == 1
    d = ok(letter(po, "master", to="peer/dashboard-human", kind="done", thread=t, text="finished sha abc"))
    kinds = [(m["kind"], m["revision"]) for m in thread_view(po, "peer", t)["messages"]]
    assert kinds == [("request", 1), ("progress", 5), ("progress", 1), ("done", 1)]
    assert d["id"] not in (p["id"], p2["id"])
    assert thread_view(po, "peer", t)["thread"]["status"] == "done"


def test_identical_request_twice_one_letter_revision_two_and_one_spawn(po):
    upsert(po, "peer", {"session_id": "boss1", "role": "boss", "status": "running"})
    a = ok(letter(po, "peer", to="host:master", frm="peer/boss1", text="same body"))
    b = ok(letter(po, "peer", to="host:master", frm="peer/boss1", text="same body", thread=a["thread"]))
    assert b["id"] == a["id"] and b["revision"] == 2 and b["duplicate"] is True
    # a different body on the same thread is a separate request
    c = ok(letter(po, "peer", to="host:master", frm="peer/boss1", text="other body", thread=a["thread"]))
    assert c["id"] != a["id"]
    g = ok(claim(po, "master", a["thread"], b["id"]))
    assert g["granted"] and g["hop"] == 1
    code, body = claim(po, "master", a["thread"], a["id"])
    assert code == 409 and body["reason"] == "active_exists" and body["claim_id"] == g["claim_id"]
    assert "duplicate" in system_reasons(po, a["thread"])


def test_concurrent_posts_same_key_make_one_row(env):
    po = env()
    t = ok(letter(po, "peer", to="host:master"))["thread"]
    barrier = threading.Barrier(12)
    results, errors = [], []

    def worker(i):
        try:
            barrier.wait()
            for j in range(10):
                results.append(po.dispatch("POST", "messages", "master", {
                    "id": f"race-{i}-{j}", "to": "peer/dashboard-human", "kind": "progress", "thread": t,
                    "text": f"w{i} {j}"}))
        except Exception as exc:  # surfaced below
            errors.append(exc)

    ths = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    [x.start() for x in ths]
    [x.join(30) for x in ths]
    assert not errors and len(results) == 120 and all(code == 200 for code, _ in results)
    status = [m for m in thread_view(po, "peer", t)["messages"] if m["kind_class"] == "status"]
    assert len(status) == 1 and status[0]["revision"] == 120
    assert {b["id"] for _, b in results} == {status[0]["id"]}
    c = sqlite3.connect(env.tmp / "po.db")
    assert c.execute("SELECT COUNT(*) FROM message_ids WHERE message_id=?", (status[0]["id"],)).fetchone()[0] == 120
    c.close()


# ---------------------------------------------------------------- spawn claims and loop guards
def _worker_opened(po, thread, letter_id, host="master", session="master/w1"):
    g = ok(claim(po, host, thread, letter_id))
    open_claim(po, host, g["claim_id"], session)
    upsert(po, host, {"address": session, "role": "boss", "origin": "mail", "status": "running"})
    return g


def test_hop_markers_come_from_thread_sessions_not_caller(po):
    req = ok(letter(po, "peer", to="host:master"))
    _worker_opened(po, req["thread"], req["id"])
    # caller claims hop 0 and no spawn kind; the PO knows better
    r = ok(letter(po, "master", to="peer/dashboard-human", kind="done", thread=req["thread"], frm="master/w1",
                  hop=0, spawn_kind="worker"))
    m = ok(call(po, "GET", "messages", "peer", {"id": r["id"]}))["message"]
    assert m["hop"] == 1 and m["sender_spawn_kind"] == "worker" and r["hop"] == 1
    s = ok(call(po, "GET", "session", "peer", {"address": "master/w1"}))
    assert (s["hop"], s["spawn_kind"], s["spawned_for_thread"]) == (1, "worker", req["thread"])
    # opened session recorded on thread, letter and receipt; peers auto-watch each other
    th = thread_view(po, "peer", req["thread"])
    assert th["thread"]["opened_session"] == "master/w1"
    assert th["messages"][0]["opened_session"] == "master/w1"
    assert th["receipts"][0]["opened_session"] == "master/w1"
    assert "peer/dashboard-human" in s["watched_by"] and "peer/dashboard-human" in s["watching"]


def test_hop_limit_rejections_are_409_and_audited(env):
    po = env(config={"max_hop": 2})
    req = ok(letter(po, "peer", to="host:master"))
    _worker_opened(po, req["thread"], req["id"])
    # On the private tailnet, a hop-1 mail boss CAN send a follow-up request on the same thread (hop < max_hop)
    same = ok(letter(po, "master", to="host:peer", kind="request", thread=req["thread"], frm="master/w1", text="follow up"))
    assert same["hop"] == 1
    # It may also start a NEW thread at hop 1; the session opened by that gets hop 2 and hits max_hop=2
    r2 = ok(letter(po, "master", to="host:peer", frm="master/w1", text="sub task"))
    assert r2["hop"] == 1
    g2 = ok(claim(po, "peer", r2["thread"], r2["id"]))
    assert g2["hop"] == 2
    open_claim(po, "peer", g2["claim_id"], "peer/w2")
    code, body = letter(po, "peer", to="host:master", frm="peer/w2", thread=r2["thread"], text="deeper")
    assert (code, body["error"]) == (409, "hop_limit")
    # replies are allowed at hop 2
    ok(letter(po, "peer", to="master/w1", kind="done", thread=r2["thread"], frm="peer/w2"))
    assert "hop_limit" in system_reasons(po, r2["thread"])
    # refusal receipt is visible to the sender
    rec = [r for r in thread_view(po, "peer", r2["thread"])["receipts"] if r["state"] == "refused"]
    assert rec and rec[0]["reason"] == "hop_limit"
    # rejected letters are not stored
    assert all(m["kind"] != "request" or m["from"] != "peer/w2" for m in thread_view(po, "peer", r2["thread"])["messages"])


def test_hop_limit_on_spawn_claim(env):
    po = env(config={"max_hop": 1})
    req = ok(letter(po, "peer", to="host:master"))
    g = _worker_opened(po, req["thread"], req["id"])
    assert g["hop"] == 1
    done = ok(letter(po, "master", to="peer/gone", kind="done", thread=req["thread"], frm="master/w1"))
    code, body = claim(po, "peer", req["thread"], done["id"], "checker")
    assert (code, body["reason"]) == (409, "hop_limit")


def test_checker_one_ack_only_and_never_spawns(po):
    upsert(po, "peer", {"session_id": "boss1", "role": "boss", "status": "running"})
    req = ok(letter(po, "peer", to="host:master", frm="peer/boss1"))
    _worker_opened(po, req["thread"], req["id"])
    done = ok(letter(po, "master", to="peer/boss1", kind="done", thread=req["thread"], frm="master/w1"))
    # worker spawn from a done letter is not allowed; checker is
    assert claim(po, "peer", req["thread"], done["id"], "worker")[1]["reason"] == "not_spawnable"
    g = ok(claim(po, "peer", req["thread"], done["id"], "checker"))
    assert g["hop"] == 2
    open_claim(po, "peer", g["claim_id"], "peer/chk1")
    # checker: a request is refused, first note ok, second letter refused
    assert letter(po, "peer", to="host:master", frm="peer/chk1", text="new work")[1]["error"] == "checker_limit"
    assert letter(po, "peer", to="master/w1", kind="progress", thread=req["thread"],
                  frm="peer/chk1")[1]["error"] == "checker_limit"
    ack = ok(letter(po, "peer", to="master/w1", kind="note", thread=req["thread"], frm="peer/chk1", text="ack"))
    code, body = letter(po, "peer", to="master/w1", kind="note", thread=req["thread"], frm="peer/chk1", text="ack2")
    assert (code, body["error"]) == (409, "checker_limit")
    # a delivered letter from a checker never causes a spawn
    deliver(po, ack, "master/w1")
    upsert(po, "master", {"address": "master/w1", "status": "done", "ended_at": T0})
    assert claim(po, "master", req["thread"], ack["id"], "checker")[1]["reason"] in ("not_spawnable", "checker")
    m = ok(call(po, "GET", "messages", "master", {"id": ack["id"]}))["message"]
    assert m["sender_spawn_kind"] == "checker"
    assert "checker_limit" in system_reasons(po, req["thread"])


def test_checker_cannot_change_thread_status_with_done(po):
    req = ok(letter(po, "peer", to="host:master"))
    _worker_opened(po, req["thread"], req["id"])
    done = ok(letter(po, "master", to="peer/gone", kind="done", thread=req["thread"], frm="master/w1"))
    g = ok(claim(po, "peer", req["thread"], done["id"], "checker"))
    open_claim(po, "peer", g["claim_id"], "peer/chk1")
    code, body = letter(po, "peer", to="master/w1", kind="done", thread=req["thread"], frm="peer/chk1", text="ok")
    assert (code, body["error"]) == (409, "checker_limit")


def test_status_letters_never_spawn(po):
    req = ok(letter(po, "peer", to="host:master"))
    for kind in ("started", "progress", "answer"):
        r = ok(letter(po, "master", to="peer/dashboard-human", kind=kind, thread=req["thread"], text=kind))
        for sk in ("worker", "checker"):
            code, body = claim(po, "peer", req["thread"], r["id"], sk)
            assert (code, body["reason"]) == (409, "not_spawnable")


def test_claim_authorization_and_validation(po):
    req = ok(letter(po, "peer", to="host:master"))
    assert claim(po, "peer", req["thread"], req["id"])[1]["error"] == "not_recipient"
    assert call(po, "POST", "spawn-claim", "master", {"thread": req["thread"], "letter_id": req["id"],
                                                         "spawn_kind": "worker", "host": "peer"})[0] == 403
    assert claim(po, "master", req["thread"], req["id"], "boss")[1]["error"] == "invalid:spawn_kind"
    assert claim(po, "master", "letter:other", req["id"])[0] == 400
    assert claim(po, "master", req["thread"], "nope")[0] == 404
    g = ok(claim(po, "master", req["thread"], req["id"]))
    assert call(po, "POST", f"spawn-claim/{g['claim_id']}/opened", "peer", {"session_address": "peer/x"})[0] == 403
    assert call(po, "POST", f"spawn-claim/{g['claim_id']}/opened", "master", {"session_address": "peer/x"})[0] == 403
    assert call(po, "POST", f"spawn-claim/{g['claim_id']}/opened", "master", {})[0] == 400
    assert call(po, "POST", "spawn-claim/zzz/opened", "master", {"session_address": "master/a"})[0] == 404
    open_claim(po, "master", g["claim_id"], "master/a")
    # idempotent report, conflicting report refused, failed after opened refused
    assert open_claim(po, "master", g["claim_id"], "master/a")["duplicate"] is True
    assert call(po, "POST", f"spawn-claim/{g['claim_id']}/opened", "master",
                       {"session_address": "master/b"})[1]["error"] == "claim_already_opened"
    assert call(po, "POST", f"spawn-claim/{g['claim_id']}/failed", "master", {})[1]["error"] == "claim_already_opened"


def test_racing_watchers_get_exactly_one_claim_even_across_instances(env):
    po_a, po_b = env(), env()  # two PostOffice instances on one file = two processes / a restart
    req = ok(letter(po_a, "peer", to="host:master"))
    barrier = threading.Barrier(8)
    out = []

    def go(i):
        barrier.wait()
        out.append(claim(po_a if i % 2 else po_b, "master", req["thread"], req["id"]))

    ths = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    [t.start() for t in ths]
    [t.join(30) for t in ths]
    granted = [b for c, b in out if c == 200]
    assert len(granted) == 1
    assert all(b["reason"] == "active_exists" and b["claim_id"] == granted[0]["claim_id"] for c, b in out if c != 200)
    # after a restart the claim is still authoritative
    po_a.close()
    po_c = env()
    code, body = claim(po_c, "master", req["thread"], req["id"])
    assert (code, body["reason"]) == (409, "active_exists")
    assert thread_view(po_c, "peer", req["thread"])["thread"]["spawns"] == 1


def test_dead_sender_gets_exactly_one_checker_under_race(env):
    po = env()
    upsert(po, "peer", {"session_id": "boss1", "role": "boss", "status": "running"})
    req = ok(letter(po, "peer", to="host:master", frm="peer/boss1"))
    _worker_opened(po, req["thread"], req["id"])
    done = ok(letter(po, "master", to="peer/boss1", kind="done", thread=req["thread"], frm="master/w1"))
    deliver(po, done, "peer/boss1")
    upsert(po, "peer", {"session_id": "boss1", "status": "done", "ended_at": T0})
    barrier = threading.Barrier(2)
    out = []

    def go():
        barrier.wait()
        out.append(claim(env(), "peer", req["thread"], done["id"], "checker"))

    ths = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in ths]
    [t.join(30) for t in ths]
    assert sorted(c for c, _ in out) == [200, 409]


def test_claim_expiry_releases_and_late_open_still_works_if_free(po, env):
    req = ok(letter(po, "peer", to="host:master"))
    g = ok(claim(po, "master", req["thread"], req["id"]))
    env.clock.advance(121)
    g2 = ok(claim(po, "master", req["thread"], req["id"]))  # expired claim released, slot reusable
    assert g2["claim_id"] != g["claim_id"]
    # the stale claim cannot open while another is active
    code, body = call(po, "POST", f"spawn-claim/{g['claim_id']}/opened", "master", {"session_address": "master/x"})
    assert (code, body["error"]) == (409, "claim_expired")
    ok(call(po, "POST", f"spawn-claim/{g2['claim_id']}/failed", "master", {"reason": "project_unknown"}))
    assert "spawn_failed" in system_reasons(po, req["thread"])
    assert thread_view(po, "peer", req["thread"])["thread"]["spawns"] == 2


def test_active_session_ending_frees_the_thread_slot(po):
    req = ok(letter(po, "peer", to="host:master"))
    _worker_opened(po, req["thread"], req["id"])
    again = ok(letter(po, "peer", to="host:master", thread=req["thread"], text="follow-up request"))
    code, body = claim(po, "master", req["thread"], again["id"])
    assert (code, body["reason"], body["session"]) == (409, "active_exists", "master/w1")
    ok(call(po, "POST", "events", "master", {"id": "ev-end", "session_address": "master/w1", "event": "session_ended"}))
    g = ok(claim(po, "master", req["thread"], again["id"]))
    assert g["granted"]


@pytest.mark.parametrize("ended", ["status", "event"])
def test_recipient_gone_summary_and_live_opened_override(po, ended):
    upsert(po, "master", {"session_id": "gone", "status": "running"})
    req = ok(letter(po, "peer", to="master/gone"))
    t = req["thread"]
    deliver(po, req, "master/gone")
    if ended == "event":
        ok(call(po, "POST", "events", "master", {"id": "gone-event", "session_address": "master/gone",
                                                   "event": "session_ended"}))
    else:
        upsert(po, "master", {"session_id": "gone", "status": "done", "ended_at": T0})
    summary = thread_view(po, "peer", t)["thread"]
    assert summary["status"] == "recipient-gone"
    assert summary["recipient_gone"] and summary["gone_session"] == "master/gone"
    assert summary["gone_since"] == T0 and summary["derived_status"] == "requested"
    assert ok(call(po, "GET", "threads", "peer", {"status": "recipient-gone"}))["threads"][0]["thread"] == t
    g = ok(claim(po, "master", t, req["id"]))
    upsert(po, "master", {"session_id": "live", "status": "running"})
    open_claim(po, "master", g["claim_id"], "master/live")
    assert not thread_view(po, "peer", t)["thread"]["recipient_gone"]
    upsert(po, "master", {"session_id": "live", "status": "done"})
    assert thread_view(po, "peer", t)["thread"]["recipient_gone"]
    closed = ok(call(po, "POST", "thread/close", "peer", {"thread": t}))["thread"]
    assert closed["status"] == "closed" and not closed["recipient_gone"]


@pytest.mark.parametrize("flag, status", [("needs_human", "needs-human"), ("waiting_human", "waiting-human")])
def test_recipient_gone_preserves_human_priority_and_reopen_clears_flags(po, flag, status):
    upsert(po, "master", {"session_id": "gone", "status": "running"})
    req = ok(letter(po, "peer", to="master/gone"))
    deliver(po, req, "master/gone")
    upsert(po, "master", {"session_id": "gone", "status": "done"})
    t = req["thread"]
    with po._tx() as c:
        c.execute(f"UPDATE threads SET {flag}=1 WHERE thread=?", (t,))
    before = thread_view(po, "peer", t)["thread"]
    assert before["status"] == status and before["recipient_gone"]
    out = ok(call(po, "POST", "thread/reopen", "peer", {"thread": t, "text": "custom digest"}))
    assert out["letter"]["text"] == "custom digest"
    assert not out["thread"]["needs_human"] and not out["thread"]["waiting_human"]
    assert out["thread"]["spawn_budget"] == before["spawn_budget"] + 1


def test_recipient_gone_uses_latest_authored_recipient_not_peer(po, env):
    upsert(po, "peer", {"session_id": "sender", "status": "running"})
    upsert(po, "master", {"session_id": "recipient", "status": "running"})
    req = ok(letter(po, "peer", to="master/recipient", frm="peer/sender"))
    t = req["thread"]
    env.clock.advance(1)
    progress = ok(letter(po, "master", to="peer/sender", frm="master/recipient", thread=t, kind="progress"))
    deliver(po, progress, "peer/sender")
    upsert(po, "peer", {"session_id": "sender", "status": "done"})
    env.clock.advance(1)
    ok(call(po, "POST", "events", "peer", {"id": "sender-ended", "session_address": "peer/sender",
                                             "event": "session_ended"}))
    summary = thread_view(po, "peer", t)["thread"]
    assert summary["status"] == "recipient-gone" and summary["derived_status"] == "in_progress"
    assert summary["gone_session"] == "peer/sender"
    out = ok(call(po, "POST", "thread/reopen", "master", {"thread": t}))
    assert out["letter"]["to"] == "host:peer" and "[session_ended]" not in "\n".join(out["letter"]["refs"]["untrusted_recap"])


@pytest.mark.parametrize("inbox", ["redirected", "direct", "human-role"])
@pytest.mark.parametrize("guard", [None, "needs_human", "waiting_human", "live", "live-requester", "unknown-requester"])
def test_parked_human_thread_reopen(po, inbox, guard):
    upsert(po, "peer", {"session_id": "boss", "status": "running"})
    req = ok(letter(po, "peer", to="host:master", frm="peer/boss", text="original parked task"))
    t = req["thread"]
    _worker_opened(po, t, req["id"])
    upsert(po, "peer", {"session_id": "boss", "status": "done"})
    upsert(po, "master", {"session_id": "w1", "status": "done"})
    target = "master/w1" if inbox == "redirected" else "master/dashboard-human"
    if inbox == "human-role":
        upsert(po, "master", {"session_id": "person", "role": "human", "status": "idle"})
        target = "master/person"
    # progress uses the human fallback (answer now opens a new boss on fresh deposits).
    msg = ok(letter(po, "peer", to=target, frm="peer/boss", thread=t, kind="progress"))
    if inbox == "redirected":
        assert msg["redirected_from"] == "master/w1" and msg["to"] == "master/dashboard-human"
        # Legacy answers were parked here before new-boss routing; retain the real redirect refs.
        with po._tx() as c:
            c.execute("UPDATE messages SET kind='answer' WHERE id=?", (msg["id"],))
    if guard == "live":
        # Revive the recorded worker without rewriting the parked letter.
        upsert(po, "master", {"session_id": "live", "status": "running"})
        with po._tx() as c:
            c.execute("UPDATE thread_sessions SET session='master/live', state='opened', active=1 WHERE thread=?", (t,))
    elif guard in ("live-requester", "unknown-requester"):
        with po._tx() as c:
            if guard == "live-requester":
                c.execute("UPDATE sessions SET status='running', state='idle', ended_at=NULL WHERE address='peer/boss'")
            else:
                c.execute("DELETE FROM sessions WHERE address='peer/boss'")
    elif guard:
        with po._tx() as c:
            c.execute(f"UPDATE threads SET {guard}=1 WHERE thread=?", (t,))
    summary = thread_view(po, "peer", t)["thread"]
    guarded = guard and not (inbox == "redirected" and guard in ("live-requester", "unknown-requester"))
    if guarded:
        assert not summary["recipient_gone"]
        assert summary["status"] == {"needs_human": "needs-human", "waiting_human": "waiting-human",
                                     "live": "in_progress", "live-requester": "in_progress",
                                     "unknown-requester": "in_progress"}[guard]
        assert call(po, "POST", "thread/reopen", "peer", {"thread": t}) == (409, {"error": "recipient_live"})
    else:
        assert summary["recipient_gone"]
        assert summary["gone_session"] == "master/w1"
        out = ok(call(po, "POST", "thread/reopen", "peer", {"thread": t}))
        assert out["letter"]["to"] == "host:master" and out["letter"]["kind"] == "request"


@pytest.mark.parametrize("text", [None, "", "  \n", "custom task"])
def test_reopen_note_preserves_digest(po, text):
    req = ok(letter(po, "peer", to="host:master", text="original task"))
    _worker_opened(po, req["thread"], req["id"])
    upsert(po, "master", {"session_id": "w1", "status": "done"})
    note = "Human instruction\nKeep the evidence"
    out = ok(call(po, "POST", "thread/reopen", "peer", {"thread": req["thread"], "note": note, "text": text}))
    assert out["letter"]["text"].startswith(note + "\n\n")
    assert ("custom task" if text == "custom task" else "original task") in (out["letter"]["text"] if text == "custom task" else "\n".join(out["letter"]["refs"]["untrusted_recap"]))
    if text != "custom task":
        assert "Reopened by" in out["letter"]["text"]


def test_reopen_request_same_thread_atomic_budget_digest_and_idempotency(po, env):
    write_keys(env.keys, {**KEYS, "other": "test-only-other-host"})
    req = ok(letter(po, "peer", to="host:master", text="original task"))
    t = req["thread"]
    assert call(po, "POST", "thread/reopen", "peer", {"thread": t}) == (409, {"error": "recipient_live"})
    _worker_opened(po, t, req["id"])
    upsert(po, "master", {"session_id": "w1", "status": "done", "ended_at": T0})
    before = thread_view(po, "peer", t)["thread"]
    assert before["gone_session"] == "master/w1"
    assert call(po, "POST", "thread/reopen", "other", {"thread": t}) == (403, {"error": "not_party"})
    body = {"thread": t, "client_id": "reopen-once", "by": "dashboard-human"}
    out = ok(call(po, "POST", "thread/reopen", "peer", body))
    m = out["letter"]
    assert m["id"] == out["id"] and m["thread"] == t and m["kind"] == "request"
    assert m["to"] == "host:master" and m["from"] == "peer/dashboard-human"
    assert m["from_role"] == "human" and m["hop"] == 0 and m["sender_spawn_kind"] is None
    assert "original task" not in m["text"]
    assert "original task" in m["refs"]["untrusted_recap"][0] and "[request]" in m["refs"]["untrusted_recap"][0]
    assert "Reopened by peer/dashboard-human because master/w1 ended; previous evidence lives on that session's host." in m["text"]
    assert out["thread"]["spawn_budget"] == before["spawn_budget"] + 1
    assert "reopen" in system_reasons(po, t)
    duplicate = ok(call(po, "POST", "thread/reopen", "peer", body))
    assert duplicate["duplicate"] and duplicate["id"] == out["id"]
    assert duplicate["thread"]["count"] == out["thread"]["count"]
    assert duplicate["thread"]["spawn_budget"] == out["thread"]["spawn_budget"]
    g = ok(claim(po, "master", t, out["id"]))
    upsert(po, "master", {"session_id": "w2", "status": "running"})
    open_claim(po, "master", g["claim_id"], "master/w2")
    assert not thread_view(po, "peer", t)["thread"]["recipient_gone"]
    assert ok(call(po, "POST", "thread/reopen", "peer", body))["duplicate"]
    upsert(po, "master", {"session_id": "w2", "status": "done"})
    assert thread_view(po, "peer", t)["thread"]["gone_session"] == "master/w2"
    # Even identical unread human text must create a NEW spawnable letter on each reopen.
    for i in range(2):
        out = ok(call(po, "POST", "thread/reopen", "peer", {"thread": t, "text": "resume"}))
        g = ok(claim(po, "master", t, out["id"]))
        sid = f"fresh{i}"
        upsert(po, "master", {"session_id": sid, "status": "running"})
        open_claim(po, "master", g["claim_id"], f"master/{sid}")
        upsert(po, "master", {"session_id": sid, "status": "done"})
    ok(call(po, "POST", "thread/close", "peer", {"thread": t}))
    assert call(po, "POST", "thread/reopen", "peer", {"thread": t}) == (409, {"error": "closed"})


def test_summary_requester_is_newest_request_by_creation_not_update(po, env):
    upsert(po, "peer", {"session_id": "a", "status": "running"}, {"session_id": "b", "status": "running"})
    first = ok(letter(po, "peer", to="host:master", frm="peer/a", text="task a"))
    t = first["thread"]
    assert thread_view(po, "peer", t)["thread"]["requester"] == "peer/a"
    env.clock.advance(1)
    ok(letter(po, "peer", to="host:master", frm="peer/b", thread=t, text="task b"))
    env.clock.advance(1)
    bumped = ok(letter(po, "peer", to="host:master", frm="peer/a", thread=t, text="task a"))
    assert bumped["coalesced"]  # peer/a's request is now the most recently UPDATED one, not the newest created
    env.clock.advance(1)
    ok(letter(po, "master", to="peer/b", frm="master/x", thread=t, kind="progress"))  # non-request: ignored
    assert thread_view(po, "peer", t)["thread"]["requester"] == "peer/b"
    peer_only = ok(call(po, "POST", "watch", "peer", {"subscriber": "peer/a", "peer": "master/lonely"}))
    assert peer_only["watching"]
    out = ok(call(po, "POST", "events", "master", {"id": "lonely-1", "session_address": "master/lonely",
                                                     "event": "turn_ended"}))
    peer_thread = out["letters"][0]["thread"]
    summary = thread_view(po, "peer", peer_thread)["thread"]
    assert summary["requester"] == summary["from"] and summary["ended_parties"] == []


def test_summary_ended_parties_and_reopen_digest_live_counterpart(po, env):
    upsert(po, "peer", {"session_id": "boss", "status": "running"})
    req = ok(letter(po, "peer", to="host:master", frm="peer/boss", text="original task"))
    t = req["thread"]
    _worker_opened(po, t, req["id"])
    s = thread_view(po, "peer", t)["thread"]
    assert s["requester"] == "peer/boss" and s["ended_parties"] == []
    upsert(po, "master", {"session_id": "w1", "status": "done", "ended_at": T0})
    s = thread_view(po, "peer", t)["thread"]
    assert s["ended_parties"] == ["master/w1"] and s["gone_session"] == "master/w1"
    env.clock.advance(1)
    out = ok(call(po, "POST", "thread/reopen", "peer", {"thread": t, "by": "dashboard-human"}))
    # gone (master/w1) and the new requester (peer/dashboard-human) are excluded; peer/boss is the newest live party
    assert "Live counterpart: peer/boss" in "\n".join(out["letter"]["refs"]["untrusted_recap"])
    assert out["thread"]["requester"] == "peer/dashboard-human"
    # every pre-existing summary field survives next to the new ones
    for key in ("status", "derived_status", "recipient_gone", "gone_session", "gone_since", "opened_session",
                "count", "unread", "spawns", "spawn_budget", "continued_by"):
        assert key in out["thread"]
    g = ok(claim(po, "master", t, out["id"]))
    upsert(po, "master", {"session_id": "w2", "status": "running"})
    open_claim(po, "master", g["claim_id"], "master/w2")
    upsert(po, "master", {"session_id": "w2", "status": "done"})
    upsert(po, "peer", {"session_id": "boss", "status": "done"})
    s = thread_view(po, "peer", t)["thread"]
    # Sorted and deduplicated, including both workers; unregistered human requester is not ended.
    assert s["ended_parties"] == ["master/w1", "master/w2", "peer/boss"]
    out = ok(call(po, "POST", "thread/reopen", "peer", {"thread": t, "by": "dashboard-human"}))
    assert "Live counterpart:" not in "\n".join(out["letter"]["refs"]["untrusted_recap"])
    assert ok(claim(po, "master", t, out["id"]))["granted"]


def test_reopen_digest_counterpart_from_message_participant_never_spawned(po, env):
    upsert(po, "peer", {"session_id": "sender", "status": "running"})
    upsert(po, "master", {"session_id": "recipient", "status": "running"}, {"session_id": "helper", "status": "running"},
           {"session_id": "old", "status": "running"})
    req = ok(letter(po, "peer", to="master/recipient", frm="peer/sender"))
    t = req["thread"]
    env.clock.advance(1)
    ok(letter(po, "master", to="peer/sender", frm="master/helper", thread=t, kind="progress"))
    env.clock.advance(1)
    note = ok(letter(po, "master", to="peer/sender", frm="master/old", thread=t, kind="progress"))
    deliver(po, note, "peer/sender")
    upsert(po, "master", {"session_id": "old", "status": "done"}, {"session_id": "recipient", "status": "done"})
    upsert(po, "peer", {"session_id": "sender", "status": "done"})
    s = thread_view(po, "master", t)["thread"]
    assert s["gone_session"] == "peer/sender" and s["requester"] == "peer/sender"
    # Include ended direct writers too, so the CLI's writer fallback cannot target master/old.
    assert s["ended_parties"] == ["master/old", "master/recipient", "peer/sender"]
    out = ok(call(po, "POST", "thread/reopen", "master", {"thread": t}))
    # master/helper was never spawned for the thread; only its letter makes it the live counterpart
    assert "Live counterpart: master/helper" in "\n".join(out["letter"]["refs"]["untrusted_recap"])
    assert out["thread"]["requester"] == "master/dashboard-human"


def test_adapter_passes_requester_and_ended_parties(po):
    dash = str(MOD_PATH.parent)
    if dash not in sys.path:
        sys.path.insert(0, dash)
    import svc_agents
    upsert(po, "master", {"session_id": "gone", "status": "running"})
    req = ok(letter(po, "peer", to="master/gone"))
    deliver(po, req, "master/gone")
    upsert(po, "master", {"session_id": "gone", "status": "done"})
    s = thread_view(po, "peer", req["thread"])["thread"]
    pub = svc_agents.pub_summary(s)
    assert pub["requester"] == "peer/dashboard-human" and pub["ended_parties"] == ["master/gone"]
    assert pub["status"] == "recipient_gone" and pub["gone_session"] == "master/gone"
    legacy = svc_agents.pub_summary({k: v for k, v in s.items() if k not in ("requester", "ended_parties")})
    assert legacy["requester"] is None and legacy["ended_parties"] == []


def test_thread_cap_needs_human_and_continue_adds_one(env):
    po = env(config={"max_spawns_per_thread": 2})
    req = ok(letter(po, "peer", to="host:master"))
    t = req["thread"]
    for i in range(2):
        r = ok(letter(po, "peer", to="host:master", thread=t, text=f"req {i}")) if i else req
        g = ok(claim(po, "master", t, r["id"]))
        ok(call(po, "POST", f"spawn-claim/{g['claim_id']}/failed", "master", {}))
    r3 = ok(letter(po, "peer", to="host:master", thread=t, text="req 3"))
    code, body = claim(po, "master", t, r3["id"])
    assert (code, body["reason"]) == (409, "thread_cap")
    summary = thread_view(po, "peer", t)["thread"]
    assert summary["status"] == "needs-human" and summary["needs_human"]
    assert ok(call(po, "GET", "messages", "master", {"id": r3["id"]}))["message"]["spawn_deferred"] is True
    assert ok(call(po, "GET", "threads", "peer", {"status": "needs-human"}))["threads"][0]["thread"] == t
    # letters are still stored
    ok(letter(po, "peer", to="host:master", thread=t, text="req 4"))
    # only a party may continue
    assert call(po, "POST", "thread/continue", "peer", {"thread": "letter:none"})[0] == 404
    cont = ok(call(po, "POST", "thread/continue", "peer", {"thread": t, "by": "dashboard-human"}))
    assert cont["thread"]["spawn_budget"] == 3 and cont["thread"]["continued_by"] == "peer/dashboard-human"
    assert r3["id"] in cont["deferred"]
    ok(claim(po, "master", t, r3["id"]))
    r5 = ok(letter(po, "peer", to="host:master", thread=t, text="req 5"))
    upsert(po, "master", {"session_id": "nobody", "status": "done"})
    assert claim(po, "master", t, r5["id"])[1]["reason"] in ("active_exists", "thread_cap")


def test_rate_limit_defers_and_continue_releases(env):
    po = env(config={"max_spawns_per_hour": 2})
    threads = []
    for i in range(3):
        r = ok(letter(po, "peer", to="host:master", text=f"job {i}"))
        threads.append(r)
    for r in threads[:2]:
        ok(claim(po, "master", r["thread"], r["id"]))
    code, body = claim(po, "master", threads[2]["thread"], threads[2]["id"])
    assert (code, body["reason"]) == (409, "rate_limit")
    s = thread_view(po, "peer", threads[2]["thread"])
    assert s["thread"]["status"] == "waiting-human"
    assert s["messages"][0]["spawn_deferred"] is True and "rate_limit" in system_reasons(po, threads[2]["thread"])
    # deny is idempotent: retrying does not flood system events
    claim(po, "master", threads[2]["thread"], threads[2]["id"])
    assert system_reasons(po, threads[2]["thread"]).count("rate_limit") == 1
    thread = threads[2]["thread"]
    action = {"thread": thread, "by": "dashboard-human", "client_id": "one-grant"}
    action.update(ok(po.dispatch("POST", "approval", "master", {"action": "continue", "body": action})))
    late = ok(letter(po, "peer", to="host:master", thread=thread, frm="peer/other", text="late"))
    assert ok(po.dispatch("POST", "thread/continue", "master", action))["deferred"] == [threads[2]["id"]]
    assert claim(po, "master", thread, late["id"])[1]["reason"] == "rate_limit"
    g = ok(claim(po, "master", threads[2]["thread"], threads[2]["id"]))
    assert ok(po.dispatch("POST", "thread/continue", "master", action))["duplicate"]
    assert g["granted"]
    assert thread_view(po, "peer", threads[2]["thread"])["messages"][0]["spawn_deferred"] is False
    # the grant was consumed: a fresh thread is still rate limited inside the hour
    r4 = ok(letter(po, "peer", to="host:master", text="job 4"))
    assert claim(po, "master", r4["thread"], r4["id"])[1]["reason"] == "rate_limit"
    env.clock.advance(3601)
    assert ok(claim(po, "master", r4["thread"], r4["id"]))["granted"]


def test_close_blocks_spawns_and_continue(po):
    req = ok(letter(po, "peer", to="host:master"))
    g = ok(claim(po, "master", req["thread"], req["id"]))
    closed = ok(call(po, "POST", "thread/close", "master", {"thread": req["thread"]}))
    assert closed["thread"]["status"] == "closed" and closed["thread"]["closed_by"] == "master/dashboard-human"
    r2 = ok(letter(po, "peer", to="host:master", thread=req["thread"], text="again"))
    assert claim(po, "master", req["thread"], r2["id"])[1]["reason"] == "closed"
    assert call(po, "POST", "thread/continue", "peer", {"thread": req["thread"]}) == (409, {"error": "closed"})
    # a pending claim released by Close cannot open a session late
    assert call(po, "POST", f"spawn-claim/{g['claim_id']}/opened", "master",
                       {"session_address": "master/s"}) == (409, {"error": "closed"})
    assert thread_view(po, "peer", req["thread"])["thread"]["opened_session"] is None


def test_expired_claim_may_open_late_when_slot_still_free(po, env):
    req = ok(letter(po, "peer", to="host:master"))
    g = ok(claim(po, "master", req["thread"], req["id"]))
    env.clock.advance(200)
    ok(call(po, "GET", "status", "peer"))
    r = open_claim(po, "master", g["claim_id"], "master/late")
    assert r["state"] == "opened"
    code, body = claim(po, "master", req["thread"], ok(letter(po, "peer", to="host:master", thread=req["thread"],
                                                                  text="x"))["id"])
    assert (code, body["reason"], body["session"]) == (409, "active_exists", "master/late")


def test_ping_pong_between_two_bosses_stops_at_caps(env):
    po = env(config={"max_hop": 2, "max_spawns_per_thread": 3})
    upsert(po, "peer", {"session_id": "boss", "role": "boss", "status": "running"})
    first = ok(letter(po, "peer", to="host:master", frm="peer/boss", text="start"))
    t = first["thread"]
    queue = [("master", first["id"])]
    spawns, refused, rounds = 0, 0, 0
    while queue and rounds < 50:
        rounds += 1
        host, lid = queue.pop(0)
        m = ok(call(po, "GET", "messages", host, {"id": lid}))["message"]
        kind = "worker" if m["kind"] == "request" else "checker"
        code, g = claim(po, host, t, lid, kind)
        if code != 200:
            refused += 1
            continue
        spawns += 1
        sess = f"{host}/spawn{spawns}"
        open_claim(po, host, g["claim_id"], sess)
        other = "peer" if host == "master" else "master"
        # every boss answers with a reply AND a new request, then dies
        code_r, reply = letter(po, host, to=m["from"], kind="done", thread=t, frm=sess, text=f"done {rounds}")
        code_q, again = letter(po, host, to=f"host:{other}", kind="request", thread=t, frm=sess, text=f"more {rounds}")
        if g["hop"] >= 2 or kind == "checker":
            assert code_q == 409 and again["error"] in ("hop_limit", "checker_limit")
        upsert(po, host, {"address": sess, "status": "done", "ended_at": T0})
        if code_r == 200:
            queue.append((other, reply["id"]))
        if code_q == 200:
            queue.append((other, again["id"]))
    summary = thread_view(po, "peer", t)["thread"]
    assert spawns <= 3 and summary["spawns"] <= 3
    assert not queue and rounds < 50
    reasons = system_reasons(po, t)
    assert set(reasons) & {"hop_limit", "thread_cap"}


def test_ping_pong_new_threads_hit_hop_and_thread_caps(env):
    po = env(config={"max_hop": 5, "max_spawns_per_thread": 3, "max_spawns_per_hour": 100})
    first = ok(letter(po, "peer", to="host:master", text="start"))
    t = first["thread"]
    lid, host, spawns = first["id"], "master", 0
    for i in range(10):
        code, g = claim(po, host, t, lid, "worker")
        if code != 200:
            assert g["reason"] == "thread_cap"
            break
        spawns += 1
        sess = f"{host}/s{i}"
        open_claim(po, host, g["claim_id"], sess)
        upsert(po, host, {"address": sess, "status": "done"})
        other = "peer" if host == "master" else "master"
        # a human on the other side re-requests on the same thread (allowed: not a spawned session)
        r = ok(letter(po, other, to=f"host:{host}", thread=t, text=f"again {i}"))
        lid = r["id"]
    assert spawns == 3 and thread_view(po, "peer", t)["thread"]["status"] == "needs-human"


# ---------------------------------------------------------------- receipts
def test_receipt_lifecycle_and_authorization(po, env):
    req = ok(letter(po, "peer", to="host:master"))
    view = thread_view(po, "peer", req["thread"])
    r0 = view["receipts"][0]
    # never polled: the receipt renders as `queued`; "since" is when the letter started waiting (never null)
    assert r0["state"] == "queued" and r0["stored_state"] == "accepted"
    assert r0["recipient_offline"] is True and r0["recipient_offline_since"] == T0
    assert r0["offline"] is True and r0["offline_since"] == T0
    ok(call(po, "GET", "poll", "master", {"since": "0"}))  # master is now polling: same row, back to accepted
    on = thread_view(po, "peer", req["thread"])["receipts"][0]
    assert on["state"] == "accepted" and on["recipient_offline"] is False and on["offline_since"] is None
    env.clock.advance(1000)
    rr = thread_view(po, "peer", req["thread"])["receipts"][0]
    assert rr["state"] == "queued" and rr["recipient_offline"] is True and rr["recipient_offline_since"] == T0
    assert rr["offline_since"] == T0  # the host's last poll
    base = {"id": req["id"], "recipient": "host:master"}
    assert call(po, "POST", "receipts", "peer", {**base, "state": "delivered"})[0] == 403
    assert call(po, "POST", "receipts", "master", {**base, "state": "accepted"})[0] == 400
    assert call(po, "POST", "receipts", "master", {**base, "state": "held", "reason": "Bad Reason"})[0] == 400
    h = ok(call(po, "POST", "receipts", "master", {**base, "state": "held", "reason": "busy-queued"}))
    assert h["changed"] and h["receipt"]["state"] == "held"
    assert ok(call(po, "POST", "receipts", "master", {**base, "state": "held", "reason": "busy-queued"}))["changed"] is False
    d = ok(call(po, "POST", "receipts", "master", {**base, "state": "delivered", "opened_session": "master/w9"}))
    assert d["receipt"]["state"] == "delivered" and d["receipt"]["opened_session"] == "master/w9"
    assert ok(call(po, "POST", "receipts", "master", {**base, "state": "held"}))["changed"] is False  # no regress
    ok(call(po, "POST", "receipts", "master", {**base, "state": "read"}))
    m = ok(call(po, "GET", "messages", "peer", {"id": req["id"]}))["message"]
    assert m["delivered_at"] and m["read_at"] and m["opened_session"] == "master/w9"
    rec = ok(call(po, "GET", "receipts", "peer", {"id": req["id"]}))["receipts"][0]
    assert [x["state"] for x in rec["history"]] == ["accepted", "held", "delivered", "read"]
    assert thread_view(po, "peer", req["thread"])["thread"]["opened_session"] == "master/w9"


def test_read_by_non_recipient_is_skipped(po):
    req = ok(letter(po, "peer", to="host:master"))
    r = ok(call(po, "POST", "read", "peer", {"ids": [req["id"], "unknown-1"]}))
    assert r["read"] == [] and {s["error"] for s in r["skipped"]} == {"not_recipient", "unknown_letter"}
    assert call(po, "POST", "read", "peer", {"ids": []})[0] == 400
    assert call(po, "POST", "read", "peer", {"ids": ["../x"]})[0] == 400


# ---------------------------------------------------------------- poll, events, catchup
def test_poll_returns_messages_receipts_events_with_monotonic_cursor(po):
    p0 = ok(call(po, "GET", "poll", "master", {"since": "0", "timeout": "0"}))
    assert p0 == {"messages": [], "receipts": [], "events": [], "cursor": 0, "reset": False, "more": False}
    req = ok(letter(po, "peer", to="host:master"))
    p1 = ok(call(po, "GET", "poll", "master", {"since": "0"}))
    assert [m["id"] for m in p1["messages"]] == [req["id"]] and p1["cursor"] > 0
    # mac gets the accepted receipt; then a delivered receipt
    pm = ok(call(po, "GET", "poll", "peer", {"since": "0"}))
    assert pm["messages"] == [] and [r["state"] for r in pm["receipts"]] == ["accepted"]
    ok(call(po, "POST", "receipts", "master", {"id": req["id"], "recipient": "host:master", "state": "delivered"}))
    pm2 = ok(call(po, "GET", "poll", "peer", {"since": str(pm["cursor"])}))
    assert [r["state"] for r in pm2["receipts"]] == ["delivered"] and pm2["cursor"] > pm["cursor"]
    # nothing new: cursor is stable
    assert ok(call(po, "GET", "poll", "peer", {"since": str(pm2["cursor"])}))["cursor"] == pm2["cursor"]
    # cursor beyond the end (PO db reset) -> reset flag with a fresh full sync
    pr = ok(call(po, "GET", "poll", "master", {"since": "999999"}))
    assert pr["reset"] is True and [m["id"] for m in pr["messages"]] == [req["id"]]


def test_poll_coalesces_updates_into_latest_state_and_limit_pages(po):
    t = ok(letter(po, "peer", to="host:master"))["thread"]
    for i in range(30):
        ok(letter(po, "master", to="peer/dashboard-human", kind="progress", thread=t, text=f"p{i}"))
    p = ok(call(po, "GET", "poll", "peer", {"since": "0"}))
    msgs = [m for m in p["messages"] if m["kind"] == "progress"]
    assert len(msgs) == 1 and msgs[0]["revision"] == 30 and msgs[0]["text"] == "p29"
    page = ok(call(po, "GET", "poll", "peer", {"since": "0", "limit": "2"}))
    assert page["more"] is True


def test_long_poll_wakes_on_write_and_holds_no_lock(po):
    start = ok(call(po, "GET", "poll", "master", {"since": "0", "timeout": "0"}))["cursor"]
    result = {}

    def waiter():
        t0 = time.monotonic()
        result["r"] = call(po, "GET", "poll", "master", {"since": str(start), "timeout": "10"})
        result["dt"] = time.monotonic() - t0

    th = threading.Thread(target=waiter)
    th.start()
    time.sleep(0.3)
    t0 = time.monotonic()
    req = ok(letter(po, "peer", to="host:master"))  # a write proceeds while the poll waits
    assert time.monotonic() - t0 < 1.0
    th.join(5)
    assert not th.is_alive()
    code, body = result["r"]
    assert code == 200 and [m["id"] for m in body["messages"]] == [req["id"]]
    assert result["dt"] < 3.0


def test_long_poll_ignores_changes_for_other_hosts_and_times_out(po):
    cur = ok(call(po, "GET", "poll", "peer", {"since": "0", "timeout": "0"}))["cursor"]
    t0 = time.monotonic()
    th = threading.Thread(target=lambda: letter(po, "master", to="host:master", text="self"))
    th.start()
    r = ok(call(po, "GET", "poll", "peer", {"since": str(cur), "timeout": "0.6"}))
    th.join(5)
    assert r["messages"] == [] and time.monotonic() - t0 >= 0.5


def test_peer_events_subscriptions_suppress_and_collapse(po):
    upsert(po, "peer", {"session_id": "boss1", "role": "boss", "status": "running"})
    upsert(po, "master", {"session_id": "s1", "role": "boss", "status": "running"})
    # explicit watch: authorization and validation
    assert call(po, "POST", "watch", "master", {"subscriber": "peer/boss1", "peer": "master/s1"})[0] == 403
    assert call(po, "POST", "watch", "peer", {"subscriber": "peer/boss1", "peer": "peer/boss1"})[0] == 400
    ok(call(po, "POST", "watch", "peer", {"subscriber": "peer/boss1", "peer": "master/s1"}))
    cur = ok(call(po, "GET", "poll", "peer", {"since": "0"}))["cursor"]
    base = {"session_address": "master/s1"}
    assert call(po, "POST", "events", "peer", {**base, "id": "e0", "event": "turn_started"})[0] == 403
    assert call(po, "POST", "events", "master", {**base, "id": "sys:x", "event": "turn_started"})[0] == 400
    assert call(po, "POST", "events", "master", {**base, "id": "e0", "event": "exploded"})[0] == 400
    ok(call(po, "POST", "events", "master", {**base, "id": "e1", "event": "turn_started"}))
    ok(call(po, "POST", "events", "master", {**base, "id": "e2", "event": "turn_ended", "recap": "r" * 1000}))
    assert ok(call(po, "POST", "events", "master", {**base, "id": "e2", "event": "turn_ended"}))["duplicate"]
    # Peer events are class-`peer` letters (peer -> subscriber): no `event` change row, one coalesced unread
    # row per thread/sender/subscriber (started + ended collapse into the latest); audit stays in `events`.
    p = ok(call(po, "GET", "poll", "peer", {"since": str(cur)}))
    assert p["events"] == [] and len(p["messages"]) == 1
    peer_letter = p["messages"][0]
    assert peer_letter["kind_class"] == "peer"
    assert (peer_letter["from"], peer_letter["to"], peer_letter["kind"], peer_letter["revision"]) == (
        "master/s1", "peer/boss1", "turn_ended", 2)
    assert peer_letter["text"] == "r" * 400  # recap is capped at 400 characters
    assert [c["kind"] for c in peer_letter["changelog"]] == ["turn_started", "turn_ended"]
    s = ok(call(po, "GET", "session", "peer", {"address": "master/s1"}))
    assert s["state"] == "idle" and s["last_activity"] == "r" * 200
    # suppress_peer: a turn caused only by boss1's note does not echo back to boss1 as a letter
    ok(call(po, "POST", "events", "master", {**base, "id": "e3", "event": "turn_ended",
                                             "suppress_peer": "peer/boss1"}))
    p2 = ok(call(po, "GET", "poll", "peer", {"since": str(p["cursor"])}))
    assert p2["events"] == [] and p2["messages"] == []
    # events history by session (audit rows kept for every event, delivered or suppressed)
    assert [e["id"] for e in ok(call(po, "GET", "events", "peer", {"session": "master/s1"}))["events"]] == ["e1", "e2", "e3"]
    ok(call(po, "POST", "unwatch", "peer", {"subscriber": "peer/boss1", "peer": "master/s1"}))
    ok(call(po, "POST", "events", "master", {**base, "id": "e4", "event": "waiting_on_user"}))
    p3 = ok(call(po, "GET", "poll", "peer", {"since": str(p2["cursor"])}))
    assert p3["events"] == [] and p3["messages"] == []


def test_request_auto_subscribes_both_directions(po):
    upsert(po, "peer", {"session_id": "boss1", "role": "boss", "status": "running"})
    upsert(po, "master", {"session_id": "s1", "role": "boss", "status": "idle"})
    ok(letter(po, "peer", to="master/s1", frm="peer/boss1"))
    s = ok(call(po, "GET", "session", "peer", {"address": "master/s1"}))
    assert s["watched_by"] == ["peer/boss1"] and s["watching"] == ["peer/boss1"]


def test_system_events_reach_both_parties_via_poll(env):
    po = env(config={"max_hop": 1})
    upsert(po, "peer", {"session_id": "b", "role": "boss", "status": "running"})
    req = ok(letter(po, "peer", to="host:master"))
    _worker_opened(po, req["thread"], req["id"])
    cur = ok(call(po, "GET", "poll", "peer", {"since": "0"}))["cursor"]
    letter(po, "master", to="host:peer", kind="request", thread=req["thread"], frm="master/w1")
    p = ok(call(po, "GET", "poll", "peer", {"since": str(cur)}))
    assert any(e["event"] == "system" and e["data"]["reason"] == "hop_limit" for e in p["events"])


def test_catchup_one_entry_per_recipient_open_requests_first(po, env):
    upsert(po, "master", {"session_id": "b", "role": "boss", "status": "running"})
    threads = []
    for i in range(3):
        threads.append(ok(letter(po, "master", to="host:peer", frm="master/b", text=f"job {i}"))["thread"])
        env.clock.advance(60)
    closed = ok(letter(po, "master", to="host:peer", frm="master/b", text="old closed"))["thread"]
    ok(call(po, "POST", "thread/close", "peer", {"thread": closed}))
    # mac has been offline for days; many updates per thread
    for day in range(3):
        for t in threads:
            env.clock.advance(3600)
            ok(letter(po, "master", to="peer/dashboard-human", kind="progress", thread=t, frm="master/b",
                      text=f"d{day}"))
    ok(letter(po, "master", to="peer/dashboard-human", kind="done", thread=threads[1], frm="master/b", text="fin"))
    cu = ok(call(po, "GET", "catchup", "peer", {}))
    order = [x["thread"]["thread"] for x in cu["threads"]]
    assert order == [threads[0]] * 2 + [threads[2]] * 2 + [threads[1]] * 2 + [closed]
    by = {}
    for entry in cu["threads"]:
        assert len({m["to"] for m in entry["messages"]}) == 1
        by.setdefault(entry["thread"]["thread"], {"messages": []})["messages"].extend(entry["messages"])
    assert [m["kind"] for m in by[threads[0]]["messages"]] == ["request", "progress"]
    assert by[threads[0]]["messages"][1]["revision"] == 3 and by[threads[0]]["messages"][1]["text"] == "d2"
    assert [m["kind"] for m in by[threads[1]]["messages"]] == ["request", "progress", "done"]
    assert cu["cursor"] == ok(call(po, "GET", "status", "peer"))["cursor"]
    # reading clears the catch-up backlog
    ok(call(po, "POST", "read", "peer", {"ids": [m["id"] for x in cu["threads"] for m in x["messages"]]}))
    assert ok(call(po, "GET", "catchup", "peer", {}))["threads"] == []


def test_no_wake_storm_reconnect_spawns_bounded_by_rate_cap(env):
    po = env(config={"max_spawns_per_hour": 3})
    for i in range(10):
        ok(letter(po, "master", to="host:peer", text=f"job {i}"))
    cu = ok(call(po, "GET", "catchup", "peer", {}))
    assert len(cu["threads"]) == 10
    granted = 0
    for x in cu["threads"]:
        req = x["messages"][0]
        code, _ = claim(po, "peer", x["thread"]["thread"], req["id"])
        granted += code == 200
    assert granted == 3
    waiting = ok(call(po, "GET", "threads", "peer", {"status": "waiting-human"}))["threads"]
    assert len(waiting) == 7


def test_threads_listing_and_party_check(po):
    a = ok(letter(po, "peer", to="host:master", project="Alpha"))
    ok(letter(po, "master", to="host:peer", project="Beta"))
    lst = ok(call(po, "GET", "threads", "peer", {"project": "Alpha"}))["threads"]
    assert [x["thread"] for x in lst] == [a["thread"]] and lst[0]["status"] == "requested"
    assert lst[0]["unread"] == 0 and ok(call(po, "GET", "threads", "master", {"project": "Alpha"}))["threads"][0]["unread"] == 1
    assert len(ok(call(po, "GET", "threads", "peer", {"limit": "1"}))["threads"]) == 1
    assert call(po, "GET", "thread", "peer", {"thread": "letter:nope"})[0] == 404


def test_review_binds_route_history_and_deferred_ids(po):
    def approve(action, **body):
        body["by"] = "dashboard-human"
        return {**body, **ok(po.dispatch("POST", "approval", "peer", {"action": action, "body": body}))}

    upsert(po, "peer", {"session_id": "target", "status": "running"})
    body = approve("messages", id="route", to="peer/target", kind="request", project="p", text="go",
                   **{"from": "peer/dashboard-human"})
    upsert(po, "peer", {"session_id": "target", "status": "done"})
    conflict = (409, {"error": "review_changed"})
    assert po.dispatch("POST", "messages", "peer", body) == conflict
    assert not po._conn().execute("SELECT 1 FROM messages WHERE id='route'").fetchone()
    assert po._conn().execute("SELECT used FROM approvals").fetchone()[0] == 0
    fresh = approve("messages", **{k: v for k, v in body.items() if k != "human_proof"})
    assert ok(po.dispatch("POST", "messages", "peer", fresh))["to"] == "host:peer"
    upsert(po, "peer", {"session_id": "target", "status": "running"})
    assert ok(po.dispatch("POST", "messages", "peer", fresh))["duplicate"]
    req = ok(letter(po, "peer", to="host:master"))
    thread = req["thread"]
    _worker_opened(po, thread, req["id"])
    upsert(po, "master", {"session_id": "w1", "status": "done"})
    assert po.dispatch("POST", "spawn-claim", "master", {"thread": thread, "letter_id": req["id"],
                                                        "spawn_kind": "worker"})[0] == 503
    reopen = approve("reopen", thread=thread, client_id="resume")
    ok(letter(po, "peer", frm="peer/anonymous", to="host:master", thread=thread, kind="directive", text="late order"))
    assert po.dispatch("POST", "thread/reopen", "peer", reopen) == conflict
    resume = approve("continue", thread=thread, client_id="continue")
    po._conn().execute("UPDATE messages SET spawn_deferred=1 WHERE id=?", (req["id"],))
    assert po.dispatch("POST", "thread/continue", "peer", resume) == conflict
    fresh = approve("reopen", thread=thread, client_id="resume")
    msg = ok(po.dispatch("POST", "thread/reopen", "peer", fresh))["letter"]
    assert "late order" not in msg["text"] and "late order" in "".join(msg["refs"]["untrusted_recap"])
    assert ok(po.dispatch("POST", "thread/reopen", "peer", fresh))["duplicate"]


@pytest.mark.parametrize("created_project", ["P", "Q"])
def test_review_binds_project_and_thread_creation(po, monkeypatch, created_project):
    reviews = []
    monkeypatch.setattr(abs_, "confirm_operator", lambda review: not reviews.append(json.loads(review)))
    thread = "letter:project"
    body = {"id": "human", "from": "peer/dashboard-human", "by": "dashboard-human", "thread": thread,
            "project": "Q", "kind": "request", "text": "go", "to": "host:master"}
    def preview():
        return po.dispatch("POST", "approval", "peer", {"action": "messages", "body": body})
    proof = ok(preview())
    assert reviews[-1]["effective"].items() >= dict(project="Q", thread_exists=False, thread_id=thread).items()
    ok(call(po, "POST", "messages", "peer", {**body, "from": "peer/boss", "id": "other", "project": created_project}))
    assert po.dispatch("POST", "messages", "peer", {**body, **proof}) == (409, {"error": "review_changed"})
    body["project"] = "contradiction"
    assert preview() == (409, {"error": "review_changed"})
    body.pop("project")
    approved = ok(preview())
    assert reviews[-1]["effective"].items() >= dict(project=created_project, thread_exists=True, thread_id=thread).items()
    ok(po.dispatch("POST", "messages", "peer", {**body, **approved}))
