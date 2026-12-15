"""po-purge CLI drives the real PostOffice.purge_threads against a real po.db (HOME redirected)."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("prov_under_test", ROOT / "scripts/agent_bus_provision.py")
prov = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prov)
sspec = importlib.util.spec_from_file_location("store_for_cli_tests", ROOT / "dashboard/agent_bus_store.py")
store = importlib.util.module_from_spec(sspec)
sspec.loader.exec_module(store)

OLD = time.time() - 100 * 3600  # seeded 100h ago, so the 12h default window has passed


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    d = tmp_path / ".santaclaude" / "agent-bus"
    d.mkdir(parents=True)
    (d / "po.json").write_text(json.dumps({"listen": []}))
    po = store.PostOffice(d / "po.db", clock=lambda: OLD)
    po._known_hosts = lambda: {"peer": "x", "master": "y"}
    yield po
    po.close()


def terminal(po, ident, host="peer"):
    d = {"id": ident, "to": "master/worker", "kind": "request", "text": "t", "project": "p"}
    code, r = po.dispatch("POST", "messages", host, d)
    assert code == 200
    thread = r["thread"]
    done = dict(d, id=ident + "-done", kind="done", thread=thread)
    assert po.dispatch("POST", "messages", host, done)[0] == 200
    return thread


def open_thread(po, ident):
    code, r = po.dispatch("POST", "messages", "peer", {"id": ident, "to": "master/worker", "kind": "request",
                                                      "text": "t", "project": "p"})
    assert code == 200
    return r["thread"]


def test_join_rotation_preserves_legacy_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = prov._ensure_dir() / "client.json"
    policy = {"cross_host_autoland": False, "projects_roots": ["/custom"], "other": {"setting": 1},
              "accept_requests": False, "enabled": False, "dashboard_url": "http://localhost:1000"}
    prov._write(path, dict(policy, host="peer", key="x" * 32))
    keys = []
    def hub_run(args, command, host, stdin_text):
        assert command == "po-add-host" and host == "peer"
        keys.append(stdin_text.splitlines())
        return 0, "", ""
    monkeypatch.setattr(prov, "_hub_run", hub_run)
    for _ in range(2):
        assert prov.main(["join", "--host", "peer", "--hub", "master", "--po-url", "http://localhost:2000", "--rotate"]) == 0
        cfg = json.loads(path.read_text())
        assert [cfg["key"], cfg["mail_key"]] == keys[-1]
        assert all(cfg[k] == v for k, v in policy.items())
    assert keys[0] != keys[1]


def threads_left(hub):
    return {r[0] for r in hub._conn().execute("SELECT thread FROM threads")}


def run(capsys, *argv):
    store.confirm_operator = lambda review: True
    prov._load_store = lambda: store
    code = prov.main(["po-purge", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_dry_run_reports_and_deletes_nothing(hub, capsys):
    tid = terminal(hub, "a1")
    code, out, _ = run(capsys, "--thread", tid)
    assert code == 0
    res = json.loads(out)
    assert res["dry_run"] is True and [x["thread"] for x in res["purged"]] == [tid]
    assert res["export_path"] is None
    assert tid in threads_left(hub)


def test_stale_purges_terminal_across_hosts_and_keeps_open_and_protected(hub, capsys):
    mac = terminal(hub, "m1", "peer")
    other_party = terminal(hub, "s1", "master")  # a thread this CLI must reach regardless of host (admin path)
    still_open = open_thread(hub, "o1")
    code, out, _ = run(capsys, "--confirm", "--stale", "--protect", other_party)
    assert code == 0
    res = json.loads(out)
    assert [x["thread"] for x in res["purged"]] == [mac]
    reasons = {x["thread"]: x["reason"] for x in res["skipped"]}
    assert reasons[other_party] == "protected" and reasons[still_open] == "open_status"
    assert Path(res["export_path"]).is_file()
    assert threads_left(hub) == {other_party, still_open}
    # Replay barrier is permanent and records --by.
    row = hub._conn().execute("SELECT purged_by FROM purged_threads WHERE thread=?", (mac,)).fetchone()
    assert row[0] == "dashboard-human"


def test_explicit_thread_by_and_not_found(hub, capsys):
    tid = terminal(hub, "e1")
    code, out, _ = run(capsys, "--thread", tid, "--thread", "letter:ghost", "--by", "ops-admin", "--confirm")
    assert code == 2 and threads_left(hub) == {tid}
    code, out, _ = run(capsys, "--thread", tid, "--thread", "letter:ghost", "--confirm")
    assert code == 0
    res = json.loads(out)
    assert [x["thread"] for x in res["purged"]] == [tid]
    assert {"thread": "letter:ghost", "reason": "not_found"} in res["skipped"]
    assert hub._conn().execute("SELECT purged_by FROM purged_threads").fetchone()[0] == "dashboard-human"


def test_min_age_hours_keeps_young_thread(hub, capsys):
    tid = terminal(hub, "y1")
    code, out, _ = run(capsys, "--thread", tid, "--min-age-hours", "1000", "--dry-run")
    assert code == 0
    assert json.loads(out)["skipped"][0]["reason"] == "young"


def test_requires_selection_and_rejects_both(hub, capsys):
    with pytest.raises(SystemExit) as e:
        prov.main(["po-purge"])
    assert e.value.code == 2
    with pytest.raises(SystemExit) as e:
        prov.main(["po-purge", "--stale", "--thread", "letter:x"])
    assert e.value.code == 2
    capsys.readouterr()


def test_invalid_thread_id_is_refused_without_traceback(hub, capsys):
    code, out, err = run(capsys, "--thread", "not-a-thread")
    assert code == 2 and out == "" and "purge refused" in err


def test_negative_min_age_is_refused(hub, capsys):
    code, _, err = run(capsys, "--stale", "--min-age-hours", "-1")
    assert code == 2 and "min_age_hours" in err


def test_not_the_post_office_fails_and_creates_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    code, _, err = run(capsys, "--stale")
    assert code == 2 and "not the post office" in err
    assert not (tmp_path / ".santaclaude" / "agent-bus" / "po.db").exists()


def test_missing_db_is_not_created(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    d = tmp_path / ".santaclaude" / "agent-bus"
    d.mkdir(parents=True)
    (d / "po.json").write_text(json.dumps({"listen": []}))
    code, _, err = run(capsys, "--stale")
    assert code == 2 and "does not exist" in err
    assert not (d / "po.db").exists()


def test_po_json_db_override_is_honoured(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    d = tmp_path / ".santaclaude" / "agent-bus"
    d.mkdir(parents=True)
    custom = tmp_path / "elsewhere.db"
    (d / "po.json").write_text(json.dumps({"listen": [], "db": str(custom)}))
    po = store.PostOffice(custom, clock=lambda: OLD)
    po._known_hosts = lambda: {"peer": "x", "master": "y"}
    tid = terminal(po, "c1")
    code, out, _ = run(capsys, "--thread", tid, "--confirm")
    assert code == 0 and [x["thread"] for x in json.loads(out)["purged"]] == [tid]
    assert threads_left(po) == set()
    po.close()
    assert sqlite3.connect(custom).execute("SELECT COUNT(*) FROM purged_threads").fetchone()[0] == 1
