#!/usr/bin/env python3
"""Guarded delete (expected_revision) and exact undelete, through the REAL gateway routes and store.

Nothing live is touched: the real app.main / app.store / app.db / app.auth on an ISOLATED temporary SQLite
DB with a synthetic admin key; only the vector index (mem0/Qdrant) is replaced by a fake at the I/O
boundary, exactly as in tests/test_http_regressions.py and tests/test_memory_reorganize.py.

If the `mem0` package is not installed (it is only in the gateway runtime venv), app.mem0_engine is replaced
by an empty stub module for the duration of each test.

Run:  <python with fastapi+pytest> -m pytest tests/test_memory_delete_guard.py -q
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import shutil
import sys
import tempfile
import time
import types
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class FakeIndex:
    COLLECTION = "fake"

    def __init__(self) -> None:
        self.vectors: dict = {}
        self.fail_add = False
        self.fail_delete = False

    def add(self, *, mem_id, text, scope, project, revision, lineage_id):
        if self.fail_add:
            raise RuntimeError("index down")
        vid = str(uuid.uuid4())
        self.vectors[vid] = {"mem_id": mem_id, "text": text, "scope": scope, "project": project,
                             "revision": revision, "lineage_id": lineage_id}
        return vid

    def search(self, query, scope, project, limit):
        return [{"mem_id": p["mem_id"], "score": 0.9, "vector_id": v}
                for v, p in self.vectors.items()
                if p["scope"] == scope and (scope != "project" or p["project"] == project)][:limit]

    def delete_vector(self, vector_id):
        if self.fail_delete:
            raise RuntimeError("index down")
        self.vectors.pop(vector_id, None)

    def register_providers(self):
        pass

    def memory(self):
        return object()


@pytest.fixture()
def W(monkeypatch):
    from fastapi.testclient import TestClient

    tmp = tempfile.mkdtemp(prefix="wm-delguard-")
    monkeypatch.setenv("WM_DB_PATH", os.path.join(tmp, "authority.db"))
    monkeypatch.setenv("WM_INDEX_ATTEMPTS", "1")

    stubbed = importlib.util.find_spec("mem0") is None
    if stubbed:
        import app as app_pkg
        stub = types.ModuleType("app.mem0_engine")
        stub.COLLECTION = "stub"
        stub.register_providers = lambda: None
        stub.memory = lambda: object()
        monkeypatch.setitem(sys.modules, "app.mem0_engine", stub)
        monkeypatch.setattr(app_pkg, "mem0_engine", stub, raising=False)

    import app.db as db
    importlib.reload(db)
    import app.store as store
    importlib.reload(store)
    import app.auth as auth
    importlib.reload(auth)
    import app.main as main
    importlib.reload(main)

    index = FakeIndex()
    monkeypatch.setattr(store, "mem0_engine", index)
    monkeypatch.setattr(main, "mem0_engine", index)
    import app.gate.retrieval as retrieval
    monkeypatch.setattr(retrieval, "mem0_engine", index)

    kid = db.new_id("adm")
    secret, salt = db.new_secret(), db.new_secret()
    with db.tx() as conn:
        conn.execute("INSERT INTO admin_keys (key_id, key_salt, key_hash, label, created_at) VALUES (?,?,?,?,?)",
                     (kid, salt, db.hash_secret(secret, salt), "test", time.time()))
    with TestClient(main.app) as client:
        yield type("W", (), {"client": client, "H": {"Authorization": f"Bearer {kid}.{secret}"},
                             "db": db, "store": store, "index": index})
    db._conn = None
    shutil.rmtree(tmp, ignore_errors=True)
    if stubbed:
        for name in [n for n in sys.modules if n == "app" or n.startswith("app.")]:
            if name != "app":
                sys.modules.pop(name, None)


def seed(W, text="guarded delete target", scope="shared", project=None) -> str:
    body = {"scope": scope, "text": text}
    if project:
        body["project"] = project
    made = W.client.post("/v1/memories/propose", headers=W.H, json=body)
    assert made.status_code == 200, made.text
    mem_id = made.json()["mem_id"]
    ap = W.client.post("/v1/admin/approve", headers=W.H, json={"mem_id": mem_id})
    assert ap.status_code == 200 and ap.json()["published"] is True, ap.text
    return mem_id


def edit(W, mem_id, text, expected_revision) -> str:
    r = W.client.post("/v1/admin/update", headers=W.H,
                      json={"mem_id": mem_id, "text": text, "expected_revision": expected_revision})
    assert r.status_code == 200, r.text
    return r.json()["mem_id"]


def row(W, mem_id):
    r = W.db.query_one("SELECT * FROM memories WHERE mem_id=?", (mem_id,))
    return dict(r) if r else None


def live_texts(W, scope="shared", project=None) -> list:
    q = f"/v1/export?scope={scope}" + (f"&project={project}" if project else "")
    r = W.client.get(q, headers=W.H)
    assert r.status_code == 200, r.text
    return sorted(x["text"] for x in r.json()["results"])


# ======================================================================== (a) guarded delete

def test_delete_with_stale_expected_revision_is_refused_and_the_edit_survives(W):
    """The check-then-act race of scripts/memory_reorganize.py: GET (revision 1), an edit lands (revision 2),
    then DELETE. The DELETE carries expected_revision=1 and must be refused with 409 instead of deleting the
    whole lineage, including the newer edited text, unseen."""
    mem_id = seed(W, "original text")
    new_id = edit(W, mem_id, "edited text that must survive", 1)

    r = W.client.delete(f"/v1/admin/memories/{mem_id}?expected_revision=1", headers=W.H)

    assert r.status_code == 409, r.text
    assert row(W, new_id)["status"] == "approved"
    assert live_texts(W) == ["edited text that must survive"]


def test_delete_of_the_head_with_a_stale_revision_is_refused(W):
    """Same race, addressed by the NEW head id but with the revision the caller last saw."""
    mem_id = seed(W)
    new_id = edit(W, mem_id, "edited head", 1)

    r = W.client.delete(f"/v1/admin/memories/{new_id}?expected_revision=1", headers=W.H)

    assert r.status_code == 409, r.text
    assert row(W, new_id)["status"] == "approved"
    assert live_texts(W) == ["edited head"]


def test_delete_with_matching_revision_deletes_the_whole_lineage(W):
    mem_id = seed(W, "v1")
    new_id = edit(W, mem_id, "v2", 1)

    r = W.client.delete(f"/v1/admin/memories/{new_id}?expected_revision=2", headers=W.H)

    assert r.status_code == 200, r.text
    assert sorted(r.json()["deleted"]) == sorted([mem_id, new_id])
    assert (r.json()["head_mem_id"], r.json()["head_revision"]) == (new_id, 2)
    assert row(W, mem_id)["status"] == row(W, new_id)["status"] == "deleted"
    assert live_texts(W) == []
    assert W.index.vectors == {}


def test_delayed_delete_cleanup_does_not_clear_restored_vector(W, monkeypatch):
    mem_id = seed(W)
    purge = W.store._purge_vectors
    in_callback = False

    def interleaved_purge(ids):
        nonlocal in_callback
        failed = purge(ids)
        if not in_callback:
            in_callback = True
            W.store.reconcile()
            restored = W.store.undelete(mem_id, admin_id="test", expected_revision=1)
            assert restored["published"] is True
        return failed

    monkeypatch.setattr(W.store, "_purge_vectors", interleaved_purge)
    W.store.delete(mem_id, admin_id="test", expected_revision=1)
    restored_row = row(W, mem_id)
    assert restored_row["status"] == "approved"
    assert restored_row["indexed"] == 1
    assert restored_row["vector_id"] in W.index.vectors


def test_guarded_delete_of_an_already_deleted_row_is_refused(W):
    mem_id = seed(W)
    assert W.client.delete(f"/v1/admin/memories/{mem_id}?expected_revision=1", headers=W.H).status_code == 200
    r = W.client.delete(f"/v1/admin/memories/{mem_id}?expected_revision=1", headers=W.H)
    assert r.status_code == 409, r.text


def test_guarded_delete_of_a_pending_row_is_refused_and_the_row_is_untouched(W):
    made = W.client.post("/v1/memories/propose", headers=W.H, json={"scope": "shared", "text": "pending one"}).json()
    r = W.client.delete(f"/v1/admin/memories/{made['mem_id']}?expected_revision=1", headers=W.H)
    assert r.status_code == 409, r.text
    assert row(W, made["mem_id"])["status"] == "pending"


def test_unguarded_delete_keeps_the_legacy_behaviour(W):
    mem_id = seed(W)
    r = W.client.delete(f"/v1/admin/memories/{mem_id}", headers=W.H)
    assert r.status_code == 200 and r.json()["fully_purged"] is True
    assert W.client.delete("/v1/admin/memories/mem_missing?expected_revision=1", headers=W.H).status_code == 404


def test_delete_and_undelete_are_admin_only(W):
    mem_id = seed(W)
    key = W.client.post("/v1/admin/hosts", headers=W.H,
                        json={"host_id": "synthg", "allowed_projects": []}).json()["host_key"]
    hh = {"Authorization": f"Bearer {key}"}
    assert W.client.delete(f"/v1/admin/memories/{mem_id}?expected_revision=1", headers=hh).status_code == 403
    assert W.client.post("/v1/admin/undelete", headers=hh, json={"mem_id": mem_id}).status_code == 403
    assert row(W, mem_id)["status"] == "approved"


# ======================================================================== exact undelete

def _strip(r: dict, *, skip_updated: bool = False) -> dict:
    drop = {"vector_id"} | ({"updated_at"} if skip_updated else set())
    return {k: v for k, v in r.items() if k not in drop}


def test_undelete_restores_a_single_revision_row_exactly_and_searchable_again(W):
    mem_id = seed(W, "restorable fact")
    before = row(W, mem_id)
    assert W.client.delete(f"/v1/admin/memories/{mem_id}?expected_revision=1", headers=W.H).status_code == 200
    assert live_texts(W) == []

    r = W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": mem_id})

    assert r.status_code == 200, r.text
    assert r.json()["published"] is True and r.json()["mem_id"] == mem_id
    after = row(W, mem_id)
    assert _strip(after) == _strip(before)                       # every column but the new vector pointer
    assert after["vector_id"] and after["vector_id"] in W.index.vectors
    assert live_texts(W) == ["restorable fact"]
    assert W.client.get(f"/v1/memories/{mem_id}", headers=W.H).json()["revision"] == 1
    hits = W.client.post("/v1/memories/search", headers=W.H,
                         json={"query": "restorable fact", "scope": "shared"}).json()["results"]
    assert [h["mem_id"] for h in hits] == [mem_id]


def test_undelete_restores_the_head_and_the_superseded_chain_and_is_idempotent_by_refusal(W):
    m1 = seed(W, "v1")
    m2 = edit(W, m1, "v2", 1)
    m3 = edit(W, m2, "v3", 2)
    before = {m: row(W, m) for m in (m1, m2, m3)}
    assert [before[m]["status"] for m in (m1, m2, m3)] == ["superseded", "superseded", "approved"]
    assert W.client.delete(f"/v1/admin/memories/{m3}?expected_revision=3", headers=W.H).status_code == 200

    # undelete by an OLD revision's id restores the lineage as a whole, exactly
    r = W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": m1})

    assert r.status_code == 200, r.text
    assert r.json()["mem_id"] == m3 and r.json()["revision"] == 3
    assert sorted(r.json()["restored"]) == sorted([m1, m2, m3])
    for m in (m1, m2, m3):
        # superseded rows' own updated_at was stamped by delete() and is not recoverable (see report)
        assert _strip(row(W, m), skip_updated=m != m3) == _strip(before[m], skip_updated=m != m3)
    assert row(W, m3)["updated_at"] == before[m3]["updated_at"]
    assert live_texts(W) == ["v3"]
    assert len(W.index.vectors) == 1                              # only the head is indexed
    assert W.client.get(f"/v1/memories/{m1}", headers=W.H).status_code == 404   # superseded stays unreadable

    again = W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": m3})
    assert again.status_code == 409, again.text
    assert len(W.index.vectors) == 1


def test_undelete_expected_revision_must_match_the_head(W):
    m1 = seed(W, "v1")
    m2 = edit(W, m1, "v2", 1)
    assert W.client.delete(f"/v1/admin/memories/{m2}?expected_revision=2", headers=W.H).status_code == 200

    assert W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": m2, "expected_revision": 1}).status_code == 409
    assert live_texts(W) == []
    assert W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": m2, "expected_revision": 2}).status_code == 200
    assert live_texts(W) == ["v2"]


def test_undelete_refuses_rows_that_are_not_a_fully_deleted_approved_lineage(W):
    live = seed(W, "still live")
    assert W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": live}).status_code == 409
    assert W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": "mem_missing"}).status_code == 404

    made = W.client.post("/v1/memories/propose", headers=W.H, json={"scope": "shared", "text": "never approved"}).json()
    assert W.client.delete(f"/v1/admin/memories/{made['mem_id']}", headers=W.H).status_code == 200   # legacy path
    r = W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": made['mem_id']})
    assert r.status_code == 409 and "never_approved" in r.text
    assert row(W, made["mem_id"])["status"] == "deleted"          # not guessed back to pending
    assert live_texts(W) == ["still live"]


def test_undelete_restores_project_scope_with_its_project(W):
    mem_id = seed(W, "project fact", scope="project", project="p1")
    assert W.client.delete(f"/v1/admin/memories/{mem_id}?expected_revision=1", headers=W.H).status_code == 200
    assert W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": mem_id}).status_code == 200
    assert live_texts(W, "project", "p1") == ["project fact"]
    assert live_texts(W) == []


# ======================================================================== reindex / reconcile

def test_undelete_when_the_index_is_down_is_202_not_live_and_reconcile_repairs_it(W):
    mem_id = seed(W, "needs reindex")
    assert W.client.delete(f"/v1/admin/memories/{mem_id}?expected_revision=1", headers=W.H).status_code == 200

    W.index.fail_add = True
    r = W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": mem_id})

    assert r.status_code == 202, r.text                           # NOT a fake 200
    assert r.json()["published"] is False and r.json()["index_error"]
    assert row(W, mem_id)["status"] == "approved" and row(W, mem_id)["indexed"] == 0
    assert W.client.get(f"/v1/memories/{mem_id}", headers=W.H).status_code == 404   # not live
    assert live_texts(W) == []
    assert [x["mem_id"] for x in W.client.get("/v1/admin/unpublished", headers=W.H).json()["results"]] == [mem_id]

    W.index.fail_add = False
    rec = W.client.post("/v1/admin/reconcile", headers=W.H)
    assert rec.status_code == 200 and rec.json()["ok"] is True and rec.json()["reindexed"] == 1, rec.text
    assert live_texts(W) == ["needs reindex"]
    assert W.client.get(f"/v1/memories/{mem_id}", headers=W.H).status_code == 200


def test_undelete_is_refused_while_a_vector_purge_is_pending_until_reconcile_finishes_it(W):
    mem_id = seed(W, "purge pending")
    W.index.fail_delete = True
    d = W.client.delete(f"/v1/admin/memories/{mem_id}?expected_revision=1", headers=W.H)
    assert d.status_code == 202 and d.json()["fully_purged"] is False
    assert row(W, mem_id)["vector_id"]                            # retry pointer kept

    r = W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": mem_id})
    assert r.status_code == 409 and "purge_pending" in r.text, r.text
    assert row(W, mem_id)["status"] == "deleted"

    W.index.fail_delete = False
    assert W.client.post("/v1/admin/reconcile", headers=W.H).json()["ok"] is True
    assert row(W, mem_id)["vector_id"] is None
    ok = W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": mem_id})
    assert ok.status_code == 200 and ok.json()["published"] is True, ok.text
    assert live_texts(W) == ["purge pending"]
    assert len(W.index.vectors) == 1                              # no orphaned old vector


def test_reconcile_after_a_restored_lineage_has_nothing_stale_to_purge(W):
    m1 = seed(W, "v1")
    m2 = edit(W, m1, "v2", 1)
    assert W.client.delete(f"/v1/admin/memories/{m2}?expected_revision=2", headers=W.H).status_code == 200
    assert W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": m2}).status_code == 200

    rec = W.client.post("/v1/admin/reconcile", headers=W.H)

    assert rec.status_code == 200, rec.text
    assert rec.json() == {"ok": True, "reindexed": 0, "reindex_failed": 0, "purged_vectors": 0,
                          "purge_failed": 0, "errors": []}
    assert live_texts(W) == ["v2"]


def test_concurrent_undeletes_restore_exactly_once(W):
    import threading
    mem_id = seed(W, "race me")
    assert W.client.delete(f"/v1/admin/memories/{mem_id}?expected_revision=1", headers=W.H).status_code == 200
    codes = []

    def go():
        codes.append(W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": mem_id}).status_code)

    ths = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in ths]
    [t.join(timeout=20) for t in ths]
    assert sorted(codes) == [200, 409, 409, 409], codes
    assert len(W.index.vectors) == 1 and live_texts(W) == ["race me"]


# ======================================================================== required contract, direct (no bridge)

def _load_reorganizer():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "memory_reorganize.py")
    spec = importlib.util.spec_from_file_location("memory_reorganize_contract", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

def test_reorganizer_undelete_path_is_served_by_the_real_gateway_without_any_bridge(W):
    """The script's own UNDELETE_PATH and JsonClient hit the REAL app route: POST /v1/admin/undelete {mem_id}."""
    mr = _load_reorganizer()
    assert mr.UNDELETE_PATH == "/v1/admin/undelete"
    m1 = seed(W, "v1")
    m2 = edit(W, m1, "v2", 1)
    assert W.client.delete(f"/v1/admin/memories/{m2}?expected_revision=2", headers=W.H).status_code == 200
    token = W.H["Authorization"].split(" ", 1)[1]
    gw = mr.JsonClient("http://testserver", token, transport=mr.testclient_transport(W.client))

    st, body = gw.request("POST", mr.UNDELETE_PATH, {"mem_id": m1})

    assert st == 200, (st, body)
    assert body["mem_id"] == m2 and body["revision"] == 2 and body["published"] is True
    assert live_texts(W) == ["v2"]

