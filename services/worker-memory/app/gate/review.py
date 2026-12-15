"""The boss's review queue (docs/knowledge-gate-design.md §7, simplified).

Single user in a private tailnet (the operator, 2026-10-07): the admin key is the boss, so a decision
needs no presence signature. A queued proposal is one the rules sent to the boss (or could not
decide yet); approving it performs the change, rejecting it discards it, and either way the
boss's decision replaces the rule's in gate_decisions, so the record says who decided what.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

from .. import db, store

QUEUE_WINDOW_S = 14 * 86400
_OPEN = ("SELECT p.*, d.action, d.rule_id, d.explanation FROM gate_proposals p"
         " LEFT JOIN gate_decisions d ON d.proposal_id = p.proposal_id"
         " WHERE p.state != 'merged' AND (d.proposal_id IS NULL OR d.action IN ('queue_for_boss',"
         " 'require_evidence', 'escalate')) AND p.received_at >= ?"
         # a written memory that is no longer pending was settled elsewhere (legacy policy, dashboard)
         " AND (p.mem_id IS NULL OR EXISTS (SELECT 1 FROM memories m WHERE m.mem_id = p.mem_id"
         " AND m.status = 'pending'))")


class ReviewError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _item(conn, r) -> Dict[str, Any]:
    payload = json.loads(r["payload"])
    text = payload.get("text") or payload.get("skill_id") or ""
    corroborations = conn.execute(
        "SELECT COUNT(DISTINCT work_unit_ref) AS n FROM gate_proposals WHERE merged_into=? AND work_unit_ref != ?",
        (r["proposal_id"], r["work_unit_ref"])).fetchone()["n"]
    item = {"proposal_id": r["proposal_id"], "received_at": r["received_at"], "op": r["op"], "target": r["target"],
            "kind": r["kind"], "project": r["project"], "scope": r["effective_scope"], "actor": r["actor_kind_effective"],
            "text": text if len(text) <= 400 else text[:397] + "...", "tags": json.loads(r["context"]).get("tags") or [],
            "rule_id": r["rule_id"], "why": r["explanation"] or f"no rule decided yet ({r['state']})",
            "mem_id": r["mem_id"], "target_ref": json.loads(r["target_ref"]) if r["target_ref"] else None,
            "corroborations": corroborations}
    if r["target"] == "skill":
        item.update({k: payload.get(k) for k in ("skill_id", "change", "folder_digest", "source_path")})
        item["companions"] = payload.get("companions", [])
    return item


def queue(conn, limit: int = 50) -> List[Dict[str, Any]]:
    rows = conn.execute(_OPEN + " ORDER BY p.received_at DESC LIMIT ?",
                        (time.time() - QUEUE_WINDOW_S, limit)).fetchall()
    return [_item(conn, r) for r in rows]


def expire(now: Optional[float] = None) -> List[str]:
    """Queue items older than QUEUE_WINDOW_S expire as REJECTED (never approved): their pending memory is
    rejected and the decision says queue_timeout. Called before the queue is read, so no job is needed."""
    now = now or time.time()
    rows = db.query_all(_OPEN.replace("AND p.received_at >= ?", "AND p.received_at < ?"), (now - QUEUE_WINDOW_S,))
    expired = []
    for r in rows:
        if r["mem_id"] and db.query_one("SELECT 1 FROM memories WHERE mem_id=? AND status='pending'", (r["mem_id"],)):
            try:
                store.reject(r["mem_id"], admin_id="gate:queue_timeout")
            except ValueError:
                continue                       # settled meanwhile by someone else
        with db.tx() as conn:
            if r["target"] == "skill" and conn.execute(
                    _OPEN + " AND p.proposal_id=?", (now - QUEUE_WINDOW_S, r["proposal_id"])).fetchone() is None:
                continue
            conn.execute("DELETE FROM gate_decisions WHERE proposal_id=?", (r["proposal_id"],))
            conn.execute(
                "INSERT INTO gate_decisions (decision_id, proposal_id, decided_at, action, rule_id, ruleset_version,"
                " at_stage, reason, invariant_downgrade, explanation, with_json, shadow) VALUES (?,?,?,?,?,?,?,?,?,?,?,0)",
                (db.new_id("kd"), r["proposal_id"], now, "auto_reject", "queue_timeout", 0, None, "queue_timeout", None,
                 f"no boss decision within {QUEUE_WINDOW_S // 86400} days: expired as rejected", "{}"))
            conn.execute("UPDATE gate_proposals SET state='decided', state_version=state_version+1 WHERE proposal_id=?",
                         (r["proposal_id"],))
        expired.append(r["proposal_id"])
    if expired:
        db.audit("gate.queue_timeout", True, actor_kind="gate", detail={"expired": expired[:50], "count": len(expired)})
    return expired


def _apply_memory(row, verdict: str, boss: str) -> Dict[str, Any]:
    """Perform an approved memory change (or discard a rejected one). Store calls own their transactions."""
    payload = json.loads(row["payload"])
    if row["op"] == "new":
        mem_id = row["mem_id"]
        if verdict == "reject":
            if mem_id:
                store.reject(mem_id, admin_id=boss)
            return {"mem_id": mem_id, "status": "rejected"}
        if not mem_id:                                   # proposed through the API, never written: write it now
            scope = row["effective_scope"] or "project"
            mem_id = store.create_proposal(scope=scope, project=None if scope == "shared" else row["project"],
                                           kind=row["kind"], text=payload["text"], host_id="gate",
                                           role=row["actor_kind_effective"], actor_id=boss)["mem_id"]
        res = store.approve(mem_id, admin_id=boss)
        return {"mem_id": mem_id, "status": "approved", "published": res["published"]}
    if verdict == "reject":
        return {"status": "rejected"}
    ref = json.loads(row["target_ref"] or "{}")
    if row["op"] == "update":
        cur = db.query_one("SELECT revision FROM memories WHERE mem_id=?", (ref.get("id"),))
        if cur is None:
            raise ReviewError(404, "target memory not found")
        res = store.update(ref["id"], payload["text"], admin_id=boss,
                           expected_revision=ref.get("base_revision") or cur["revision"])
        return {"status": "updated", **{k: res.get(k) for k in ("mem_id", "revision", "published")}}
    res = store.delete(ref.get("id"), admin_id=boss)
    return {"status": "deleted", **{k: res.get(k) for k in ("deleted", "lineage_id")}}


def decide(principal, proposal_id: str, verdict: str, note: Optional[str] = None) -> Dict[str, Any]:
    if verdict not in ("approve", "reject"):
        raise ReviewError(400, "verdict must be approve or reject")
    row = db.query_one(_OPEN + " AND p.proposal_id=?", (time.time() - QUEUE_WINDOW_S, proposal_id))
    if row is None:
        raise ReviewError(404, "not in the review queue (unknown, already decided, merged or expired)")
    skill = row["target"] == "skill"
    if skill:
        payload = json.loads(row["payload"])
        result = {"status": "approved" if verdict == "approve" else "rejected", "target": "skill",
                  **{k: payload.get(k) for k in ("skill_id", "change", "folder_digest", "source_path", "skill_md")},
                  "companions": payload.get("companions", [])}
    else:
        boss = f"boss:{principal.audit_id}"
        try:
            result = _apply_memory(row, verdict, boss)
        except (KeyError, ValueError) as exc:
            raise ReviewError(409, f"could not apply: {exc}") from exc
    now = time.time()
    expl = f"boss {verdict}d" + (f": {note[:300]}" if note else "") + (f" (rule said: {row['explanation']})"
                                                                      if row["explanation"] else "")
    with db.tx() as conn:
        if skill and conn.execute(_OPEN + " AND p.proposal_id=?",
                                  (now - QUEUE_WINDOW_S, proposal_id)).fetchone() is None:
            raise ReviewError(404, "not in the review queue (unknown, already decided, merged or expired)")
        conn.execute("DELETE FROM gate_decisions WHERE proposal_id=?", (proposal_id,))
        conn.execute(
            "INSERT INTO gate_decisions (decision_id, proposal_id, decided_at, action, rule_id, ruleset_version,"
            " at_stage, reason, invariant_downgrade, explanation, with_json, shadow) VALUES (?,?,?,?,?,?,?,?,?,?,?,0)",
            (db.new_id("kd"), proposal_id, now, f"boss_{verdict}", "boss", 0, None, note, None, expl, "{}"))
        conn.execute("UPDATE gate_proposals SET state='decided', state_version=state_version+1,"
                     " mem_id=COALESCE(mem_id, ?) WHERE proposal_id=?", (result.get("mem_id"), proposal_id))
    db.audit("gate.review", True, actor_host=principal.audit_id, actor_kind=principal.kind, target=proposal_id,
             detail={"verdict": verdict, **{k: v for k, v in result.items() if k != "published"}})
    if skill:
        return {"proposal_id": proposal_id, **result}
    return {"proposal_id": proposal_id, "verdict": verdict, **result}
