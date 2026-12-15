"""Attestations (docs/knowledge-gate-design.md §6, Phase C): which path really produced a proposal.

A hook process observes the act and reports it:
  * UserPromptSubmit saw the operator type `/santaclaude:remember ...` -> human_typed / boss_human
  * PostToolUse saw a Bash `remember` succeed, with the mem_id      -> hook_attested / boss_model|subagent|swarm

An attestation binds to one proposal, in either arrival order, within WINDOW_S: by mem_id
(the tee records which memory the remember wrote), else by the normalized text hash plus
session. Binding replaces the proposal's 'unattested' actor and re-runs the rules.

Trust: every local process still shares one credential, so this is advisory -- it shows
which path made a proposal, it does not prove who holds the key. Invariant I6 keeps
everything short of a presence signature (Phase D) from being auto-approved on the boss's
authority alone, and nothing in shadow mode is applied anyway.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .. import db
from . import rules

WINDOW_S = 120
_ACTORS = {"human_typed": {"boss_human"}, "hook_attested": {"boss_model", "subagent", "swarm"}}


class AttestationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["human_typed", "hook_attested"]
    actor_kind: Literal["boss_human", "boss_model", "subagent", "swarm"]
    session_id: Optional[str] = Field(default=None, max_length=100)
    agent_id: Optional[str] = Field(default=None, max_length=100)
    agent_type: Optional[str] = Field(default=None, max_length=100)
    text_sha: Optional[str] = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    mem_id: Optional[str] = Field(default=None, pattern=r"^mem_[0-9a-f]{16}$")

    @model_validator(mode="after")
    def _shape(self) -> "AttestationIn":
        if self.actor_kind not in _ACTORS[self.kind]:
            raise ValueError(f"{self.kind} cannot attest {self.actor_kind}")
        if (self.text_sha is None) == (self.mem_id is None):
            raise ValueError("exactly one of text_sha or mem_id")
        return self


def rebind(conn, proposal_id: str, actor_kind: str, attestation: str) -> Optional[Dict[str, Any]]:
    """Give an existing proposal its attested actor and re-decide what S1 already knows. Same tx as caller."""
    row = conn.execute("SELECT context, completed_stage, state FROM gate_proposals WHERE proposal_id=?",
                       (proposal_id,)).fetchone()
    if row is None:
        return None
    ctx = json.loads(row["context"])
    ctx.update(actor_kind=actor_kind, attestation=attestation)
    version, rs, _warning = rules.active(conn)
    decision, _ = rules.evaluate(rs, ctx, row["completed_stage"])
    old = conn.execute("SELECT action, rule_id FROM gate_decisions WHERE proposal_id=?", (proposal_id,)).fetchone()
    state = "decided" if decision else ("merged" if row["state"] == "merged" else f"awaiting_s{row['completed_stage'] + 1}")
    conn.execute("UPDATE gate_proposals SET actor_kind_effective=?, attestation=?, context=?, state=?,"
                 " state_version=state_version+1 WHERE proposal_id=?",
                 (actor_kind, attestation, json.dumps(ctx, ensure_ascii=False), state, proposal_id))
    new = (decision.action, decision.rule_id) if decision else None
    if (tuple(old) if old else None) != new:
        conn.execute("DELETE FROM gate_decisions WHERE proposal_id=?", (proposal_id,))
        if decision is not None:
            expl = decision.explanation(ctx.get("tags") or []) + f"; re-decided after {attestation} attestation"
            conn.execute(
                "INSERT INTO gate_decisions (decision_id, proposal_id, decided_at, action, rule_id, ruleset_version,"
                " at_stage, reason, invariant_downgrade, explanation, with_json, shadow) VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
                (db.new_id("kd"), proposal_id, time.time(), decision.action, decision.rule_id, version,
                 decision.at_stage, decision.reason, decision.invariant_downgrade, expl, json.dumps(decision.with_)))
    return {"state": state, "decision": new}


def find_for_proposal(conn, chash: str, session: Optional[str], now: float) -> Optional[Any]:
    """An unbound text attestation that arrived before the proposal (the human-typed path)."""
    return conn.execute(
        "SELECT att_id, kind, actor_kind FROM gate_attestations WHERE proposal_id IS NULL AND text_sha=?"
        " AND created_at >= ? AND (session_id IS NULL OR ? IS NULL OR session_id=?)"
        " ORDER BY created_at DESC LIMIT 1", (chash, now - WINDOW_S, session, session)).fetchone()


def record(principal, att: AttestationIn) -> Dict[str, Any]:
    """Store an attestation and bind it to the proposal it describes, if that one arrived first."""
    now = time.time()
    att_id = db.new_id("ka")
    bound = None
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO gate_attestations (att_id, created_at, principal_id, kind, actor_kind, session_id, agent_id,"
            " agent_type, text_sha, mem_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (att_id, now, principal.audit_id, att.kind, att.actor_kind, att.session_id, att.agent_id,
             att.agent_type, att.text_sha, att.mem_id))
        if att.mem_id:
            row = conn.execute("SELECT proposal_id FROM gate_proposals WHERE mem_id=? AND attestation IN ('claimed','declared')"
                               " ORDER BY received_at DESC LIMIT 1", (att.mem_id,)).fetchone()
        else:
            row = conn.execute(
                "SELECT proposal_id FROM gate_proposals WHERE target='memory' AND op='new' AND content_hash=?"
                " AND attestation IN ('claimed','declared') AND received_at >= ? AND (boss_session IS NULL OR ? IS NULL"
                " OR boss_session=?) ORDER BY received_at DESC LIMIT 1",
                (att.text_sha, now - WINDOW_S, att.session_id, att.session_id)).fetchone()
        if row is not None:
            result = rebind(conn, row["proposal_id"], att.actor_kind, att.kind)
            conn.execute("UPDATE gate_attestations SET proposal_id=? WHERE att_id=?", (row["proposal_id"], att_id))
            bound = {"proposal_id": row["proposal_id"], **(result or {})}
    db.audit("gate.attest", True, actor_host=principal.audit_id, actor_kind=principal.kind, target=att_id,
             detail={"kind": att.kind, "actor_kind": att.actor_kind, "bound": bool(bound)})
    return {"att_id": att_id, "bound": bound}