def test_undelete_json_body_is_validated(W):
    assert W.client.post("/v1/admin/undelete", headers=W.H, json={}).status_code == 422
    assert W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": ""}).status_code == 422
    assert W.client.post("/v1/admin/undelete", json={"mem_id": "x"}).status_code in (401, 403)

def test_path_alias_still_works(W):
    mem_id = seed(W, "alias")
    assert W.client.delete(f"/v1/admin/memories/{mem_id}?expected_revision=1", headers=W.H).status_code == 200
    assert W.client.post(f"/v1/admin/memories/{mem_id}/undelete", headers=W.H).status_code == 200
    assert live_texts(W) == ["alias"]

# ======================================================================== highest revision / all rows deleted / index safety

def test_undelete_restores_the_highest_revision_even_when_addressed_by_the_oldest_id(W):
    ids = [seed(W, "r1")]
    for n in range(2, 6):
        ids.append(edit(W, ids[-1], f"r{n}", n - 1))
    assert W.client.delete(f"/v1/admin/memories/{ids[0]}", headers=W.H).status_code == 200

    r = W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": ids[0]})

    assert r.status_code == 200 and (r.json()["mem_id"], r.json()["revision"]) == (ids[-1], 5), r.text
    assert [row(W, m)["status"] for m in ids] == ["superseded"] * 4 + ["approved"]
    assert live_texts(W) == ["r5"]

