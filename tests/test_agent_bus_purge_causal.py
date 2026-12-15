"""Causal finality through real dispatch and permanent, host-scoped purge.

Only schema/validation contracts inspect storage/responses beyond fixture setup;
finality assertions use purge ids, skip reasons and surviving threads, so the same
scenarios exercise git-extracted older stores without copying their predicates.
"""
from __future__ import annotations

import importlib.util
import random
import sqlite3
from pathlib import Path
from typing import Any

import pytest

spec = importlib.util.spec_from_file_location(
    "causal_store", Path(__file__).resolve().parents[1] / "dashboard/agent_bus_store.py")
store = importlib.util.module_from_spec(spec)
spec.loader.exec_module(store)
store.confirm_operator = lambda review: True

T = 1_800_000_000.0
ABSENT = object()


class History:
    def __init__(self, po: Any, clock: list[float]) -> None:
        self.po, self.clock = po, clock
        self.po._mail_keys = {"master": "a" * 64}
        self.thread = ""
        self.serial = 0

    def call(self, route: str, body: dict, host: str = "master") -> dict:
        if route == "thread/close" and hasattr(self.po, "_approve"):
            body["by"] = "dashboard-human"
            body.update(self.po._approve(host, {"action": "close", "body": body})[1])
        if route.startswith("spawn-claim"):
            body = dict(body, mail_proof=store.route_proof("a" * 64, host, route, body))
        code, result = self.po.dispatch("POST", route, host, body)
        assert code == 200, (route, code, result)
        return result

    def upsert(self, **fields: Any) -> None:
        self.call("sessions/upsert", {"batch": [{"session_id": "worker", **fields}]})

    def setup(self, *, register: bool = True) -> None:
        self.clock[0] = T - 90000
        message = self.call("messages", {"id": "request", "to": "host:master",
                            "kind": "request", "text": "fixture", "project": "fixture"}, "peer")
        self.thread = message["thread"]
        claim = self.call("spawn-claim", {"thread": self.thread, "letter_id": "request",
                                          "spawn_kind": "worker"})
        self.call(f"spawn-claim/{claim['claim_id']}/opened", {"session_address": "master/worker"})
        self.call("thread/close", {"thread": self.thread}, "peer")
        self.clock[0] = T
        if register:
            self.upsert(status="done", state="ended", ended_at=T, last_seen=T - 10, origin="hook")

    def event(self, offset: float, event: str, epoch: Any = ABSENT,
              *, ident: str | None = None, **fields: Any) -> None:
        self.clock[0] = T + offset
        self.serial += 1
        body = {"id": ident or f"event-{self.serial}", "session_address": "master/worker",
                "event": event, "thread": self.thread, **fields}
        if epoch is not ABSENT:
            body["epoch"] = epoch
        self.call("events", body)

    def unread_guard(self) -> None:
        # As in REVIEW6b's guard probe: isolate unread finality after lifecycle
        # redirection, without fabricating session/event evidence.
        self.po._conn().execute("DELETE FROM thread_sessions WHERE thread=?", (self.thread,))
        self.po._conn().execute("UPDATE messages SET to_addr='master/worker', delivered_at=NULL, "
                                "read_at=NULL WHERE thread=?", (self.thread,))

    def purge(self, offset: float, reason: str | None = "live_origin") -> None:
        self.clock[0] = T + offset
        result = self.po.purge_threads([self.thread], host="peer", dry_run=False)
        assert [r["thread"] for r in result["purged"]] == ([] if reason else [self.thread]), result
        assert [(r["thread"], r["reason"]) for r in result["skipped"]] == (
            [(self.thread, reason)] if reason else []), result
        remaining = [r[0] for r in self.po._conn().execute("SELECT thread FROM threads")]
        assert remaining == ([self.thread] if reason else [])


@pytest.fixture
def history(tmp_path: Path):
    clock = [T - 90000]
    po = store.PostOffice(tmp_path / "fixture.db", clock=lambda: clock[0])
    po._known_hosts = lambda: {"peer": "x", "master": "y"}
    h = History(po, clock)
    h.setup()
    yield h
    po.close()


SHAPES = ["late_semantic_end", "exact_duplicate_end", "start_before_equal_end",
          "end_before_equal_start", "pruned_resume", "late_end_undelivered",
          "directory_rewrites_resume", "pruned_duplicate_end", "review7", "review8",
          "resumed_and_ended_again"]


@pytest.mark.parametrize("number", range(1, 12), ids=[f"L{i}-{s}" for i, s in enumerate(SHAPES, 1)])
def test_legacy_parity(history: History, number: int) -> None:
    run_shape(history, number, tagged=False)


@pytest.mark.parametrize("number", range(1, 12), ids=[f"C{i}-{s}" for i, s in enumerate(SHAPES, 1)])
def test_causal_parity_and_release(history: History, number: int) -> None:
    run_shape(history, number, tagged=True)


