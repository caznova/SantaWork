#!/usr/bin/env python3
"""HTTP-layer regression suite (findings 3, 5, 6, 9).

Uses FastAPI's TestClient against an ISOLATED temporary DB with a fake index
engine, so no live service, no live Qdrant collection and no production host
credential is involved. All host fixtures are synthetic.

Run:  .venv310/bin/python -m pytest tests/test_http_regressions.py -q
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import sys
import tempfile
import time
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class FakeEngine:
    def __init__(self):
        self.vectors = {}

    def add(self, *, mem_id, text, scope, project, revision, lineage_id):
        vid = str(uuid.uuid4())
        self.vectors[vid] = {"mem_id": mem_id, "scope": scope, "project": project}
        return vid

    def search(self, query, scope, project, limit):
        return [{"mem_id": p["mem_id"], "score": 0.9, "vector_id": v}
                for v, p in self.vectors.items()
                if p["scope"] == scope and (scope != "project" or p["project"] == project)][:limit]

    def delete_vector(self, vector_id):
        self.vectors.pop(vector_id, None)

    def register_providers(self):
        pass

    def memory(self):
        return object()

    COLLECTION = "fake"


@pytest.fixture()
def cli(monkeypatch):
    from fastapi.testclient import TestClient

    tmp = tempfile.mkdtemp(prefix="wm-http-")
    os.environ["WM_DB_PATH"] = os.path.join(tmp, "authority.db")
    os.environ["WM_INDEX_ATTEMPTS"] = "1"

    import app.db as db
    importlib.reload(db)
    import app.store as store
    importlib.reload(store)
    import app.auth as auth
    importlib.reload(auth)
    import app.main as main
    importlib.reload(main)

    engine = FakeEngine()
    monkeypatch.setattr(store, "mem0_engine", engine)
    monkeypatch.setattr(main, "mem0_engine", engine)
    import app.gate.retrieval as retrieval
    monkeypatch.setattr(retrieval, "mem0_engine", engine)

    # Synthetic admin key -- created here, destroyed with the temp dir.
    kid = db.new_id("adm")
    secret, salt = db.new_secret(), db.new_secret()
    with db.tx() as conn:
        conn.execute("INSERT INTO admin_keys (key_id, key_salt, key_hash, label,"
                     " created_at) VALUES (?,?,?,?,?)",
                     (kid, salt, db.hash_secret(secret, salt), "test", time.time()))
    admin_token = f"{kid}.{secret}"

    with TestClient(main.app) as client:
        yield type("C", (), {"client": client, "admin": admin_token, "kid": kid,
                             "db": db, "store": store, "engine": engine})
    db._conn = None
    shutil.rmtree(tmp, ignore_errors=True)


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


# ------------------------------------------- finding 5: real body-size bound

def test_oversized_content_length_rejected(cli):
    big = "x" * (70 * 1024)
    r = cli.client.post("/v1/memories/propose", headers=H(cli.admin),
                        json={"scope": "shared", "text": big})
    assert r.status_code == 413


def test_chunked_body_over_limit_rejected(cli):
    """No Content-Length at all: the old check was a complete bypass."""
    def gen():
        for _ in range(80):
            yield b"x" * 1024        # 80 KiB total, no length header

    r = cli.client.post("/v1/memories/propose", headers=H(cli.admin),
                        content=gen(),
                        # httpx uses chunked encoding for a generator body
                        )
    assert r.status_code == 413, r.status_code


def test_malformed_content_length_is_safe(cli):
    r = cli.client.post("/v1/memories/propose", headers={
        **H(cli.admin), "Content-Length": "notanumber",
        "Content-Type": "application/json"}, content=b'{"scope":"shared","text":"hi"}')
    assert r.status_code in (400, 413, 422), r.status_code


def test_body_within_limit_still_works(cli):
    r = cli.client.post("/v1/memories/propose", headers=H(cli.admin),
                        json={"scope": "shared", "text": "small and fine"})
    assert r.status_code == 200, r.text


# ------------------------------- finding 3: no silent enrollment resurrection

def test_enroll_existing_host_does_not_rotate_key_silently(cli):
    r = cli.client.post("/v1/admin/hosts", headers=H(cli.admin),
                        json={"host_id": "synth1", "allowed_projects": ["p1"]})
    assert r.status_code == 200 and r.json()["action"] == "created"
    key = r.json()["host_key"]

    r2 = cli.client.post("/v1/admin/hosts", headers=H(cli.admin),
                         json={"host_id": "synth1", "allowed_projects": ["p1", "p2"]})
    assert r2.status_code == 200 and r2.json()["action"] == "rescoped"
    assert "host_key" not in r2.json()          # no silent re-key
    who = cli.client.get("/v1/whoami", headers=H(key))
    assert who.status_code == 200               # old key still valid
    assert who.json()["allowed_projects"] == ["p1", "p2"]


def test_revoked_host_is_not_silently_resurrected(cli):
    r = cli.client.post("/v1/admin/hosts", headers=H(cli.admin),
                        json={"host_id": "synth2", "allowed_projects": ["p1"]})
    key = r.json()["host_key"]
    assert cli.client.post("/v1/admin/hosts/host_synth2/revoke",
                           headers=H(cli.admin)).status_code == 200
    assert cli.client.get("/v1/whoami", headers=H(key)).status_code == 401

    # Re-enrolling WITHOUT explicit intent must fail, not resurrect.
    r2 = cli.client.post("/v1/admin/hosts", headers=H(cli.admin),
                         json={"host_id": "synth2", "allowed_projects": ["p1"]})
    assert r2.status_code == 409
    assert cli.client.get("/v1/whoami", headers=H(key)).status_code == 401

    # Explicit, documented reactivation works and issues a NEW key.
    r3 = cli.client.post("/v1/admin/hosts", headers=H(cli.admin),
                         json={"host_id": "synth2", "allowed_projects": ["p1"],
                               "reactivate": True})
    assert r3.status_code == 200 and r3.json()["action"] == "reactivated"
    newkey = r3.json()["host_key"]
    assert cli.client.get("/v1/whoami", headers=H(newkey)).status_code == 200
    assert cli.client.get("/v1/whoami", headers=H(key)).status_code == 401  # old dead


def test_explicit_rotation_invalidates_old_key(cli):
    r = cli.client.post("/v1/admin/hosts", headers=H(cli.admin),
                        json={"host_id": "synth3", "allowed_projects": ["p1"]})
    old = r.json()["host_key"]
    r2 = cli.client.post("/v1/admin/hosts", headers=H(cli.admin),
                         json={"host_id": "synth3", "allowed_projects": ["p1"],
                               "rotate_key": True})
    assert r2.json()["action"] == "rotated"
    new = r2.json()["host_key"]
    assert cli.client.get("/v1/whoami", headers=H(old)).status_code == 401
    assert cli.client.get("/v1/whoami", headers=H(new)).status_code == 200


def test_revoking_nonexistent_host_or_token_is_404(cli):
    assert cli.client.post("/v1/admin/hosts/host_nope/revoke",
                           headers=H(cli.admin)).status_code == 404
    assert cli.client.post("/v1/admin/run-tokens/run_nope/revoke",
                           headers=H(cli.admin)).status_code == 404


def test_double_revoke_is_404_not_fake_success(cli):
    cli.client.post("/v1/admin/hosts", headers=H(cli.admin),
                    json={"host_id": "synth4", "allowed_projects": ["p1"]})
    assert cli.client.post("/v1/admin/hosts/host_synth4/revoke",
                           headers=H(cli.admin)).status_code == 200
    assert cli.client.post("/v1/admin/hosts/host_synth4/revoke",
                           headers=H(cli.admin)).status_code == 404


# -------------------------------- finding 9: host cannot bypass run scoping

def test_host_reads_project_memory_and_mints_any_project_single_user(cli):
    # Single-user deployment inside a private tailnet (operator, 2026-10-07): a host key reads any
    # project and may mint run tokens for any project; admin routes stay admin-only (next test).
    r = cli.client.post("/v1/admin/hosts", headers=H(cli.admin),
                        json={"host_id": "synth5", "allowed_projects": ["p1"]})
    key = r.json()["host_key"]
    tok = cli.client.post("/v1/run-tokens", headers=H(key),
                          json={"project": "p1", "role": "w", "run_id": "r1"}).json()["token"]
    made = cli.client.post("/v1/memories/propose", headers=H(tok),
                           json={"scope": "project", "project": "p1", "text": "project scoped fact"}).json()
    ap = cli.client.post("/v1/admin/approve", headers=H(cli.admin), json={"mem_id": made["mem_id"]})
    assert ap.status_code == 200 and ap.json()["published"] is True
    assert cli.client.get(f"/v1/memories/{made['mem_id']}", headers=H(key)).status_code == 200
    assert cli.client.get("/v1/memories?scope=shared", headers=H(key)).status_code == 200
    assert cli.client.post("/v1/run-tokens", headers=H(key),
                           json={"project": "other", "role": "w", "run_id": "r"}).status_code == 200


def test_host_cannot_reach_admin_routes(cli):
    key = cli.client.post("/v1/admin/hosts", headers=H(cli.admin),
                          json={"host_id": "synth7",
                                "allowed_projects": ["p1"]}).json()["host_key"]
    for method, path in [("get", "/v1/admin/pending"),
                         ("get", "/v1/admin/audit"),
                         ("post", "/v1/admin/reconcile")]:
        assert getattr(cli.client, method)(path, headers=H(key)).status_code == 403


# --------------------------- finding 1: HTTP truthfulness on index failure

def test_approve_returns_202_when_index_fails(cli, monkeypatch):
    made = cli.client.post("/v1/memories/propose", headers=H(cli.admin),
                           json={"scope": "shared", "text": "will fail"}).json()

    def boom(**kwargs):
        raise RuntimeError("index down")

    monkeypatch.setattr(cli.engine, "add", boom)
    r = cli.client.post("/v1/admin/approve", headers=H(cli.admin),
                        json={"mem_id": made["mem_id"]})
    assert r.status_code == 202, r.text
    assert r.json()["published"] is False
    assert cli.client.get(f"/v1/memories/{made['mem_id']}",
                          headers=H(cli.admin)).status_code == 404

    unp = cli.client.get("/v1/admin/unpublished", headers=H(cli.admin)).json()
    assert unp["count"] == 1


def test_search_returns_503_when_backend_down(cli, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("backend down")

    monkeypatch.setattr(cli.engine, "search", boom)
    r = cli.client.post("/v1/memories/search", headers=H(cli.admin),
                        json={"query": "anything", "scope": "shared"})
    assert r.status_code == 503
    assert "Traceback" not in r.text and "backend down" not in r.text


# ------------------------------------ finding 6: responsiveness under load

def test_healthz_stays_responsive_during_auth_load(cli):
    """Bounded check that PBKDF2 auth is not blocking the event loop.

    Not a destructive load test: a handful of concurrent bad-credential
    requests (each costing a full PBKDF2 round) while /healthz is polled.
    """
    import threading

    stop = threading.Event()
    latencies = []

    def hammer():
        while not stop.is_set():
            cli.client.get("/v1/whoami", headers=H("host_x.badsecret"))

    ths = [threading.Thread(target=hammer, daemon=True) for _ in range(4)]
    [t.start() for t in ths]
    try:
        for _ in range(10):
            t0 = time.time()
            r = cli.client.get("/healthz")
            latencies.append(time.time() - t0)
            assert r.status_code == 200
    finally:
        stop.set()
        [t.join(timeout=5) for t in ths]
    worst = max(latencies)
    assert worst < 5.0, f"healthz worst latency {worst:.2f}s under auth load"


def test_audit_identifies_admin_key_id(cli):
    """Finding 7: admin actions are attributable to a key ID, never a secret."""
    cli.client.post("/v1/memories/propose", headers=H(cli.admin),
                    json={"scope": "shared", "text": "audit probe"})
    rows = cli.client.get("/v1/admin/audit?limit=50", headers=H(cli.admin)).json()
    blob = json.dumps(rows)
    assert cli.kid in blob                          # key id present
    assert cli.admin.split(".")[1] not in blob      # secret absent


# ---------------- B2: truthful purge over HTTP during a backend outage

class _OutageEngine:
    """Fake index whose delete path goes through the REAL adapter function
    wired to a stub backend that RAISES (transport outage)."""

    class _Stub:
        def __init__(self):
            self.deleted = []

        def get(self, vector_id):
            raise ConnectionError("qdrant unreachable")

        def delete(self, vector_id):
            raise ConnectionError("qdrant unreachable")

    def __init__(self):
        self.vectors = {}
        self.deleted = []
        self.outage = False

    def add(self, *, mem_id, text, scope, project, revision, lineage_id):
        vid = str(uuid.uuid4())
        self.vectors[vid] = {"mem_id": mem_id, "scope": scope, "project": project}
        return vid

    def search(self, query, scope, project, limit):
        return [{"mem_id": p["mem_id"], "score": 0.9, "vector_id": v}
                for v, p in self.vectors.items()
                if p["scope"] == scope and (scope != "project" or p["project"] == project)][:limit]

    def delete_vector(self, vector_id):
        # Route through the REAL engine adapter (app.mem0_engine.delete_vector)
        # so the outage-handling under test is the shipped code path.
        import app.mem0_engine as me
        me.delete_vector(vector_id)

    def register_providers(self):
        pass

    def memory(self):
        return self._Stub()

    COLLECTION = "fake-outage"


class _ValueErrorEngine(_OutageEngine):
    """Adapter-backed engine for ValueError failures from Memory.get()."""

    class _Stub:
        def get(self, vector_id):
            raise ValueError("corrupt backend payload")

        def delete(self, vector_id):
            raise AssertionError("delete must not run after a failed get")


def test_delete_during_outage_returns_202_and_keeps_pointer(cli, monkeypatch):
    import app.mem0_engine as me
    outage_engine = _OutageEngine()
    monkeypatch.setattr(cli.store, "mem0_engine", outage_engine)

    r = cli.client.post("/v1/memories/propose", headers=H(cli.admin),
                        json={"scope": "shared", "text": "outage purge target"})
    mem_id = r.json()["mem_id"]
    r = cli.client.post("/v1/admin/approve", headers=H(cli.admin),
                        json={"mem_id": mem_id})
    assert r.status_code == 200, r.text
    row = cli.db.query_one("SELECT * FROM memories WHERE mem_id=?", (mem_id,))
    vid = row["vector_id"]

    # Point the REAL memory() adapter at a raising stub (transport outage).
    monkeypatch.setattr(me, "memory", lambda: outage_engine._Stub())

    r = cli.client.delete(f"/v1/admin/memories/{mem_id}", headers=H(cli.admin))
    assert r.status_code == 202, r.text            # NOT a fake 200
    body = r.json()
    assert body["fully_purged"] is False
    assert body["vectors_purge_failed"] == 1 and body["vectors_purged"] == 0
    # Retry pointer retained so reconcile retries the stale vector.
    row = cli.db.query_one("SELECT * FROM memories WHERE mem_id=?", (mem_id,))
    assert row["vector_id"] == vid
    # Not readable despite the index still holding it (SQLite is authority).
    assert cli.client.get(f"/v1/memories/{mem_id}",
                          headers=H(cli.admin)).status_code == 404
    # No raw internal error text leaked to the caller.
    assert "qdrant" not in r.text.lower() and "traceback" not in r.text.lower()


def test_delete_value_error_returns_202_and_keeps_pointer(cli, monkeypatch):
    """A ValueError from the real adapter is an outage, not an absent point."""
    import app.mem0_engine as me
    engine = _ValueErrorEngine()
    monkeypatch.setattr(cli.store, "mem0_engine", engine)

    r = cli.client.post("/v1/memories/propose", headers=H(cli.admin),
                        json={"scope": "shared", "text": "corrupt purge target"})
    mem_id = r.json()["mem_id"]
    assert cli.client.post("/v1/admin/approve", headers=H(cli.admin),
                           json={"mem_id": mem_id}).status_code == 200
    vid = cli.db.query_one("SELECT vector_id FROM memories WHERE mem_id=?", (mem_id,))["vector_id"]
    monkeypatch.setattr(me, "memory", lambda: engine._Stub())

    r = cli.client.delete(f"/v1/admin/memories/{mem_id}", headers=H(cli.admin))
    assert r.status_code == 202, r.text
    assert r.json()["fully_purged"] is False
    assert cli.db.query_one("SELECT vector_id FROM memories WHERE mem_id=?", (mem_id,))["vector_id"] == vid
    assert "corrupt backend payload" not in r.text.lower()


def test_reconcile_after_recovery_purges_pointerless_stale(cli, monkeypatch):
    """Recovery path: once the backend answers None (point gone), reconcile
    retires the retry pointer and reports the purge truthfully."""
    import app.mem0_engine as me
    outage_engine = _OutageEngine()
    monkeypatch.setattr(cli.store, "mem0_engine", outage_engine)

    class _Recovered:
        def get(self, vector_id):
            return None            # explicitly absent

        def delete(self, vector_id):
            raise AssertionError("delete must not run for an absent point")

    r = cli.client.post("/v1/memories/propose", headers=H(cli.admin),
                        json={"scope": "shared", "text": "recovery target"})
    mem_id = r.json()["mem_id"]
    assert cli.client.post("/v1/admin/approve", headers=H(cli.admin),
                           json={"mem_id": mem_id}).status_code == 200
    row = cli.db.query_one("SELECT * FROM memories WHERE mem_id=?", (mem_id,))
    vid = row["vector_id"]

    # Simulate a crashed delete: row deleted/unindexed but vector_id retained,
    # so reconcile must purge it (reindex only touches approved rows).
    with cli.db.tx() as conn:
        conn.execute(
            "UPDATE memories SET status='deleted', indexed=0 WHERE mem_id=?",
            (mem_id,))
    monkeypatch.setattr(me, "memory", lambda: _Recovered())
    r = cli.client.post("/v1/admin/reconcile", headers=H(cli.admin))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["purged_vectors"] >= 1 and body["purge_failed"] == 0
    row = cli.db.query_one("SELECT * FROM memories WHERE mem_id=?", (mem_id,))
    assert row["vector_id"] is None   # pointer retired after truthful purge
