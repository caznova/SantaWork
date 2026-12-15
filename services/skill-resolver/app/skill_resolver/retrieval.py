"""Candidate selection with authorization enforced BEFORE semantic retrieval.

Strategies:

* :class:`IsolatedCorpusRetriever` — for a backend that VERIFIABLY supports exact
  candidate-set restriction. The interface passes the exact authorized ID set
  (``allowed_ids``) to the backend and refuses (``PrefilterUnsupported``) when the
  backend's ``query`` signature cannot accept it, when no corpus is mapped, or when
  the backend does not declare isolation support. A project-only corpus route with
  post-filtering is NOT acceptable and is not attempted.
* :class:`LocalRankingRetriever` — deterministic, offline, allowed-only lexical
  ranking. Never touches the network.

Defence in depth: every returned ID is re-checked against the trusted Authorization,
and malformed entries are recorded by TYPE ONLY (never repr/content) so unrelated
backend content cannot leak into audits or packets.

Deployment reality: LightRAG 1.5.7's ``LIGHTRAG-WORKSPACE`` header is NOT an ACL and
cannot restrict candidates to an exact authorized set; a shared instance therefore
cannot satisfy this contract. See README.
"""
from __future__ import annotations

import inspect
import re
from dataclasses import dataclass
from typing import Any, Mapping

from .policy import Authorization, ScopeDenied


class RetrievalError(RuntimeError):
    """Retrieval failed (network, timeout, backend error). Callers must fall back or fail closed."""


class PrefilterUnsupported(RetrievalError):
    """The backend cannot restrict candidates to the exact authorized set. Never degrade silently."""


@dataclass(frozen=True)
class RetrievalOutcome:
    """Result of one candidate-selection pass, with sanitized audit detail."""

    skill_ids: tuple
    strategy: str
    prefilter_applied: bool
    candidate_universe: tuple = ()
    dropped_unauthorized: tuple = ()
    malformed_entries: tuple = ()
    notes: tuple = ()

    def audit(self) -> dict:
        return {
            "strategy": self.strategy,
            "prefilter_applied": self.prefilter_applied,
            "selected": list(self.skill_ids),
            "candidate_universe": list(self.candidate_universe),
            "dropped_unauthorized": list(self.dropped_unauthorized),
            "malformed_entries": list(self.malformed_entries),
            "notes": list(self.notes),
        }


def _enforce(ids, auth: Authorization):
    """Split raw backend output into (allowed, dropped, malformed).

    Malformed entries are recorded as ``<TypeName>`` ONLY — repr/content of
    untrusted backend values never enters the audit.
    """
    allowed, dropped, malformed = [], [], []
    for item in ids or []:
        if not isinstance(item, str) or not item:
            malformed.append(f"<{type(item).__name__}>")
            continue
        if auth.permits(item):
            if item not in allowed:
                allowed.append(item)
        else:
            dropped.append(item)
    return allowed, dropped, malformed


_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(text: str):
    return set(_TOKEN.findall((text or "").lower()))


def _accepts_exact_candidates(api: Any) -> bool:
    """Require an explicit adapter contract, never a generic ``**kwargs`` guess.

    This declaration is a deployment configuration contract, not empirical proof that a
    remote backend enforces it. Deployment must separately verify the adapter.
    """
    if getattr(api, "trusted_exact_candidate_enforcement", False) is not True:
        return False
    try:
        sig = inspect.signature(api.query)
    except (TypeError, ValueError):
        return False
    param = sig.parameters.get("allowed_ids")
    return param is not None and param.kind in (
        param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY
    )


