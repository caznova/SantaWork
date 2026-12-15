"""S5: the boss's rules (docs/knowledge-gate-design.md §4).

Rules are YAML, versioned in gate_rulesets, and decide; stage results only feed
them. Evaluation: after stage n, the rules with `at_stage: n` are checked in list
order using only fields known by then (a missing field never matches); rules
without `at_stage` run after S4. First match wins; no match leaves the proposal
for the next stage, and after the last stage the default action applies.

Invariants are code, not YAML: a ruleset cannot switch them off, and they can
only make an outcome stricter (I1/I7 reject outright, the others downgrade an
auto_approve to queue_for_boss).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, Tuple

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

RULES_PATH = os.environ.get("WM_GATE_RULES", os.path.join(os.path.dirname(__file__), "default_rules.yaml"))
LAST_STAGE = 4
# The boss session: the operator typing, the main model and its subagents (single user, operator 2026-10-07)
BOSS_KINDS = frozenset({"boss_human", "boss_ui", "boss_model", "subagent"})
UNATTESTED = frozenset({"claimed", "unattested"})

ACTIONS = ("auto_approve", "queue_for_boss", "auto_reject", "require_evidence", "escalate")
_FIELDS = {
    "actor_kind", "attestation", "op", "target", "kind", "requested_scope", "effective_scope", "project",
    "relation", "dup.cosine", "size.chars", "evidence.verdict", "evidence.present", "evidence.skill_executed",
    "evidence.generalizable", "adversary.reject_confidence", "escalated", "target.trust", "target.author_kind",
    "target.scope", "target.file_sourced", "reason_code", "work_unit.kind", "work_unit.exit_code", "model",
    "batch.size",
}
_FIELD_PREFIXES = ("score.", "update.", "delete.")
_SPECIAL = {"tags_any", "tags_all", "tags_none", "any"}
_OPS = {"not", "gte", "gt", "lte", "lt", "exists"}
_WITH_KEYS = {"trust", "hold_until_closeout", "priority", "notify", "recommend", "batch_by", "prompt", "reason",
              "quarantine", "digest", "corroborate", "sample_for_audit", "wait_minutes", "then"}
_MISSING = object()
MAX_RULES = 300
MAX_ANY_DEPTH = 3


class RuleError(ValueError):
    """A ruleset that must not be activated (unknown key, action, field or operator)."""


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    at_stage: Optional[int] = Field(default=None, ge=1, le=3)
    match: Dict[str, Any] = Field(default_factory=dict)
    action: Literal["auto_approve", "queue_for_boss", "auto_reject", "require_evidence", "escalate"]
    with_: Dict[str, Any] = Field(default_factory=dict, alias="with")

    @field_validator("match")
    @classmethod
    def _known_fields(cls, m: Dict[str, Any]) -> Dict[str, Any]:
        _validate_match(m)
        return m

    @field_validator("with_")
    @classmethod
    def _known_with(cls, w: Dict[str, Any]) -> Dict[str, Any]:
        unknown = set(w) - _WITH_KEYS
        if unknown:
            raise ValueError(f"unknown 'with' keys: {sorted(unknown)}")
        bad = [k for k, v in w.items() if not _scalar(v)]   # a YAML date here would fail json.dumps at decide time
        if bad:
            raise ValueError(f"'with' values must be plain strings, numbers or booleans: {sorted(bad)}")
        return w


class Ruleset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_: str = Field(alias="schema", pattern=r"^knowledge-gate/rules@1$")
    defaults: Dict[str, Any] = Field(default_factory=lambda: {"action": "queue_for_boss", "trust": "probation"})
    queue: Dict[str, Any] = Field(default_factory=dict)
    thresholds: Dict[str, Any] = Field(default_factory=dict)
    floors: Dict[str, Any] = Field(default_factory=dict)
    judge: Dict[str, Any] = Field(default_factory=dict)
    promotion: Dict[str, Any] = Field(default_factory=dict)
    expiry: Dict[str, Any] = Field(default_factory=dict)
    rules: List[Rule] = Field(max_length=MAX_RULES)

    @field_validator("rules")
    @classmethod
    def _unique_ids(cls, rules: List[Rule]) -> List[Rule]:
        ids = [r.id for r in rules]
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup:
            raise ValueError(f"duplicate rule ids: {dup}")
        return rules

    @field_validator("defaults")
    @classmethod
    def _default_action(cls, d: Dict[str, Any]) -> Dict[str, Any]:
        if d.get("action", "queue_for_boss") not in ("queue_for_boss", "auto_reject"):
            raise ValueError("defaults.action must be queue_for_boss or auto_reject (never approve by default)")
        return d


def _scalar(v: Any) -> bool:
    return v is None or isinstance(v, (str, int, float, bool))


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _validate_match(m: Dict[str, Any], depth: int = 0) -> None:
    """Names AND argument types: a rule that parses must never raise while being evaluated."""
    for key, val in m.items():
        if not isinstance(key, str):
            raise ValueError(f"match keys must be strings, got {type(key).__name__}")
        if key == "any":
            if depth >= MAX_ANY_DEPTH:
                raise ValueError(f"'any' nested deeper than {MAX_ANY_DEPTH}")
            if not isinstance(val, list) or not val or not all(isinstance(x, dict) for x in val):
                raise ValueError("'any' must be a non-empty list of match objects")
            for sub in val:
                _validate_match(sub, depth + 1)
            continue
        if key in _SPECIAL:
            if not isinstance(val, list) or not all(isinstance(t, str) for t in val):
                raise ValueError(f"'{key}' must be a list of tag strings")
            continue
        if key not in _FIELDS and not key.startswith(_FIELD_PREFIXES):
            raise ValueError(f"unknown match field: {key}")
        if isinstance(val, dict):
            unknown = set(val) - _OPS
            if unknown:
                raise ValueError(f"unknown operator(s) for {key}: {sorted(unknown)}")
            for op, arg in val.items():
                if op in ("gte", "gt", "lte", "lt") and not _number(arg):
                    raise ValueError(f"{key}.{op} needs a number, got {type(arg).__name__}")
                if op == "exists" and not isinstance(arg, bool):
                    raise ValueError(f"{key}.exists needs true/false")
                if op == "not" and not (_scalar(arg) or (isinstance(arg, list) and all(_scalar(x) for x in arg))):
                    raise ValueError(f"{key}.not needs a value or a list of values")
        elif not (_scalar(val) or (isinstance(val, list) and all(_scalar(x) for x in val))):
            raise ValueError(f"{key} needs a value or a list of values")


def _no_duplicate_keys(node: Any) -> None:
    """PyYAML keeps the last of two equal keys silently; the reviewed file must be what runs."""
    if isinstance(node, yaml.MappingNode):
        seen = set()
        for k, v in node.value:
            key = (k.tag, k.value) if isinstance(k, yaml.ScalarNode) else id(k)
            if key in seen:
                raise RuleError(f"duplicate key {k.value!r} at line {k.start_mark.line + 1}")
            seen.add(key)
            _no_duplicate_keys(v)
    elif isinstance(node, yaml.SequenceNode):
        for v in node.value:
            _no_duplicate_keys(v)


def parse(text: str) -> Ruleset:
    """Parse and validate a ruleset. Any failure, whatever its type, is a RuleError: the caller
    keeps the last valid version instead of going down."""
    try:
        # No anchors/aliases: a few lines of them expand into exponential validation work
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
                raise RuleError("YAML anchors and aliases are not allowed in rulesets")
        _no_duplicate_keys(yaml.compose(text, Loader=yaml.SafeLoader))
        data = yaml.safe_load(text)
        return Ruleset.model_validate(data)
    except RuleError:
        raise
    except Exception as exc:  # noqa: BLE001 -- yaml raises bare ValueError on e.g. 2026-02-30
        raise RuleError(f"{type(exc).__name__}: {exc}") from exc


# ------------------------------------------------------------------ evaluation

def _get(ctx: Dict[str, Any], path: str) -> Any:
    # "target" is the memory|skill string; facts about the target object live under target_info
    if path.startswith("target."):
        path = "target_info." + path[len("target."):]
    cur: Any = ctx
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur or cur[part] is None:
            return _MISSING
        cur = cur[part]
    return cur


def _cmp(value: Any, cond: Any) -> bool:
    if isinstance(cond, dict):
        if "exists" in cond:
            if bool(cond["exists"]) != (value is not _MISSING):
                return False
        if value is _MISSING:
            return "exists" in cond and not cond["exists"] and len(cond) == 1
        for op, arg in cond.items():
            if op == "not":
                if (value in arg) if isinstance(arg, list) else (value == arg):
                    return False
            elif op in ("gte", "gt", "lte", "lt"):
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    return False
                if not {"gte": value >= arg, "gt": value > arg, "lte": value <= arg, "lt": value < arg}[op]:
                    return False
        return True
    if value is _MISSING:
        return False
    if isinstance(cond, list):
        return value in cond
    return value == cond


def matches(match: Dict[str, Any], ctx: Dict[str, Any]) -> bool:
    tags = set(ctx.get("tags") or ())
    for key, cond in match.items():
        if key == "tags_any":
            ok = bool(tags & set(cond))
        elif key == "tags_all":
            ok = set(cond) <= tags
        elif key == "tags_none":
            ok = not (tags & set(cond))
        elif key == "any":
            ok = any(matches(sub, ctx) for sub in cond)
        else:
            ok = _cmp(_get(ctx, key), cond)
        if not ok:
            return False
    return True


@dataclass
class Decision:
    action: str
    rule_id: str
    at_stage: Optional[int]
    with_: Dict[str, Any] = field(default_factory=dict)
    reason: Optional[str] = None
    invariant_downgrade: Optional[str] = None

    def explanation(self, tags: List[str]) -> str:
        where = f"S{self.at_stage}" if self.at_stage else "after S4"
        out = f"{self.rule_id} at {where}: {self.action}"
        if self.reason:
            out += f" ({self.reason})"
        if self.invariant_downgrade:
            out += f"; {self.invariant_downgrade} downgraded an auto_approve"
        if tags:
            out += "; tags: " + ", ".join(tags)
        return out


def _pre_invariants(ctx: Dict[str, Any], stage: int) -> Optional[Decision]:
    """I1 (secret) and I7 (fabricated evidence / actor mismatch) reject before any rule runs."""
    tags = set(ctx.get("tags") or ())
    if stage == 1 and "secret" in tags:
        return Decision("auto_reject", "I1", 1, {"quarantine": True, "notify": True}, "G17_secret")
    if stage == 1 and "actor_kind_mismatch" in tags:
        return Decision("auto_reject", "I7", 1, {"notify": True}, "actor_kind_mismatch")
    if stage == 3 and _get(ctx, "evidence.verdict") == "fabricated":
        return Decision("auto_reject", "I7", 3, {"notify": True}, "fabricated_evidence")
    return None


def post_invariants(ctx: Dict[str, Any], d: Decision) -> Decision:
    if d.action != "auto_approve":
        return d
    tags = set(ctx.get("tags") or ())
    actor = ctx.get("actor_kind")
    boss = actor in BOSS_KINDS
    reasons = []
    if "requires_boss" in tags and not boss:
        reasons.append("I3")
    if "injection_suspect" in tags:
        reasons.append("I4")
    if ctx.get("attestation") in UNATTESTED or actor == "unattested":
        reasons.append("I6")
    if ctx.get("op") == "new" and ctx.get("effective_scope") == "shared" and not boss:
        reasons.append("I8")
    if ctx.get("target") == "skill" and (ctx.get("work_unit", {}).get("kind") == "swarm_task"
                                         or (not boss and actor != "sync")):
        reasons.append("I5")
    if ctx.get("judge_unavailable"):
        reasons.append("I2")
    if reasons:
        return Decision("queue_for_boss", d.rule_id, d.at_stage, {"notify": "digest"}, d.reason, ",".join(reasons))
    if ctx.get("target") == "skill" and not boss:   # I5: agent-made skills only ever reach probation
        d.with_ = {**d.with_, "trust": "probation"}
    return d


def decide_at_stage(rs: Ruleset, ctx: Dict[str, Any], stage: int) -> Optional[Decision]:
    pre = _pre_invariants(ctx, stage)
    if pre is not None:
        return pre
    for r in rs.rules:
        if (r.at_stage if r.at_stage is not None else LAST_STAGE) != stage:
            continue
        if matches(r.match, ctx):
            return post_invariants(ctx, Decision(r.action, r.id, r.at_stage, dict(r.with_), r.with_.get("reason")))
    if stage == LAST_STAGE:
        return Decision(rs.defaults.get("action", "queue_for_boss"), "default", None, {}, "no_rule_matched")
    return None


def evaluate(rs: Ruleset, ctx: Dict[str, Any], completed_stage: int) -> Tuple[Optional[Decision], int]:
    """Run stages 1..completed_stage. Returns (decision or None, the stage it stopped at)."""
    for stage in range(1, completed_stage + 1):
        d = decide_at_stage(rs, ctx, stage)
        if d is not None:
            return d, stage
    return None, completed_stage


# ------------------------------------------------------------------ active ruleset

_cache_lock = threading.Lock()
_cache: Dict[str, Tuple[int, Ruleset]] = {}
_in_force: Optional[int] = None


def _mark_in_force(conn, version: int) -> None:
    """Record when a version becomes the one in force, so a broken file falls back to it (not MAX(version))."""
    global _in_force
    if _in_force != version:
        conn.execute("UPDATE gate_rulesets SET activated_at=? WHERE version=?", (time.time(), version))
        _in_force = version


def active(conn) -> Tuple[int, Ruleset, Optional[str]]:
    """(version, ruleset, file_error). The file in RULES_PATH, recorded once per distinct sha.

    A file that fails to parse never takes the gate down: the newest stored version stays
    active and file_error says why, so the caller can surface it (audit, API response).
    """
    try:
        text = open(RULES_PATH, encoding="utf-8").read()
    except OSError as exc:
        return _last_good(conn, f"rules file unreadable: {type(exc).__name__}")
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    row = conn.execute("SELECT version FROM gate_rulesets WHERE sha256=?", (sha,)).fetchone()
    with _cache_lock:
        hit = _cache.get(sha)
    if hit is not None and row is not None and row["version"] == hit[0]:
        _mark_in_force(conn, hit[0])
        return hit[0], hit[1], None
    try:
        rs = parse(text)
    except RuleError as exc:
        return _last_good(conn, f"rules file invalid, kept last valid version: {str(exc)[:300]}")
    if row is None:
        prev = conn.execute("SELECT MAX(version) AS v FROM gate_rulesets").fetchone()["v"]
        version = (prev or 0) + 1
        conn.execute("INSERT INTO gate_rulesets (version, yaml, sha256, parent_version, source, created_at)"
                     " VALUES (?,?,?,?,?,?)", (version, text, sha, prev, RULES_PATH, time.time()))
    else:
        version = row["version"]
    _mark_in_force(conn, version)
    with _cache_lock:
        _cache[sha] = (version, rs)
    return version, rs, None


def _last_good(conn, why: str) -> Tuple[int, Ruleset, Optional[str]]:
    row = conn.execute("SELECT version, yaml FROM gate_rulesets"
                       " ORDER BY activated_at IS NULL, activated_at DESC, version DESC LIMIT 1").fetchone()
    if row is None:
        raise RuleError(why + " (and no earlier version is stored)")
    return row["version"], parse(row["yaml"]), why


# ------------------------------------------------------------------ replay (dry-run)

def replay_rows(conn, since: float) -> List[Any]:
    """Stored contexts and decisions to replay. Read under the DB lock; evaluation happens outside it."""
    return conn.execute(
        "SELECT p.proposal_id, p.context, p.completed_stage, p.state, d.action, d.rule_id FROM gate_proposals p"
        " LEFT JOIN gate_decisions d ON d.proposal_id = p.proposal_id WHERE p.received_at >= ?", (since,)).fetchall()


def replay(rows: List[Any], candidate_text: str) -> Dict[str, Any]:
    """Re-decide stored proposals with a candidate ruleset. Pure: no DB, no LLM calls."""
    rs = parse(candidate_text)
    flips: List[Dict[str, Any]] = []
    totals: Dict[str, int] = {}
    for r in rows:
        ctx = json.loads(r["context"])
        d, _ = evaluate(rs, ctx, r["completed_stage"])
        undecided = ("merged", "-") if r["state"] == "merged" else ("undecided", "-")
        new = (d.action, d.rule_id) if d else undecided
        totals[new[0]] = totals.get(new[0], 0) + 1
        old = (r["action"], r["rule_id"]) if r["action"] else undecided
        if new != old:
            flips.append({"proposal_id": r["proposal_id"], "from": list(old), "to": list(new)})
    return {"evaluated": sum(totals.values()), "by_action": totals, "flips": flips[:200], "flip_count": len(flips),
            "caveats": ["history-dependent tags (reproposal_of_rejected, merged_into_open) are replayed as "
                        "recorded under the old rules, so loosening a stage-1 reject understates its flips"]}
