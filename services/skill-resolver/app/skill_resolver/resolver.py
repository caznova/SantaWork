"""Staged skill resolver: policy -> prefiltered retrieval -> canonical verified load -> packet.

Order is a security property, not a convenience:

1. ``policy.authorize`` runs FIRST. An unknown project/role/scope raises before any
   retrieval call (no network traffic on an unauthorized request). Authorization
   failures NEVER degrade.
2. Candidate selection passes the exact authorized ID set to the backend BEFORE
   retrieval; backends that cannot enforce it are refused and the resolver degrades
   to the deterministic allowed-only offline set.
3. Mandatory skills are added independently of top-k, and policy fork substitution is
   applied. A mandatory skill that fails to load or verify blocks the whole resolution
   (fail closed) — no packet and no launch can be prepared from a partial grant.
4. Each surviving exact ID is loaded from the trusted local index with containment +
   SHA256 verification. Retrieval never supplies a path, a hash, or instructions.
5. Retrieval outage (bounded ``Exception``) degrades to the offline fallback with a
   sanitized reason (exception type name only). ``BaseException`` — cancellation,
   ``SystemExit``, ``KeyboardInterrupt`` — is never swallowed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from .loader import CanonicalLoader, SkillRecord
from .policy import Authorization, PolicyError, ScopeDenied, TrustedPolicy
from .retrieval import RetrievalOutcome


class MandatorySkillLost(RuntimeError):
    """A mandatory skill failed canonical load/verification; resolution fails closed."""


_SECRET_LIKE = re.compile(
    r"(sk-[A-Za-z0-9_-]{6,}|api[_-]?key|token|bearer\s+\S+|password|secret)", re.IGNORECASE
)


def sanitize_reason(text: str, limit: int = 300) -> str:
    """Reduce an untrusted error string to a non-secret reason.

    Keeps the exception TYPE name plus a scrubbed, length-capped fragment; anything
    that looks like a credential is masked. Backend exception bodies never reach a
    packet or log verbatim.
    """
    cleaned = _SECRET_LIKE.sub("[redacted]", str(text))
    cleaned = "".join(ch for ch in cleaned if ch in "\n" or 32 <= ord(ch) < 127)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 3] + "..."
    return cleaned


#: The only strategy labels this codebase may ever emit. A backend-controlled string is
#: never echoed: an arbitrary value (secret text, huge blob, non-string) collapses to a
#: fixed placeholder before it can enter an audit record or a worker packet.
ALLOWED_STRATEGIES = frozenset({
    "local-allowed-only-ranking",
    "isolated-corpus-exact-ids",
    "offline-fallback-allowed-only",
})


def safe_strategy(value: Any) -> str:
    """Allowlist a strategy label; anything else becomes ``unrecognized_strategy``."""
    if isinstance(value, str) and value in ALLOWED_STRATEGIES:
        return value
    return "unrecognized_strategy"


#: The only fallback reason strings the resolver may ever emit. Backend exception
#: messages and exception *class names* are NEVER echoed anywhere (a custom class
#: name can itself carry data); each bounded retrieval failure maps to exactly
#: one fixed diagnostic code so timeouts/outages remain distinguishable.
ALLOWED_FALLBACK_REASONS = frozenset({
    "retrieval_timeout",
    "retrieval_unavailable",
    "retrieval_protocol_error",
    "prefilter_unsupported",
    "retrieval_unexpected_error",
})


def fallback_reason_code(exc: BaseException) -> str:
    """Map a bounded retrieval exception to a fixed allowlisted reason code.

    No exception text and no exception class name (attacker-controllable) is
    included — only this module's own fixed codes.
    """
    from .retrieval import PrefilterUnsupported, RetrievalError

    if isinstance(exc, PrefilterUnsupported):
        return "prefilter_unsupported"
    if isinstance(exc, TimeoutError):
        return "retrieval_timeout"
    if isinstance(exc, RetrievalError):
        return "retrieval_unavailable"
    if isinstance(exc, (ConnectionError, OSError)):
        return "retrieval_protocol_error"
    return "retrieval_unexpected_error"


def safe_fallback_reason(value: Any) -> str:
    """Allowlist a fallback reason; anything else becomes a fixed generic code."""
    if isinstance(value, str) and value in ALLOWED_FALLBACK_REASONS:
        return value
    return "retrieval_unexpected_error"


@dataclass(frozen=True)
class ResolutionResult:
    """Everything the coordinator needs to build a worker packet, plus full audit."""

    project: str
    role: str
    scope_label: Optional[str]
    skill_ids: tuple
    records: tuple
    strategy: str
    prefilter_applied: bool
    fallback_used: bool = False
    fallback_reason: str = ""
    retrieval_audit: dict = field(default_factory=dict)
    load_failures: tuple = ()
    mandatory_skills: tuple = ()

    def audit(self) -> dict:
        """Non-secret audit record. IDs/hashes only; never skill bodies, keys or raw errors."""
        return {
            "project": self.project,
            "role": self.role,
            "scope": self.scope_label,
            "resolved_skill_ids": list(self.skill_ids),
            "mandatory_skills": list(self.mandatory_skills),
            "strategy": safe_strategy(self.strategy),
            "prefilter_applied": self.prefilter_applied,
            "fallback_used": self.fallback_used,
            "fallback_reason": safe_fallback_reason(self.fallback_reason),
            "retrieval": dict(self.retrieval_audit),
            "load_failures": [
                {"skill_id": f["skill_id"], "error_type": f["error_type"],
                 "reason": sanitize_reason(f.get("reason", ""))}
                for f in self.load_failures
            ],
            "loaded": [r.audit() for r in self.records],
        }

    def worker_packet(self) -> dict:
        """Coordinator-side packet. Only authorized, verified skills; no credentials."""
        return {
            "packet_version": 1,
            "project": self.project,
            "role": self.role,
            "scope": self.scope_label,
            "skills": [
                {
                    "skill_id": r.skill_id,
                    "sha256": r.sha256,
                    "source_path": r.path,
                    "content": r.content,
                }
                for r in self.records
            ],
            "audit": self.audit(),
        }

    def launcher_skills_argument(self) -> str:
        """Exact comma-joined IDs, matching the launcher's ``--skills a,b,c`` contract."""
        return ",".join(self.skill_ids)


