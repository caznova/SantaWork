"""Causal sender proofs: real raw-line ingestion, SQLite outbox, and PostOffice purge."""
from __future__ import annotations

import builtins
import json
import os
import random
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import agent_bus
import agent_watcher
from test_agent_bus_purge_causal import History, T, store


class Sender:
    def __init__(self, root: Path) -> None:
        self.client = agent_bus.Client({"key": "fixture", "host": "master", "po_url": "http://127.0.0.1:1"}, root)
        self.w = agent_watcher.Watcher(self.client, None, None, None)
        self.serial = 0

    def hook(self, event: str, *, tagged: bool = True, orphan: bool = False, nonce: int | None = None) -> list[dict]:
        self.serial += 1
        rec = {"hook_event_name": event, "session_id": "worker"}
        if tagged:
            rec["santa"] = {"v": 2, "pid": nonce if nonce is not None else self.serial, "ppid": 100, "orphan": orphan}
        with patch.object(agent_watcher.time, "time", return_value=T):
            self.w._spool_line(json.dumps(rec).encode())
        return self.take()

    def take(self) -> list[dict]:
        rows = self.client.outbox_rows()
        with self.client._tx() as c:
            c.execute("DELETE FROM outbox")  # fixture transport drains the REAL queued bodies, no predicate double
        return [r["body"] for r in rows if r["sub"] == "events"]

    def close(self) -> None:
        self.w.db.close()
        self.client.close()