class LocalRankingRetriever:
    """Offline deterministic ranking over ALLOWED skills only. No network, ever."""

    strategy = "local-allowed-only-ranking"

    def __init__(self, descriptions: Mapping):
        self._descriptions = dict(descriptions or {})

    def search(self, query: str, auth: Authorization, top_k: int = 5) -> RetrievalOutcome:
        # Prefilter FIRST: the scoring universe is constructed from the grant, not the corpus.
        universe = tuple(sorted(auth.allowed_skills))
        q = _tokens(query)
        scored = []
        for sid in universe:
            desc = self._descriptions.get(sid, "")
            overlap = len(q & (_tokens(desc) | _tokens(sid.replace("-", " "))))
            scored.append((-overlap, sid))
        scored.sort()
        ranked = [sid for score, sid in scored if -score > 0][: max(0, int(top_k))]
        return RetrievalOutcome(
            skill_ids=tuple(ranked),
            strategy=self.strategy,
            prefilter_applied=True,
            candidate_universe=universe,
            notes=("offline deterministic ranking over the exact authorized set; no network call",),
        )


class IsolatedCorpusRetriever:
    """Queries a corpus restricted to the EXACT authorized ID set, or refuses.

    The exact ``allowed_ids`` set (already narrowed by role and named scope) is passed
    to a backend only after its explicit ``trusted_exact_candidate_enforcement``
    declaration and ``allowed_ids`` signature are checked. This is an operator adapter
    contract requiring separately verified deployment; it is not evidence that a live
    backend was empirically verified here. Per-project routing never substitutes for it.

    * the backend does not declare isolation support;
    * the backend's ``query`` cannot verifiably accept ``allowed_ids`` (verified by
      signature inspection — never guessed);
    * no corpus is mapped for the project.

    A returned ID outside the authorized set proves the backend ignored the
    restriction; such IDs are dropped and recorded, and the outcome is downgraded to
    ``prefilter_applied=False`` so no caller can claim an enforced prefilter.
    """

    strategy = "isolated-corpus-exact-ids"

    def __init__(self, api: Any, corpus_map: Mapping):
        self._api = api
        self._corpus_map = dict(corpus_map or {})

    def search(self, query: str, auth: Authorization, top_k: int = 5) -> RetrievalOutcome:
        if not _accepts_exact_candidates(self._api):
            raise PrefilterUnsupported(
                "Backend query() cannot accept an exact allowed_ids candidate set; "
                "project-only routing with post-filtering is not a prefilter. "
                "Use the local allowed-only fallback."
            )
        corpus_id = self._corpus_map.get(auth.project)
        if not corpus_id:
            raise PrefilterUnsupported(
                f"No verified isolated corpus is mapped for project {auth.project!r}; failing closed."
            )
        allowed_ids = tuple(sorted(auth.allowed_skills))
        try:
            raw = self._api.query(corpus_id, query, max(0, int(top_k)), allowed_ids=allowed_ids)
        except PrefilterUnsupported:
            raise
        except RetrievalError:
            raise
        except TimeoutError as exc:
            raise RetrievalError(f"Retrieval timed out against corpus {corpus_id!r}") from exc
        except Exception as exc:  # network, protocol, decode — message never escapes
            # A backend authorization rejection is not an outage and must never trigger
            # the resolver's allowed-only fallback.
            if getattr(exc, "status_code", None) in (401, 403):
                raise ScopeDenied("Retrieval backend denied the authorized request") from exc
            raise RetrievalError(
                f"Retrieval failed against corpus {corpus_id!r}: {type(exc).__name__}"
            ) from exc

        allowed, dropped, malformed = _enforce(raw, auth)
        if dropped:
            # A capability contract contradicted by a response is a security violation,
            # not an ordinary query result that callers may continue to use.
            raise PrefilterUnsupported(
                "Backend returned an ID outside the exact authorized candidate set; "
                "refusing its result."
            )
        return RetrievalOutcome(
            skill_ids=tuple(allowed[: max(0, int(top_k))]),
            strategy=self.strategy,
            prefilter_applied=True,
            candidate_universe=allowed_ids,
            malformed_entries=tuple(malformed),
            notes=("exact-candidate adapter queried before retrieval",),
        )