class SkillResolver:
    """Reusable resolver. Disabled-by-default integration lives in the plugin/adapter."""

    def __init__(
        self,
        policy: TrustedPolicy,
        loader: CanonicalLoader,
        retriever: Any,
        skill_index: Mapping,
        *,
        offline_descriptions: Optional[Mapping] = None,
    ):
        if tuple(loader.permitted_roots) != tuple(
            __import__("pathlib").Path(root).expanduser().resolve(strict=False)
            for root in policy.permitted_roots
        ):
            raise ScopeDenied(
                "Canonical loader roots must exactly match the trusted policy grant"
            )
        self._policy = policy
        self._loader = loader
        self._retriever = retriever
        self._index = dict(skill_index or {})
        self._descriptions = dict(offline_descriptions or {})

    def resolve(
        self,
        project: str,
        role: str,
        query: str,
        *,
        scope: Optional[str] = None,
        top_k: int = 5,
    ) -> ResolutionResult:
        # 1. Authorization first. Never degrades — an invalid request raises,
        #    before any retrieval call is attempted.
        auth: Authorization = self._policy.authorize(project, role, scope)

        # 2. Prefiltered candidate selection. Only bounded Exceptions degrade to the
        #    offline fallback; BaseException (cancellation, SystemExit) propagates.
        fallback_used = False
        fallback_reason = ""
        try:
            outcome: RetrievalOutcome = self._retriever.search(query, auth, top_k=top_k)
            selected = list(outcome.skill_ids)
            strategy = outcome.strategy
            prefilter = outcome.prefilter_applied
            retrieval_audit = self._sanitize_retrieval_audit(outcome.audit())
        except (ScopeDenied, PolicyError):
            raise  # authorization/policy failures deny; no fallback
        except Exception as exc:  # network, timeout, protocol, malformed — degrade safely
            fallback_used = True
            fallback_reason = fallback_reason_code(exc)  # fixed code; no backend text/class names
            selected, strategy, prefilter, retrieval_audit = self._offline_fallback(auth, top_k)

        # 3. Mandatory skills independent of top-k; fork substitution from trusted policy only.
        resolved_ids = []
        for sid in list(auth.mandatory_skills) + [s for s in selected if s not in auth.mandatory_skills]:
            if not auth.permits(sid):
                continue  # defence in depth; unauthorized ids never loaded
            final = auth.resolve_id(sid)
            if final not in resolved_ids:
                resolved_ids.append(final)

        # 4. Canonical verified loading.
        records, failures = self._loader.load_many(resolved_ids, self._index)

        # 4b. FAIL CLOSED: a mandatory skill (after fork substitution) that did not
        # load and verify blocks the packet. A launch without the mandatory grant is
        # unauthorized in a different, more dangerous way.
        mandatory_final = {auth.resolve_id(s) for s in auth.mandatory_skills}
        loaded_ids = {r.skill_id for r in records}
        missing_mandatory = sorted(mandatory_final - loaded_ids)
        if missing_mandatory:
            reasons = [f for f in failures if f["skill_id"] in missing_mandatory]
            detail = "; ".join(
                f"{f['skill_id']}: {f['error_type']} {sanitize_reason(f['reason'])}" for f in reasons
            ) or "no failure detail recorded"
            raise MandatorySkillLost(
                f"Mandatory skill(s) {missing_mandatory} failed canonical load/verification "
                f"— refusing to prepare any packet or launch ({detail})"
            )

        return ResolutionResult(
            project=auth.project,
            role=auth.role,
            scope_label=auth.scope_label,
            skill_ids=tuple(r.skill_id for r in records),
            records=records,
            strategy=strategy,
            prefilter_applied=prefilter,
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
            retrieval_audit=retrieval_audit,
            load_failures=failures,
            mandatory_skills=tuple(auth.resolve_id(s) for s in auth.mandatory_skills),
        )

    def _sanitize_retrieval_audit(self, audit: dict) -> dict:
        """Emit fixed, allowlisted audit metadata — never backend text or arbitrary IDs."""
        audit = audit if isinstance(audit, dict) else {}
        selected = audit.get("selected", [])
        selected = selected if isinstance(selected, list) else []
        selected = [sid for sid in selected if isinstance(sid, str)]
        # These values are independently constrained by the resolved records below;
        # retain only the generic structured fields needed for operations.
        return {
            "strategy": safe_strategy(audit.get("strategy")),
            "prefilter_applied": audit.get("prefilter_applied") is True,
            "selected_count": len(selected),
            "malformed_entry_types": sorted({
                type(value).__name__ for value in (audit.get("malformed_entries") or [])
            }),
        }

    def _offline_fallback(self, auth: Authorization, top_k: int):
        """Deterministic allowed-only set. No network. Mandatory skills added by the caller."""
        selected = list(auth.allowed_skills)[: max(0, int(top_k))]
        audit = {
            "strategy": "offline-fallback-allowed-only",
            "prefilter_applied": True,
            "selected": list(selected),
            "candidate_universe": list(auth.allowed_skills),
            "notes": ["retrieval unavailable; restricted to permitted skills + mandatory"],
        }
        return selected, "offline-fallback-allowed-only", True, audit