@pytest.fixture
def sender(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    s = Sender(tmp_path / ".santaclaude" / "agent-bus")
    yield s
    s.close()


@pytest.fixture
def history(tmp_path: Path, sender: Sender):
    clock = [T - 90000]
    po = store.PostOffice(tmp_path / "disposable-po.db", clock=lambda: clock[0])
    po._known_hosts = lambda: {"peer": "fixture", "master": "fixture"}
    h = History(po, clock)
    h.setup()
    yield h
    po.close()


def deliver(h: History, body: dict, offset: float) -> None:
    h.clock[0] = T + offset
    # A closed ordinary thread is not auto-selected by the PO; this explicit fixture hint
    # ties the actual sender event to the old claim being tested (as in the review probes).
    h.call("events", {**body, "thread": h.thread})


def test_W1_one_epoch_until_end_and_durable_restart(sender: Sender) -> None:
    bodies = [sender.hook(e)[0] for e in ("UserPromptSubmit", "Stop", "SessionEnd")]
    assert [b["event"] for b in bodies] == ["turn_started", "turn_ended", "session_ended"]
    assert len({b["epoch"] for b in bodies}) == 1
    sender.w.db.close()
    sender.w = agent_watcher.Watcher(sender.client, None, None, None)
    assert sender.hook("Stop")[0]["epoch"] > bodies[-1]["epoch"]


def test_W2_legacy_leaves_epoch_table_untouched(sender: Sender) -> None:
    for e in ("UserPromptSubmit", "Stop", "SessionEnd"):
        assert "epoch" not in sender.hook(e, tagged=False)[0]
    assert sender.w.db.q("SELECT * FROM lifecycle_epoch") == []


def test_W3_orphan_end_advances_but_does_not_close_on_wire(sender: Sender) -> None:
    before = sender.hook("Stop")[0]
    end = sender.hook("SessionEnd", orphan=True)[0]
    assert end["event"] == "session_ended" and "epoch" not in end
    assert sender.hook("UserPromptSubmit")[0]["epoch"] > before["epoch"]


def test_W4_nonce_distinguishes_stops_legacy_identical_line_is_dropped(sender: Sender) -> None:
    first = sender.hook("Stop", nonce=10)[0]
    second = sender.hook("Stop", nonce=11)[0]
    assert first["id"] != second["id"]
    assert sender.hook("Stop", nonce=11) == []
    assert len(sender.hook("Stop", tagged=False)) == 1
    assert sender.hook("Stop", tagged=False) == []


@pytest.mark.parametrize("orphan", [False, True], ids=["ordered-end", "late-orphan"])
@pytest.mark.parametrize("start_receipt", [1, -1], ids=["aligned", "host-ahead"])
def test_W5_review8(sender: Sender, history: History, orphan: bool, start_receipt: int) -> None:
    old_start = sender.hook("UserPromptSubmit")[0]
    old_stop = sender.hook("Stop")[0]
    old_end = None if orphan else sender.hook("SessionEnd")[0]
    new_start = sender.hook("UserPromptSubmit")[0]
    new_stop = sender.hook("Stop")[0]
    if orphan:
        old_end = sender.hook("SessionEnd", orphan=True)[0]
    # The host-ahead case puts the new start before the host-stamped ended_at on
    # the hub clock. No event is lost: a timestamp-only store cannot order it.
    for at, body in sorted([(-5, old_start), (start_receipt, new_start), (0.7, old_stop),
                            (10, new_stop), (20, old_end)], key=lambda item: item[0]):
        deliver(history, body, at)
    history.purge(3620)
    history.purge(3620 + 86400)


@pytest.mark.parametrize("start_receipt", [1, -1], ids=["aligned", "host-ahead"])
def test_W6_review7(sender: Sender, history: History, start_receipt: int) -> None:
    stop = sender.hook("Stop")[0]
    end = sender.hook("SessionEnd")[0]
    resume = sender.hook("UserPromptSubmit")[0]
    assert resume["epoch"] > end["epoch"]
    for at, body in sorted([(start_receipt, resume), (0.7, stop), (2, end)], key=lambda item: item[0]):
        deliver(history, body, at)
    history.purge(3)
    history.purge(86403)


@pytest.mark.parametrize("resume", [False, True], ids=["one-run", "second-end"])
def test_W7_release(sender: Sender, history: History, resume: bool) -> None:
    # setup already sent the real directory-shaped ended row BEFORE receipt of Stop.
    for e, at in (("UserPromptSubmit", -5), ("Stop", 0.7), ("SessionEnd", 2)):
        deliver(history, sender.hook(e)[0], at)
    if resume:
        for e, at in (("UserPromptSubmit", 47), ("Stop", 59), ("SessionEnd", 61)):
            deliver(history, sender.hook(e)[0], at)
    end = 61 if resume else 2
    history.purge(end + 299)
    history.purge(end + 300, None)


@pytest.mark.parametrize("epoch", [None, 9, 10, 11])
def test_W8_collapse_never_downgrades(sender: Sender, epoch: int | None) -> None:
    c = sender.client
    old = {"id": "first", "session_address": "master/worker", "event": "turn_ended", "epoch": 10}
    first = c.enqueue("events", old)
    new = {"id": "new", "session_address": "master/worker", "event": "session_ended"}
    if epoch is not None:
        new["epoch"] = epoch
    second = c.enqueue("events", new)
    rows = c.outbox_rows()
    if epoch is None or epoch < 10:
        assert second != first and len(rows) == 2
        assert rows[0]["body"]["epoch"] == 10
    else:
        assert second == first and len(rows) == 1  # Only the body, not the retry identity, changes.
        assert rows[0]["uuid"] == rows[0]["body"]["id"] == first
        assert rows[0]["body"]["own_id"] == "new"
        assert rows[0]["body"]["epoch"] == epoch
    c.enqueue("events", {**old, "id": "start", "event": "turn_started", "epoch": 12})
    assert len(c.outbox_rows()) == len(rows) + 1


def test_W8_same_id_cannot_downgrade(sender: Sender) -> None:
    body = {"id": "same", "session_address": "master/worker", "event": "turn_ended", "epoch": 10}
    sender.client.enqueue("events", body)
    sender.client.enqueue("events", {**body, "epoch": 9})
    assert sender.take()[0]["epoch"] == 10


def test_W9_chat_stream_registry_and_reregistration(sender: Sender) -> None:
    w = sender.w
    registry = {"worker": {}}
    w.chat = SimpleNamespace(_registry_lock=__import__("threading").RLock(), _load_registry=lambda: dict(registry))
    w._scan_registry()
    epochs = []
    end_ids = []
    for pid in (10, 11):
        registry["worker"] = {}
        w._scan_registry()
        w._on_chat_event({"kind": "input", "sid": "worker", "pid": pid, "seq": 1, "t": pid})
        start = sender.take()[0]
        w._on_chat_event({"kind": "exit", "sid": "worker", "pid": pid, "code": 0, "t": pid + 1})
        stop = sender.take()[0]
        # Registered per-turn hooks must not advance the epoch or emit extra ends.
        assert sender.hook("SessionEnd") == []
        assert w._epoch("worker") == start["epoch"]
        registry.clear()
        w._scan_registry()
        end = sender.take()[0]
        assert start["epoch"] == stop["epoch"] == end["epoch"]
        assert end["event"] == "session_ended"
        assert w.db.one("SELECT 1 FROM once WHERE key='end:worker'")
        epochs.append(end["epoch"])
        end_ids.append(end["id"])
    assert epochs[1] > epochs[0] and end_ids[1] != end_ids[0]
    w._chat_event("worker", "turn_started", None, None, {"t0": 99})
    assert sender.take()[0]["epoch"] > epochs[-1]


def test_W10_fresh_watcher_database_uses_new_wall_clock(sender: Sender, tmp_path: Path) -> None:
    old = sender.hook("Stop")[0]["epoch"]
    fresh = Sender(tmp_path / "fresh-home" / ".santaclaude" / "agent-bus")
    try:
        with patch.object(agent_watcher.time, "time", return_value=T + 1):
            fresh.w._spool_line(b'{"hook_event_name":"Stop","session_id":"worker","santa":{"v":2}}')
        assert fresh.take()[0]["epoch"] > old
    finally:
        fresh.close()


def spool_record(event: str) -> bytes:
    santa = {"v": 2, "ts": int(T * 1000)} if event == "UserPromptSubmit" else {
        "v": 2, "pid": 101 if event == "Stop" else 102, "ppid": 100, "orphan": False}
    return (json.dumps({"hook_event_name": event, "session_id": "worker", "santa": santa}) + "\n").encode()


def ingest_at(sender: Sender, at: float) -> list[dict]:
    with patch.object(agent_watcher.time, "time", return_value=at), patch.object(
            agent_watcher.time, "time_ns", return_value=int(at * 1e9)):
        sender.w._ingest_spool()
    return sender.take()


def rotation_resume(sender: Sender, history: History, scan_time: float) -> None:
    spool = sender.w.spool
    spool.write_bytes(spool_record("Stop"))
    fd = os.open(spool, os.O_WRONLY | os.O_APPEND)
    try:
        stop, = ingest_at(sender, T)
        deliver(history, stop, .7)
        end_line = spool_record("SessionEnd")
        assert os.write(fd, end_line) == len(end_line)
    finally:
        os.close(fd)
    # The old end is fully appended BEFORE the resumed prompt on the fresh inode.
    spool.write_bytes(spool_record("UserPromptSubmit"))
    bodies = ingest_at(sender, scan_time)
    for body in bodies:
        deliver(history, body, 3)
    history.upsert(status="done", state="ended", ended_at=T, last_seen=T - 10)
    history.purge(1000)  # Assert safety first: the old sorter purges this thread.
    by_event = {b["event"]: b for b in bodies}
    assert by_event["session_ended"]["epoch"] < by_event["turn_started"]["epoch"]


def test_W11_rotation_rollback_keeps_resumed_thread(sender: Sender, history: History) -> None:
    rotation_resume(sender, history, T - 60)


def test_W12_rotation_forward_clock_keeps_resumed_thread(sender: Sender, history: History) -> None:
    rotation_resume(sender, history, T + 1)


def test_W13_unregistered_file_precedes_fresh_rotation(sender: Sender, history: History) -> None:
    # A recovered file sorts AFTER the next rotation but must be registered first.
    recovered = sender.w.root / "spool.9999999999999999999.recovered.ingest"
    recovered.write_bytes(spool_record("SessionEnd"))
    sender.w.spool.write_bytes(spool_record("UserPromptSubmit"))
    bodies = ingest_at(sender, T)
    for body in bodies:
        deliver(history, body, 3)
    history.upsert(status="done", state="ended", ended_at=T, last_seen=T - 10)
    history.purge(1000)
    assert [b["event"] for b in bodies] == ["session_ended", "turn_started"]
    assert bodies[0]["epoch"] < bodies[1]["epoch"]


def test_W14_rotation_rollback_releases_completed_run(sender: Sender, history: History) -> None:
    sender.w.spool.write_bytes(spool_record("UserPromptSubmit"))
    start, = ingest_at(sender, T)
    deliver(history, start, -5)
    sender.w.spool.write_bytes(spool_record("Stop") + spool_record("SessionEnd"))
    bodies = ingest_at(sender, T - 60)
    # Client may collapse Stop into SessionEnd: the real pending body closes the run.
    assert [b["event"] for b in bodies] == ["session_ended"]
    assert bodies[0]["epoch"] == start["epoch"]
    deliver(history, bodies[0], 2)
    history.upsert(status="done", state="ended", ended_at=T, last_seen=T - 10)
    history.purge(301)
    history.purge(302, None)


def test_end_replay_after_missing_spool_seen_does_not_advance_twice(sender: Sender) -> None:
    first = sender.hook("SessionEnd", nonce=42)[0]
    with sender.w.db.tx() as c:
        c.execute("DELETE FROM spool_seen")
    repeated = sender.hook("SessionEnd", nonce=42)[0]
    assert repeated == first
    assert sender.hook("Stop")[0]["epoch"] == first["epoch"] + 1


@pytest.fixture
def dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    assert child.wait(timeout=10) == 0
    return child.pid


def proc_record(event: str, proc: int | None, nonce: int = 0, *, orphan: bool = False) -> bytes:
    rec = json.loads(spool_record(event))
    rec["santa"].pop("ppid", None)
    rec["santa"].update(ts=int(T * 1000) + nonce, orphan=orphan)
    if proc is not None:
        rec["santa"]["ppid"] = proc
    return (json.dumps(rec) + "\n").encode()


def ended_directory(h: History) -> None:
    h.upsert(status="done", state="ended", ended_at=T, last_seen=T - 10)


def ingest_proc(sender: Sender, h: History, event: str, proc: int | None, at: float) -> dict:
    sender.w.spool.write_bytes(proc_record(event, proc, int(at * 1000)))
    body, = ingest_at(sender, T + at)
    deliver(h, body, at)
    return body


def test_W15_snapshot_overlap_keeps_live_process(sender: Sender, history: History, dead_pid: int) -> None:
    spool = sender.w.spool
    spool.write_bytes(proc_record("Stop", dead_pid))
    fd_a = os.open(spool, os.O_WRONLY | os.O_APPEND)
    try:
        stop, = ingest_at(sender, T)
        deliver(history, stop, .1)
        older = next(sender.w.root.glob("spool.*.ingest"))
        spool.write_bytes(b'{"hook_event_name":"Stop","session_id":"other"}\n')
        fd_b = os.open(spool, os.O_WRONLY | os.O_APPEND)
        try:
            real_open = builtins.open
            fired = False

            class Snapshot:
                def __init__(self, f): self.f = f
                def __enter__(self): return self
                def __exit__(self, *args): return self.f.__exit__(*args)
                def seek(self, *args): return self.f.seek(*args)
                def read(self, *args):
                    nonlocal fired
                    data = self.f.read(*args)
                    assert not fired
                    fired = True
                    for fd, raw in ((fd_a, proc_record("SessionEnd", dead_pid)),
                                    (fd_b, proc_record("UserPromptSubmit", os.getpid()))):
                        assert os.write(fd, raw) == len(raw)
                    return data

            def snapshot_open(path, mode="r", *args, **kwargs):
                f = real_open(path, mode, *args, **kwargs)
                return Snapshot(f) if Path(path) == older and mode == "rb" else f

            assert os.write(fd_a, b"\n") == 1
            with patch.object(builtins, "open", snapshot_open):
                bodies = ingest_at(sender, T + 1)
            assert fired
        finally:
            os.close(fd_b)
    finally:
        os.close(fd_a)
    bodies += ingest_at(sender, T + 2)
    worker = [stop] + [b for b in bodies if b["session_address"] == "master/worker"]
    for i, body in enumerate(worker[1:], 1):
        deliver(history, body, i + .1)
    assert [b["event"] for b in worker] == ["turn_ended", "turn_started", "session_ended"]
    ended_directory(history)
    history.purge(1000)  # Old watcher deletes the working session's thread here.
    assert worker[2]["epoch"] == worker[1]["epoch"]
    assert worker[2]["open_from"] == worker[1]["epoch"]
    ingest_proc(sender, history, "Stop", os.getpid(), 1001)
    ingest_proc(sender, history, "SessionEnd", os.getpid(), 1002)
    ended_directory(history)
    history.purge(1302, None)


def test_W16_serial_different_processes_release(sender: Sender, history: History, dead_pid: int) -> None:
    stop = ingest_proc(sender, history, "Stop", dead_pid, 0)
    end = ingest_proc(sender, history, "SessionEnd", dead_pid, 1)
    assert end["epoch"] == stop["epoch"]
    start = ingest_proc(sender, history, "UserPromptSubmit", os.getpid(), 2)
    assert start["epoch"] > end["epoch"]
    ended_directory(history)
    history.purge(1000)
    ingest_proc(sender, history, "Stop", os.getpid(), 1001)
    ingest_proc(sender, history, "SessionEnd", os.getpid(), 1002)
    ended_directory(history)
    history.purge(1302, None)


def test_W17_older_live_process_protects_until_own_end(sender: Sender, history: History, dead_pid: int) -> None:
    start = ingest_proc(sender, history, "UserPromptSubmit", os.getpid(), 0)
    for i, event in enumerate(("UserPromptSubmit", "Stop", "SessionEnd"), 1):
        end = ingest_proc(sender, history, event, dead_pid, i)
    ended_directory(history)
    history.purge(1000)
    assert end["epoch"] == start["epoch"]
    assert end["open_from"] == start["epoch"]
    ingest_proc(sender, history, "Stop", os.getpid(), 1001)
    ingest_proc(sender, history, "SessionEnd", os.getpid(), 1002)
    ended_directory(history)
    history.purge(1302, None)


def proc_rows(sender: Sender) -> list[dict]:
    # The extracted old watcher has no process table: its absence means no tracked processes.
    if not sender.w.db.one("SELECT 1 FROM sqlite_master WHERE name='lifecycle_proc'"):
        return []
    return [dict(r) for r in sender.w.db.q("SELECT * FROM lifecycle_proc ORDER BY sid, proc")]


def test_W18_crashed_process_does_not_pin(sender: Sender, history: History, dead_pid: int) -> None:
    ingest_proc(sender, history, "UserPromptSubmit", dead_pid, 0)
    for i, event in enumerate(("UserPromptSubmit", "Stop", "SessionEnd"), 1):
        ingest_proc(sender, history, event, os.getpid(), i)
    ended_directory(history)
    history.purge(303, None)
    assert proc_rows(sender) == []


def test_W19_legacy_shapes_and_chat_suppression(sender: Sender, history: History) -> None:
    for event in ("UserPromptSubmit", "Stop", "SessionEnd"):
        sender.hook(event, tagged=False)
    assert sender.w.db.q("SELECT * FROM lifecycle_epoch") == []
    assert proc_rows(sender) == []
    registry = {"worker": {}}
    sender.w.chat = SimpleNamespace(_registry_lock=__import__("threading").RLock(),
                                    _load_registry=lambda: dict(registry))
    for event in ("UserPromptSubmit", "Stop", "SessionEnd"):
        sender.w._spool_line(proc_record(event, os.getpid(), 99))
    assert sender.take() == []
    assert sender.w.db.q("SELECT * FROM lifecycle_epoch") == []
    assert proc_rows(sender) == []
    sender.w.chat = None
    sender.w._invalidate_registry()
    for invalid in (None, True, 1, 0, -1, "123", 2.5, 2**31, 2**80, -5):
        for event in ("UserPromptSubmit", "SessionEnd"):
            with patch.object(agent_watcher.os, "kill") as kill:
                sender.w._spool_line(proc_record(event, invalid, sender.serial + 100))
                kill.assert_not_called()
            sender.serial += 1
            body, = sender.take()
            assert "epoch" in body and "open_from" not in body
            assert proc_rows(sender) == []
    test_W14_rotation_rollback_releases_completed_run(sender, history)


def test_W20_capped_end_replay_changes_nothing(sender: Sender, history: History, dead_pid: int) -> None:
    start = ingest_proc(sender, history, "UserPromptSubmit", os.getpid(), 0)
    raw = proc_record("SessionEnd", dead_pid, 1)
    sender.w.spool.write_bytes(raw)
    end, = ingest_at(sender, T + 1)
    assert end["epoch"] == start["epoch"]
    assert end["open_from"] == start["epoch"]
    clock = dict(sender.w.db.one("SELECT * FROM lifecycle_epoch WHERE sid='worker'"))
    processes = proc_rows(sender)
    assert processes == [{"sid": "worker", "proc": os.getpid(), "epoch": start["epoch"]}]
    with sender.w.db.tx() as c:
        c.execute("DELETE FROM spool_seen")
    sender.w.spool.write_bytes(raw)
    replay, = ingest_at(sender, T + 2)
    assert replay == end
    assert dict(sender.w.db.one("SELECT * FROM lifecycle_epoch WHERE sid='worker'")) == clock
    assert proc_rows(sender) == processes


def test_W21_seeded_process_schedules(tmp_path: Path, dead_pid: int, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    rng = random.Random(511)
    # Three real process identities: two live and one reaped, plus unknown-process records.
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        for case in range(240):
            s = Sender(tmp_path / str(case) / "bus")
            clock = [T - 90000]
            po = store.PostOffice(tmp_path / str(case) / "po.db", clock=lambda: clock[0])
            po._known_hosts = lambda: {"peer": "fixture", "master": "fixture"}
            h = History(po, clock)
            h.setup()
            opened = set()
            last_nonend = last_end = -1
            prior = []
            try:
                for step in range(rng.randint(5, 15)):
                    replay = bool(prior) and rng.random() < .2
                    if replay:
                        raw = rng.choice(prior)
                        # Exact spool retries are deduped; missing-seen END replay is covered by W20.
                    else:
                        proc = rng.choice([os.getpid(), child.pid, dead_pid, None])
                        event = rng.choice(["UserPromptSubmit", "Stop", "SessionEnd"])
                        orphan = event == "SessionEnd" and rng.random() < .2
                        raw = proc_record(event, proc, case * 100 + step, orphan=orphan)
                        prior.append(raw)
                        if event == "SessionEnd":
                            opened.discard(proc)
                            if not orphan:
                                last_end = step
                        else:
                            last_nonend = step
                            if proc in (os.getpid(), child.pid):
                                opened.add(proc)
                    with patch.object(agent_watcher.time, "time", return_value=T + step):
                        s.w._spool_line(raw)
                    for body in s.take():
                        deliver(h, body, step)
                    ended_directory(h)
                    if store._final_end(po._conn(), "master/worker", T + step + 1000, 300):
                        assert last_nonend <= last_end, (case, step, prior)
                        assert not opened, (case, step, opened, prior)
            finally:
                s.close()
                po.close()
    finally:
        child.stdin.close()
        assert child.wait(timeout=10) == 0


def test_process_rows_survive_restart_and_unknown_end(sender: Sender, history: History) -> None:
    start = ingest_proc(sender, history, "UserPromptSubmit", os.getpid(), 0)
    before = proc_rows(sender)
    sender.w.db.close()
    sender.w = agent_watcher.Watcher(sender.client, None, None, None)
    assert proc_rows(sender) == before
    end = ingest_proc(sender, history, "SessionEnd", None, 1)
    assert end["epoch"] == start["epoch"]
    assert end["open_from"] == start["epoch"]
    assert proc_rows(sender) == before
    clock = dict(sender.w.db.one("SELECT * FROM lifecycle_epoch WHERE sid='worker'"))
    sender.w.db.close()
    sender.w = agent_watcher.Watcher(sender.client, None, None, None)
    with sender.w.db.tx() as c:
        c.execute("DELETE FROM spool_seen")
    sender.w.spool.write_bytes(proc_record("SessionEnd", None, 1000))
    assert ingest_at(sender, T + 2) == [end]
    assert dict(sender.w.db.one("SELECT * FROM lifecycle_epoch WHERE sid='worker'")) == clock
    assert proc_rows(sender) == before
    ended_directory(history)
    history.purge(1000)
    ingest_proc(sender, history, "SessionEnd", os.getpid(), 1001)
    ended_directory(history)
    history.purge(1301, None)


def test_lifecycle_alive_only_probes_safe_posix_pids(dead_pid: int) -> None:
    assert agent_watcher._lifecycle_alive(os.getpid())
    assert not agent_watcher._lifecycle_alive(dead_pid)
    with patch.object(agent_watcher.os, "kill") as kill:
        for invalid in (None, True, False, -2, 0, 1, "2", 2**31, 2**80):
            assert agent_watcher._lifecycle_alive(invalid)
        with patch.object(agent_watcher.os, "name", "nt"):
            assert agent_watcher._lifecycle_alive(os.getpid())
        kill.assert_not_called()
    for exc in (PermissionError("denied"), OSError("unknown")):
        with patch.object(agent_watcher.os, "kill", side_effect=exc) as kill:
            assert agent_watcher._lifecycle_alive(os.getpid())
            kill.assert_called_once_with(os.getpid(), 0)


@pytest.mark.parametrize("source", ["registry", "chat"])
def test_unknown_end_builders_carry_open_from(sender: Sender, history: History, source: str) -> None:
    start = ingest_proc(sender, history, "UserPromptSubmit", os.getpid(), 0)
    registry = {"worker": {}}
    sender.w.chat = SimpleNamespace(_registry_lock=__import__("threading").RLock(),
                                    _load_registry=lambda: dict(registry))
    if source == "registry":
        sender.w._scan_registry()
        registry.clear()
        sender.w._scan_registry()
    else:
        sender.w._chat_event("worker", "session_ended", None, None, {"t0": 1})
    end, = sender.take()
    assert end["epoch"] == end["open_from"] == start["epoch"]
    deliver(history, end, 1)
    ended_directory(history)
    history.purge(1000)


def test_old_integer_reservation_replay_is_untouched(sender: Sender) -> None:
    raw = proc_record("SessionEnd", None, 1)
    rid = agent_watcher._h(raw.strip())
    with sender.w.db.tx() as c:
        c.execute("INSERT INTO kv(k,v) VALUES (?,?)", (f"epoch-end:worker:{rid}", "42"))
        c.execute("INSERT INTO lifecycle_epoch(sid,epoch) VALUES ('worker',99)")
    sender.w._spool_line(raw)
    end, = sender.take()
    assert end["epoch"] == 42 and "open_from" not in end
    assert sender.w.db.one("SELECT epoch FROM lifecycle_epoch WHERE sid='worker'")["epoch"] == 99
    assert proc_rows(sender) == []


def outbox_signature(sender: Sender) -> list[tuple]:
    return [(r["seq"], r["uuid"], r["sub"], r["ckey"],
             {k: v for k, v in json.loads(r["body"]).items() if k != "open_from"})
            for r in sender.client._conn().execute("SELECT * FROM outbox ORDER BY seq")]


def test_W22_pending_outbox_parity(tmp_path: Path, dead_pid: int, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    rng = random.Random(1222)
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    coverage = set()
    try:
        for case in range(120):
            live, dead = Sender(tmp_path / str(case) / "live"), Sender(tmp_path / str(case) / "dead")
            prior = []
            try:
                for step in range(20):
                    replay = bool(prior) and rng.random() < .3
                    raw = rng.choice(prior) if replay else proc_record(
                        rng.choice(["UserPromptSubmit", "Stop", "SessionEnd"]),
                        rng.choice([os.getpid(), child.pid, dead_pid, None]), case * 100 + step,
                        orphan=rng.random() < .2)
                    prior.append(raw)
                    clear = replay and rng.random() < .6
                    if clear:
                        coverage.add(json.loads(raw)["hook_event_name"])
                        for s in (live, dead):
                            with s.w.db.tx() as c:
                                c.execute("DELETE FROM spool_seen")
                    with patch.object(agent_watcher.time, "time", return_value=T + step):
                        live.w._spool_line(raw)
                        with patch.object(agent_watcher, "_lifecycle_alive", return_value=False, create=True):
                            dead.w._spool_line(raw)
                    assert all("open_from" not in r["body"] for r in dead.client.outbox_rows())
                    assert outbox_signature(live) == outbox_signature(dead), (case, step, prior)
                    if rng.random() < .3:
                        live.take()
                        dead.take()
                    assert outbox_signature(live) == outbox_signature(dead)
            finally:
                live.close()
                dead.close()
    finally:
        child.stdin.close()
        assert child.wait(timeout=10) == 0
    assert coverage == {"UserPromptSubmit", "Stop", "SessionEnd"}


def test_W23_pending_replay_keeps_live_origin(sender: Sender, history: History, dead_pid: int) -> None:
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        first = proc_record("SessionEnd", os.getpid(), 0)
        lines = [first, proc_record("Stop", child.pid, 1),
                 proc_record("SessionEnd", dead_pid, 2, orphan=True),
                 first, proc_record("Stop", os.getpid(), 4), proc_record("SessionEnd", child.pid, 5)]
        for step, raw in enumerate(lines):
            if step == 3:
                with sender.w.db.tx() as c:
                    c.execute("DELETE FROM spool_seen")
            sender.w.spool.write_bytes(raw)
            with patch.object(agent_watcher.time, "time", return_value=T + step), patch.object(
                    agent_watcher.time, "time_ns", return_value=int((T + step) * 1e9)):
                sender.w._ingest_spool()
            # Crucially, replay / Stop(P) / End(Q) collapse while PENDING, not after delivery.
            if step in (2, 5):
                for body in sender.take():
                    deliver(history, body, step + .1)
        ended_directory(history)
        history.purge(1000)
    finally:
        child.stdin.close()
        assert child.wait(timeout=10) == 0


def test_W24_crash_replay_collapse_preserves_new_live_work(sender: Sender, history: History) -> None:
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    trace = []

    def transport(method, sub, body, **kwargs):
        result = history.po.dispatch(method, sub, "master", body)
        trace.append((body, result))
        return result

    def ingest(offset):
        with patch.object(agent_watcher.time, "time", return_value=T + offset), patch.object(
                agent_watcher.time, "time_ns", return_value=int((T + offset) * 1e9)):
            sender.w._ingest_spool()

    sender.client.request = transport
    try:
        history.event(1, "session_ended", 100, ident="cap", open_from=11)
        replay = b'{"hook_event_name":"UserPromptSubmit","session_id":"worker"}\n'
        sender.w.spool.write_bytes(replay)
        act = sender.w._spool_act

        def crash(*args):
            act(*args)
            # Legal optional routing hint, supplied through the real API before send.
            # Today's CLI spool producer does not attach this hint itself.
            body, = [r["body"] for r in sender.client.outbox_rows()]
            sender.client.enqueue("events", {**body, "thread": history.thread})
            history.clock[0] = T + 2
            assert sender.client._drain() == (1, False, False)
            raise RuntimeError("crash after send before spool_seen")

        with patch.object(sender.w, "_spool_act", crash), pytest.raises(RuntimeError, match="before spool_seen"):
            ingest(2)
        old_id = "sp-" + agent_watcher._h(replay.strip())
        assert trace[-1][0]["id"] == old_id and not trace[-1][1][1].get("duplicate")
        assert not sender.w.db.one("SELECT 1 FROM spool_seen WHERE id=?", (old_id[3:],))
        history.clock[0] = T + 3
        history.upsert(status="done", state="ended", ended_at=T + 3, last_seen=T - 10)
        history.purge(1000)
        history.clock[0] = T + 1001
        history.call("watch", {"subscriber": "peer/dashboard-human", "peer": "master/worker"}, "peer")
        close = history.call("events", {"id": "close", "session_address": "master/worker",
                                        "event": "session_ended", "epoch": 200})
        peer = close["letters"][0]["thread"]
        history.call("thread/close", {"thread": peer}, "peer")
        sender.w.db.close()
        sender.w = agent_watcher.Watcher(sender.client, None, None, None)
        ingest(90000)  # Intact ledger and unread offset naturally replay the crashed line.
        before, = sender.client.outbox_rows()
        assert before["uuid"] == old_id and before["attempts"] == 0
        raw = proc_record("UserPromptSubmit", child.pid, 90001)
        sender.w.spool.write_bytes(raw)
        ingest(90001)
        pending, = sender.client.outbox_rows()
        expected_id = "sp-" + agent_watcher._h(raw.strip())
        epoch = pending["body"]["epoch"]
        assert proc_rows(sender) == [{"sid": "worker", "proc": child.pid, "epoch": epoch}]
        history.clock[0] = T + 90001
        assert sender.client._drain() == (1, False, False)
        seen = history.po._conn().execute("SELECT seen FROM session_epochs").fetchone()[0]
        purge = history.po.purge_threads([peer], host="peer", dry_run=False)
        print("W24", {"response": trace[-1][1], "seen": seen, "epoch": epoch,
                      "purged": purge["purged"], "skipped": purge["skipped"], "pending": pending})
        assert child.poll() is None
        assert trace[-1][1] == (200, {"id": old_id, "duplicate": True}), purge
        assert seen == epoch
        assert not history.po._conn().execute("SELECT 1 FROM events WHERE id=?", (expected_id,)).fetchone()
        assert not purge["purged"] and purge["skipped"][0]["reason"] in ("peer_live", "live_origin")
        assert pending["sub"] == "events" and pending["attempts"] == 0 and not pending["inflight"]
        assert pending["uuid"] == pending["body"]["id"] == old_id
        assert pending["body"]["own_id"] == expected_id
        sender.w.spool.write_bytes(proc_record("SessionEnd", child.pid, 90002))
        ingest(90002)
        history.clock[0] = T + 90002
        assert sender.client._drain() == (1, False, False)
        history.upsert(status="done", state="ended", ended_at=T + 3, last_seen=T - 10)
        history.clock[0] = T + 90302
        released = history.po.purge_threads([peer], host="peer", dry_run=False)
        assert [r["thread"] for r in released["purged"]] == [peer] and not released["skipped"]
    finally:
        child.stdin.close()
        assert child.wait(timeout=10) == 0


def test_W25_six_line_pending_replay_releases_after_own_end(sender: Sender, history: History, dead_pid: int) -> None:
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)

    def transport(method, sub, body, **kwargs):
        return history.po.dispatch(method, sub, "master", {**body, "thread": history.thread})

    sender.client.request = transport
    try:
        first = proc_record("SessionEnd", os.getpid(), 0)
        lines = [first, proc_record("Stop", child.pid, 1),
                 proc_record("SessionEnd", dead_pid, 2, orphan=True),
                 first, proc_record("Stop", os.getpid(), 4), proc_record("SessionEnd", child.pid, 5)]
        for step, raw in enumerate(lines):
            if step == 3:
                with sender.w.db.tx() as c:
                    c.execute("DELETE FROM spool_seen")  # Explicit missing-seen replay, not fake epoch logic.
            sender.w.spool.write_bytes(raw)
            with patch.object(agent_watcher.time, "time", return_value=T + step), patch.object(
                    agent_watcher.time, "time_ns", return_value=int((T + step) * 1e9)):
                sender.w._ingest_spool()
            if step in (2, 5):
                history.clock[0] = T + step + .1
                assert sender.client._drain() == (2 if step == 2 else 1, False, False)
        ended_directory(history)
        history.purge(1000)
        sender.w.spool.write_bytes(proc_record("SessionEnd", os.getpid(), 1001))
        with patch.object(agent_watcher.time, "time", return_value=T + 1001):
            sender.w._ingest_spool()
        history.clock[0] = T + 1001
        assert sender.client._drain() == (1, False, False)
        ended_directory(history)
        history.purge(1301, None)
    finally:
        child.stdin.close()
        assert child.wait(timeout=10) == 0


def test_W26_crash_replay_finds_collapsed_row(sender: Sender, history: History) -> None:
    children = [subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                 stdin=subprocess.PIPE) for _ in range(2)]
    q, r = children
    assert len({os.getpid(), q.pid, r.pid}) == 3

    def line(raw, offset):
        with patch.object(agent_watcher.time, "time", return_value=T + offset):
            sender.w._spool_line(raw)

    def transport(method, sub, body, **kwargs):
        # Legal optional routing hint associates these real events with the old closed claim.
        code, result = history.po.dispatch(method, sub, "master", {**body, "thread": history.thread})
        assert code == 200 and not result.get("duplicate"), result
        return code, result

    sender.client.request = transport
    try:
        first = proc_record("SessionEnd", os.getpid(), 0)
        stop = proc_record("Stop", q.pid, 1)
        end = proc_record("SessionEnd", q.pid, 3)
        start = proc_record("UserPromptSubmit", r.pid, 4)
        ids = ["sp-" + agent_watcher._h(raw.strip()) for raw in (first, stop, end, start)]
        act = sender.w._spool_act

        def crash(*args):
            act(*args)
            raise RuntimeError("crash after enqueue before spool_seen")

        with patch.object(sender.w, "_spool_act", crash), pytest.raises(RuntimeError, match="before spool_seen"):
            line(first, 0)
        assert not sender.w.db.one("SELECT 1 FROM spool_seen")
        initial, = sender.client.outbox_rows()
        assert initial["uuid"] == ids[0] and initial["attempts"] == 0
        epoch = initial["body"]["epoch"]
        seq = sender.client._conn().execute("SELECT seq FROM outbox").fetchone()[0]
        sender.w.db.close()
        sender.w = agent_watcher.Watcher(sender.client, None, None, None)
        line(stop, 1)
        sender.w.spool.write_bytes(first)  # Identical unread raw END, intact reservation after restart.
        with patch.object(agent_watcher.time, "time", return_value=T + 2):
            sender.w._ingest_spool()
        line(end, 3)
        line(start, 4)
        rows = sender.client.outbox_rows()
        assert len(rows) == 2, rows
        assert [(x["uuid"], x["body"]["id"], x["body"]["event"]) for x in rows] == [
            (ids[0], ids[0], "session_ended"), (ids[3], ids[3], "turn_started")]
        assert rows[0]["body"]["own_id"] == ids[2]
        assert all(x["attempts"] == 0 and not x["inflight"] for x in rows)
        assert [x["body"]["epoch"] for x in rows] == [epoch + 1, int((T + 3) * 1000)]
        assert "open_from" not in rows[0]["body"]
        assert [row[0] for row in sender.client._conn().execute("SELECT uuid FROM outbox ORDER BY seq")] == [
            ids[0], ids[3]]
        assert sender.client._conn().execute("SELECT seq FROM outbox ORDER BY seq").fetchone()[0] == seq
        assert proc_rows(sender) == [{"sid": "worker", "proc": r.pid, "epoch": rows[1]["body"]["epoch"]}]
        for i, expected_seen in enumerate((None, rows[1]["body"]["epoch"])):
            history.clock[0] = T + 4.1 + i * .1
            assert sender.client._drain(stop_after=rows[i]["uuid"]) == (1, False, False)
            state = history.po._conn().execute("SELECT seen, ended FROM session_epochs").fetchone()
            assert tuple(state) == (expected_seen, epoch + 1)
            ended_directory(history)
            history.clock[0] = T + 1004.2
            outcome = history.po.purge_threads([history.thread], host="peer", dry_run=(i == 0))
            assert r.poll() is None
            if i == 0:
                assert [x["thread"] for x in outcome["purged"]] == [history.thread]
            else:
                assert not outcome["purged"] and outcome["skipped"][0]["reason"] in ("live_origin", "peer_live")
        line(proc_record("SessionEnd", r.pid, 1005), 1005)
        history.clock[0] = T + 1005
        assert sender.client._drain() == (1, False, False)
        ended_directory(history)
        history.purge(1305, None)
    finally:
        for child in children:
            child.stdin.close()
            assert child.wait(timeout=10) == 0


def test_W27_later_id_replay_preserves_notification_first(sender: Sender, history: History) -> None:
    children = [subprocess.Popen(
        [sys.executable, "-c", "import sys; print(sum(range(1000000)), flush=True); sys.stdin.read()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for _ in range(2)]
    q, r = children
    snapshots = []

    def line(raw, offset):
        with patch.object(agent_watcher.time, "time", return_value=T + offset):
            sender.w._spool_line(raw)

    def queue(expected):
        rows = list(sender.client._conn().execute("SELECT * FROM outbox ORDER BY seq"))
        assert len(rows) == len(expected), [dict(row) for row in rows]
        assert [row["seq"] for row in rows] == list(range(1, len(rows) + 1))
        for row, (ident, event, epoch, first_id) in zip(rows, expected):
            body = json.loads(row["body"])
            assert row["uuid"] == body["id"] == first_id
            assert body == {"id": first_id, "session_address": "master/worker", "event": event, "epoch": epoch,
                            **({"own_id": ident} if ident != first_id else {})}
            assert row["sub"] == "events" and row["attempts"] == 0 and not row["inflight"]
        snapshots.append((rows, expected))

    def transport(method, sub, body, **kwargs):
        result = history.po.dispatch(method, sub, "master", {**body, "thread": history.thread})
        assert result[0] == 200 and not result[1].get("duplicate"), result
        return result

    sender.client.request = transport
    try:
        assert all(child.stdout.readline().strip() == "499999500000" for child in children)
        assert len({os.getpid(), q.pid, r.pid}) == 3
        a, b, c, d, start = (proc_record(event, pid, nonce) for event, pid, nonce in (
            ("Stop", os.getpid(), 0), ("SessionEnd", os.getpid(), 1),
            ("Notification", q.pid, 2), ("SessionEnd", q.pid, 4), ("UserPromptSubmit", r.pid, 5)))
        aid, bid, cid, did, rid = ["sp-" + agent_watcher._h(raw.strip()) for raw in (a, b, c, d, start)]
        e, f, h = int(T * 1000), int((T + 1) * 1000), int((T + 4) * 1000)
        line(a, 0)
        queue([(aid, "turn_ended", e, aid)])
        act = sender.w._spool_act

        def crash(*args):
            act(*args)
            raise RuntimeError("crash after enqueue before spool_seen")

        with patch.object(sender.w, "_spool_act", crash), pytest.raises(RuntimeError, match="before spool_seen"):
            line(b, 1)
        queue([(bid, "session_ended", e, aid)])
        assert not sender.w.db.one("SELECT 1 FROM spool_seen WHERE id=?", (bid[3:],))
        assert sender.client.result(bid) is None
        sender.w.db.close()
        sender.w = agent_watcher.Watcher(sender.client, None, None, None)
        line(c, 2)
        notification = (cid, "waiting_on_user", f, aid)
        queue([notification])
        sender.w.spool.write_bytes(b)  # Identical unread END; keep its reservation across the crash.
        with patch.object(agent_watcher.time, "time", return_value=T + 3):
            sender.w._ingest_spool()
        queue([notification, (bid, "session_ended", e, bid)])
        line(d, 4)
        end = (did, "session_ended", f, bid)
        queue([notification, end])
        line(start, 5)
        queue([notification, end, (rid, "turn_started", h, rid)])
        # Every saved boundary retains the first id, independently of the body's own hash.
        for rows, expected in snapshots:
            assert [row["uuid"] for row in rows] == [item[3] for item in expected]
        assert proc_rows(sender) == [{"sid": "worker", "proc": r.pid, "epoch": h}]
        # BASE-client observations from probe18-contract-boundary: keep, candidate, keep.
        baseline = [((f, None), False), ((f, f), True), ((h, f), False)]
        for i, (ident, (watermarks, candidate)) in enumerate(zip((aid, bid, rid), baseline)):
            history.clock[0] = T + 5.1 + i * .1
            assert sender.client._drain(stop_after=ident) == (1, False, False)
            state = history.po._conn().execute("SELECT seen, ended FROM session_epochs").fetchone()
            assert tuple(state) == watermarks
            ended_directory(history)
            history.clock[0] = T + 1005.1
            outcome = history.po.purge_threads([history.thread], host="peer", dry_run=True)
            assert r.poll() is None
            # Boundary 1 is the declared delivery window on BOTH stacks: R's start is still queued.
            assert bool(outcome["purged"]) == candidate
            if candidate:
                assert [row["thread"] for row in outcome["purged"]] == [history.thread]
            else:
                assert outcome["skipped"][0]["reason"] == "live_origin"
        line(proc_record("SessionEnd", r.pid, 1006), 1006)
        history.clock[0] = T + 1006
        assert sender.client._drain() == (1, False, False)
        ended_directory(history)
        history.purge(1306, None)
    finally:
        for child in children:
            child.stdin.close()
            assert child.wait(timeout=10) == 0
            child.stdout.close()


def test_W28_replayed_later_id_is_accepted_on_both_stacks(tmp_path: Path, monkeypatch) -> None:
    from test_agent_bus_client import _historical_bus_module

    monkeypatch.setenv("HOME", str(tmp_path))
    base = "eb648a688e33c348a303b7a3a3f9e1ad53ce2411"
    old_client = _historical_bus_module(tmp_path, base)
    old_store = _historical_bus_module(tmp_path, base, "agent_bus_store")
    old_watcher = _historical_bus_module(tmp_path, base, "agent_watcher")
    outcomes, appended = [], []
    x, y, z = (proc_record(event, None, nonce, orphan=orphan) for event, nonce, orphan in (
        ("SessionEnd", 1, True), ("SessionEnd", 2, False), ("Stop", 3, False)))
    xid, yid, zid = ["sp-" + agent_watcher._h(raw.strip()) for raw in (x, y, z)]
    for label, client_mod, watcher_mod, hub in (
            ("N", agent_bus, agent_watcher, store), ("B", old_client, old_watcher, old_store)):
        root = tmp_path / label
        cfg = {"key": "fixture", "host": "master", "po_url": "http://127.0.0.1:1"}
        c = client_mod.Client(cfg, root / "bus")
        w = watcher_mod.Watcher(c, None, None, None)
        clock = [T - 90000]
        po = hub.PostOffice(root / "po.db", clock=lambda: clock[0])
        po._known_hosts = lambda: {"peer": "fixture", "master": "fixture"}
        h = History(po, clock)
        h.setup()
        sent = []

        def transport(method, sub, body, **kwargs):
            wire = {**body, "thread": h.thread}
            result = po.dispatch(method, sub, "master", wire)
            sent.append((wire, result))
            return result

        def lost_response(*args, **kwargs):
            transport(*args, **kwargs)
            raise RuntimeError("crash after hub commit before spool_seen")

        def line(raw, offset):
            clock[0] = T + offset
            with patch.object(watcher_mod.time, "time", return_value=clock[0]):
                w._spool_line(raw)

        try:
            line(x, 0)
            act = w._spool_act

            def crash(*args):
                act(*args)
                c._drain()

            c.request = lost_response
            with patch.object(w, "_spool_act", crash), pytest.raises(RuntimeError, match="before spool_seen"):
                line(y, 1)
            first_wire = sent[-1][0]
            assert not sent[-1][1][1].get("duplicate")
            assert not w.db.one("SELECT 1 FROM spool_seen WHERE id=?", (yid[3:],))
            w.db.close()
            c.close()
            c = client_mod.Client(cfg, root / "bus")
            w = watcher_mod.Watcher(c, None, None, None)
            c.request = transport
            line(z, 2)  # Attempted carrier stays; the newer end-phase row prevents a downgrade.
            line(y, 3)  # Intact ledger: identical unread Y appends, never invents another id.
            rows = c.outbox_rows()
            assert len(rows) == 3 and rows[0]["attempts"] == 1
            assert rows[1]["uuid"] == rows[1]["body"]["id"] == zid
            assert rows[-1]["body"]["epoch"] < rows[1]["body"]["epoch"]
            assert c._drain() == (3, False, False)
            print("W28", label, {"appended": rows[-1], "response": sent[-1][1]})
            assert not sent[-1][1][1].get("duplicate")
            assert rows[0]["uuid"] == first_wire["id"] == xid
            assert rows[-1]["uuid"] == rows[-1]["body"]["id"] == yid
            appended.append((rows[-1]["uuid"], rows[-1]["body"]))
            held = po._conn().execute("SELECT * FROM events WHERE id=?", (yid,)).fetchone()
            assert held is not None and held["epoch"] == rows[-1]["body"]["epoch"]
            # Accepted Y is an older END and cannot close the newer Stop's epoch.
            assert po._conn().execute("SELECT seen FROM session_epochs WHERE address='master/worker'").fetchone()[0] == rows[1]["body"]["epoch"]
            h.upsert(status="done", state="ended", ended_at=T, last_seen=T - 10)
            clock[0] = T + 1000
            result = po.purge_threads([h.thread], host="peer", dry_run=False)
            outcomes.append((len(result["purged"]), [r["reason"] for r in result["skipped"]]))
        finally:
            w.db.close()
            c.close()
            po.close()
    assert appended[0] == appended[1]
    # Z's newer Stop is open evidence on both hubs; replaying Y cannot close it.
    assert outcomes == [(0, ["live_origin"]), (0, ["live_origin"])]


@pytest.mark.parametrize("replay", [True, False], ids=["replay", "no-replay-control"])
def test_W29_changed_recap_replay_keeps_live_origin(tmp_path: Path, monkeypatch, replay: bool) -> None:
    from test_agent_bus_client import _historical_bus_module

    monkeypatch.setenv("HOME", str(tmp_path))
    base = "eb648a688e33c348a303b7a3a3f9e1ad53ce2411"
    old_client = _historical_bus_module(tmp_path, base)
    old_store = _historical_bus_module(tmp_path, base, "agent_bus_store")
    old_watcher = _historical_bus_module(tmp_path, base, "agent_watcher")
    child = subprocess.Popen([sys.executable, "-c",
        "import sys\nfor line in sys.stdin:\n print(sum(range(int(line))),flush=True)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    transcript = tmp_path / "transcript.jsonl"
    rec = json.loads(proc_record("Stop", child.pid, 2))
    rec["transcript_path"] = str(transcript)
    raw = (json.dumps(rec) + "\n").encode()
    yid = "sp-" + agent_watcher._h(raw.strip())
    outcomes = []
    try:
        for label, client_mod, watcher_mod, hub in (
                ("N", agent_bus, agent_watcher, store), ("B", old_client, old_watcher, old_store)):
            root = tmp_path / label
            cfg = {"key": "fixture", "host": "master", "po_url": "http://127.0.0.1:1"}
            c = client_mod.Client(cfg, root / "bus")
            w = watcher_mod.Watcher(c, None, None, None)
            clock = [T]
            po = hub.PostOffice(root / "po.db", clock=lambda: clock[0])
            po._known_hosts = lambda: {"peer": "fixture", "master": "fixture"}
            h = History(po, clock)
            h.setup()
            sent = []

            def transport(method, sub, body, **kwargs):
                answer = po.dispatch(method, sub, "master", body)
                sent.append((dict(body), answer))
                return answer

            def ingest(line, offset):
                clock[0] = T + offset
                w.spool.write_bytes(line)
                with patch.object(watcher_mod.time, "time", return_value=clock[0]), patch.object(
                        watcher_mod.time, "time_ns", return_value=int(clock[0] * 1e9)):
                    w._ingest_spool()

            def text(value):
                transcript.write_text(json.dumps({"type": "assistant", "message": {"content": value}}) + "\n")

            try:
                text("old assistant work")
                ingest(proc_record("SessionEnd", None, 1, orphan=True), 0)
                act = w._spool_act

                def lost(*args, **kwargs):
                    transport(*args, **kwargs)
                    raise RuntimeError("crash after hub commit before spool_seen")

                def crash(*args):
                    act(*args)
                    c.request = lost
                    c._drain()

                with patch.object(w, "_spool_act", crash), pytest.raises(RuntimeError, match="before spool_seen"):
                    ingest(raw, 1)
                first = sent[-1][0]
                assert not sent[-1][1][1].get("duplicate")
                assert not w.db.one("SELECT 1 FROM spool_seen WHERE id=?", (yid[3:],))
                w.db.close()
                c.close()
                c = client_mod.Client(cfg, root / "bus")
                w = watcher_mod.Watcher(c, None, None, None)
                c.request = transport
                clock[0] = T + 2
                assert c._drain() == (1, False, False)
                # Recovered Y is still unread; process fresh Z without deleting its intact ledger.
                with patch.object(watcher_mod.time, "time", return_value=T + 2.1):
                    w._spool_line(proc_record("SessionEnd", child.pid, 3))
                c.request = lambda *args, **kwargs: (0, {"error": "lost transport"})
                assert c._drain() == (0, True, False)
                child.stdin.write("1000000\n")
                child.stdin.flush()
                assert child.stdout.readline().strip() == "499999500000"
                assert child.poll() is None
                text("NEW assistant work received only in replay recap")
                if replay:
                    # _ingest_spool naturally re-reads the identical raw Y at its unread offset.
                    clock[0] = T + 3
                    with patch.object(watcher_mod.time, "time", return_value=clock[0]):
                        w._ingest_spool()
                    rows = c.outbox_rows()
                    assert len(rows) == 2 and rows[0]["attempts"] == 1
                    assert rows[-1]["body"]["id"] == yid
                    assert rows[-1]["body"]["recap"] != first["recap"]
                    epoch = rows[-1]["body"]["epoch"]
                    if label == "N":
                        assert proc_rows(SimpleNamespace(w=w)) == [{"sid": "worker", "proc": child.pid, "epoch": epoch}]
                c.request = transport
                clock[0] = T + 4
                assert c._drain() == (2 if replay else 1, False, False)
                if replay:
                    assert not sent[-1][1][1].get("duplicate")
                ended_directory(h)
                clock[0] = T + 1000
                result = po.purge_threads([h.thread], host="peer", dry_run=False)
                outcome = (len(result["purged"]), [r["reason"] for r in result["skipped"]])
                print("W29", label, {"replay": replay, "purged": outcome[0], "skipped": outcome[1]})
                assert child.poll() is None
                assert outcome == ((0, ["live_origin"]) if replay else (1, [])), result
                if replay:
                    assert po._conn().execute("SELECT seen FROM session_epochs WHERE address='master/worker'").fetchone()[0] == epoch
                outcomes.append(outcome)
            finally:
                w.db.close()
                c.close()
                po.close()
    finally:
        child.stdin.close()
        assert child.wait(timeout=10) == 0
        child.stdout.close()
    assert outcomes[0] == outcomes[1]


def test_W30_dead_process_replay_purges_like_base(tmp_path: Path, monkeypatch, dead_pid: int) -> None:
    from test_agent_bus_client import _historical_bus_module

    monkeypatch.setenv("HOME", str(tmp_path))
    base = "eb648a688e33c348a303b7a3a3f9e1ad53ce2411"
    modules = [_historical_bus_module(tmp_path, base, name)
               for name in ("agent_bus", "agent_watcher", "agent_bus_store")]
    raw = proc_record("Stop", dead_pid, 1)
    for label, client_mod, watcher_mod, hub in (("N", agent_bus, agent_watcher, store), ("B", *modules)):
        root = tmp_path / label
        cfg = {"key": "fixture", "host": "master", "po_url": "http://127.0.0.1:1"}
        c = client_mod.Client(cfg, root / "bus")
        w = watcher_mod.Watcher(c, None, None, None)
        clock = [T]
        po = hub.PostOffice(root / "po.db", clock=lambda: clock[0])
        po._known_hosts = lambda: {"peer": "fixture", "master": "fixture"}
        h = History(po, clock)
        h.setup()
        sent = []

        def transport(method, sub, body, **kwargs):
            answer = po.dispatch(method, sub, "master", {**body, "thread": h.thread})
            sent.append(answer)
            return answer

        try:
            w.spool.write_bytes(raw)
            act = w._spool_act

            def lost(*args, **kwargs):
                assert transport(*args, **kwargs)[0] == 200
                raise RuntimeError("crash after commit before spool_seen")

            def crash(*args):
                act(*args)
                c.request = lost
                c._drain()

            with patch.object(w, "_spool_act", crash), patch.object(watcher_mod.time, "time", return_value=T), \
                    pytest.raises(RuntimeError, match="before spool_seen"):
                w._ingest_spool()
            assert not w.db.one("SELECT 1 FROM spool_seen")
            w.db.close()
            c.close()
            c = client_mod.Client(cfg, root / "bus")
            w = watcher_mod.Watcher(c, None, None, None)
            c.request = transport
            clock[0] = T + 1
            assert c._drain() == (1, False, False)
            with patch.object(watcher_mod.time, "time", return_value=T + 2):
                w._spool_line(proc_record("SessionEnd", dead_pid, 2))
            clock[0] = T + 2
            assert c._drain() == (1, False, False)
            assert not proc_rows(SimpleNamespace(w=w))
            ended_directory(h)
            clock[0] = T + 1000
            assert len(po.purge_threads([h.thread], host="peer", dry_run=True)["purged"]) == 1
            with patch.object(watcher_mod.time, "time", return_value=T + 3):
                w._ingest_spool()  # Intact ledger and unread retained Stop, not manufactured replay state.
            clock[0] = T + 4
            assert c._drain() == (1, False, False) and sent[-1][1].get("duplicate")
            ended_directory(h)
            h.purge(1000, None)
            print("W30", label, "purged=1 skipped=[]")
        finally:
            w.db.close()
            c.close()
            po.close()


def test_W31_untagged_overwrite_replay_keeps_like_base(tmp_path: Path, monkeypatch) -> None:
    from test_agent_bus_client import _historical_bus_module

    monkeypatch.setenv("HOME", str(tmp_path))
    base = "eb648a688e33c348a303b7a3a3f9e1ad53ce2411"
    old_client = _historical_bus_module(tmp_path, base)
    old_store = _historical_bus_module(tmp_path, base, "agent_bus_store")
    for label, client_mod, hub in (("N", agent_bus, store), ("B", old_client, old_store)):
        c = client_mod.Client({"key": "fixture", "host": "master", "po_url": "http://127.0.0.1:1"}, tmp_path / label)
        clock = [T]
        po = hub.PostOffice(tmp_path / f"{label}.db", clock=lambda: clock[0])
        po._known_hosts = lambda: {"peer": "fixture", "master": "fixture"}
        h = History(po, clock)
        h.setup()

        def transport(method, sub, body, **kwargs):
            return po.dispatch(method, sub, "master", {**body, "thread": h.thread})

        def lost(*args, **kwargs):
            assert transport(*args, **kwargs)[0] == 200
            return 0, {"error": "lost response"}

        try:
            # REVIEW22 overwrite uses public Client bodies, not _ingest_spool.
            stop = {"id": "A", "session_address": "master/worker", "event": "turn_ended"}
            replay = {**stop, "id": "B"}
            c.enqueue("events", stop)
            c.enqueue("events", replay)
            clock[0] = T + 1
            c.request = lost
            assert c._drain() == (0, True, False)
            c.enqueue("events", {**stop, "id": "C", "event": "session_ended"})
            c.enqueue("events", replay)
            assert [r["uuid"] for r in c.outbox_rows()] == ["A", "C"]
            h.upsert(status="done", state="ended", ended_at=T + 4, last_seen=T - 10)
            c.request = transport
            for offset, ident in ((2, "A"), (3, "C")):
                clock[0] = T + offset
                assert c._drain(stop_after=ident) == (1, False, False)
            h.purge(1000)
            print("W31", label, "purged=0 skipped=live_origin")
        finally:
            c.close()
            po.close()


@pytest.mark.parametrize("schedule", ["tag-loss", "lost-response"], ids=["W32", "W33"])
def test_W32_W33_tag_loss_and_retry_match_base(tmp_path: Path, monkeypatch, schedule: str) -> None:
    from test_agent_bus_client import _historical_bus_module

    monkeypatch.setenv("HOME", str(tmp_path))
    base = "eb648a688e33c348a303b7a3a3f9e1ad53ce2411"
    old_client = _historical_bus_module(tmp_path, base)
    old_store = _historical_bus_module(tmp_path, base, "agent_bus_store")
    outcomes = []
    for label, client_mod, hub in (("N", agent_bus, store), ("B", old_client, old_store)):
        c = client_mod.Client({"key": "fixture", "host": "master", "po_url": "http://127.0.0.1:1"}, tmp_path / label)
        clock = [T]
        po = hub.PostOffice(tmp_path / f"{label}.db", clock=lambda: clock[0])
        po._known_hosts = lambda: {"peer": "fixture", "master": "fixture"}
        h = History(po, clock)
        h.setup()
        sent = []

        def transport(method, sub, body, **kwargs):
            result = po.dispatch(method, sub, "master", body)
            sent.append(result)
            return result

        def lost(*args, **kwargs):
            assert transport(*args, **kwargs)[0] == 200
            return 0, {"error": "lost response"}

        try:
            body = {"id": "X", "session_address": "master/worker", "event": "turn_ended"}
            if schedule == "tag-loss":
                for ident in ("X", "Y"):
                    c.enqueue("events", {**body, "id": ident, "epoch": 10})
                c.request = transport
                clock[0] = T + 1
                assert c._drain() == (1, False, False)
                h.event(2, "session_ended", 10, ident="end")
                c.enqueue("events", {**body, "id": "Y"})
            else:
                h.upsert(status="running", state="idle", ended_at=None, last_seen=T - 10)
                c.enqueue("events", body)
                c.request = lost
                clock[0] = T + 1
                assert c._drain() == (0, True, False)
                c.enqueue("events", {**body, "id": "end", "event": "session_ended"})
                c.enqueue("sessions/upsert", {"batch": [{"session_id": "worker", "status": "done",
                    "state": "ended", "ended_at": T + 2, "last_seen": T - 10}]})
            c.request = transport
            clock[0] = T + 3
            assert c._drain() == (1 if schedule == "tag-loss" else 3, False, False)
            if schedule == "tag-loss":
                assert not sent[-1][1].get("duplicate")
                h.upsert(status="done", state="ended", ended_at=T + 2, last_seen=T - 10)
                clock[0] = T + 1000
                result = po.purge_threads([h.thread], host="peer", dry_run=False)
                assert not result["purged"] and [(r["thread"], r["reason"]) for r in result["skipped"]] == [(h.thread, "live_origin")]
                assert h.thread in {r[0] for r in po._conn().execute("SELECT thread FROM threads")}
                h.upsert(ended_at=T + 4)
            else:
                assert sent[-3][1].get("duplicate")
                assert po._conn().execute("SELECT created_at FROM events WHERE id='X'").fetchone()[0] == T + 1
            peers = {r[0] for r in po._conn().execute("SELECT thread FROM threads")} - {h.thread}
            assert peers
            clock[0] = T + 1001
            result = po.purge_threads([h.thread], host="peer", dry_run=False)
            assert [r["thread"] for r in result["purged"]] == [h.thread] and not result["skipped"]
            assert {r[0] for r in po._conn().execute("SELECT thread FROM threads")} == peers
            outcomes.append("kept then purged at 1001" if schedule == "tag-loss" else "purged at 1001")
            print(schedule, label, outcomes[-1])
        finally:
            c.close()
            po.close()
    assert outcomes[0] == outcomes[1]


def test_open_from_one_preserves_epoch_and_keeps(sender: Sender, history: History, dead_pid: int) -> None:
    with patch.object(agent_watcher.time, "time", return_value=.001):
        sender.w._spool_line(proc_record("UserPromptSubmit", os.getpid()))
        assert sender.take()[0]["epoch"] == 1
        sender.w._spool_line(proc_record("SessionEnd", dead_pid))
    end, = sender.take()
    assert end["epoch"] == end["open_from"] == 1
    deliver(history, end, 1)  # No start reaches the hub: the end itself is the evidence.
    row = history.po._conn().execute("SELECT * FROM session_epochs").fetchone()
    assert row["ended"] is None and row["ended_seen_at"] == T + 1 and row["seen"] == 1
    ended_directory(history)
    history.purge(1000)
    assert sender.w.db.one("SELECT epoch FROM lifecycle_epoch WHERE sid='worker'")["epoch"] == 2


def test_W34_long_explicit_id_preserves_new_live_work(sender: Sender, history: History) -> None:
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    trace = []

    def transport(method, sub, body, **kwargs):
        result = history.po.dispatch(method, sub, "master", body)
        trace.append((body, result))
        return result

    def ingest(offset):
        with patch.object(agent_watcher.time, "time", return_value=T + offset), patch.object(
                agent_watcher.time, "time_ns", return_value=int((T + offset) * 1e9)):
            sender.w._ingest_spool()

    sender.client.request = transport
    try:
        history.event(1, "session_ended", 100, ident="cap", open_from=11)
        replay = b'{"hook_event_name":"UserPromptSubmit","session_id":"worker"}\n'
        sender.w.spool.write_bytes(replay)
        act = sender.w._spool_act

        def crash(*args):
            act(*args)
            # Legal optional routing hint, supplied through the real API before send.
            # Today's CLI spool producer does not attach this hint itself.
            body, = [r["body"] for r in sender.client.outbox_rows()]
            sender.client.enqueue("events", {**body, "thread": history.thread})
            history.clock[0] = T + 2
            assert sender.client._drain() == (1, False, False)
            raise RuntimeError("crash after send before spool_seen")

        with patch.object(sender.w, "_spool_act", crash), pytest.raises(RuntimeError, match="before spool_seen"):
            ingest(2)
        old_id = "sp-" + agent_watcher._h(replay.strip())
        assert trace[-1][0]["id"] == old_id and not trace[-1][1][1].get("duplicate")
        assert not sender.w.db.one("SELECT 1 FROM spool_seen WHERE id=?", (old_id[3:],))
        history.clock[0] = T + 3
        history.upsert(status="done", state="ended", ended_at=T + 3, last_seen=T - 10)
        history.purge(1000)
        history.clock[0] = T + 1001
        history.call("watch", {"subscriber": "peer/dashboard-human", "peer": "master/worker"}, "peer")
        close = history.call("events", {"id": "close", "session_address": "master/worker",
                                        "event": "session_ended", "epoch": 200})
        peer = close["letters"][0]["thread"]
        history.call("thread/close", {"thread": peer}, "peer")
        sender.w.db.close()
        sender.w = agent_watcher.Watcher(sender.client, None, None, None)
        ingest(90000)  # Intact ledger and unread offset naturally replay the crashed line.
        before, = sender.client.outbox_rows()
        assert before["uuid"] == old_id and before["attempts"] == 0
        record = json.loads(proc_record("UserPromptSubmit", child.pid, 90001))
        record["id"] = "q" * 118
        raw = (json.dumps(record) + "\n").encode()
        sender.w.spool.write_bytes(raw)
        ingest(90001)
        pending, = sender.client.outbox_rows()
        expected_id = "sp-" + "q" * 118
        epoch = pending["body"]["epoch"]
        assert proc_rows(sender) == [{"sid": "worker", "proc": child.pid, "epoch": epoch}]
        history.clock[0] = T + 90001
        assert sender.client._drain() == (1, False, False)
        seen = history.po._conn().execute("SELECT seen FROM session_epochs").fetchone()[0]
        purge = history.po.purge_threads([peer], host="peer", dry_run=False)
        print("W24", {"response": trace[-1][1], "seen": seen, "epoch": epoch,
                      "purged": purge["purged"], "skipped": purge["skipped"], "pending": pending})
        assert child.poll() is None
        assert trace[-1][1] == (200, {"id": old_id, "duplicate": True}), purge
        assert seen == epoch
        assert not history.po._conn().execute("SELECT 1 FROM events WHERE id=?", (expected_id,)).fetchone()
        assert not purge["purged"] and purge["skipped"][0]["reason"] in ("peer_live", "live_origin")
        assert pending["sub"] == "events" and pending["attempts"] == 0 and not pending["inflight"]
        assert pending["uuid"] == pending["body"]["id"] == old_id
        assert pending["body"]["own_id"] == expected_id
        sender.w.spool.write_bytes(proc_record("SessionEnd", child.pid, 90002))
        ingest(90002)
        history.clock[0] = T + 90002
        assert sender.client._drain() == (1, False, False)
        history.upsert(status="done", state="ended", ended_at=T + 3, last_seen=T - 10)
        history.clock[0] = T + 90302
        released = history.po.purge_threads([peer], host="peer", dry_run=False)
        assert [r["thread"] for r in released["purged"]] == [peer] and not released["skipped"]
    finally:
        child.stdin.close()
        assert child.wait(timeout=10) == 0


def test_W35_spool_trim_preserves_legacy_on_both(tmp_path: Path, monkeypatch) -> None:
    from test_agent_bus_client import _historical_bus_module

    monkeypatch.setenv("HOME", str(tmp_path))
    base = _historical_bus_module(tmp_path, "eb648a688e33c348a303b7a3a3f9e1ad53ce2411", "agent_bus_store")
    results = []
    for label, module in (("N", store), ("B", base)):
        sender = Sender(tmp_path / label / "bus")
        clock = [T - 90000]
        po = module.PostOffice(tmp_path / label / "po.db", clock=lambda: clock[0])
        po._known_hosts = lambda: {"peer": "fixture", "master": "fixture"}
        h = History(po, clock)
        h.setup()
        transcript = tmp_path / label / "transcript.jsonl"

        def stop(nonce, tagged=True):
            rec = {"hook_event_name": "Stop", "session_id": "worker", "id": f"line-{nonce}",
                   "transcript_path": str(transcript)}
            if tagged:
                rec["santa"] = {"v": 2, "ts": nonce}
            return json.dumps(rec).encode()

        def line(raw, at):
            with patch.object(agent_watcher.time, "time", return_value=T + at):
                sender.w._spool_line(raw)

        def transport(method, sub, body, **kwargs):
            return po.dispatch(method, sub, "master", {**body, "thread": h.thread})

        def drain(at):
            clock[0] = T + at
            sender.client.request = transport
            assert sender.client._drain() == (1, False, False)

        try:
            transcript.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "legacy"}}) + "\n")
            line(stop("legacy", False), 1)
            drain(1)
            raw = stop(0)
            act = sender.w._spool_act

            def crash(*args):
                act(*args)
                raise RuntimeError("before spool_seen")

            with patch.object(sender.w, "_spool_act", crash), pytest.raises(RuntimeError, match="before spool_seen"):
                line(raw, 2)
            drain(2)
            for i in range(1, 198):
                line(stop(i), i + 2)
                drain(i + 2)
            assert po._conn().execute("SELECT count(*) FROM events WHERE session_address='master/worker'").fetchone()[0] == 199
            sender.w.db.close()
            sender.w = agent_watcher.Watcher(sender.client, None, None, None)
            line(raw, 200)
            transcript.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "new work"}}) + "\n")
            line(stop("fresh"), 201)
            sender.client.request = lambda *a, **k: (0, {"error": "offline"})
            assert sender.client._drain() == (0, True, False)
            line(json.dumps({"hook_event_name": "SessionEnd", "session_id": "worker", "id": "line-end",
                             "santa": {"v": 2, "ts": 202, "orphan": False}}).encode(), 202)
            assert len(sender.client.outbox_rows()) == 2
            clock[0] = T + 203
            sender.client.request = transport
            assert sender.client._drain() == (2, False, False)
            h.upsert(status="done", state="ended", ended_at=T, last_seen=T - 10)
            c = po._conn()
            assert c.execute("SELECT 1 FROM events WHERE id='sp-line-legacy'").fetchone()
            assert [module._final_end(c, "master/worker", T + 203 + d, 300) for d in (1, 300, 1000)] == [False] * 3
            clock[0] = T + 1203
            result = po.purge_threads([h.thread], host="peer", dry_run=False)
            assert not result["purged"] and [x["reason"] for x in result["skipped"]] == ["live_origin"]
            results.append([{**dict(r), "thread": "requested" if r["thread"] == h.thread else r["thread"]}
                            for r in po._conn().execute("SELECT * FROM events WHERE session_address='master/worker' AND id NOT LIKE 'sys:own:%' ORDER BY id")])
        finally:
            sender.close()
            po.close()
    # Recap paths are transport metadata, not stored event data; plain audit is identical.
    assert results[0] == results[1]