def run_shape(h: History, number: int, *, tagged: bool) -> None:
    old, resumed = (10, 11) if tagged else (ABSENT, ABSENT)
    if number in (1, 2, 6, 7, 8):
        h.event(1, "session_ended", old, ident="original-end")
        h.event(2, "turn_started", resumed)
        if number == 8:
            # Default cap=200: the original end is gone before exact-id replay.
            for i in range(200):
                h.event(3 + i, "turn_started", resumed)
        if number != 7:
            h.event(203 if number == 8 else 3, "session_ended", old,
                    ident="original-end" if number in (2, 8) else "delayed-old-end")
        if number == 6:
            h.unread_guard()
        if number == 7:
            # ended_at NULL short-circuits even with tagged work, exactly as main.
            h.upsert(status="done", ended_at=None)
        h.purge(90000, None if number == 7 else "undelivered" if number == 6 else "live_origin")
    elif number in (3, 4):
        if number == 3:
            h.event(0, "turn_started", old)
            h.event(0, "session_ended", old)
        else:
            h.event(0, "session_ended", old)
            h.event(0, "turn_started", resumed)
        h.purge(90000, None if number == 3 else "live_origin")
    elif number == 5:
        h.event(1, "session_ended", old)
        h.event(2, "turn_started", resumed)
        # Prune the resume with earlier-run start evidence. Busy/last_seen survives
        # on legacy; the durable seen watermark must survive on causal history.
        h.po.cfg["events_keep_per_session"] = 1
        h.event(3, "turn_started", old)
        h.purge(90000)
        if tagged:
            h.upsert(status="done", state="ended", last_seen=T - 10, ended_at=T)
            h.purge(90001)
    elif number == 9:
        # REVIEW7: old Stop +0.7, old asynchronous end +2, resume +1.
        h.event(0.7, "turn_ended", old)
        if tagged:
            h.event(1, "turn_started", resumed)
        h.event(2, "session_ended", old)
        h.purge(3)
        h.purge(86403)
    elif number == 10:
        # REVIEW8: a new tool-free turn's recap, then the OLD asynchronous end.
        h.event(10, "turn_ended", resumed, recap="NEW resumed turn completed after the stored end")
        h.event(20, "session_ended", old)
        h.purge(3620)
        h.purge(90020)
    else:
        # RESULT9 S4: stored end is still the FIRST run's host timestamp.
        h.event(0.06, "session_ended", old)
        h.event(0.43, "turn_ended", old)
        h.event(47.18, "turn_started", resumed)
        h.event(59.85, "turn_ended", resumed)
        h.purge(60)  # the second run is still open
        h.event(61.15, "session_ended", resumed)
        h.event(62.45, "turn_ended", resumed)
        h.event(99.54, "session_ended", resumed)
        h.purge(361.14)
        h.purge(361.15, None if tagged else "live_origin")


@pytest.mark.parametrize("settle", [300, 17], ids=["default", "configured"])
def test_R1_cli_settle_boundary(history: History, settle: int) -> None:
    h = history
    if settle != 300:
        h.po.cfg["purge_settle_s"] = settle
    h.event(-5, "turn_started", 10)
    h.event(0.7, "turn_ended", 10)
    h.event(2, "session_ended", 10)
    h.purge(2 + settle - 1)
    h.purge(2 + settle, None)


def test_R2_dashboard_chat_registry_removal(history: History) -> None:
    h = history
    h.clock[0] = T - 20
    h.upsert(origin="chat", status="idle", state="idle", ended_at=None)
    h.event(-5, "turn_started", 10)
    h.clock[0] = T
    h.upsert(origin="hook", status="done", ended_at=T, last_seen=T - 10)
    # D2a peer/746d0c4e: final turn +0.511326; removal almost four hours later.
    h.event(0.511326, "turn_ended", 10)
    h.event(14369.547524, "session_ended", 10)
    h.purge(14669.547524, None)


def test_R3_end_only_d2a(history: History) -> None:
    # D2a peer/6a890c00: no post-end non-end event; receipt alone pinned main.
    history.event(1.3, "session_ended", 10)
    history.purge(301.3, None)


def test_R4_out_of_order_completion_cannot_revive_state(history: History) -> None:
    history.event(1, "session_ended", 10)
    history.event(2, "turn_ended", 10)
    history.purge(301, None)


def test_S1_tagged_work_untagged_end(history: History) -> None:
    history.event(1, "turn_started", 11)
    history.event(2, "session_ended")
    history.purge(90000)


def test_S2_untagged_evidence_still_protects(history: History) -> None:
    history.event(-5, "turn_started", 10)
    history.event(1, "turn_ended", recap="legacy resumed work")
    history.event(2, "session_ended", 10)
    # Isolate retained untagged evidence from its redundant last_seen protection.
    history.upsert(last_seen=T - 10)
    history.purge(90000)


def test_S3_only_matching_end_finalizes(history: History) -> None:
    history.event(1, "turn_started", 11)
    history.event(2, "session_ended", 10)
    history.purge(90000)
    history.event(90001, "session_ended", 11)
    history.purge(90300)
    history.purge(90301, None)


def test_S4_old_end_new_id(history: History) -> None:
    history.event(1, "session_ended", 10, ident="first")
    history.event(2, "turn_started", 11)
    history.event(3, "session_ended", 10, ident="replayed-new-id")
    history.purge(90000)


