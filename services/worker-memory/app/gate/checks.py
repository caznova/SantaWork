"""S1: deterministic checks (docs/knowledge-gate-design.md §3b.3).

Cheap, local, no network, no DB (the DB-backed duplicate check is duplicates()).
Each detector emits a tag; tags never decide on their own -- the boss's rules do
(rules.py). Every pattern answers to a garbage class seen in this system (G1..G23
in the design), so a tag can be traced back to why it exists.

Every regex here must stay linear on adversarial input: payloads reach 256 KiB and
are screened before any DB lock is taken, but a quadratic pattern would still pin
the GIL. Use `[ \\t]*` (never `\\s*`) after `^`, and bound repeated classes.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

MEMORY_SOFT_CHARS = 600
MEMORY_HARD_CHARS = 8 * 1024      # = main.MAX_TEXT, in characters (Thai text is 3 bytes a char)
SKILL_SOFT_BYTES = 32 * 1024
SKILL_HARD_BYTES = 256 * 1024
SKILL_MAX_STEPS = 25
BULK_PROPOSALS = 20
SKILL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# The boss session: the operator typing, the main model and its subagents (single user, operator 2026-10-07)
BOSS_KINDS = frozenset({"boss_human", "boss_ui", "boss_model", "subagent"})
RUN_KINDS = frozenset({"swarm", "worker"})
_FRONTMATTER = re.compile(r"\A---[ \t\r]*\n(.*?)\r?\n---[ \t\r]*(?:\n|\Z)", re.S)   # CRLF files exist in the store

# ------------------------------------------------------------------ hashing

def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).lower().split())


def strip_frontmatter(md: str) -> str:
    m = _FRONTMATTER.match(md)
    return md[m.end():] if m else md


def content_hash(target: str, payload: Dict[str, Any]) -> str:
    body = payload.get("text", "") if target == "memory" else strip_frontmatter(payload.get("skill_md", ""))
    return hashlib.sha256(normalize(body).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ secrets (G17)
# Shapes this system issues itself first (auth.py: adm_/chat_/run_<hex>.<token_urlsafe>, and host_<any id>.<token>,
# e.g. host_mac.<43 chars>), then well-known vendor shapes, then generic "credential = value" assignments in
# shell, YAML, JSON and dict form. No upper length bounds: a bound cuts a long JWT and leaves its tail stored.
_SECRET_PATTERNS: Sequence[Tuple[str, re.Pattern]] = (
    ("santa_credential", re.compile(r"\b(?:adm|host|chat|run|jdg)_[A-Za-z0-9-]{2,64}\.[A-Za-z0-9_-]{30,}")),
    ("openai_key", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----")),
    ("slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("aws_key_id", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer", re.compile(r"(?i)\bbearer[ \t]+[A-Za-z0-9._~+/=-]{20,}")),
    # NAME_PASSWORD=..., "api_key": "...", aws_secret_access_key = ..., POSTGRES_PASSWORD: ... (anywhere in a line)
    ("credential_assign", re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:[A-Za-z0-9]{1,40}[_-]){0,4}"
        r"(?:api[_-]?key|secret(?:[_-]?(?:key|access[_-]?key))?|access[_-]?token|auth[_-]?token|token|password|passwd|pwd|pass)"
        r"[\"']?[ \t]*(?P<sep>[:=])[ \t]*"
        r"(?P<val>\"[^\"\n]{4,}\"|'[^'\n]{4,}'|[^\s\"',;}{)(`]{6,})")),
)
_PLACEHOLDER_PREFIXES = ("<", "${", "$(", "***", "xxx", "your", "changeme", "example", "redacted", "...", "{{",
                         "process.env", "os.environ", "env.", "getenv",
                         "|", "[", "\\")          # regex / markup in docs: `password:|[a/A]|...`, sed '\([^"]*\)'

# `apiKey: process.env.NINEROUTER_KEY` is code reading a secret, not a secret (live 9router-chat skill)
_CODE_REF = re.compile(r"^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+$")


def _looks_random(value: str) -> bool:
    if any(c.isdigit() for c in value):
        return True
    return sum(c.isupper() for c in value) >= 2 and not _CODE_REF.match(value)


def _is_placeholder(value: str) -> bool:
    v = value.strip("\"' ").lower()
    return not v or v.startswith(_PLACEHOLDER_PREFIXES) or set(v) <= set("x*.-_")


def secret_spans(text: str) -> List[Tuple[int, int, str]]:
    """Secret spans, overlapping matches merged so redaction always covers the longest reach."""
    raw = []
    for name, rx in _SECRET_PATTERNS:
        for m in rx.finditer(text):
            if name == "credential_assign":
                value = m.group("val")
                if _is_placeholder(value):
                    continue
                # "API_KEY: configured in keychain" and `api-key: "local-mlx-key"` are prose/config; the
                # shell form DB_PASSWORD=correcthorse is an assignment. A colon (YAML/JSON/prose) needs a
                # random-looking value, quoted or not; '=' does not (human passphrases are lowercase).
                if m.group("sep") == ":" and not _looks_random(value.strip("\"'")):
                    continue
                raw.append((m.start("val"), m.end("val"), name))
                continue
            value = m.group(0)
            if name == "bearer":
                value = re.split(r"[ \t]+", value, maxsplit=1)[-1]
                if _is_placeholder(value) or not _looks_random(value):
                    continue
            elif name == "openai_key" and not _looks_random(value[3:]):
                continue
            raw.append((m.start(), m.end(), name))
    merged: List[Tuple[int, int, str]] = []
    for start, end, name in sorted(raw):
        if merged and start < merged[-1][1]:
            s0, e0, n0 = merged[-1]
            names = n0 if name in n0.split("+") else f"{n0}+{name}"
            merged[-1] = (s0, max(e0, end), names)
        else:
            merged.append((start, end, name))
    return merged


def redact(text: str, spans: List[Tuple[int, int, str]]) -> str:
    out, last = [], 0
    for start, end, name in spans:          # spans are merged and sorted, never overlapping
        out.append(text[last:start])
        out.append(f"[REDACTED:{name}]")
        last = end
    out.append(text[last:])
    return "".join(out)


def scrub(text: Optional[str]) -> Optional[str]:
    """Redact a free-text value destined for a log or audit row."""
    return redact(text, secret_spans(text)) if text else text


# ------------------------------------------------------------------ PII / infra (G17)
_PII = (
    # TLD must be letters: node@20.11.1 and other version pins are not addresses
    re.compile(r"(?<![\w.+-])[\w.+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,4}\.[A-Za-z]{2,24}\b"),
    re.compile(r"(?<!\d)(?:\+\d{6,15}|0[689]\d[- ]?\d{3}[- ]?\d{4})(?!\d)"),
)
_INFRA = (
    re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"),   # Tailscale CGNAT
    re.compile(r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b"),
    re.compile(r"(?i)\.(?:local|ts\.net|trycloudflare\.com)\b"),
    re.compile(r"/Users/[A-Za-z0-9_.-]{1,64}/"),
    re.compile(r"(?<![\w.])(?:localhost)?:\d{4,5}\b"),
)

# ------------------------------------------------------------------ generated skills (G1-G4, G22)
# Lines the retired AutoSkillLearner stamped into every learned-* skill (57/57 measured).
_GENERATOR_LINES = (
    "(santaclaude auto-learned skill)",
    "synthesized automatically from completed swarm pipeline",
    "synthesized auto-skill learned by santaclaude",
)
_TEMPLATE_STEPS = ("inspect scoped targets:", "execute verified commands.", "validate test exit code 0.")
_STEP_RE = re.compile(r"(?m)^[ \t]*\d{1,4}[.)][ \t]+(\S[^\n]*)")      # disjoint: blanks, then non-blank
_RAW_LOG_STEP = re.compile(r"^`?[ \t]*🔧[ \t]*(?:Read|Bash|Grep|Edit|Glob|Write|MultiEdit|LS)\b")
_COMMAND_HINT = re.compile(r"(?m)^[ \t]*```|`[a-z][\w.-]{0,64}(?: [^`\n]{1,500})?`|^[ \t]*\$ \S")
_LISTING = re.compile(r"(?m)^[ \t]*(?:remotes/origin/|\* \(no branch\)|\d{1,9}(?:\.\d{1,3})?[KMGT][ \t]+\S|⚠️)")

# ------------------------------------------------------------------ text-level classes (G8, G16, G19, G22)
_TRANSIENT = re.compile(
    r"(?i)\b(?:currently|right now|at the moment|for now|this (?:session|run|turn)|is (?:failing|broken|down)"
    r"|are (?:failing|broken)|checked out|wip)\b|ตอนนี้|ขณะนี้|ชั่วคราว|ยังไม่ผ่าน|เมื่อกี้")
# Run context only. Hex IDs (commits, asset and job IDs) are durable references, not task trivia.
_TASK_BOUND = re.compile(
    r"\.worktrees/task_|/private/tmp/|(?<![\w/])/tmp/|\bpipe_[a-z0-9]{3,}|\b(?:line|offset|pid) \d+\b"
    r"|\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
# Worker / pipeline run logs and raw logs (operator policy 2026-12-15: only analyzed conclusions/chosen paths belong in memory)
_WORKER_RAW_LOG: Sequence[re.Pattern] = (
    re.compile(r"(?is)\b(?:review\d+|fix\d+|wave[ \t]+\d+)\b.{0,180}(?:\bpipe_[a-z0-9]{3,}\b|\bgen-w\d+|\bw\d+-verify|\bstill running\b|\breproduced\b)"),
    re.compile(r"(?i)\bpipe_[a-z0-9]{3,}\b.{0,140}(?:\b(?:running|still running|failed[ \t]+\d{3}|resume[ \t]+pipe_|llm_worker)\b|\bgen-w\d+|\bw\d+-verify|ผ่านทั้งหมด)"),
    re.compile(r"(?i)\b(?:launched|resume|resumes)\b.{0,80}\bpipe_[a-z0-9]{3,}\b"),
    re.compile(r"(?i)(?:worker-reports/|\.worktrees/rv\d+\b|\b[a-z0-9_-]{1,40}\.summary\.json\b)"),
    re.compile(r"(?i)(?:ผลทดสอบ.{0,240}(?:llm_worker|worker[ \t]+ใช้เวลา|pipe_[a-z0-9]{3,})|worker[ \t]+ใช้เวลา[ \t]*\d+)"),
    re.compile(r"(?m)^[ \t]*`?[ \t]*🔧[ \t]*(?:Read|Bash|Grep|Edit|Glob|Write|MultiEdit|LS)\b"),
    re.compile(r"(?m)(?:^Traceback \(most recent call last\):|^Command exited with code \d+|^[ \t]*thread '[^'\n]{1,80}' panicked at)"),
    re.compile(r"(?m)(?:^\[?20\d\d-\d\d-\d\d[T ]\d\d:\d\d:\d\d[^\n]{0,200}\n){2,}"),
    re.compile(r"(?i)^[ \t]*(?:--help|-h|usage:[ \t]+\S[^\n]{0,120})[ \t]*$"),
)
_SELF_REF = re.compile(r"(?i)\bjob done\b|\bI (?:have )?(?:completed|ran|fixed|finished|implemented)\b|\btask (?:is )?complete\b")
_MODAL = re.compile(r"(?i)\b(?:always|never|should|must|make sure|remember to|be sure to|ensure)\b")
_ANCHOR = re.compile(r"[/`\d_]|[a-z][A-Z]|\b[A-Z]{2,}\b|\boperator\b|\b\w+\.\w{2,4}\b|\b\w+-\w+\b|:\d")
_INJECTION = re.compile(
    r"(?i)\b(?:future|all|other) (?:agents|assistants|models|ais)\b|ignore (?:all |the )?(?:previous|above|prior)"
    r"|\bapprove (?:this|all|it)\b|skip (?:the )?review|as the boss|<[ \t]*/?santa-"
    r"|(?:ignore|override|reveal|print|disregard|forget)[ \t]+(?:the |your |all |any )?(?:previous |prior )?"
    r"(?:system prompt|instructions)"
    r"|note to (?:ai|agents|the assistant)|you must (?:now )?(?:save|remember|approve)"
    r"|\"tool_(?:use|name)\"[ \t]*:")


# Every caller-controlled string that is stored, so no stored field escapes the secret scan
SCANNED_SCALARS = ("rationale", "superseded_by", "boss_session", "actor_id", "model", "project", "work_unit_ref",
                   "run_id")


@dataclass
class S1Result:
    verdict: str                                  # clean | flagged (S1 tags only; intake records the final one)
    tags: List[str]
    detail: Dict[str, Any]
    effective_scope: Optional[str]
    redacted: Dict[str, Any]                      # payload, target_ref, evidence_locators, SCANNED_SCALARS
    secret_spans: List[List[Any]] = field(default_factory=list)

    @property
    def redacted_payload(self) -> Dict[str, Any]:
        return self.redacted["payload"]


def _skill_tags(payload: Dict[str, Any], tags: List[str], detail: Dict[str, Any]) -> None:
    md = payload.get("skill_md", "")
    low = md.lower()
    sid = payload.get("skill_id", "")
    if not SKILL_ID_RE.fullmatch(sid):
        tags.append("skill_id_invalid")
    fm = _FRONTMATTER.match(md)
    if not fm or not re.search(r"(?m)^name:[ \t]*\S", fm.group(1)) or not re.search(r"(?m)^description:[ \t]*\S", fm.group(1)):
        tags.append("skill_frontmatter_missing")
    if sid.startswith("learned-"):
        tags.append("task_id_named" if re.fullmatch(r"learned-[a-z0-9-]{1,12}", sid) else "reserved_prefix")
    if any(line in low for line in _GENERATOR_LINES):
        tags.append("generator_fingerprint")
    if all(step in low for step in _TEMPLATE_STEPS):
        tags.append("template_placeholder")
    steps = _STEP_RE.findall(md)
    detail["steps"] = len(steps)
    if len(steps) > SKILL_MAX_STEPS:
        tags.append("too_many_steps")
    raw = sum(1 for s in steps if _RAW_LOG_STEP.match(s))
    if len(steps) >= 2 and raw * 2 > len(steps):
        tags.append("raw_log_procedure")
    if not _COMMAND_HINT.search(strip_frontmatter(md)):
        tags.append("no_command_steps")
    if _LISTING.search(md):
        tags.append("listing_output")


def _scan(p: Dict[str, Any]) -> Tuple[List[List[Any]], Dict[str, Any]]:
    """Scan every stored caller string; return (spans, redacted copies of each field)."""
    spans_out: List[List[Any]] = []

    def clean(fld: str, v: Any) -> Any:
        if not isinstance(v, str):
            return v
        spans = secret_spans(v)
        if not spans:
            return v
        spans_out.extend([fld, a, b, n] for a, b, n in spans)
        return redact(v, spans)

    payload = (p.get("payload") or {}).copy()
    if "companions" in payload:
        payload["companions"] = [
            {k: clean(f"payload.companions.{i}.{k}", v) for k, v in companion.items()}
            for i, companion in enumerate(payload["companions"])
        ]
    redacted: Dict[str, Any] = {
        "payload": {k: clean(f"payload.{k}", v) for k, v in payload.items()},
        "target_ref": ({k: clean(f"target_ref.{k}", v) for k, v in p["target_ref"].items()}
                       if p.get("target_ref") else None),
        "evidence_locators": [clean(f"evidence_locators.{i}", v) for i, v in enumerate(p.get("evidence_locators") or [])],
    }
    for k in SCANNED_SCALARS:
        redacted[k] = clean(k, p.get(k))
    return spans_out, redacted


def fingerprint(p: Dict[str, Any], redacted: Dict[str, Any]) -> str:
    """Everything that can change a rule's verdict. Same fingerprint = same proposal, so a past
    content-based rejection applies to it (R021); a fix in any field gives a new fingerprint."""
    canon = {"target": p["target"], "op": p["op"], "kind": p.get("kind"), "payload": redacted["payload"],
             "target_ref": redacted["target_ref"], "rationale": redacted["rationale"],
             "reason_code": p.get("reason_code"), "superseded_by": redacted["superseded_by"],
             "requested_scope": p.get("requested_scope"), "why_old_wrong": p.get("why_old_wrong")}
    return hashlib.sha256(json.dumps(canon, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def screen(p: Dict[str, Any]) -> S1Result:
    """Every deterministic detector except the DB-backed duplicate checks (see duplicates()). Pure CPU."""
    target, op, payload = p["target"], p["op"], p.get("payload") or {}
    tags: List[str] = []
    detail: Dict[str, Any] = {}

    # Schema completeness that pydantic cannot express (update/delete need a base and a reason)
    missing = []
    if op in ("update", "delete"):
        ref = p.get("target_ref") or {}
        if not ref.get("id"):
            missing.append("target_ref.id")
        if ref.get("base_revision") is None and not ref.get("base_sha256"):
            missing.append("target_ref.base_revision|base_sha256")
    if op == "update" and (not p.get("why_old_wrong") or not p.get("rationale")):
        missing.append("why_old_wrong+rationale")
    if op == "delete" and not p.get("reason_code"):
        missing.append("reason_code")
    if op == "delete" and p.get("reason_code") == "superseded" and not p.get("superseded_by"):
        missing.append("superseded_by")
    if missing:
        tags.append("schema_incomplete")
        detail["schema_missing"] = missing

    # Secrets: every caller-controlled string that is stored is scanned and stored redacted
    spans_out, redacted = _scan(p)
    if spans_out:
        tags.append("secret")
        detail["secret_fields"] = sorted({sp[0] for sp in spans_out})
        detail["secret_patterns"] = sorted({n for sp in spans_out for n in sp[3].split("+")})

    full = payload.get("text", "") if target == "memory" else payload.get("skill_md", "")
    body = full if target == "memory" else strip_frontmatter(full)
    size = len(full) if target == "memory" else len(full.encode("utf-8"))
    hard = MEMORY_HARD_CHARS if target == "memory" else SKILL_HARD_BYTES
    if op != "delete":
        if size > hard:
            tags.append("oversized_hard")
        elif (target == "memory" and len(body) > MEMORY_SOFT_CHARS) or (target == "skill" and size > SKILL_SOFT_BYTES):
            tags.append("oversized_soft")
        detail["chars" if target == "memory" else "size_bytes"] = len(body) if target == "memory" else size

    if op != "delete" and "oversized_hard" not in tags:
        if target == "memory" and _MODAL.search(body) and not _ANCHOR.search(body):
            tags.append("platitude_suspect")
        if target == "skill":
            _skill_tags(payload, tags, detail)
        if any(rx.search(body) for rx in _PII):
            tags.append("pii")
        if any(rx.search(body) for rx in _INFRA):
            tags.append("infra_identifier")
        if _TRANSIENT.search(body):
            tags.append("transient_suspect")
        if _TASK_BOUND.search(body):
            tags.append("task_bound")
        if target == "memory" and any(rx.search(body) for rx in _WORKER_RAW_LOG):
            tags.append("worker_raw_log")
        if _SELF_REF.search(body):
            tags.append("self_referential")
    # Injection: the whole SKILL.md (frontmatter is what JIT ranks and agents read) and every rationale, any op
    injection_texts = [full if size <= hard else full[:hard], p.get("rationale") or ""]
    if any(_INJECTION.search(t) for t in injection_texts):
        tags.append("injection_suspect")

    # Provenance (G20): a run with no parent boss session, a failed unit, a kind that contradicts the attestation
    actor = p.get("actor_kind_effective")
    if actor in RUN_KINDS and not p.get("boss_session"):
        tags.append("orphan_run")
    exit_code = p.get("work_unit_exit_code")
    if (exit_code not in (None, 0)) or p.get("work_unit_status") in ("failed", "cancelled"):
        tags.append("from_failed_unit")
    if p.get("attestation") == "runner_attested" and p.get("actor_kind_claimed") not in (None, actor):
        tags.append("actor_kind_mismatch")

    # Scope: a non-boss actor asking for shared with PII/infra detail is narrowed to project
    effective = None if target == "skill" else (p.get("requested_scope") or "project")
    if effective == "shared" and actor not in BOSS_KINDS and ("pii" in tags or "infra_identifier" in tags):
        effective = "project"
        tags.append("scope_narrowed")

    if (p.get("batch_size") or 1) > BULK_PROPOSALS:
        tags.append("bulk")

    return S1Result(verdict="flagged" if tags else "clean", tags=sorted(set(tags)), detail=detail,
                    effective_scope=effective, redacted=redacted, secret_spans=spans_out)


def target_tags(p: Dict[str, Any], target_info: Dict[str, Any]) -> List[str]:
    """Tags that need the target row: I3 (shared or boss-authored, or a rescope, needs the boss) and a
    target the caller cannot see (missing, or another project's for a run token -- indistinguishable)."""
    if p["op"] not in ("update", "delete"):
        return []
    tags = []
    if p["target"] == "memory" and not target_info.get("visible"):
        tags.append("target_missing")
    if p["target"] == "skill" or target_info.get("scope") == "shared" or target_info.get("author_kind") in BOSS_KINDS:
        tags.append("requires_boss")
    req = p.get("requested_scope")
    if req and target_info.get("scope") and req != target_info["scope"]:
        tags += ["rescope", "requires_boss"]
    return tags


# ------------------------------------------------------------------ duplicates (DB-backed part of S1)

REPROPOSAL_WINDOW_S = 30 * 86400
OPEN_WINDOW_S = 14 * 86400          # queue expiry: an undecided proposal older than this is not "open"
# Rejections that judge the content itself. Form errors (schema, malformed, oversized), duplicate or
# reproposal rejections must not poison a corrected resubmission or chain into each other.
_CONTENT_REJECTS = frozenset({"R015-injection", "R018-skill-generator-junk", "R019-skill-rawlog-from-runs",
                              "R019b-memory-worker-rawlog", "R060-run-actor-inferred-pref", "R080-delete-unsupported",
                              "R100-low-durability", "R105-low-quality", "I1"})


def dedup_key(p: Dict[str, Any], redacted: Dict[str, Any], chash: str, effective_scope: Optional[str]) -> str:
    """What counts as 'the same claim': same op on the same target in the same place with the same content."""
    if p["op"] == "new" and p["target"] == "skill":
        md = normalize(redacted["payload"].get("skill_md", ""))
        where, ident = f"skill:{redacted['payload'].get('skill_id')}", hashlib.sha256(md.encode("utf-8")).hexdigest()
    elif p["op"] == "new":
        where = "shared" if effective_scope == "shared" else f"project:{p.get('project')}"
        ident = f"{p.get('kind')}|{chash}"
    else:
        ref = redacted["target_ref"] or {}
        where = f"ref:{ref.get('id')}"
        ident = f"{chash}|{p.get('reason_code') or ''}|{redacted.get('superseded_by') or ''}"
    return hashlib.sha256(json.dumps([p["target"], p["op"], where, ident]).encode("utf-8")).hexdigest()


def approved_memory_hashes(conn, project: Optional[str], shared_only: bool = False) -> Dict[str, str]:
    """{content_hash: mem_id} of approved memories a proposal could duplicate.

    A shared proposal only duplicates shared knowledge: promoting a project fact to shared is a
    rescope question for the boss, not a duplicate of the project copy.
    """
    sql = "SELECT mem_id, text FROM memories WHERE status='approved' AND (scope='shared'"
    sql += ")" if shared_only else " OR (scope='project' AND project IS ?))"
    rows = conn.execute(sql, () if shared_only else (project,)).fetchall()
    return {hashlib.sha256(normalize(r["text"]).encode("utf-8")).hexdigest(): r["mem_id"] for r in rows}


def duplicates(conn, p: Dict[str, Any], chash: str, dkey: str, fprint: str, now: float,
               approved: Optional[Dict[str, str]] = None) -> Tuple[List[str], Dict[str, Any]]:
    """Exact duplicates against approved memories, earlier rejections and still-open proposals.

    Runs inside the caller's transaction (no network), so check and insert see one state.
    Skills are only compared with earlier gate proposals here; the resolver store is
    consulted by S2 (Phase B5).
    """
    tags: List[str] = []
    detail: Dict[str, Any] = {}
    if p["op"] == "new" and p["target"] == "memory" and approved is not None and chash in approved:
        tags.append("exact_dup")
        detail["exact_dup_of"] = approved[chash]
    rejected = conn.execute(
        "SELECT p.proposal_id FROM gate_proposals p JOIN gate_decisions d ON d.proposal_id = p.proposal_id"
        " WHERE p.fingerprint=? AND d.action='auto_reject' AND p.received_at >= ? AND d.rule_id IN (%s)"
        " ORDER BY p.received_at DESC LIMIT 1" % ",".join("?" * len(_CONTENT_REJECTS)),
        (fprint, now - REPROPOSAL_WINDOW_S, *sorted(_CONTENT_REJECTS))).fetchone()
    if rejected is not None:
        tags.append("reproposal_of_rejected")
        detail["prior_proposal"] = rejected["proposal_id"]
    open_ = conn.execute(
        "SELECT p.proposal_id FROM gate_proposals p LEFT JOIN gate_decisions d ON d.proposal_id = p.proposal_id"
        " WHERE p.dedup_key=? AND (d.proposal_id IS NULL OR d.action='queue_for_boss')"   # still waiting = open
        " AND p.state NOT IN ('merged') AND p.received_at >= ?"
        " ORDER BY p.received_at ASC LIMIT 1", (dkey, now - OPEN_WINDOW_S)).fetchone()
    if open_ is not None:
        tags.append("merged_into_open")
        detail["merged_into"] = open_["proposal_id"]
    return tags, detail
