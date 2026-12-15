"""Migration import: provenance-preserving, idempotent, PENDING-only.

Semantics that must not be misread:

* Imported records are created with status='pending' and indexed=0. They are
  therefore NOT published, NOT semantically searchable, and invisible to every
  normal read path (store._authorized_row). Importing is staging, not
  approval. Nothing here approves, indexes or embeds anything.
* Every record carries its provenance (source system, host, workspace, peer
  pair, source id, source timestamp, content hash) in a dedicated table, so a
  destination row can always be traced back to the exact source object.
* Idempotence is by deterministic import_id = H(batch|category|source_key|
  content_hash). Re-running the same batch inserts nothing new; it reports
  duplicates truthfully. Duplicate SOURCE content with distinct source ids is
  preserved as distinct records -- transport-level dedup only, never semantic
  cleanup.
* Rollback is batch-scoped: only rows belonging to that import batch are
  touched, and only pending ones. Nothing else in the DB is modified.

Admin-only by construction: callers reach this module solely through
/v1/admin/import*, which requires an admin key.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Dict, List, Optional

from . import db

IMPORT_PROJECT = "memory-import"   # private migration staging namespace
IMPORT_ROLE = "memory-import"
MAX_ITEMS_PER_BATCH = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS import_records (
    import_id      TEXT PRIMARY KEY,
    batch          TEXT NOT NULL,
    category       TEXT NOT NULL,
    source_system  TEXT,
    source_host    TEXT,
    workspace      TEXT,
    observer       TEXT,
    observed       TEXT,
    source_id      TEXT,
    source_ts      TEXT,
    content_hash   TEXT NOT NULL,
    mem_id         TEXT,
    created_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_import_batch ON import_records(batch);
CREATE INDEX IF NOT EXISTS idx_import_hash ON import_records(content_hash);
CREATE INDEX IF NOT EXISTS idx_import_mem ON import_records(mem_id);
"""


def ensure_schema() -> None:
    conn = db.connect()
    with db._lock:  # noqa: SLF001 -- same module family, single process lock
        conn.executescript(SCHEMA)
        conn.commit()


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def import_id(batch: str, category: str, source_key: str, chash: str) -> str:
    raw = f"{batch}|{category}|{source_key}|{chash}".encode("utf-8")
    return "imp_" + hashlib.sha256(raw).hexdigest()[:32]


def import_batch(batch: str, items: List[Dict[str, Any]], *, admin_id: str,
                 project: str = IMPORT_PROJECT) -> Dict[str, Any]:
    """Insert PENDING memories with provenance. Idempotent per import_id.

    Returns real counts; a duplicate is reported as a duplicate, never as an
    insert. The whole batch is one transaction, so a failure leaves nothing
    half-applied.
    """
    ensure_schema()
    if len(items) > MAX_ITEMS_PER_BATCH:
        raise ValueError("batch_too_large")

    now = time.time()
    inserted: List[Dict[str, str]] = []
    duplicates: List[str] = []

    with db.tx() as conn:
        for it in items:
            text = it["text"]
            chash = it.get("content_hash") or content_hash(text)
            if chash != content_hash(text):
                raise ValueError("content_hash_mismatch")
            category = it["category"]
            source_key = it["source_key"]
            iid = import_id(batch, category, source_key, chash)
            exists = conn.execute(
                "SELECT mem_id FROM import_records WHERE import_id=?", (iid,)
            ).fetchone()
            if exists is not None:
                duplicates.append(iid)
                continue

            mem_id = db.new_id("mem")
            lineage = db.new_id("lin")
            conn.execute(
                "INSERT INTO memories (mem_id, scope, project, kind, text, status,"
                " revision, lineage_id, source_host, source_role, created_at, updated_at)"
                " VALUES (?,?,?,?,?, 'pending', 1, ?,?,?,?,?)",
                (mem_id, "project", project, it.get("kind", "fact"), text, lineage,
                 it.get("source_host") or "?", IMPORT_ROLE, now, now),
            )
            conn.execute(
                "INSERT INTO import_records (import_id, batch, category, source_system,"
                " source_host, workspace, observer, observed, source_id, source_ts,"
                " content_hash, mem_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (iid, batch, category, it.get("source_system"), it.get("source_host"),
                 it.get("workspace"), it.get("observer"), it.get("observed"),
                 it.get("source_id"), it.get("source_ts"), chash, mem_id, now),
            )
            inserted.append({"import_id": iid, "mem_id": mem_id})

    db.audit("memory.import", True, actor_host=admin_id, actor_role="admin",
             actor_kind="admin", project=project, target=batch,
             detail={"inserted": len(inserted), "duplicate": len(duplicates),
                     "received": len(items)})
    return {"batch": batch, "received": len(items), "inserted": len(inserted),
            "duplicate": len(duplicates), "records": inserted}