@pytest.mark.parametrize("epoch", [True, False, -1, 0, 10.0, "10", 2**62, 2**62 + 1, None],
                         ids=["true", "false", "negative", "zero", "float", "string", "limit", "over", "null"])
def test_S5_invalid_epoch(history: History, epoch: Any) -> None:
    code, _ = history.po.dispatch("POST", "events", "master", {
        "id": "invalid", "session_address": "master/worker", "event": "session_ended", "epoch": epoch})
    assert code == 400


def test_S5_absent_epoch_accepted(history: History) -> None:
    history.event(0, "session_ended")
    history.purge(90000, None)


def test_S6_v6_migration_preserves_historical_pin(tmp_path: Path) -> None:
    path = tmp_path / "migration.db"
    with sqlite3.connect(path) as c:
        for migration in store.MIGRATIONS[:6]:
            for statement in migration:
                c.execute(statement)
        c.execute("INSERT INTO sessions(address,host,session_id,status,state,ended_at,last_seen,updated_at) "
                  "VALUES ('master/worker','master','worker','done','ended',?,?,?)", (T, T + 2, T + 2))
        for ident, event, at in (("old-stop", "turn_ended", T + 0.7), ("old-end", "session_ended", T + 2)):
            c.execute("INSERT INTO events(id,host,session_address,event,created_at) "
                      "VALUES (?,'master','master/worker',?,?)", (ident, event, at))
        c.execute("PRAGMA user_version=6")
        before_session = c.execute("SELECT * FROM sessions").fetchall()
        before_events = c.execute("SELECT * FROM events ORDER BY id").fetchall()
        event_columns = [r[1] for r in c.execute("PRAGMA table_info(events)")]
    clock = [T + 90000]
    po = store.PostOffice(path, clock=lambda: clock[0])
    po._known_hosts = lambda: {"peer": "x", "master": "y"}
    try:
        c = po._conn()
        # Additive migration only: no historical session or event value is rewritten.
        assert c.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
        assert [tuple(r) for r in c.execute("SELECT * FROM sessions")] == before_session
        assert [tuple(r) for r in c.execute(f"SELECT {','.join(event_columns)} FROM events ORDER BY id")] == before_events
        assert [r[0] for r in c.execute("SELECT epoch FROM events")] == [None, None]
        h = History(po, clock)
        h.setup(register=False)
        # Opening the old claim is fixture setup, so end it through the real directory.
        h.upsert(status="done")
        h.purge(90000)
    finally:
        po.close()


def test_S7_duplicate_id_different_epoch_changes_nothing(history: History) -> None:
    history.event(1, "turn_started", 11)
    history.event(2, "session_ended", 10, ident="end")
    history.event(3, "session_ended", 11, ident="end")
    history.upsert(last_seen=T - 10)
    history.purge(90000)
    history.event(90001, "session_ended", 11, ident="actual-end")
    history.purge(90301, None)


def test_S8_epoch_before_session_registration(tmp_path: Path) -> None:
    clock = [T - 90000]
    po = store.PostOffice(tmp_path / "unregistered.db", clock=lambda: clock[0])
    po._known_hosts = lambda: {"peer": "x", "master": "y"}
    try:
        h = History(po, clock)
        h.setup(register=False)
        h.event(-2, "turn_started", 11)
        h.event(-1, "session_ended", 10)
        h.upsert(status="done", state="ended", ended_at=T, last_seen=T - 10)
        # All event timestamps predate the host end: only durable epochs protect.
        h.purge(90000)
        h.event(90001, "session_ended", 11)
        h.purge(90301, None)
    finally:
        po.close()


@pytest.mark.parametrize("tagged", [False, True], ids=["legacy", "tagged"])
def test_S9_direct_sql_last_seen_protects(history: History, tagged: bool) -> None:
    if tagged:
        history.event(-2, "turn_started", 10)
        history.event(-1, "session_ended", 10)
    history.po._conn().execute("UPDATE sessions SET status='done', state='ended', last_seen=? "
                              "WHERE address='master/worker'", (T + 60,))
    history.purge(90000)


@pytest.mark.parametrize("replayed_epoch", [10, 9], ids=["same", "lower"])
def test_S10_replayed_end_does_not_restart_settle(history: History, replayed_epoch: int) -> None:
    history.event(-5, "turn_started", 10)
    history.event(2, "session_ended", 10, ident="first-end")
    history.event(202, "session_ended", replayed_epoch, ident="replayed-end")
    history.purge(301)
    history.purge(302, None)


def test_C12_end_alone_carries_open_work(history: History) -> None:
    history.event(1, "session_ended", 10, open_from=10)
    history.purge(1000)
    history.event(1001, "session_ended", 11)
    history.purge(1300)
    history.purge(1301, None)


@pytest.mark.parametrize("opened,closed,first_at,again_at", [
    (4, 3, T + 1, T + 1), (1, None, T + 1, T + 1001)])
