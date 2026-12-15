#!/usr/bin/env python3
"""Regression suite for the independently-reported security defects.

Runs OFFLINE against an isolated temporary SQLite DB and a FAKE mem0 engine
(app.store.mem0_engine is monkeypatched), so it:
  * never touches the live authority DB, the live Qdrant collection, or any
    real host credential -- in particular it NEVER revokes the production
    host_win. Every host used here is a synthetic fixture created in the temp
    DB and torn down with it.
  * can inject index failures deterministically, which is the only way to test
    the publication/fail-closed behaviour.

Each test maps to a numbered finding from the remediation task.

Run:  .venv310/bin/python -m pytest tests/test_regressions.py -q
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
import threading
import time
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# --------------------------------------------------------------- fake engine

class FakeEngine:
    """Stand-in for app.mem0_engine with controllable failure injection."""

    def __init__(self):
        self.vectors = {}         # vector_id -> payload
        self.fail_add = False
        self.fail_delete = False
        self.add_calls = 0
        self.delete_calls = 0

    def add(self, *, mem_id, text, scope, project, revision, lineage_id):
        self.add_calls += 1
        if self.fail_add:
            raise RuntimeError("injected index failure")
        vid = str(uuid.uuid4())
        self.vectors[vid] = {"mem_id": mem_id, "text": text, "scope": scope,
                             "project": project, "revision": revision,
                             "lineage_id": lineage_id}
        return vid

    def search(self, query, scope, project, limit):
        out = []
        for vid, p in self.vectors.items():
            if p["scope"] != scope:
                continue
            if scope == "project" and p["project"] != project:
                continue
            out.append({"mem_id": p["mem_id"], "score": 0.9, "vector_id": vid})
        return out[:limit]

    def delete_vector(self, vector_id):
        self.delete_calls += 1
        if self.fail_delete:
            raise RuntimeError("injected purge failure")
        self.vectors.pop(vector_id, None)


@pytest.fixture()
def env(monkeypatch):
    """Isolated DB + store wired to a fake index. Nothing live is touched."""
    tmp = tempfile.mkdtemp(prefix="wm-regress-")
    os.environ["WM_DB_PATH"] = os.path.join(tmp, "authority.db")
    os.environ["WM_INDEX_ATTEMPTS"] = "1"        # keep failure tests fast

    import app.db as db
    importlib.reload(db)
    import app.store as store
    importlib.reload(store)
    import app.auth as auth
    importlib.reload(auth)

    engine = FakeEngine()
    monkeypatch.setattr(store, "mem0_engine", engine)
    db.connect()
    try:
        yield type("Env", (), {"db": db, "store": store, "auth": auth,
                               "engine": engine, "tmp": tmp})
    finally:
        try:
            db.connect().close()
        except Exception:
            pass
        db._conn = None
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def mk_host(db, host_id, projects, revoked=False):
    secret, salt = db.new_secret(), db.new_secret()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO hosts (host_id, tailscale_ip, key_salt, key_hash,"
            " allowed_projects, can_admin, created_at, revoked_at)"
            " VALUES (?,?,?,?,?,0,?,?)",
            (host_id, "100.64.0.1", salt, db.hash_secret(secret, salt),
             json.dumps(projects), time.time(),
             time.time() if revoked else None))
    return f"{host_id}.{secret}"


def mk_run_token(db, host_id, project, *, ttl=3600, perms=("read", "propose"),
                 revoked=False):
    tid = db.new_id("run")
    secret, salt = db.new_secret(), db.new_secret()
    now = time.time()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO run_tokens (token_id, token_salt, token_hash, host_id,"
            " project, role, run_id, permissions, issued_at, expires_at, revoked_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (tid, salt, db.hash_secret(secret, salt), host_id, project, "worker",
             "run1", json.dumps(list(perms)), now, now + ttl,
             now if revoked else None))
    return tid, f"{tid}.{secret}"


def propose_and_approve(store, project="proj-a", scope="project", text="hello"):
    p = store.create_proposal(scope=scope, project=project, kind="fact",
                              text=text, host_id="host_fixture", role="worker")
    res = store.approve(p["mem_id"], admin_id="adm_test")
    return p["mem_id"], res


# ------------------------------------------- finding 1: publication predicate

def test_approve_index_failure_is_not_published(env):
    store, engine = env.store, env.engine
    engine.fail_add = True
    mem_id, res = propose_and_approve(store)
    assert res["published"] is False
    assert res["indexed"] is False
    assert res["index_error"]

    admin = env.auth.Principal(kind="admin", host_id="controller", role="admin",
                               permissions=["read", "admin"])
    # The row says 'approved' in SQL, but it must NOT be readable anywhere.
    row = env.db.query_one("SELECT * FROM memories WHERE mem_id=?", (mem_id,))
    assert row["status"] == "approved" and row["indexed"] == 0
    assert store.is_published(row) is False
    assert store.get(mem_id, admin) is None
    assert store.list_memories(admin, "project", "proj-a") == []
    assert store.export(admin, "project", "proj-a") == []


def test_reconcile_publishes_after_backend_recovers(env):
    store, engine = env.store, env.engine
    engine.fail_add = True
    mem_id, res = propose_and_approve(store)
    assert res["published"] is False

    engine.fail_add = False
    rec = store.reconcile()
    assert rec["ok"] is True and rec["reindexed"] == 1 and rec["reindex_failed"] == 0

    admin = env.auth.Principal(kind="admin", permissions=["read", "admin"])
    assert store.get(mem_id, admin) is not None


def test_reconcile_reports_failures_truthfully(env):
    store, engine = env.store, env.engine
    engine.fail_add = True
    propose_and_approve(store)
    rec = store.reconcile()
    assert rec["ok"] is False
    assert rec["reindex_failed"] == 1 and rec["reindexed"] == 0


def test_update_with_index_failure_is_not_published(env):
    store, engine = env.store, env.engine
    mem_id, res = propose_and_approve(store, text="v1 text")
    assert res["published"] is True
    admin = env.auth.Principal(kind="admin", permissions=["read", "admin"])

    engine.fail_add = True
    up = store.update(mem_id, "v2 text", admin_id="adm_test", expected_revision=1)
    assert up["published"] is False
    # Neither the old (superseded) nor the new (unindexed) revision is readable.
    assert store.get(mem_id, admin) is None
    assert store.get(up["mem_id"], admin) is None
    assert store.search(admin, "text", "project", "proj-a") == []


def test_search_revalidates_stale_vector(env):
    """A vector whose row is no longer published must not surface."""
    store = env.store
    mem_id, _ = propose_and_approve(store, text="secret content")
    admin = env.auth.Principal(kind="admin", permissions=["read", "admin"])
    assert len(store.search(admin, "secret", "project", "proj-a")) == 1

    # Simulate a crashed delete: SQL says deleted, the vector is still there.
    with env.db.tx() as conn:
        conn.execute("UPDATE memories SET status='deleted' WHERE mem_id=?", (mem_id,))
    assert store.search(admin, "secret", "project", "proj-a") == []
    assert store.get(mem_id, admin) is None


def test_rogue_vector_cannot_publish(env):
    """A vector injected straight into the index publishes nothing."""
    store, engine = env.store, env.engine
    engine.vectors["rogue-vector"] = {
        "mem_id": "mem_rogue", "text": "attacker controlled", "scope": "project",
        "project": "proj-a", "revision": 1, "lineage_id": "lin_rogue"}
    admin = env.auth.Principal(kind="admin", permissions=["read", "admin"])
    assert store.search(admin, "attacker", "project", "proj-a") == []
    assert store.get("mem_rogue", admin) is None


def test_vector_id_mismatch_is_dropped(env):
    """An old-revision vector for a live row is rejected on revalidation."""
    store, engine = env.store, env.engine
    mem_id, _ = propose_and_approve(store, text="current")
    engine.vectors["ghost"] = {"mem_id": mem_id, "text": "old revision",
                               "scope": "project", "project": "proj-a",
                               "revision": 1, "lineage_id": "x"}
    admin = env.auth.Principal(kind="admin", permissions=["read", "admin"])
    hits = store.search(admin, "current", "project", "proj-a")
    assert len(hits) == 1  # the ghost candidate was filtered, not returned twice


# ------------------------------------------ finding 2: live enrollment checks

def test_run_token_dies_when_project_descoped(env):
    db, auth = env.db, env.auth
    mk_host(db, "host_synth_a", ["proj-a", "proj-b"])
    _, tok = mk_run_token(db, "host_synth_a", "proj-b")
    p = auth.authenticate(f"Bearer {tok}")
    assert p.kind == "run" and p.project == "proj-b"

    # Admin removes proj-b from the host's enrollment. The existing token must
    # stop working immediately, without an explicit token revocation.
    with db.tx() as conn:
        conn.execute("UPDATE hosts SET allowed_projects=? WHERE host_id=?",
                     (json.dumps(["proj-a"]), "host_synth_a"))
    with pytest.raises(Exception) as e:
        auth.authenticate(f"Bearer {tok}")
    assert e.value.status_code == 401


def test_expired_run_token_rejected(env):
    db, auth = env.db, env.auth
    mk_host(db, "host_synth_b", ["proj-a"])
    _, tok = mk_run_token(db, "host_synth_b", "proj-a", ttl=-1)
    with pytest.raises(Exception) as e:
        auth.authenticate(f"Bearer {tok}")
    assert e.value.status_code == 401


def test_revoked_token_and_host_rejected(env):
    db, auth = env.db, env.auth
    mk_host(db, "host_synth_c", ["proj-a"])
    _, revoked_tok = mk_run_token(db, "host_synth_c", "proj-a", revoked=True)
    with pytest.raises(Exception):
        auth.authenticate(f"Bearer {revoked_tok}")

    _, good_tok = mk_run_token(db, "host_synth_c", "proj-a")
    assert auth.authenticate(f"Bearer {good_tok}").kind == "run"
    with db.tx() as conn:
        conn.execute("UPDATE hosts SET revoked_at=? WHERE host_id=?",
                     (time.time(), "host_synth_c"))
    with pytest.raises(Exception):
        auth.authenticate(f"Bearer {good_tok}")


def test_wrong_secret_rejected(env):
    db, auth = env.db, env.auth
    key = mk_host(db, "host_synth_d", ["proj-a"])
    ident = key.split(".")[0]
    with pytest.raises(Exception):
        auth.authenticate(f"Bearer {ident}.wrongsecret")
    with pytest.raises(Exception):
        auth.authenticate("Bearer garbage")
    with pytest.raises(Exception):
        auth.authenticate(None)
    assert auth.authenticate(f"Bearer {key}").kind == "host"


# ------------------------------- finding 9: host cannot read project memory

def test_host_credential_reads_any_project_single_user(env):
    # Single-user deployment inside a private tailnet (operator, 2026-10-07): project scoping is
    # organisation, not a security boundary, so a host key reads every project
    # (auth.Principal.may_read_project) and may mint for any project (auto-enrolled).
    db, auth, store = env.db, env.auth, env.store
    key = mk_host(db, "host_synth_e", ["proj-a"])
    host = auth.authenticate(f"Bearer {key}")
    mem_id, _ = propose_and_approve(store, project="proj-a", text="project fact")
    assert host.may_read_project("proj-a") is True
    assert store.get(mem_id, host) is not None
    assert host.may_mint_project("proj-z") is True
    assert "proj-z" in host.allowed_projects
    assert host.may_read_project(None) is True


def test_run_token_cannot_cross_project(env):
    db, auth, store = env.db, env.auth, env.store
    mk_host(db, "host_synth_f", ["proj-a", "proj-b"])
    _, tok = mk_run_token(db, "host_synth_f", "proj-a")
    p = auth.authenticate(f"Bearer {tok}")
    mem_b, _ = propose_and_approve(store, project="proj-b", text="other project")
    assert store.get(mem_b, p) is None
    assert store.search(p, "other", "project", "proj-a") == []
    with pytest.raises(Exception) as e:
        auth.resolve_scope(p, "project", "proj-b")
    assert e.value.status_code == 403


# ---------------------------------- finding 4: rowcount-based approval guard

def test_concurrent_approval_exactly_one_wins(env):
    store = env.store
    p = store.create_proposal(scope="project", project="proj-a", kind="fact",
                              text="race", host_id="h", role="w")
    results = []
    lock = threading.Lock()

    def go():
        try:
            r = store.approve(p["mem_id"], admin_id="adm_test")
            with lock:
                results.append(("ok", r["published"]))
        except Exception as exc:
            with lock:
                results.append(("err", str(exc)))

    ths = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    assert sum(1 for k, _ in results if k == "ok") == 1, results
    assert sum(1 for k, _ in results if k == "err") == 5, results


def test_second_approve_after_warm_connection_rejected(env):
    """conn.total_changes is cumulative; this is the case it got wrong."""
    store = env.store
    mem_id, res = propose_and_approve(store)     # warms the connection
    assert res["published"] is True
    with pytest.raises(ValueError) as e:
        store.approve(mem_id, admin_id="adm_test")
    assert "not_pending" in str(e.value)


def test_concurrent_update_only_one_revision_two(env):
    store = env.store
    mem_id, _ = propose_and_approve(store, text="base")
    results = []
    lock = threading.Lock()

    def go(n):
        try:
            r = store.update(mem_id, f"v2 from {n}", admin_id="adm_test",
                             expected_revision=1)
            with lock:
                results.append(("ok", r["mem_id"]))
        except Exception as exc:
            with lock:
                results.append(("err", str(exc)))

    ths = [threading.Thread(target=go, args=(i,)) for i in range(5)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    assert sum(1 for k, _ in results if k == "ok") == 1, results
    rows = env.db.query_all("SELECT revision FROM memories WHERE revision=2")
    assert len(rows) == 1


# ---------------------------------------- finding 8: truthful purge results

def test_delete_reports_purge_failure_truthfully(env):
    store, engine = env.store, env.engine
    mem_id, _ = propose_and_approve(store, text="to delete")
    engine.fail_delete = True
    res = store.delete(mem_id, admin_id="adm_test")
    assert res["fully_purged"] is False
    assert res["vectors_purge_failed"] == 1
    assert res["vectors_purged"] == 0
    # Data is unreadable regardless, because SQLite is the authority.
    admin = env.auth.Principal(kind="admin", permissions=["read", "admin"])
    assert store.get(mem_id, admin) is None
    assert store.search(admin, "delete", "project", "proj-a") == []

    # And the stale vector is retried, then reported as really purged.
    engine.fail_delete = False
    rec = store.reconcile()
    assert rec["ok"] is True and rec["purged_vectors"] == 1


def test_delete_removes_whole_lineage(env):
    store = env.store
    mem_id, _ = propose_and_approve(store, text="rev one")
    up = store.update(mem_id, "rev two", admin_id="adm_test", expected_revision=1)
    res = store.delete(up["mem_id"], admin_id="adm_test")
    assert len(res["deleted"]) == 2 and res["fully_purged"] is True
    admin = env.auth.Principal(kind="admin", permissions=["read", "admin"])
    assert store.get(mem_id, admin) is None
    assert store.get(up["mem_id"], admin) is None
    assert store.search(admin, "rev", "project", "proj-a") == []


# --------------------------------------------- finding 7: constant-time cmp

def test_verify_secret_is_constant_time_and_correct(env):
    import hmac as _hmac
    db = env.db
    salt = db.new_secret()
    secret = db.new_secret()
    h = db.hash_secret(secret, salt)
    assert db.verify_secret(secret, salt, h) is True
    assert db.verify_secret(secret + "x", salt, h) is False
    assert db.verify_secret(secret, salt, "") is False
    src = __import__("inspect").getsource(db.verify_secret)
    assert "compare_digest" in src
    assert _hmac  # imported by db


def test_audit_records_admin_key_id_not_secret(env):
    """Finding 7: the audit trail must name WHICH admin key acted."""
    store, db = env.store, env.db
    mem_id, _ = propose_and_approve(store)
    rows = db.query_all("SELECT * FROM audit WHERE action='memory.approve'")
    assert rows and rows[-1]["actor_host"] == "adm_test"
    blob = json.dumps([dict(r) for r in db.query_all("SELECT * FROM audit")])
    assert "secret" not in blob.lower() or "index_error" in blob


# --------------------------------------- finding 11: no unauthorized publish

def test_pending_proposal_never_indexed_or_visible(env):
    store, engine = env.store, env.engine
    p = store.create_proposal(scope="project", project="proj-a", kind="fact",
                              text="pending thing", host_id="h", role="w")
    assert engine.add_calls == 0
    admin = env.auth.Principal(kind="admin", permissions=["read", "admin"])
    assert store.get(p["mem_id"], admin) is None
    assert store.search(admin, "pending", "project", "proj-a") == []


def test_rejected_memory_never_published(env):
    store = env.store
    p = store.create_proposal(scope="project", project="proj-a", kind="fact",
                              text="nope", host_id="h", role="w")
    store.reject(p["mem_id"], admin_id="adm_test")
    admin = env.auth.Principal(kind="admin", permissions=["read", "admin"])
    assert store.get(p["mem_id"], admin) is None
    with pytest.raises(ValueError):
        store.approve(p["mem_id"], admin_id="adm_test")


def test_index_unavailable_raises_not_empty_success(env):
    store, engine = env.store, env.engine
    propose_and_approve(store, text="live one")

    def boom(*a, **k):
        raise RuntimeError("backend down")

    engine.search = boom
    admin = env.auth.Principal(kind="admin", permissions=["read", "admin"])
    with pytest.raises(store.IndexUnavailable):
        store.search(admin, "live", "project", "proj-a")


# --------------------- B2: truthful purge during a backend outage (REAL adapter)

class StubMemory:
    """Stand-in for the real mem0.Memory backend of the INSTALLED package.

    Mimics the semantics verified against installed mem0 0.1.118:
    Memory.get() -> vector_store.get(), which RETURNS None for a missing point
    and RAISES on transport/backend failure; Memory.delete() deletes.
    """

    def __init__(self):
        self.fail_get = None        # exception instance to raise from get()
        self.fail_delete = None
        self.points = {}            # vector_id -> payload-ish object
        self.deleted = []

    def get(self, vector_id):
        if self.fail_get is not None:
            raise self.fail_get
        return self.points.get(vector_id)

    def delete(self, vector_id):
        if self.fail_delete is not None:
            raise self.fail_delete
        self.deleted.append(vector_id)
        self.points.pop(vector_id, None)


def _real_adapter(monkeypatch, stub):
    """Point the REAL app.mem0_engine.delete_vector at a stub backend."""
    import app.mem0_engine as me
    monkeypatch.setattr(me, "memory", lambda: stub)
    return me


def test_real_delete_vector_absent_id_is_idempotent(monkeypatch):
    """Explicit absence (backend answers None) -> success, no delete call."""
    stub = StubMemory()
    me = _real_adapter(monkeypatch, stub)
    me.delete_vector("11111111-1111-1111-1111-111111111111")  # not in points
    assert stub.deleted == []


def test_real_delete_vector_value_error_propagates(monkeypatch):
    """ValueError is not absence: malformed IDs must fail truthfully."""
    stub = StubMemory()
    stub.fail_get = ValueError("invalid uuid")
    me = _real_adapter(monkeypatch, stub)
    with pytest.raises(ValueError, match="invalid uuid"):
        me.delete_vector("not-a-uuid")
    assert stub.deleted == []


def test_real_delete_vector_transport_error_propagates(monkeypatch):
    """B2 core: a backend/transport failure must NOT be treated as absence."""
    stub = StubMemory()
    stub.fail_get = ConnectionError("qdrant unreachable")
    me = _real_adapter(monkeypatch, stub)
    with pytest.raises(ConnectionError):
        me.delete_vector("11111111-1111-1111-1111-111111111111")
    assert stub.deleted == []


def test_installed_memory_get_corrupt_payload_value_error_propagates(monkeypatch):
    """A valid point with corrupt data makes installed Memory.get raise ValueError."""
    from mem0 import Memory
    import mem0.memory.main as mem0_main

    class Point:
        id = "11111111-1111-1111-1111-111111111111"
        payload = {"data": None}

    class VectorStore:
        def get(self, *, vector_id):
            return Point()

    monkeypatch.setattr(mem0_main, "capture_event", lambda *args, **kwargs: None)
    mem = Memory.__new__(Memory)
    mem.vector_store = VectorStore()
    me = _real_adapter(monkeypatch, mem)
    with pytest.raises(ValueError):
        me.delete_vector(Point.id)


def test_installed_memory_get_non_json_response_value_error_propagates(monkeypatch):
    """A provider JSON decode error must not be converted into absent."""
    from json import JSONDecodeError
    from mem0 import Memory
    import mem0.memory.main as mem0_main

    class VectorStore:
        def get(self, *, vector_id):
            raise JSONDecodeError("Expecting value", "<html>ok</html>", 0)

    monkeypatch.setattr(mem0_main, "capture_event", lambda *args, **kwargs: None)
    mem = Memory.__new__(Memory)
    mem.vector_store = VectorStore()
    me = _real_adapter(monkeypatch, mem)
    with pytest.raises(JSONDecodeError):
        me.delete_vector("11111111-1111-1111-1111-111111111111")


def test_store_delete_during_outage_is_truthful_and_retries(env, monkeypatch):
    """Full adapter path: outage -> 202-style truth + pointer retained; then
    recovery -> retry succeeds. Exercises the REAL engine adapter function,
    not the FakeEngine's own delete_vector."""
    store, engine, db = env.store, env.engine, env.db
    stub = StubMemory()
    stub.fail_get = ConnectionError("qdrant unreachable")
    me = _real_adapter(monkeypatch, stub)
    # Route the store's purge calls through the REAL adapter.
    monkeypatch.setattr(engine, "delete_vector", me.delete_vector)

    mem_id, res0 = propose_and_approve(store, text="purge me")
    assert res0["published"] is True
    row = db.query_one("SELECT * FROM memories WHERE mem_id=?", (mem_id,))
    vid = row["vector_id"]
    stub.points[vid] = {"payload": {"data": "purge me"}}  # the live point

    # Outage: delete must NOT claim success.
    res = store.delete(mem_id, admin_id="adm_test")
    assert res["fully_purged"] is False
    assert res["vectors_purge_failed"] == 1 and res["vectors_purged"] == 0
    # Retry pointer retained so reconcile can retry it.
    row = db.query_one("SELECT * FROM memories WHERE mem_id=?", (mem_id,))
    assert row["vector_id"] == vid
    # Data unreadable regardless (SQLite is the authority).
    admin = env.auth.Principal(kind="admin", permissions=["read", "admin"])
    assert store.get(mem_id, admin) is None
    assert store.search(admin, "purge", "project", "proj-a") == []

    # Backend recovers: retry purges the stale vector for real.
    stub.fail_get = None
    rec = store.reconcile()
    assert rec["ok"] is True and rec["purged_vectors"] == 1
    assert rec["purge_failed"] == 0
    assert vid in stub.deleted  # the real backend delete was invoked
    assert vid not in stub.points


