"""Memory store: SQLite authority + mem0/Qdrant retrieval index.

Invariants (the ones that must never break):

1. PUBLICATION PREDICATE. A row is publishable only when it is
   status=='approved' AND indexed==1 (see is_published). Approval alone is NOT
   publication: until the vector write has actually landed, the record is not
   readable through get/list/search/export, so a partially applied approval can
   never be observed as a live memory.
2. CANDIDATES ONLY. A vector hit is a candidate. Every returned record is
   re-read from SQLite and re-checked (status, indexed, revision, scope,
   authorization). A stale index entry -- from a crashed delete, a failed
   update, a rogue mem0 write or a direct Qdrant write -- cannot leak anything.
3. FAIL CLOSED, TRUTHFULLY. Index write failures leave indexed=0, are reported
   to the caller as not-published (HTTP 202, never a 200 "success"), and are
   repaired idempotently by reconcile(), which reports real counts including
   failures.

Blocking calls (embedding HTTP, Qdrant, SQLite) live here and are invoked from
the API layer through run_in_threadpool; nothing in this module may be awaited
on the event loop directly.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional, Tuple

from . import db, mem0_engine

MAX_INDEX_ATTEMPTS = int(os.environ.get("WM_INDEX_ATTEMPTS", "3"))


class IndexUnavailable(RuntimeError):
    """Raised when the retrieval backend cannot serve a query. Never faked."""


# ------------------------------------------------------- publication predicate

def is_published(row) -> bool:
    """The single definition of 'this memory is live'.

    Both conditions are load-bearing: `status=='approved'` alone was the old
    bug -- it published rows whose vector write had failed, and it also made a
    failed approval look successful to get/list/export.
    """
    if row is None:
        return False
    return row["status"] == "approved" and int(row["indexed"] or 0) == 1


# ------------------------------------------------------------------- writes

def create_proposal(
    *, scope: str, project: Optional[str], kind: str, text: str,
    host_id: str, role: str, actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Workers submit PENDING proposals only. Never indexed, never visible.

    host_id/role are SOURCE attribution stored on the record; actor_id is the
    credential identity (run token id or admin key id) recorded in the audit
    trail, so every action names which key performed it.
    """
    now = time.time()
    mem_id = db.new_id("mem")
    lineage = db.new_id("lin")
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO memories (mem_id, scope, project, kind, text, status,"
            " revision, lineage_id, source_host, source_role, created_at, updated_at)"
            " VALUES (?,?,?,?,?, 'pending', 1, ?,?,?,?,?)",
            (mem_id, scope, project, kind, text, lineage, host_id, role, now, now),
        )
    db.audit("memory.propose", True, actor_host=actor_id or host_id,
             actor_role=role, actor_kind="run", project=project, target=mem_id)
    return {"mem_id": mem_id, "status": "pending", "revision": 1,
            "lineage_id": lineage}


def _index(row: Dict[str, Any]) -> str:
    """Write the vector through the real mem0 engine. Raises on failure."""
    return mem0_engine.add(
        mem_id=row["mem_id"], text=row["text"], scope=row["scope"],
        project=row["project"], revision=row["revision"],
        lineage_id=row["lineage_id"],
    )