def test_undelete_refuses_a_lineage_with_a_non_deleted_row_and_changes_nothing(W):
    """All-rows-deleted guard: one row of the lineage left non-deleted (partial delete / manual damage)."""
    m1 = seed(W, "v1")
    m2 = edit(W, m1, "v2", 1)
    assert W.client.delete(f"/v1/admin/memories/{m2}", headers=W.H).status_code == 200
    with W.db.tx() as conn:
        conn.execute("UPDATE memories SET status='superseded' WHERE mem_id=?", (m1,))
    before = {m: row(W, m) for m in (m1, m2)}

    r = W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": m2})

    assert r.status_code == 409 and "not_deleted" in r.text, r.text
    assert {m: row(W, m) for m in (m1, m2)} == before
    assert live_texts(W) == [] and W.index.vectors == {}

def test_undelete_refuses_an_ambiguous_lineage_where_the_top_revision_is_not_the_only_head(W):
    m1 = seed(W, "v1")
    m2 = edit(W, m1, "v2", 1)
    assert W.client.delete(f"/v1/admin/memories/{m2}", headers=W.H).status_code == 200
    with W.db.tx() as conn:            # damage: the old revision loses its superseded_by pointer
        conn.execute("UPDATE memories SET superseded_by=NULL WHERE mem_id=?", (m1,))
    r = W.client.post("/v1/admin/undelete", headers=W.H, json={"mem_id": m2})
    assert r.status_code == 409 and "ambiguous_lineage" in r.text, r.text
    assert row(W, m1)["status"] == row(W, m2)["status"] == "deleted"

def test_try_index_row_never_double_publishes_and_drops_the_duplicate_vector(W):
    """Index safety: a second indexer (reconcile racing approve/undelete) must not overwrite the winner's
    vector_id; its own vector is purged, so exactly one vector exists."""
    mem_id = seed(W, "indexed once")
    snap = row(W, mem_id)
    first_vid = snap["vector_id"]
    assert len(W.index.vectors) == 1

    ok, err = W.store._try_index_row(dict(snap))          # stale snapshot, row already indexed=1

    assert (ok, err) == (True, None)
    assert row(W, mem_id)["vector_id"] == first_vid
    assert list(W.index.vectors) == [first_vid]

def test_try_index_row_on_a_deleted_row_still_purges_its_vector(W):
    mem_id = seed(W, "gone")
    snap = row(W, mem_id)
    assert W.client.delete(f"/v1/admin/memories/{mem_id}", headers=W.H).status_code == 200
    ok, err = W.store._try_index_row(dict(snap))
    assert (ok, err) == (False, "status_changed")
    assert W.index.vectors == {}
