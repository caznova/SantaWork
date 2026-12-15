"""Gate intake (docs/knowledge-gate-design.md §3, §6): envelope -> proposals -> S1 -> rules.

Phase B is SHADOW: decisions are recorded, nothing is applied. Who the actor is
comes from the credential, never from the body: today every local process shares
one admin key, so only a run token bound to the envelope's run_id is attested
(runner_attested); everything else is 'unattested' until Phase C adds hook
attestations. A run token's project is its own; it cannot file under another.

S1's pattern checks are pure CPU and run BEFORE the DB lock is taken. Only the
target lookup, the duplicate check, the rule evaluation and the inserts run inside
one transaction (no network I/O), so check and insert see the same state.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Annotated, Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .. import db
from . import attest, checks, retrieval, rules

ActorKind = Literal["boss_human", "boss_model", "subagent", "swarm", "worker", "sync", "import", "boss_ui"]
_STRICT = ConfigDict(extra="forbid")
DEFAULT_PROJECT = "default"          # santa_policy.DEFAULT_PROJECT: memory with no project lands here
# Per-field caps: above the S1 hard caps (so the oversized tag still fires) but bounded, so no single
# field can carry the whole 512 KiB body into the scanners.
_PAYLOAD_CAPS = {"text": 16 * 1024, "skill_md": 300 * 1024, "skill_id": 200, "source_path": 1024}
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


class ProjectMismatch(PermissionError):
    """A run token tried to file a proposal under a project it is not bound to."""


class WorkUnit(BaseModel):
    model_config = _STRICT
    kind: Literal["swarm_task", "cli_run", "subagent", "boss_session", "sync", "import", "boss_ui"]
    ref: str = Field(min_length=1, max_length=200)
    run_id: Optional[str] = Field(default=None, max_length=200)
    status: Optional[Literal["completed", "failed", "cancelled", "running"]] = None
    exit_code: Optional[int] = None


class Provenance(BaseModel):
    model_config = _STRICT
    boss_session: Optional[str] = Field(default=None, max_length=100)
    actor_kind_claimed: Optional[ActorKind] = None
    actor_id: Optional[str] = Field(default=None, max_length=100)
    agent_type: Optional[str] = Field(default=None, max_length=100)
    project: Optional[str] = Field(default=None, max_length=100)
    pipeline_id: Optional[str] = Field(default=None, max_length=200)
    task_id: Optional[str] = Field(default=None, max_length=200)
    worker_session_id: Optional[str] = Field(default=None, max_length=100)
    model: Optional[str] = Field(default=None, max_length=100)
    collector: Optional[str] = Field(default=None, max_length=100)


class TargetRef(BaseModel):
    model_config = _STRICT
    id: Optional[str] = Field(default=None, max_length=200)
    lineage_id: Optional[str] = Field(default=None, max_length=200)
    base_revision: Optional[int] = None
    base_sha256: Optional[str] = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ProposalIn(BaseModel):
    model_config = _STRICT
    proposal_key: str = Field(min_length=1, max_length=64)
    op: Literal["new", "update", "delete"]
    target: Literal["memory", "skill"]
    kind: Literal["fact", "preference", "decision", "skill"]
    target_ref: Optional[TargetRef] = None
    payload: Dict[str, Any] = Field(default_factory=dict)
    requested_scope: Optional[Literal["project", "shared"]] = None
    rationale: Optional[str] = Field(default=None, max_length=2000)
    why_old_wrong: Optional[Literal["stale", "incomplete", "incorrect", "too_broad", "wrong_scope", "merge"]] = None
    reason_code: Optional[Literal["superseded", "contradicted", "stale", "harmful", "duplicate", "garbage",
                                  "expired_unused", "source_missing"]] = None
    superseded_by: Optional[str] = Field(default=None, max_length=200)
    evidence_locators: List[Annotated[str, StringConstraints(max_length=500)]] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _shape(self) -> "ProposalIn":
        if (self.target == "skill") != (self.kind == "skill"):
            raise ValueError("kind 'skill' goes with target 'skill' and only with it")
        allowed = ({"text"} if self.target == "memory" else
                   {"skill_id", "skill_md", "source_path", "folder_digest", "change", "companions"})
        unknown = set(self.payload) - allowed
        if unknown:
            raise ValueError(f"unknown payload keys for {self.target}: {sorted(unknown)}")
        for k, v in self.payload.items():
            if k == "companions":
                if not isinstance(v, list) or len(v) > 200:
                    raise ValueError("payload.companions must be a list of at most 200 entries")
                for i, companion in enumerate(v):
                    prefix = f"payload.companions.{i}"
                    if not isinstance(companion, dict) or set(companion) != {"rel_path", "sha256", "bytes"}:
                        raise ValueError(f"{prefix} must have rel_path, sha256 and bytes")
                    path = companion["rel_path"]
                    if (not isinstance(path, str) or len(path) > 1024 or not path or path.startswith("/")
                            or "\\" in path or "\x00" in path or ".." in path
                            or any(part in ("", ".") for part in path.split("/"))
                            or path.split("/")[-1] == "SKILL.md"):
                        raise ValueError(f"{prefix}.rel_path must be a safe relative path, never SKILL.md")
                    if not isinstance(companion["sha256"], str) or not _SHA256.fullmatch(companion["sha256"]):
                        raise ValueError(f"{prefix}.sha256 must be 64 lowercase hex characters")
                    if type(companion["bytes"]) is not int or companion["bytes"] < 0:
                        raise ValueError(f"{prefix}.bytes must be a nonnegative integer")
                continue
            if not isinstance(v, str):
                raise ValueError(f"payload.{k} must be a string")
            if k == "folder_digest" and not _SHA256.fullmatch(v):
                raise ValueError("payload.folder_digest must be 64 lowercase hex characters")
            if k == "change" and v not in ("new", "update"):
                raise ValueError("payload.change must be new or update")
            if k in _PAYLOAD_CAPS and len(v) > _PAYLOAD_CAPS[k]:
                raise ValueError(f"payload.{k} exceeds {_PAYLOAD_CAPS[k]} characters")
        if self.op != "delete":
            need = ("text",) if self.target == "memory" else ("skill_id", "skill_md")
            for k in need:
                if not isinstance(self.payload.get(k), str) or not self.payload[k].strip():
                    raise ValueError(f"payload.{k} is required for {self.op} {self.target}")
        return self


class EnvelopeIn(BaseModel):
    model_config = _STRICT
    envelope_version: Literal[1]
    work_unit: WorkUnit
    provenance: Provenance = Field(default_factory=Provenance)
    proposals: List[ProposalIn] = Field(min_length=1, max_length=50)
    evidence: Optional[Dict[str, Any]] = None          # consumed by S3 (Phase B6); not stored here
    idempotency_key: Optional[str] = None              # ignored: the server derives its own


def derive_actor(principal, env: EnvelopeIn) -> tuple:
    """(actor_kind_effective, attestation).

    Single user in a private tailnet (the operator, 2026-10-07): the gate guards against junk, not attackers,
    so a declared kind is trusted ('declared'). A run token bound to its run is 'runner_attested';
    hooks refine later (human_typed / hook_attested). Only a proposal that declares nothing is
    'unattested'.
    """
    if principal.kind == "run" and env.work_unit.run_id and env.work_unit.run_id == principal.run_id:
        return ("swarm" if (principal.role or "").startswith("swarm") else "worker"), "runner_attested"
    if env.provenance.actor_kind_claimed:
        return env.provenance.actor_kind_claimed, "declared"
    return "unattested", "claimed"


def resolve_project(principal, env: EnvelopeIn) -> str:
    claimed = env.provenance.project
    if principal.kind == "run":
        if claimed not in (None, principal.project):
            raise ProjectMismatch(f"run token is bound to another project")
        return principal.project
    return claimed or DEFAULT_PROJECT


def _idempotency_key(principal, project: str, env: EnvelopeIn, redacted_prop: Dict[str, Any]) -> str:
    """Same submitter, same work unit, same proposal in every field -> a replay. Canonical JSON (no
    separator collisions) over the REDACTED proposal (never a hash of a raw secret). A corrected
    resubmission differs in some field, so it is screened anew."""
    canon = {"principal": principal.audit_id, "project": project, "work_unit": env.work_unit.model_dump(),
             "proposal": redacted_prop}
    return hashlib.sha256(json.dumps(canon, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


_BOSSISH_SOURCES = {"chat", "boss", "admin", "boss_human", "boss_ui"}


def _target_info(conn, principal, project: str, prop: ProposalIn) -> Dict[str, Any]:
    """Facts about the memory an update/delete points at (scope, trust, who wrote it).

    A run token only sees shared memories and its own project's; another project's memory is
    reported exactly like a missing one, so the gate never confirms it exists.
    """
    if prop.target != "memory" or prop.op == "new" or not prop.target_ref or not prop.target_ref.id:
        return {}
    row = conn.execute("SELECT scope, project, status, source_role FROM memories WHERE mem_id=?",
                       (prop.target_ref.id,)).fetchone()
    if row is None or (principal.kind == "run" and row["scope"] != "shared" and row["project"] != project):
        return {"visible": False}
    # Writes that predate the gate carry only a free-text role; treat human-ish ones as boss-authored
    # so changes to them always need the boss (invariant I3) -- the conservative reading.
    author = "boss_human" if (row["source_role"] or "chat") in _BOSSISH_SOURCES else (row["source_role"] or "unknown")
    return {"visible": True, "scope": row["scope"], "status": row["status"],
            "trust": "active" if row["status"] == "approved" else row["status"], "author_kind": author}


def _context(p: Dict[str, Any], s1: checks.S1Result, tags: List[str], target_info: Dict[str, Any],
             effective_scope: Optional[str], s2: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "relation": (s2 or {}).get("relation"), "dup": {"cosine": (s2 or {}).get("cosine")},
        "actor_kind": p["actor_kind_effective"], "attestation": p["attestation"], "op": p["op"],
        "target": p["target"], "kind": p["kind"], "requested_scope": p.get("requested_scope"),
        "effective_scope": effective_scope, "project": s1.redacted["project"], "tags": tags,
        "size": {"chars": s1.detail.get("chars") or s1.detail.get("size_bytes")},
        "work_unit": {"kind": p.get("work_unit_kind"), "exit_code": p.get("work_unit_exit_code")},
        "model": s1.redacted["model"], "batch": {"size": p.get("batch_size")}, "reason_code": p.get("reason_code"),
        "target_info": target_info,
    }


def submit(principal, env: EnvelopeIn, source: str = "intake") -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Screen and decide every proposal in the envelope. Returns (results, ruleset_warning)."""
    actor, attestation = derive_actor(principal, env)
    project = resolve_project(principal, env)
    now = time.time()

    # S1 pattern checks: pure CPU, before any lock
    prepared = []
    for prop in env.proposals:
        p = {
            **prop.model_dump(), "target_ref": prop.target_ref.model_dump() if prop.target_ref else None,
            "actor_kind_effective": actor, "actor_kind_claimed": env.provenance.actor_kind_claimed,
            "attestation": attestation, "run_id": env.work_unit.run_id, "project": project,
            "boss_session": env.provenance.boss_session, "actor_id": env.provenance.actor_id,
            "work_unit_ref": env.work_unit.ref, "work_unit_kind": env.work_unit.kind,
            "work_unit_exit_code": env.work_unit.exit_code, "work_unit_status": env.work_unit.status,
            "model": env.provenance.model, "batch_size": len(env.proposals),
        }
        s1 = checks.screen(p)
        red = s1.redacted
        chash = checks.content_hash(prop.target, red["payload"])          # never a hash of a raw secret
        redacted_prop = {**prop.model_dump(), "payload": red["payload"], "target_ref": red["target_ref"],
                         "rationale": red["rationale"], "superseded_by": red["superseded_by"],
                         "evidence_locators": red["evidence_locators"]}
        prepared.append((prop, p, s1, chash, checks.fingerprint(p, red),
                         _idempotency_key(principal, red["project"] or project, env, redacted_prop)))

    # S2: embedding + vector search, still outside the DB lock. Failure keeps the proposal at stage 1.
    with db.tx() as conn:
        _v, rs0, _w = rules.active(conn)
    s2_results: List[Optional[Dict[str, Any]]] = []
    for prop, p, s1, *_ in prepared:
        try:
            s2_results.append(retrieval.stage2(p, s1.effective_scope, rs0.thresholds))
        except Exception as exc:  # noqa: BLE001 -- recorded as s2_unavailable; the proposal waits at stage 1
            s2_results.append({"error": type(exc).__name__})

    out: List[Dict[str, Any]] = []
    with db.tx() as conn:
        version, rs, rules_warning = rules.active(conn)
        approved: Dict[bool, Dict[str, str]] = {}
        for (prop, p, s1, chash, fprint, key), s2 in zip(prepared, s2_results):
            red = s1.redacted
            s2_failed = bool(s2 and s2.get("error"))
            seen = conn.execute(
                "SELECT p.proposal_id, p.state, p.merged_into, d.action, d.rule_id, d.explanation FROM gate_proposals p"
                " LEFT JOIN gate_decisions d ON d.proposal_id = p.proposal_id WHERE p.idempotency_key=?",
                (key,)).fetchone()
            if seen is not None:
                out.append({"proposal_key": prop.proposal_key, "proposal_id": seen["proposal_id"],
                            "duplicate_submission": True, "state": seen["state"], "merged_into": seen["merged_into"],
                            "decision": ({"action": seen["action"], "rule_id": seen["rule_id"],
                                          "explanation": seen["explanation"]} if seen["action"] else None)})
                continue
            target_info = _target_info(conn, principal, project, prop)
            # update/delete act where the target lives; a different requested scope is a rescope (target_tags)
            effective = target_info.get("scope") or s1.effective_scope if prop.op != "new" else s1.effective_scope
            dkey = checks.dedup_key(p, red, chash, effective)
            hashes = None
            if prop.target == "memory" and prop.op == "new":
                shared_only = effective == "shared"
                if shared_only not in approved:
                    approved[shared_only] = checks.approved_memory_hashes(conn, project, shared_only)
                hashes = approved[shared_only]
            att = None
            if prop.target == "memory" and prop.op == "new" and p["attestation"] in ("claimed", "declared"):
                att = attest.find_for_proposal(conn, chash, red["boss_session"], now)
                if att is not None:   # the hook saw this act before the proposal arrived
                    p = {**p, "actor_kind_effective": att["actor_kind"], "attestation": att["kind"]}
            dup_tags, dup_detail = checks.duplicates(conn, p, chash, dkey, fprint, now, hashes)
            s2_tags = ["s2_unavailable"] if s2_failed else list((s2 or {}).get("tags") or [])
            tags = sorted(set(s1.tags) | set(dup_tags) | set(checks.target_tags(p, target_info)) | set(s2_tags))
            ctx = _context(p, s1, tags, target_info, effective, None if s2_failed else s2)
            completed = 1 if s2_failed else 2          # S2 not applicable (skills, update/delete) counts as done
            decision, _stage = rules.evaluate(rs, ctx, completed_stage=completed)
            # Skills do not have S3/S4 workers: a clean run skill still needs the boss before it can publish.
            if (prop.target == "skill" and decision is None
                    and (env.work_unit.kind == "swarm_task" or actor not in rules.BOSS_KINDS | {"sync"})):
                decision = rules.Decision("queue_for_boss", "skill_run_review", completed,
                                          {"notify": "digest"}, "skill_requires_boss")
            # A copy of a proposal that is still waiting joins it instead of queueing a second item
            merged_into = (dup_detail.get("merged_into")
                           if decision is None or decision.action == "queue_for_boss" else None)
            if merged_into:
                decision = None
            state = "decided" if decision else ("merged" if merged_into else f"awaiting_s{completed + 1}")
            pid = db.new_id("kp")
            conn.execute(
                "INSERT INTO gate_proposals (proposal_id, idempotency_key, received_at, mode, source, principal_id,"
                " principal_kind, host_id, actor_kind_claimed, actor_kind_effective, attestation, boss_session,"
                " actor_id, project, work_unit_kind, work_unit_ref, run_id, model, op, target, kind, target_ref,"
                " requested_scope, effective_scope, content_hash, dedup_key, fingerprint, merged_into, payload,"
                " rationale, reason_code, context, completed_stage, state)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, key, now, "shadow", source, principal.audit_id, principal.kind, principal.host_id,
                 env.provenance.actor_kind_claimed, p["actor_kind_effective"], p["attestation"], red["boss_session"],
                 red["actor_id"], red["project"], env.work_unit.kind, red["work_unit_ref"],
                 red["run_id"], red["model"], prop.op, prop.target, prop.kind,
                 json.dumps(red["target_ref"]) if red["target_ref"] else None, prop.requested_scope,
                 effective, chash, dkey, fprint, merged_into, json.dumps(red["payload"], ensure_ascii=False),
                 red["rationale"], prop.reason_code, json.dumps(ctx, ensure_ascii=False), completed, state))
            conn.execute(
                "INSERT INTO gate_stage_results (proposal_id, stage, verdict, tags, detail, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (pid, 1, "flagged" if tags else "clean", json.dumps(tags), json.dumps({**s1.detail, **dup_detail}), now))
            if s2 is not None:
                conn.execute(
                    "INSERT INTO gate_stage_results (proposal_id, stage, verdict, tags, detail, created_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (pid, 2, "unavailable" if s2_failed else s2["relation"], json.dumps(s2_tags),
                     json.dumps({k: v for k, v in s2.items() if k != "tags"}, ensure_ascii=False), now))
            if att is not None:
                conn.execute("UPDATE gate_attestations SET proposal_id=? WHERE att_id=?", (pid, att["att_id"]))
            if s1.secret_spans:
                conn.execute("INSERT INTO gate_quarantine (proposal_id, spans, created_at) VALUES (?,?,?)",
                             (pid, json.dumps(s1.secret_spans), now))
            dec_out = None
            if decision is not None:
                expl = decision.explanation(tags)
                conn.execute(
                    "INSERT INTO gate_decisions (decision_id, proposal_id, decided_at, action, rule_id,"
                    " ruleset_version, at_stage, reason, invariant_downgrade, explanation, with_json, shadow)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
                    (db.new_id("kd"), pid, now, decision.action, decision.rule_id, version, decision.at_stage,
                     decision.reason, decision.invariant_downgrade, expl, json.dumps(decision.with_)))
                dec_out = {"action": decision.action, "rule_id": decision.rule_id, "at_stage": decision.at_stage,
                           "reason": decision.reason, "explanation": expl}
            out.append({"proposal_key": prop.proposal_key, "proposal_id": pid, "duplicate_submission": False,
                        "state": state, "merged_into": merged_into, "actor_kind": p["actor_kind_effective"],
                        "attestation": p["attestation"], "effective_scope": effective, "tags": tags,
                        "decision": dec_out, "ruleset_version": version})
    # Audit after commit: db.audit commits on the shared connection and must not run inside tx()
    db.audit("gate.propose", True, actor_host=principal.audit_id, actor_role=principal.role,
             actor_kind=principal.kind, project=checks.scrub(project), target=checks.scrub(env.work_unit.ref),
             detail={"source": source, "proposals": [o["proposal_id"] for o in out],
                     "decided": sum(1 for o in out if o.get("decision"))})
    if rules_warning:
        db.audit("gate.rules_invalid", False, actor_host=principal.audit_id, actor_kind=principal.kind,
                 detail={"warning": rules_warning, "kept_version": version})
    return out, rules_warning


def link_memory(proposal_id: str, mem_id: str) -> None:
    """Record which memory a teed remember wrote, so a PostToolUse attestation (which only sees
    the CLI's 'saved mem_...' output) can find the proposal."""
    with db.tx() as conn:
        conn.execute("UPDATE gate_proposals SET mem_id=? WHERE proposal_id=? AND mem_id IS NULL", (mem_id, proposal_id))