def batch_stats(batch: str) -> Dict[str, Any]:
    rows = db.query_all(
        "SELECT category, COUNT(*) n FROM import_records WHERE batch=?"
        " GROUP BY category", (batch,))
    by_cat = {r["category"]: r["n"] for r in rows}
    status = db.query_all(
        "SELECT m.status s, COUNT(*) n FROM import_records i"
        " JOIN memories m ON m.mem_id = i.mem_id WHERE i.batch=? GROUP BY m.status",
        (batch,))
    return {"batch": batch, "total": sum(by_cat.values()),
            "by_category": by_cat,
            "by_status": {r["s"]: r["n"] for r in status},
            "searchable": 0,
            "note": "imported records are pending: stored, not indexed, not searchable"}


def batch_hashes(batch: str, limit: int = 5000, offset: int = 0) -> List[Dict[str, Any]]:
    rows = db.query_all(
        "SELECT import_id, category, source_id, content_hash, mem_id FROM import_records"
        " WHERE batch=? ORDER BY import_id LIMIT ? OFFSET ?", (batch, limit, offset))
    return [dict(r) for r in rows]


def get_record(import_id_value: str) -> Optional[Dict[str, Any]]:
    """Controller-only raw readback of one imported record (text included)."""
    row = db.query_one(
        "SELECT i.*, m.text AS text, m.status AS status, m.project AS project,"
        " m.revision AS revision FROM import_records i"
        " LEFT JOIN memories m ON m.mem_id = i.mem_id WHERE i.import_id=?",
        (import_id_value,))
    if row is None:
        return None
    rec = dict(row)
    rec["stored_hash"] = content_hash(rec["text"]) if rec.get("text") else None
    rec["hash_match"] = rec["stored_hash"] == rec["content_hash"]
    return rec


def rollback_batch(batch: str, *, admin_id: str) -> Dict[str, Any]:
    """Batch-scoped rollback. Only PENDING rows of this batch are removed.

    A record that was approved after import is deliberately NOT deleted: that
    is authoritative state now, and silently destroying it would be the kind of
    data loss this whole migration exists to avoid. It is reported instead.
    """
    ensure_schema()
    removed, kept = 0, 0
    with db.tx() as conn:
        rows = conn.execute(
            "SELECT i.import_id, i.mem_id, m.status FROM import_records i"
            " LEFT JOIN memories m ON m.mem_id=i.mem_id WHERE i.batch=?",
            (batch,)).fetchall()
        for r in rows:
            if r["status"] == "pending":
                conn.execute("DELETE FROM memories WHERE mem_id=? AND status='pending'",
                             (r["mem_id"],))
                conn.execute("DELETE FROM import_records WHERE import_id=?",
                             (r["import_id"],))
                removed += 1
            else:
                kept += 1
    db.audit("memory.import.rollback", True, actor_host=admin_id, actor_role="admin",
             actor_kind="admin", target=batch,
             detail={"removed": removed, "kept_non_pending": kept})
    return {"batch": batch, "removed": removed, "kept_non_pending": kept}


def dumps_manifest(obj: Dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)