def test_C13_open_watermarks(history: History, opened: int, closed: int | None,
                            first_at: float, again_at: float) -> None:
    history.event(1, "session_ended", 10, open_from=opened)
    row = history.po._conn().execute("SELECT * FROM session_epochs WHERE address='master/worker'").fetchone()
    assert row["ended"] == closed
    assert row["seen"] == opened
    assert row["ended_seen_at"] == first_at
    assert history.po._conn().execute("SELECT epoch FROM events WHERE id='event-1'").fetchone()[0] == 10
    history.purge(1000)
    history.event(1001, "session_ended", 2, open_from=1)
    again = history.po._conn().execute("SELECT * FROM session_epochs").fetchone()
    assert dict(again) == {**dict(row), "ended_seen_at": again_at}


@pytest.mark.parametrize("fields", [
    {"epoch": 10, "open_from": v} for v in (True, False, "4", 0, -1, 11, None, 4.0)
] + [{"open_from": 1}, {"epoch": 10, "open_from": 4, "event": "turn_started"}])
def test_C14_invalid_open_from_is_atomic(history: History, fields: dict) -> None:
    history.event(0, "session_ended", 2)
    c = history.po._conn()
    before = [dict(r) for r in c.execute("SELECT * FROM session_epochs")]
    events = [dict(r) for r in c.execute("SELECT * FROM events")]
    code, _ = history.po.dispatch("POST", "events", "master", {
        "id": "invalid", "session_address": "master/worker", "event": "session_ended", **fields})
    assert code == 400
    assert [dict(r) for r in history.po._conn().execute("SELECT * FROM session_epochs")] == before
    assert [dict(r) for r in history.po._conn().execute("SELECT * FROM events")] == events


def test_C14_duplicate_open_from_changes_nothing(history: History) -> None:
    history.event(0, "session_ended", 10, ident="known")
    c = history.po._conn()
    before = [dict(r) for r in c.execute("SELECT * FROM session_epochs")]
    result = history.call("events", {"id": "known", "session_address": "master/worker",
                                    "event": "session_ended", "epoch": 20, "open_from": 11})
    assert result["duplicate"] is True
    assert [dict(r) for r in history.po._conn().execute("SELECT * FROM session_epochs")] == before
    history.purge(1000, None)


def test_C15_seeded_hub_monotonicity(tmp_path: Path) -> None:
    rng = random.Random(1215)
    for case in range(120):
        histories = []
        for name in ("open", "plain"):
            clock = [T]
            po = store.PostOffice(tmp_path / f"{case}-{name}.db", clock=lambda clock=clock: clock[0])
            po._known_hosts = lambda: {"peer": "fixture", "master": "fixture"}
            h = History(po, clock)
            h.setup()
            histories.append(h)
        prior = []
        try:
            for step in range(24):
                if prior and rng.random() < .2:
                    body = rng.choice(prior)
                else:
                    body = {"id": f"evt-{step}", "session_address": "master/worker",
                            "event": rng.choice(["turn_started", "turn_ended", "session_ended"])}
                    if rng.random() < .85:
                        body["epoch"] = rng.randint(1, 20)
                        if body["event"] == "session_ended" and rng.random() < .7:
                            body["open_from"] = rng.randint(1, body["epoch"])
                    prior.append(body)
                at = T + step * 1000  # let earlier windows settle before the next arrival
                for index, h in enumerate(histories):
                    h.clock[0] = at
                    h.call("events", {k: v for k, v in body.items() if index == 0 or k != "open_from"})
                    h.upsert(status="done", state="ended", ended_at=T, last_seen=T - 10)
                for delay in (1, 300, 1000):
                    finals = [store._final_end(h.po._conn(), "master/worker", at + delay, 300)
                              for h in histories]
                    assert not finals[0] or finals[1], (case, step, delay, prior)
        finally:
            for h in histories:
                h.po.close()


@pytest.mark.parametrize("opened", [5, 1], ids=["C16", "C16b-existing"])
def test_C16_wire_epoch_restarts_settle(history: History, opened: int) -> None:
    history.event(1, "session_ended", 10)
    history.event(1000, "session_ended", 20, open_from=opened)
    row = history.po._conn().execute("SELECT ended,seen,ended_seen_at FROM session_epochs").fetchone()
    history.purge(1001)  # exercise the destructive path before checking the watermarks
    assert tuple(row) == (10, opened, T + 1000)
    history.purge(1000 + history.po.cfg["purge_settle_s"], None)


def test_C16b_fresh_zero_cap(history: History) -> None:
    history.event(1000, "session_ended", 20, open_from=1)
    row = history.po._conn().execute("SELECT ended,seen,ended_seen_at FROM session_epochs").fetchone()
    assert tuple(row) == (None, 1, T + 1000)
    history.purge(1001)
    history.purge(1000 + history.po.cfg["purge_settle_s"])