def test_W36_replayed_old_stop_preserves_newer_state(tmp_path: Path, monkeypatch) -> None:
    from test_agent_bus_client import _historical_bus_module

    monkeypatch.setenv("HOME", str(tmp_path))
    base = "eb648a688e33c348a303b7a3a3f9e1ad53ce2411"
    old_client = _historical_bus_module(tmp_path, base)
    old_watcher = _historical_bus_module(tmp_path, base, "agent_watcher")
    old_store = _historical_bus_module(tmp_path, base, "agent_bus_store")
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    results = []
    try:
        for label, client_mod, watcher, hub in (("N", agent_bus, agent_watcher, store),
                                               ("B", old_client, old_watcher, old_store)):
            client = client_mod.Client({"key": "fixture", "host": "master", "po_url": "http://127.0.0.1:1"}, tmp_path / label)
            w = watcher.Watcher(client, None, None, None)
            clock = [T]
            po = hub.PostOffice(tmp_path / f"w36-{label}.db", clock=lambda: clock[0])
            po._known_hosts = lambda: {"peer": "fixture", "master": "fixture"}
            h = History(po, clock)
            h.setup()
            transcript = tmp_path / label / "old.jsonl"
            transcript.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "OLD finished turn"}}) + "\n")
            def old(ident):
                return json.dumps({"id": ident, "hook_event_name": "Stop", "session_id": "worker",
                                   "transcript_path": str(transcript), "santa": {"v": 2, "ppid": child.pid}}).encode()
            def line(raw, at):
                with patch.object(watcher.time, "time", return_value=T + at):
                    w._spool_line(raw)
            def drain(at):
                clock[0] = T + at
                assert client._drain() == (1, False, False)
            client.request = lambda method, sub, body, **kw: po.dispatch(method, sub, "master", body)
            try:
                act = w._spool_act
                def crash(*args):
                    act(*args)
                    raise RuntimeError("before spool_seen")
                for ident in ("X", "Z"):
                    with patch.object(w, "_spool_act", crash), pytest.raises(RuntimeError, match="before spool_seen"):
                        line(old(ident), 1)
                drain(2)
                line(proc_record("SessionEnd", child.pid, 3), 3)
                drain(3)
                newer = tmp_path / label / "new.jsonl"
                newer.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "NEW work recap"}}) + "\n")
                line(json.dumps({"id": "NEW-stop", "hook_event_name": "Stop", "session_id": "worker", "transcript_path": str(newer)}).encode(), 3.5)
                drain(3.5)
                line(json.dumps({"id": "NEW-start", "hook_event_name": "UserPromptSubmit", "session_id": "worker"}).encode(), 4)
                drain(4)
                def state():
                    return dict(po._conn().execute("SELECT state,last_activity,last_seen FROM sessions WHERE address='master/worker'").fetchone())
                before = state()
                w.db.close()
                w = watcher.Watcher(client, None, None, None)
                for ident in ("X", "Z"):
                    line(old(ident), 5)
                drain(6)
                assert child.poll() is None
                assert state() == before == {"state": "busy", "last_activity": "NEW work recap", "last_seen": T + 4}
                results.append((state(), po._conn().execute("SELECT seen FROM session_epochs").fetchone()[0]))
            finally:
                w.db.close()
                client.close()
                po.close()
        assert results[0][0] == results[1][0] and results[0][1] >= results[1][1]
    finally:
        child.stdin.close()
        assert child.wait(timeout=10) == 0