def _try_index_row(row: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    """Index with bounded retry. On failure the row stays indexed=0."""
    last = None
    for attempt in range(MAX_INDEX_ATTEMPTS):
        try:
            vid = _index(row)
        except Exception as exc:  # noqa: BLE001 -- fail closed on anything
            last = type(exc).__name__
            if attempt + 1 < MAX_INDEX_ATTEMPTS:
                time.sleep(0.2 * (attempt + 1))
            continue
        with db.tx() as conn:
            cur = conn.execute(
                "UPDATE memories SET vector_id=?, indexed=1 WHERE mem_id=?"
                " AND status='approved' AND indexed=0",
                (vid, row["mem_id"]),
            )
            landed = cur.rowcount == 1
            live = None if landed else conn.execute(
                "SELECT status, indexed FROM memories WHERE mem_id=?", (row["mem_id"],)).fetchone()
        if not landed and live is not None and live["status"] == "approved" and live["indexed"] == 1:
            # A concurrent indexer (reconcile vs approve/undelete) already published this row: ours is a
            # duplicate vector. Drop it, never overwrite the winner's vector_id (that would orphan one).
            _purge_vectors([vid])
            return True, None
        if not landed:
            # Status changed underneath us (rejected/deleted/superseded): the
            # vector we just wrote is orphaned, so remove it immediately.
            _purge_vectors([vid])
            return False, "status_changed"
        return True, None
    return False, last or "index_failed"


def _purge_vectors(vector_ids: List[str]) -> List[str]:
    """Delete vectors, returning the ids that could NOT be removed."""
    failed: List[str] = []
    for vid in vector_ids:
        if not vid:
            continue
        ok = False
        for attempt in range(MAX_INDEX_ATTEMPTS):
            try:
                mem0_engine.delete_vector(vid)
                ok = True
                break
            except Exception:  # noqa: BLE001
                if attempt + 1 < MAX_INDEX_ATTEMPTS:
                    time.sleep(0.2 * (attempt + 1))
        if not ok:
            failed.append(vid)
    return failed


def approve(mem_id: str, *, admin_id: str, expected_revision: Optional[int] = None
            ) -> Dict[str, Any]:
    """Admin-only. Optimistic concurrency via expected_revision.

    The status flip and the claim are one atomic transaction (BEGIN IMMEDIATE +
    rowcount on the guarded UPDATE), so exactly one of N concurrent approvals
    wins. Indexing happens after commit; if it fails the row stays indexed=0,
    is NOT published, and the caller is told so (published=False) rather than
    receiving a bare success.
    """
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM memories WHERE mem_id=?", (mem_id,)).fetchone()
        if row is None:
            raise KeyError(mem_id)
        if expected_revision is not None and row["revision"] != expected_revision:
            raise ValueError("revision_conflict")
        if row["status"] != "pending":
            raise ValueError(f"not_pending:{row['status']}")
        now = time.time()
        # rowcount of THIS statement -- conn.total_changes is cumulative for the
        # whole connection and is never 0 on a warm process, so it could not
        # detect a lost race.
        cur = conn.execute(
            "UPDATE memories SET status='approved', approved_by=?, approved_at=?,"
            " updated_at=?, indexed=0, vector_id=NULL WHERE mem_id=? AND status='pending'",
            (admin_id, now, now, mem_id),
        )
        if cur.rowcount != 1:
            raise ValueError("race_lost")
        snapshot = dict(conn.execute("SELECT * FROM memories WHERE mem_id=?",
                                     (mem_id,)).fetchone())

    ok, err = _try_index_row(snapshot)
    db.audit("memory.approve", ok, actor_host=admin_id, actor_role="admin",
             actor_kind="admin", project=snapshot["project"], target=mem_id,
             detail=None if ok else {"index_error": err})
    return {"mem_id": mem_id, "status": "approved", "revision": snapshot["revision"],
            "published": ok, "indexed": ok, "index_error": err}


def reject(mem_id: str, *, admin_id: str) -> Dict[str, Any]:
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM memories WHERE mem_id=?", (mem_id,)).fetchone()
        if row is None:
            raise KeyError(mem_id)
        if row["status"] != "pending":
            raise ValueError(f"not_pending:{row['status']}")
        cur = conn.execute(
            "UPDATE memories SET status='rejected', updated_at=?, indexed=0"
            " WHERE mem_id=? AND status='pending'", (time.time(), mem_id))
        if cur.rowcount != 1:
            raise ValueError("race_lost")
    db.audit("memory.reject", True, actor_host=admin_id, actor_role="admin",
             actor_kind="admin", target=mem_id)
    return {"mem_id": mem_id, "status": "rejected"}


def update(mem_id: str, new_text: str, *, admin_id: str,
           expected_revision: int) -> Dict[str, Any]:
    """Create revision N+1 and supersede N atomically.

    The supersede UPDATE is guarded on (mem_id, revision, status) and checked by
    rowcount inside the same transaction as the INSERT, so two concurrent
    updates cannot both produce a revision N+1. The new revision starts
    indexed=0 and is only published once its vector lands.
    """
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM memories WHERE mem_id=?", (mem_id,)).fetchone()
        if row is None:
            raise KeyError(mem_id)
        if row["status"] != "approved":
            raise ValueError(f"not_approved:{row['status']}")
        if row["revision"] != expected_revision:
            raise ValueError("revision_conflict")
        now = time.time()
        new_mem = db.new_id("mem")
        old_vector = row["vector_id"]
        cur = conn.execute(
            "UPDATE memories SET status='superseded', superseded_by=?, updated_at=?,"
            " indexed=0 WHERE mem_id=? AND revision=? AND status='approved'",
            (new_mem, now, mem_id, expected_revision),
        )
        if cur.rowcount != 1:
            raise ValueError("revision_conflict")
        conn.execute(
            "INSERT INTO memories (mem_id, scope, project, kind, text, status, revision,"
            " lineage_id, source_host, source_role, created_at, updated_at, approved_by,"
            " approved_at, indexed) VALUES (?,?,?,?,?, 'approved', ?,?,?,?,?,?,?,?, 0)",
            (new_mem, row["scope"], row["project"], row["kind"], new_text,
             row["revision"] + 1, row["lineage_id"], row["source_host"],
             row["source_role"], now, now, admin_id, now),
        )
        snapshot = dict(conn.execute("SELECT * FROM memories WHERE mem_id=?",
                                     (new_mem,)).fetchone())

    # Drop the superseded vector FIRST. A crash between the two steps leaves
    # the old vector present but SQLite-superseded, which read-time
    # revalidation filters out; reconcile() then purges it for real.
    stale = _purge_vectors([old_vector]) if old_vector else []
    if not stale and old_vector:
        with db.tx() as conn:
            conn.execute("UPDATE memories SET vector_id=NULL WHERE mem_id=? AND vector_id=?",
                         (mem_id, old_vector))
    ok, err = _try_index_row(snapshot)
    db.audit("memory.update", ok, actor_host=admin_id, actor_role="admin",
             actor_kind="admin", project=snapshot["project"], target=new_mem,
             detail={"supersedes": mem_id, "stale_vectors": len(stale),
                     "index_error": err})
    return {"mem_id": new_mem, "supersedes": mem_id, "status": "approved",
            "revision": snapshot["revision"], "published": ok, "indexed": ok,
            "index_error": err, "stale_vectors": len(stale)}


def delete(mem_id: str, *, admin_id: str,
           expected_revision: Optional[int] = None) -> Dict[str, Any]:
    """Delete the whole lineage: every revision and every derived vector copy.

    SQLite is flipped first, so the data is unreadable the instant the
    transaction commits regardless of what the index does. The vector purge is
    then attempted with retry and reported TRUTHFULLY: any vector we failed to
    remove keeps its vector_id so reconcile() retries it.

    expected_revision makes the delete a compare-and-delete: the target must be
    the CURRENT approved head of its lineage at exactly that revision, checked
    inside the same transaction that flips the status. A caller that read
    revision N and then lost a race against an edit (head is now N+1, so the
    row it names is superseded) gets ValueError("revision_conflict") and
    nothing is deleted. Without it the legacy unguarded behaviour is kept.

    The response names the approved head that was live (head_mem_id /
    head_revision) so undelete() can restore exactly that state.
    """
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM memories WHERE mem_id=?", (mem_id,)).fetchone()
        if row is None:
            raise KeyError(mem_id)
        if expected_revision is not None and (
                row["status"] != "approved" or row["revision"] != expected_revision):
            raise ValueError("revision_conflict")
        lineage = row["lineage_id"]
        rows = conn.execute(
            "SELECT mem_id, vector_id, status, revision FROM memories WHERE lineage_id=?",
            (lineage,)).fetchall()
        ids = [r["mem_id"] for r in rows]
        vec_map = {r["mem_id"]: r["vector_id"] for r in rows if r["vector_id"]}
        head = next((r for r in rows if r["status"] == "approved"), None)
        conn.execute("UPDATE memories SET status='deleted', updated_at=?, indexed=0"
                     " WHERE lineage_id=?", (time.time(), lineage))

    failed = set(_purge_vectors(list(vec_map.values())))
    purged = [m for m, v in vec_map.items() if v not in failed]
    with db.tx() as conn:
        for m in purged:
            conn.execute("UPDATE memories SET vector_id=NULL WHERE mem_id=? AND vector_id=?",
                         (m, vec_map[m]))
    db.audit("memory.delete", True, actor_host=admin_id, actor_role="admin",
             actor_kind="admin", target=mem_id,
             detail={"lineage": lineage, "count": len(ids),
                     "guarded": expected_revision is not None,
                     "vectors_purged": len(purged),
                     "vectors_purge_failed": len(failed)})
    return {"deleted": ids, "lineage_id": lineage,
            "head_mem_id": head["mem_id"] if head else None,
            "head_revision": head["revision"] if head else None,
            "vectors_purged": len(purged),
            "vectors_purge_failed": len(failed),
            "fully_purged": not failed}


def undelete(mem_id: str, *, admin_id: str,
             expected_revision: Optional[int] = None) -> Dict[str, Any]:
    """Exact inverse of delete(): put a deleted lineage back as it was.

    delete() flips every row of the lineage to 'deleted' and keeps superseded_by
    and approved_at, which is what makes the prior state recoverable:
      * superseded_by set        -> the row was superseded      -> status 'superseded'
      * superseded_by NULL and approved_at set -> it was the approved head -> 'approved'
      * superseded_by NULL and approved_at NULL -> never approved (pending or
        rejected, indistinguishable now) -> refused, nothing is guessed.
    Same mem_ids, same revisions, same texts, same lineage; the head's
    updated_at is restored from approved_at (equal to it for any head that was
    never touched after approval).

    Refused (ValueError -> 409) unless every row of the lineage is 'deleted'
    and none still holds a vector pointer: a purge that failed at delete time
    must be finished by reconcile() first, otherwise re-indexing would orphan
    the old vector. The check and the flip are one transaction, so exactly one
    of N concurrent undeletes wins.

    The head is re-indexed after commit and published only when its vector
    landed; otherwise it stays approved+indexed=0 (not live) and reconcile()
    repairs it, exactly like approve().
    """
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM memories WHERE mem_id=?", (mem_id,)).fetchone()
        if row is None:
            raise KeyError(mem_id)
        lineage = row["lineage_id"]
        rows = conn.execute("SELECT * FROM memories WHERE lineage_id=?", (lineage,)).fetchall()
        if not rows or any(r["status"] != "deleted" for r in rows):
            raise ValueError(f"not_deleted:{row['status']}")
        if any(r["vector_id"] for r in rows):
            raise ValueError("purge_pending")
        # The head is the HIGHEST revision, not merely "the row without superseded_by": it must be unique,
        # must be the only row with superseded_by NULL, and every older row must have been superseded.
        top = max(r["revision"] for r in rows)
        tops = [r for r in rows if r["revision"] == top]
        if len(tops) != 1 or tops[0]["superseded_by"] is not None or any(
                r["superseded_by"] is None for r in rows if r["mem_id"] != tops[0]["mem_id"]):
            raise ValueError("ambiguous_lineage")
        head = tops[0]
        if head["approved_at"] is None:
            raise ValueError("never_approved")
        if expected_revision is not None and head["revision"] != expected_revision:
            raise ValueError("revision_conflict")
        cur = conn.execute(
            "UPDATE memories SET status='superseded' WHERE lineage_id=? AND status='deleted'"
            " AND mem_id!=?", (lineage, head["mem_id"]))
        superseded = cur.rowcount
        if superseded != len(rows) - 1:
            raise ValueError("race_lost")
        cur = conn.execute(
            "UPDATE memories SET status='approved', indexed=0, vector_id=NULL, updated_at=?"
            " WHERE mem_id=? AND status='deleted'", (head["approved_at"], head["mem_id"]))
        if cur.rowcount != 1:
            raise ValueError("race_lost")
        snapshot = dict(conn.execute("SELECT * FROM memories WHERE mem_id=?",
                                     (head["mem_id"],)).fetchone())

    ok, err = _try_index_row(snapshot)
    db.audit("memory.undelete", ok, actor_host=admin_id, actor_role="admin",
             actor_kind="admin", project=snapshot["project"], target=snapshot["mem_id"],
             detail={"lineage": lineage, "requested": mem_id, "superseded_restored": superseded,
                     "index_error": None if ok else err})
    return {"mem_id": snapshot["mem_id"], "lineage_id": lineage, "status": "approved",
            "revision": snapshot["revision"], "restored": [r["mem_id"] for r in rows],
            "published": ok, "indexed": ok, "index_error": err}


def reconcile() -> Dict[str, Any]:
    """Idempotent repair: index approved-but-unindexed, purge stale vectors.

    Reports real numbers. A purge that fails is counted in purge_failed and the
    row keeps its vector_id so the next run retries it; it is never reported as
    purged. The overall call reports ok=False when anything remains broken.
    """
    unindexed = db.query_all(
        "SELECT * FROM memories WHERE status='approved' AND indexed=0")
    fixed, failed = 0, 0
    errors: List[str] = []
    for row in unindexed:
        ok, err = _try_index_row(dict(row))
        if ok:
            fixed += 1
        else:
            failed += 1
            if err and err not in errors:
                errors.append(err)

    stale = db.query_all(
        "SELECT mem_id, vector_id FROM memories"
        " WHERE (status!='approved' OR indexed=0) AND vector_id IS NOT NULL")
    stale_map = {r["mem_id"]: r["vector_id"] for r in stale}
    purge_failed = set(_purge_vectors(list(stale_map.values())))
    purged = [m for m, v in stale_map.items() if v not in purge_failed]
    if purged:
        with db.tx() as conn:
            for m in purged:
                conn.execute("UPDATE memories SET vector_id=NULL WHERE mem_id=? AND vector_id=?",
                             (m, stale_map[m]))

    result = {
        "ok": failed == 0 and not purge_failed,
        "reindexed": fixed,
        "reindex_failed": failed,
        "purged_vectors": len(purged),
        "purge_failed": len(purge_failed),
        "errors": errors,
    }
    db.audit("memory.reconcile", result["ok"], actor_kind="admin", detail=result)
    return result


# -------------------------------------------------------------------- reads

def _authorized_row(row, principal) -> bool:
    """The single chokepoint every read path goes through.

    Publication (approved AND indexed) is checked here, not just status, so a
    half-applied approval or a row awaiting reconciliation is invisible.
    """
    if not is_published(row):
        return False
    return principal.may_read_project(row["project"])


def get(mem_id: str, principal) -> Optional[Dict[str, Any]]:
    row = db.query_one("SELECT * FROM memories WHERE mem_id=?", (mem_id,))
    if not _authorized_row(row, principal):
        return None
    return _public(row)


def list_memories(principal, scope: str, project: Optional[str],
                  limit: int = 50) -> List[Dict[str, Any]]:
    if scope == "shared":
        rows = db.query_all(
            "SELECT * FROM memories WHERE status='approved' AND indexed=1"
            " AND scope='shared' ORDER BY updated_at DESC LIMIT ?", (limit,))
    else:
        rows = db.query_all(
            "SELECT * FROM memories WHERE status='approved' AND indexed=1"
            " AND scope='project' AND project=? ORDER BY updated_at DESC LIMIT ?",
            (project, limit))
    # The SQL filter is an optimisation; _authorized_row remains the decision.
    return [_public(r) for r in rows if _authorized_row(r, principal)]


def search(principal, query: str, scope: str, project: Optional[str],
           limit: int = 10) -> List[Dict[str, Any]]:
    """Vector hits are candidates only; SQLite decides what is returned."""
    try:
        candidates = mem0_engine.search(query, scope, project, max(limit * 4, 20))
    except Exception as exc:  # noqa: BLE001
        # No degraded/empty-result success: an unavailable index is an error.
        raise IndexUnavailable(type(exc).__name__) from exc

    out: List[Dict[str, Any]] = []
    seen = set()
    for cand in candidates:
        mid = cand["mem_id"]
        if mid in seen:
            continue
        row = db.query_one("SELECT * FROM memories WHERE mem_id=?", (mid,))
        if not _authorized_row(row, principal):
            continue  # pending / rejected / superseded / deleted / unindexed / other project
        # Revision re-validation: a vector written for an older revision of the
        # same row must not be served as if it were current.
        if cand.get("vector_id") and row["vector_id"] != cand["vector_id"]:
            continue
        if row["scope"] != scope or (scope == "project" and row["project"] != project):
            continue
        # Mark seen ONLY after the candidate is fully accepted (N1): marking
        # before validation let a stale high-scoring duplicate of a mem_id
        # suppress the valid later hit for that same mem_id.
        seen.add(mid)
        rec = _public(row)
        rec["score"] = cand["score"]
        out.append(rec)
        if len(out) >= limit:
            break
    return out


def export(principal, scope: str, project: Optional[str]) -> List[Dict[str, Any]]:
    return list_memories(principal, scope, project, limit=10_000)


def _public(row) -> Dict[str, Any]:
    return {
        "mem_id": row["mem_id"], "scope": row["scope"], "project": row["project"],
        "kind": row["kind"], "text": row["text"], "status": row["status"],
        "revision": row["revision"], "lineage_id": row["lineage_id"],
        "source_host": row["source_host"], "source_role": row["source_role"],
        "approved_by": row["approved_by"], "updated_at": row["updated_at"],
    }