@pytest.mark.parametrize("rollback", [False, True], ids=["monotone", "clock-steps"])
def test_C17_seeded_wire_timestamp_monotonicity(tmp_path: Path, rollback: bool) -> None:
    rng = random.Random(1317)
    arrivals = random.Random(1417)
    for case in range(300):
        clock = [T]
        po = store.PostOffice(tmp_path / f"wire-{case}.db", clock=lambda: clock[0])
        po._known_hosts = lambda: {"peer": "fixture", "master": "fixture"}
        h = History(po, clock)
        h.setup()
        # M is BASE's wire high-water spec, not an implementation of N's upsert.
        maximum, baseline_at, opened = 0, None, 0
        try:
            for step in range(16):
                event = rng.choice(["session_ended", "session_ended", "turn_started", "turn_ended"])
                epoch = rng.randint(1, 40)
                fields = {}
                if event == "session_ended" and rng.random() < .75:
                    fields["open_from"] = rng.randint(1, epoch)
                    opened = max(opened, fields["open_from"])
                before = po._conn().execute("SELECT * FROM session_epochs").fetchone()
                at = arrivals.randint(1, 16000) if rollback else 1 + step * 1000
                h.event(at, event, epoch, **fields)
                row = po._conn().execute("SELECT * FROM session_epochs").fetchone()
                if event == "session_ended":
                    if epoch > maximum:
                        baseline_at = T + at
                        assert before is None or before["ended"] is None or epoch > before["ended"]
                        assert row["ended_seen_at"] >= baseline_at, (case, step, epoch, maximum)
                    maximum = max(maximum, epoch)
                    assert row["ended_seen_at"] >= baseline_at
                    # A8' permits extra resets below M, but never at/below N's stored ended.
                    if before is not None and before["ended"] is not None and epoch <= before["ended"]:
                        assert row["ended_seen_at"] == before["ended_seen_at"]
                    else:
                        previous_at = before["ended_seen_at"] if before is not None else None
                        assert row["ended_seen_at"] == (T + at if previous_at is None else max(previous_at, T + at))
                    assert (row["ended"] or 0) <= maximum
                    assert (row["seen"] or 0) >= opened
        finally:
            po.close()


@pytest.mark.parametrize("capped", [True, False], ids=["capped", "plain-stricter-than-BASE"])
def test_C18_clock_rollback_keeps_settle_window(history: History, capped: bool) -> None:
    history.event(1000, "session_ended", 100 if capped else 20, **({"open_from": 11} if capped else {}))
    history.event(1, "session_ended", 20 if capped else 30)
    stamp = history.po._conn().execute("SELECT ended_seen_at FROM session_epochs").fetchone()[0]
    history.clock[0] = T + 301
    result = history.po.purge_threads([history.thread], host="peer", dry_run=False)
    # Plain ends deliberately hold longer than BASE, which stores T+1 after this clock step.
    assert (stamp, [r["thread"] for r in result["purged"]],
            [(r["thread"], r["reason"]) for r in result["skipped"]]) == (
                T + 1000, [], [(history.thread, "live_origin")])
    history.purge(1300, None)


@pytest.mark.parametrize("capped", [False, True], ids=["plain", "capped"])
def test_C19_negative_monotone_clock_has_no_zero_floor(tmp_path: Path, capped: bool) -> None:
    clock = [-101.0]
    po = store.PostOffice(tmp_path / "negative.db", clock=lambda: clock[0])
    po._known_hosts = lambda: {"peer": "fixture", "master": "fixture"}
    h = History(po, clock)
    try:
        h.upsert(status="done", state="ended", ended_at=-101, last_seen=-102)
        clock[0] = -100
        h.call("events", {"id": "start", "session_address": "master/worker",
                          "event": "turn_started", "epoch": 1})
        before = po._conn().execute("SELECT * FROM session_epochs").fetchone()
        assert (before["seen"], before["ended"], before["ended_seen_at"]) == (1, None, None)
        clock[0] = -99
        h.call("events", {"id": "end", "session_address": "master/worker",
                          "event": "session_ended", "epoch": 2, **({"open_from": 2} if capped else {})})
        row = po._conn().execute("SELECT * FROM session_epochs").fetchone()
        assert row["ended_seen_at"] == -99
        assert (row["ended"], row["seen"]) == ((1, 2) if capped else (2, 1))
    finally:
        po.close()


