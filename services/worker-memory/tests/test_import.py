#!/usr/bin/env python3
"""Migration importer tests — isolated temp DB, fake index, no live data.

These tests assert the properties the migration depends on:
  * imported records are PENDING: never published, never searchable, invisible
    to a read-authorized principal;
  * idempotence: re-running the identical batch inserts nothing new;
  * provenance preservation: source ids, peers, workspace, hashes survive, and
    duplicate CONTENT with distinct source ids is preserved as two records;
  * roundtrip fidelity: stored text hashes back to the source hash;
  * rollback is batch-scoped and refuses to destroy approved records.

Run: .venv310/bin/python -m pytest tests/test_import.py -q
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_regressions import FakeEngine  # noqa: E402


def h(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


@pytest.fixture()
def env(monkeypatch):
    tmp = tempfile.mkdtemp(prefix="wm-import-")
    os.environ["WM_DB_PATH"] = os.path.join(tmp, "authority.db")
    os.environ["WM_INDEX_ATTEMPTS"] = "1"

    import app.db as db
    importlib.reload(db)
    import app.store as store
    importlib.reload(store)
    import app.auth as auth
    importlib.reload(auth)
    import app.importer as importer
    importlib.reload(importer)

    engine = FakeEngine()
    monkeypatch.setattr(store, "mem0_engine", engine)
    db.connect()
    importer.ensure_schema()
    try:
        yield type("Env", (), {"db": db, "store": store, "auth": auth,
                               "importer": importer, "engine": engine})
    finally:
        try:
            db.connect().close()
        except Exception:
            pass
        db._conn = None
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def item(text, source_id, category="honcho_conclusion", **kw):
    d = {"category": category, "source_key": f"ws:{category}:{source_id}",
         "text": text, "content_hash": h(text), "kind": "fact",
         "source_system": "honcho", "workspace": "operator-shared",
         "observer": "santawork-node", "observed": "operator", "source_id": source_id,
         "source_ts": "2026-09-16T00:00:00Z", "source_host": "node-a"}
    d.update(kw)
    return d


def run_principal(auth, project):
    return auth.Principal(kind="run", host_id="host_mac", role="w",
                          project=project, run_id="r1", token_id="run_x",
                          permissions=["read", "propose"],
                          allowed_projects=[project])


# ------------------------------------------------------------------- staging

def test_imported_records_are_pending_and_not_published(env):
    res = env.importer.import_batch("b1", [item("fact one", "c1")],
                                    admin_id="adm_test")
    assert res["inserted"] == 1 and res["duplicate"] == 0
    mem_id = res["records"][0]["mem_id"]
    row = env.db.query_one("SELECT * FROM memories WHERE mem_id=?", (mem_id,))
    assert row["status"] == "pending"
    assert int(row["indexed"]) == 0
    assert row["vector_id"] is None
    assert env.store.is_published(row) is False
    # never embedded: the index was not touched at all
    assert env.engine.add_calls == 0


def test_pending_import_is_invisible_to_a_read_authorized_principal(env):
    res = env.importer.import_batch("b1", [item("secret-ish business fact", "c2")],
                                    admin_id="adm_test")
    mem_id = res["records"][0]["mem_id"]
    p = run_principal(env.auth, env.importer.IMPORT_PROJECT)
    assert env.store.get(mem_id, p) is None
    assert env.store.list_memories(p, "project", env.importer.IMPORT_PROJECT) == []
    assert env.store.export(p, "project", env.importer.IMPORT_PROJECT) == []


def test_pending_import_is_not_searchable_even_if_index_claims_a_hit(env):
    """A rogue/stale vector for an imported id must not surface it."""
    res = env.importer.import_batch("b1", [item("findable text", "c3")],
                                    admin_id="adm_test")
    mem_id = res["records"][0]["mem_id"]
    env.engine.vectors["v-fake"] = {"mem_id": mem_id}

    def fake_search(query, scope, project, limit):
        return [{"mem_id": mem_id, "vector_id": "v-fake", "score": 0.99}]

    env.engine.search = fake_search
    p = run_principal(env.auth, env.importer.IMPORT_PROJECT)
    assert env.store.search(p, "findable", "project",
                            env.importer.IMPORT_PROJECT, 10) == []


# --------------------------------------------------------------- idempotence

def test_rerun_of_identical_batch_creates_zero_duplicates(env):
    items = [item(f"fact {i}", f"c{i}") for i in range(5)]
    first = env.importer.import_batch("b1", items, admin_id="adm_test")
    second = env.importer.import_batch("b1", items, admin_id="adm_test")
    assert first["inserted"] == 5 and second["inserted"] == 0
    assert second["duplicate"] == 5
    n = env.db.query_one("SELECT COUNT(*) c FROM memories")["c"]
    assert n == 5
    assert env.importer.batch_stats("b1")["total"] == 5


def test_identical_content_from_distinct_sources_is_preserved(env):
    """Duplicate FACTS are user data, not noise: both occurrences survive."""
    dup = "operator prefers Thai summaries"
    res = env.importer.import_batch(
        "b1", [item(dup, "c10"), item(dup, "c11")], admin_id="adm_test")
    assert res["inserted"] == 2
    rows = env.importer.batch_hashes("b1")
    assert len({r["import_id"] for r in rows}) == 2
    assert {r["source_id"] for r in rows} == {"c10", "c11"}
    assert len({r["content_hash"] for r in rows}) == 1  # same bytes, two records


# ----------------------------------------------------------------- provenance

def test_provenance_and_roundtrip_hash_survive(env):
    text = "operator ใช้ภาษาไทยสำหรับสรุปงาน"      # non-ASCII roundtrip
    res = env.importer.import_batch("b1", [item(text, "c20")], admin_id="adm_test")
    rec = env.importer.get_record(res["records"][0]["import_id"])
    assert rec["text"] == text
    assert rec["hash_match"] is True
    assert rec["content_hash"] == h(text)
    assert rec["workspace"] == "operator-shared"
    assert rec["observer"] == "santawork-node" and rec["observed"] == "operator"
    assert rec["source_id"] == "c20"
    assert rec["source_ts"] == "2026-09-16T00:00:00Z"
    assert rec["status"] == "pending"


def test_hash_mismatch_is_rejected_and_nothing_is_written(env):
    bad = item("real text", "c30")
    bad["content_hash"] = h("different text")
    with pytest.raises(ValueError):
        env.importer.import_batch("b1", [bad], admin_id="adm_test")
    assert env.db.query_one("SELECT COUNT(*) c FROM memories")["c"] == 0
    assert env.db.query_one("SELECT COUNT(*) c FROM import_records")["c"] == 0


def test_batch_stats_reports_categories_and_zero_searchable(env):
    env.importer.import_batch("b1", [
        item("a", "c1"),
        item("b", "c2", category="honcho_card"),
        item("c", "l1", category="local_user"),
    ], admin_id="adm_test")
    s = env.importer.batch_stats("b1")
    assert s["by_category"] == {"honcho_conclusion": 1, "honcho_card": 1,
                                "local_user": 1}
    assert s["by_status"] == {"pending": 3}
    assert s["searchable"] == 0


# ------------------------------------------------------------------- rollback

def test_rollback_is_batch_scoped_and_spares_approved_records(env):
    a = env.importer.import_batch("b1", [item("keep me", "c1")], admin_id="adm_test")
    b = env.importer.import_batch("b2", [item("other batch", "c2")],
                                  admin_id="adm_test")
    approved_mem = a["records"][0]["mem_id"]
    env.store.approve(approved_mem, admin_id="adm_test")

    extra = env.importer.import_batch("b1", [item("pending one", "c3")],
                                      admin_id="adm_test")
    out = env.importer.rollback_batch("b1", admin_id="adm_test")
    assert out["removed"] == 1 and out["kept_non_pending"] == 1

    # approved survivor untouched, other batch untouched
    assert env.db.query_one("SELECT status FROM memories WHERE mem_id=?",
                            (approved_mem,))["status"] == "approved"
    assert env.db.query_one("SELECT COUNT(*) c FROM memories WHERE mem_id=?",
                            (extra["records"][0]["mem_id"],))["c"] == 0
    assert env.db.query_one("SELECT status FROM memories WHERE mem_id=?",
                            (b["records"][0]["mem_id"],))["status"] == "pending"


def test_batch_too_large_is_refused(env):
    big = [item(f"t{i}", f"c{i}")
           for i in range(env.importer.MAX_ITEMS_PER_BATCH + 1)]
    with pytest.raises(ValueError):
        env.importer.import_batch("b1", big, admin_id="adm_test")


def test_import_is_audited_with_counts_only(env):
    env.importer.import_batch("b1", [item("audited fact", "c1")],
                              admin_id="adm_test")
    row = env.db.query_one(
        "SELECT * FROM audit WHERE action='memory.import' ORDER BY id DESC")
    assert row is not None and row["ok"] == 1
    detail = json.loads(row["detail"])
    assert detail["inserted"] == 1
    # the audit trail must not carry the memory text
    assert "audited fact" not in (row["detail"] or "")


def test_exporter_import_ids_are_deterministic_and_content_bound(env):
    a = env.importer.import_id("b1", "cat", "k1", h("x"))
    assert a == env.importer.import_id("b1", "cat", "k1", h("x"))
    assert a != env.importer.import_id("b1", "cat", "k1", h("y"))
    assert a != env.importer.import_id("b2", "cat", "k1", h("x"))