def test_store_delete_absent_vector_is_idempotent(env, monkeypatch):
    """Vector already gone from the backend -> delete still succeeds cleanly."""
    store, engine, db = env.store, env.engine, env.db
    stub = StubMemory()  # points empty: backend will answer None
    me = _real_adapter(monkeypatch, stub)
    monkeypatch.setattr(engine, "delete_vector", me.delete_vector)

    mem_id, res0 = propose_and_approve(store, text="already gone")
    assert res0["published"] is True
    res = store.delete(mem_id, admin_id="adm_test")
    assert res["fully_purged"] is True and res["vectors_purge_failed"] == 0


# --------------- N1: search dedupe must not suppress a valid later duplicate

def test_search_stale_high_scoring_duplicate_does_not_suppress_valid(env):
    """N1: seen[] was marked before validation, so a stale high-scoring
    duplicate of a mem_id suppressed the valid later hit for the same mem_id.
    Both candidate orderings must return the same authorized live revision."""
    store, engine, db = env.store, env.engine, env.db
    mem_id, _ = propose_and_approve(store, text="live revision text")
    row = db.query_one("SELECT * FROM memories WHERE mem_id=?", (mem_id,))
    vid = row["vector_id"]
    # Stale vector (old revision / wrong vector id) scores HIGHER than the
    # valid current one, and appears FIRST in the candidate stream.
    stale = {"mem_id": mem_id, "score": 0.99, "vector_id": "ghost-old-vector"}
    valid = {"mem_id": mem_id, "score": 0.70, "vector_id": vid}
    admin = env.auth.Principal(kind="admin", permissions=["read", "admin"])

    for order in ([stale, valid], [valid, stale]):
        engine.search = (lambda q, s, p, l, _order=list(order): _order)
        hits = store.search(admin, "live revision", "project", "proj-a")
        assert len(hits) == 1, f"order={[c['vector_id'] for c in _order]}: {hits}"
        assert hits[0]["mem_id"] == mem_id
        assert hits[0]["revision"] == 1
        assert abs(hits[0]["score"] - 0.70) < 1e-9  # served the VALID candidate

    # And a candidate stream of ONLY the stale duplicate returns nothing.
    engine.search = lambda q, s, p, l: [stale]
    assert store.search(admin, "live revision", "project", "proj-a") == []
