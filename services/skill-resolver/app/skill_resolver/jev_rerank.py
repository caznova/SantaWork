"""Optional Jev reranking of an ALREADY-SELECTED shortlist.

Placement in the pipeline is deliberate and is the security property:

    manifest -> embedding retrieval -> ids (top_k)  -> [jev rerank] -> canonical rows

Jev sees only skill *metadata* (id + the manifest description) for ids the
retrieval step already selected from the same-profile manifest. It cannot add a
skill, cannot drop one, cannot alter a description and cannot touch the raw-byte
hash validation in ``_canonical_rows`` — that runs afterwards, unchanged, on
whatever order comes back.

Mandatory/preloaded names are NOT passed to Jev: they are appended by
``_canonical_rows`` after this step, so reranking can never hide a preload.

Off by default. Requires JEV_RERANK_ENABLED=1 and JEV_RERANK_SKILLS=1 plus a
credential in the process environment.

The audit returned here is deliberately ID-free and content-free: the caller
logs it, and a skill id or a description fragment in an operator log is an
avoidable leak of the same metadata this module is careful to bound on egress.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping, Optional

_ROOT = Path(__file__).resolve().parents[1]

try:  # vendored shared adapter
    import sys
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from jevrank import Candidate, load_config, rerank as _rerank
    from jevrank.redact import scrub_for_egress as _scrub
    _AVAILABLE = True
except Exception:  # pragma: no cover - adapter absent = feature simply off
    _AVAILABLE = False

SURFACE = "skill_shortlist"
#: Descriptions are short metadata already; this is a hard ceiling, not a target.
MAX_DESC_CHARS = 400

#: Diagnostic seam, ``None`` in production. A callable ``(cfg) -> dict`` of extra
#: keyword arguments for :func:`jevrank.rerank` (an injected client or cache), so
#: offline tests can exercise THIS module and the real adapter without a network.
#: It cannot enable the feature: the opt-in flags and credential are checked
#: before it is ever consulted.
RERANK_HOOK = None

#: Audit keys that are safe to surface: no ids, no text, no credential.
_SAFE_AUDIT_KEYS = ("applied", "reason", "elapsed_ms", "cache_hits", "usage")


def _safe_audit(audit: Mapping) -> dict:
    """Project the adapter audit onto ID-free, content-free fields.

    ``scores`` and ``errors`` are keyed by skill id and ``order`` is the id list;
    they are replaced by counts and by the sorted set of machine-readable error
    reasons, which are fixed sentences from the client, never provider text.
    """
    out = {k: audit[k] for k in _SAFE_AUDIT_KEYS if k in audit}
    usage = out.get("usage")
    if isinstance(usage, Mapping):
        out["usage"] = {k: v for k, v in usage.items()
                        if isinstance(v, (int, float)) and not isinstance(v, bool)}
    scores = audit.get("scores")
    if isinstance(scores, Mapping):
        out["scored"] = len(scores)
    errors = audit.get("errors")
    if isinstance(errors, Mapping):
        out["error_count"] = len(errors)
        out["error_reasons"] = sorted({str(v) for v in errors.values()})
    dropped = audit.get("dropped_unauthorized")
    if isinstance(dropped, (list, tuple)):
        out["dropped_unauthorized"] = len(dropped)
    return out


def status(env: Optional[Mapping[str, str]] = None) -> dict:
    if not _AVAILABLE:
        return {"surface": SURFACE, "enabled": False, "reason": "adapter_unavailable",
                "endpoint": "", "model": "", "credential_present": False}
    return load_config(SURFACE, env if env is not None else os.environ).status().as_dict()


def maybe_rerank(ids, manifest: dict, prompt: str,
                 env: Optional[Mapping[str, str]] = None,
                 *, client=None) -> tuple:
    """Return ``(ordered_ids, audit)``.

    ``ordered_ids`` is always a permutation of ``ids``; on any failure it is
    ``ids`` unchanged with an honest reason. Never raises. ``audit`` never
    contains a skill id, a description, the prompt or anything key-adjacent.
    """
    ids = list(ids or [])
    if not _AVAILABLE:
        return ids, {"applied": False, "reason": "adapter_unavailable"}
    try:
        cfg = load_config(SURFACE, env if env is not None else os.environ)
        if not cfg.enabled:
            return ids, {"applied": False, "reason": cfg.reason}
        by_id = {e.get("id"): e for e in manifest.get("entries", [])
                 if isinstance(e, dict)}
        cands = []
        for i, sid in enumerate(ids):
            entry = by_id.get(sid)
            if not entry:
                # An id absent from the manifest is a hard error downstream in
                # _canonical_rows. Do not pre-empt it; just skip reranking.
                return ids, {"applied": False, "reason": "id_absent_from_manifest"}
            desc = entry.get("description")
            if not isinstance(desc, str) or not isinstance(sid, str):
                return ids, {"applied": False, "reason": "manifest_metadata_malformed"}
            # Redact BEFORE bounding. A raw ``desc[:N]`` slice can cut a
            # credential-shaped string in half and leave an unrecognisable
            # fragment that the shared redactor then no longer matches.
            cands.append(Candidate(cid=sid, text=_scrub(f"{sid}: {desc}", MAX_DESC_CHARS),
                                   authorized=True, base_rank=i))
        extra = {"client": client}
        if RERANK_HOOK is not None:
            # The hook may supply an injected client/cache; an explicit caller
            # argument still wins.
            for k, v in dict(RERANK_HOOK(cfg) or {}).items():
                if extra.get(k) is None:
                    extra[k] = v
        out = _rerank(cfg, prompt, cands, **extra)
        order = list(out.order)
        if sorted(order) != sorted(ids):  # belt and braces at the call site too
            return ids, {"applied": False, "reason": "permutation_violation"}
        return order, _safe_audit(out.audit())
    except Exception as exc:  # never break the shortlist path
        return ids, {"applied": False, "reason": f"adapter_error:{type(exc).__name__}"}