def _pin_rows(h: History) -> list[list[dict]]:
    return [[dict(r) for r in h.po._conn().execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in ("session_epochs", "sessions", "events", "messages", "threads")]


@pytest.mark.parametrize("case", ["higher", "lower", "equal", "untagged", "legacy", "end", "address", "event", "host"])
def test_K2_duplicate_no_change(history: History, case: str) -> None:
    h = history
    h.event(1, "turn_started", ABSENT if case == "legacy" else 10, ident="Y", recap="r1")
    h.event(2, "session_ended", 30, ident="Z")
    body = {"id": "Y", "session_address": "master/worker", "event": "turn_started", "epoch": 20, "recap": "r2"}
    host = "master"
    if case in ("lower", "equal", "higher"):
        body["epoch"] = {"lower": 9, "equal": 10, "higher": 40}[case]
    elif case in ("untagged", "legacy"):
        body.pop("epoch")
    elif case == "end":
        body.update(id="Z", event="session_ended", epoch=40)
    elif case == "address":
        body["session_address"] = "master/other"
    elif case == "event":
        body["event"] = "turn_ended"
    else:
        host, body["session_address"] = "peer", "peer/worker"
    before = _pin_rows(h)
    h.clock[0] = T + 1000
    answer = h.po.dispatch("POST", "events", host, body)
    assert answer == ((409, {"error": "id_conflict"}) if case == "host" else
                      (200, {"id": body["id"], "duplicate": True}))
    assert _pin_rows(h) == before


def test_K6_own_path_raises_only_seen(history: History) -> None:
    h = history
    h.call("watch", {"subscriber": "peer/dashboard-human", "peer": "master/worker"}, "peer")
    h.event(1, "turn_started", 10, ident="X", recap="old")
    h.event(2, "session_ended", 10)
    before = _pin_rows(h)
    body = {"id": "X", "own_id": "Z", "session_address": "master/worker",
            "event": "turn_started", "epoch": 20, "recap": "new work"}
    h.clock[0] = T + 3
    answer = h.call("events", body)
    assert answer == {"id": "X", "duplicate": True}
    after = _pin_rows(h)
    assert after[1:] == before[1:]
    assert after[0] == [{**before[0][0], "seen": 20}]
    c = h.po._conn()
    assert {r[0] for r in c.execute("SELECT thread FROM threads")} == {h.thread}
    assert not store._final_end(c, "master/worker", T + 1000, 300)
    h.clock[0] = T + 1000
    assert h.call("events", body) == {"id": "X", "duplicate": True}
    assert _pin_rows(h) == after  # Lost-response retry cannot create another letter or refresh audit.
    result = h.po.purge_threads([h.thread], host="peer", dry_run=False)
    assert not result["purged"] and [(r["thread"], r["reason"]) for r in result["skipped"]] == [(h.thread, "live_origin")]
    assert {r[0] for r in h.po._conn().execute("SELECT thread FROM threads")} == {h.thread}
    h.event(1001, "session_ended", 30)
    h.clock[0] = T + 1301
    result = h.po.purge_threads([h.thread], host="peer", dry_run=False)
    assert [r["thread"] for r in result["purged"]] == [h.thread] and not result["skipped"]


@pytest.mark.parametrize("case", ["same", "end", "address", "missing", "number", "empty", "invalid", "oversized", "host", "lower", "equal", "stale", "untagged"])
def test_K7_own_path_inert_guards(history: History, case: str) -> None:
    h = history
    h.event(1, "turn_started", 10, ident="X", recap="same")
    body = {"id": "X", "own_id": "Z", "session_address": "master/worker",
            "event": "turn_started", "epoch": 20, "recap": "new"}
    host = "master"
    if case == "same":
        body.update(epoch=10, recap="same")
    elif case == "end":
        body["event"] = "session_ended"
    elif case == "address":
        body["session_address"] = "master/other"
    elif case == "host":
        host, body["session_address"] = "peer", "peer/worker"
    elif case == "missing":
        body.pop("own_id")
    elif case in ("lower", "equal"):
        body["epoch"] = 9 if case == "lower" else 10
    elif case == "stale":
        h.event(2, "session_ended", 30)
    elif case == "untagged":
        body.pop("epoch")
    else:
        body["own_id"] = {"number": 7, "empty": "", "invalid": "bad id", "oversized": "z" * 129}[case]
    before = _pin_rows(h)
    h.clock[0] = T + 1000
    assert h.po.dispatch("POST", "events", host, body) == (
        (409, {"error": "id_conflict"}) if case == "host" else (200, {"id": "X", "duplicate": True}))
    if case == "stale":
        assert _pin_rows(h)[1:] == before[1:]
        assert _pin_rows(h)[0] == [{**before[0][0], "seen": 20}]
        assert store._final_end(h.po._conn(), "master/worker", T + 1000, 300)
    else:
        assert _pin_rows(h) == before


def test_K8_plain_id_acceptance_superset(tmp_path: Path) -> None:
    from test_agent_bus_client import _historical_bus_module

    rev9 = _historical_bus_module(tmp_path, "49bcb9e174ea4cd663f84c8ac1a973cfb0990a95", "agent_bus_store")
    answers = []
    for label, module in (("N", store), ("R9", rev9)):
        clock = [T]
        po = module.PostOffice(tmp_path / f"{label}.db", clock=lambda: clock[0])
        po._known_hosts = lambda: {"master": "fixture", "peer": "fixture"}
        h = History(po, clock)
        try:
            h.upsert(status="done", state="ended", ended_at=T, last_seen=T - 10)
            h.call("watch", {"subscriber": "peer/dashboard-human", "peer": "master/worker"}, "peer")
            h.call("events", {"id": "X", "session_address": "master/worker", "event": "turn_started", "epoch": 10})
            assert h.call("events", {"id": "X", "own_id": "Z", "session_address": "master/worker",
                                     "event": "turn_started", "epoch": 20}) == {"id": "X", "duplicate": True}
            answer = h.call("events", {"id": "Z", "session_address": "master/worker",
                                       "event": "turn_started", "epoch": 30})
            assert answer["id"] == "Z" and not answer.get("duplicate") and answer["letters"]
            answers.append((answer, _all_rows(po)))
        finally:
            po.close()
    assert answers[0] == answers[1]


def test_K10_public_own_namespace_remains_available(tmp_path: Path) -> None:
    from test_agent_bus_client import _historical_bus_module

    base = _historical_bus_module(tmp_path, "eb648a688e33c348a303b7a3a3f9e1ad53ce2411", "agent_bus_store")
    for label, module in (("N", store), ("B", base)):
        po = module.PostOffice(tmp_path / f"k10-{label}.db", clock=lambda: T)
        po._known_hosts = lambda: {"master": "fixture"}
        try:
            body = {"id": "X", "session_address": "master/worker", "event": "turn_started", "epoch": 10}
            assert po.dispatch("POST", "events", "master", body)[0] == 200
            assert po.dispatch("POST", "events", "master", {**body, "own_id": "Z", "epoch": 20})[0] == 200
            code, answer = po.dispatch("POST", "events", "master", {**body, "id": "own:Z", "epoch": 30})
            assert code == 200 and answer["id"] == "own:Z" and not answer.get("duplicate")
            assert po.dispatch("POST", "events", "master", {**body, "id": "sys:own:Z"})[0] == 400
        finally:
            po.close()


def test_K9_without_own_id_matches_revision_nine(tmp_path: Path) -> None:
    from test_agent_bus_client import _historical_bus_module

    rev9 = _historical_bus_module(tmp_path, "49bcb9e174ea4cd663f84c8ac1a973cfb0990a95", "agent_bus_store")
    rng = random.Random(2509)
    histories = []
    try:
        for label, module in (("N", store), ("R9", rev9)):
            clock = [T]
            po = module.PostOffice(tmp_path / f"{label}.db", clock=lambda clock=clock: clock[0])
            po._known_hosts = lambda: {"master": "fixture", "peer": "fixture"}
            h = History(po, clock)
            h.upsert(status="done", state="ended", ended_at=T, last_seen=T - 10)
            histories.append(h)
        for step in range(300):
            body = {"id": f"evt-{rng.randrange(30)}", "session_address": "master/worker",
                    "event": rng.choice(["turn_started", "turn_ended", "session_ended", "waiting_on_user"]),
                    "recap": rng.choice(["", "old", "new"])}
            if rng.random() < .8:
                body["epoch"] = rng.randint(1, 50)
                if body["event"] == "session_ended" and rng.random() < .5:
                    body["open_from"] = rng.randint(1, body["epoch"])
            at = T + rng.randint(-1000, 1000)
            answers = []
            for h in histories:
                h.clock[0] = at
                answers.append(h.po.dispatch("POST", "events", "master", body))
            assert answers[0] == answers[1], (step, body, answers)
            assert _pin_rows(histories[0]) == _pin_rows(histories[1]), (step, body)
    finally:
        for h in histories:
            h.po.close()


def test_K11_lower_own_preserves_newest_state(tmp_path: Path) -> None:
    from test_agent_bus_client import _historical_bus_module

    base = _historical_bus_module(tmp_path, "eb648a688e33c348a303b7a3a3f9e1ad53ce2411", "agent_bus_store")
    for label, module in (("N", store), ("B", base)):
        clock = [T]
        po = module.PostOffice(tmp_path / f"k11-{label}.db", clock=lambda: clock[0])
        po._known_hosts = lambda: {"master": "fixture", "peer": "fixture"}
        h = History(po, clock)
        try:
            h.setup()
            h.call("watch", {"subscriber": "peer/dashboard-human", "peer": "master/worker"}, "peer")
            h.event(1, "turn_started", 10, ident="X", recap="old")
            h.event(2, "session_ended", 20)
            h.event(3, "turn_started", 30, recap="NEW running work")
            before = _pin_rows(h)
            clock[0] = T + 4
            assert h.call("events", {"id": "X", "own_id": "lower", "session_address": "master/worker",
                                     "event": "turn_ended", "epoch": 25, "recap": "OLD delayed stop"}) == {
                                         "id": "X", "duplicate": True}
            assert _pin_rows(h) == before
            row = po._conn().execute("SELECT state,last_activity FROM sessions WHERE address='master/worker'").fetchone()
            assert tuple(row) == ("busy", "NEW running work")
        finally:
            po.close()


def test_K12_every_legal_own_id_and_retry(history: History) -> None:
    h = history
    h.event(1, "turn_started", 10, ident="X")
    original = _pin_rows(h)
    for step, own in enumerate(["z" * n for n in (1, 119, 120, 121, 128)] +
                               [store.hashlib.sha256(("z" * 121).encode()).hexdigest()], 20):
        body = {"id": "X", "own_id": own, "session_address": "master/worker",
                "event": "turn_started", "epoch": step}
        answer = h.call("events", body)
        assert answer == {"id": "X", "duplicate": True}
        assert _pin_rows(h)[1:] == original[1:]
        before = _pin_rows(h)
        assert h.call("events", body) == {"id": "X", "duplicate": True}
        assert _pin_rows(h) == before
        assert h.po._conn().execute("SELECT seen FROM session_epochs").fetchone()[0] == step


@pytest.mark.parametrize("keep", [2, 200])
def test_K13_trim_matches_base_with_case_variant_ids(tmp_path: Path, keep: int) -> None:
    from test_agent_bus_client import _historical_bus_module

    base = _historical_bus_module(tmp_path, "eb648a688e33c348a303b7a3a3f9e1ad53ce2411", "agent_bus_store")
    snapshots = []
    for label, module in (("N", store), ("B", base)):
        clock = [T]
        po = module.PostOffice(tmp_path / f"k13-{label}.db", config={"events_keep_per_session": keep}, clock=lambda: clock[0])
        po._known_hosts = lambda: {"master": "fixture", "peer": "fixture"}
        h = History(po, clock)
        try:
            h.setup()
            if keep == 2:
                for ident in ("SYS:OWN:literal", "normal1", "normal2"):
                    h.event(1, "turn_started", 10, ident=ident)
            else:
                h.event(1, "turn_ended", ABSENT, ident="SYS:OWN:legacy")
                h.event(2, "turn_started", 10, ident="X")
                h.event(3, "session_ended", 20)
                for i in range(200):
                    clock[0] = T + 4 + i
                    h.call("events", {"id": "X", "own_id": f"new-{i}", "session_address": "master/worker",
                                      "event": "turn_started", "epoch": 30 + i})
                h.event(205, "session_ended", 1000, ident="final-end")
                h.upsert(status="done", state="ended", ended_at=T, last_seen=T - 10)
                assert po._conn().execute("SELECT 1 FROM events WHERE id='SYS:OWN:legacy'").fetchone()
                assert [module._final_end(po._conn(), "master/worker", T + 205 + d, 300)
                        for d in (1, 300, 1000)] == [False] * 3
                h.purge(1205)
            rows = [dict(r) for r in po._conn().execute("SELECT * FROM events WHERE session_address='master/worker' ORDER BY id")]
            snapshots.append([{**r, "thread": "requested" if r["thread"] == h.thread else r["thread"]} for r in rows])
        finally:
            po.close()
    assert snapshots[0] == snapshots[1]


def _all_rows(po: Any) -> dict[str, list[dict]]:
    c = po._conn()
    rows = {r[0]: [dict(row) for row in c.execute(f'SELECT * FROM "{r[0]}" ORDER BY rowid')]
            for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")}
    assert not rows.pop("approvals", [])
    for alias in rows["message_ids"]:
        assert alias.pop("human_request", None) is None
    for thread in rows["threads"]:
        assert thread.pop("continue_scope", None) is None
    for message in rows["messages"]:
        assert message.pop("deferred_group", None) is None
        assert message.pop("deferred_binding", None) is None
        assert message.pop("handoff", None) is None
        assert message.pop("reopen_scope", None) is None
        assert not message.pop("verified", False)
        assert message.pop("original_to", message["to_addr"]) == message["to_addr"]
        assert message.pop("route_version", 1) == 1
    messages = {m["id"]: m for m in rows["messages"]}
    for receipt in rows["receipts"]:
        assert receipt.pop("route_version", 1) == 1
        m = messages[receipt["message_id"]]
        assert receipt.pop("body_rev", m["body_rev"]) == m["body_rev"]
        assert receipt.pop("reply_counterparty", m["from_addr"]) == m["from_addr"]
    return rows


@pytest.mark.parametrize("keep", [2, 200])
def test_K14_only_seen_differs_from_rev9(tmp_path: Path, keep: int) -> None:
    from test_agent_bus_client import _historical_bus_module

    rev9 = _historical_bus_module(tmp_path, "49bcb9e174ea4cd663f84c8ac1a973cfb0990a95", "agent_bus_store")
    for repeat in range(2):
        rng = random.Random(2819)
        clock = [T]
        offices = [m.PostOffice(tmp_path / f"k14-{repeat}-{i}.db",
                               config={"events_keep_per_session": keep}, clock=lambda: clock[0])
                   for i, m in enumerate((store, rev9))]
        for po in offices:
            po._known_hosts = lambda: {"master": "fixture", "peer": "fixture"}
        try:
            for step in range(600):
                body = {"id": rng.choice(["X", "Z", "SYS:OWN:legacy", f"event-{step}"]),
                        "session_address": rng.choice(["master/worker", "master/other"]),
                        "event": rng.choice(["turn_started", "turn_ended", "session_ended", "waiting_on_user"]),
                        "recap": rng.choice(["old", "new", ""])}
                if step % 3 == 0:
                    body["own_id"] = rng.choice(["z", "q" * 128, "bad id", "", 7])
                if rng.random() < .85:
                    body["epoch"] = rng.randint(1, 100)
                    if body["event"] == "session_ended" and rng.random() < .5:
                        body["open_from"] = rng.randint(1, body["epoch"])
                clock[0] = T + rng.randint(-100, 100)
                answers = [p.dispatch("POST", "events", "master", body) for p in offices]
                assert answers[0] == answers[1], (repeat, step, body, answers)
                n, b = [_all_rows(p) for p in offices]
                ne = {r["address"]: r for r in n.pop("session_epochs")}
                be = {r["address"]: r for r in b.pop("session_epochs")}
                assert n == b, (repeat, step, body)
                assert be.keys() <= ne.keys()
                for address, row in ne.items():
                    other = be.get(address, {"address": address, "seen": None, "ended": None, "ended_seen_at": None})
                    assert (row["seen"] or 0) >= (other["seen"] or 0)
                    assert {**row, "seen": None} == {**other, "seen": None}
        finally:
            for po in offices:
                po.close()
