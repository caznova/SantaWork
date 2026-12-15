"""DEPRECATED HTTP adapter for a separately configured LightRAG exact-grant store.

SUPERSEDED by :mod:`skill_resolver.lightrag_store`, which runs real embedded LightRAG
1.5.7 ingestion and ``aquery_data``. Keep this module only for a possible future HTTP
deployment of the same exact-grant strategy.

Correction from real-API inspection: this adapter treats a response ``reference_id`` as
a skill id. The real LightRAG 1.5.7 ``/query/data`` contract does NOT do that —
``reference_id`` is a per-response ORDINAL ("1", "2", ...). A future HTTP deployment
must map through ``file_path`` plus a trusted ingestion manifest, exactly as
``EmbeddedLightRAGExactGrantBackend`` does. Do not deploy this adapter unmodified.

The stock LightRAG 1.5.7 HTTP query API has no ``allowed_ids`` parameter. This adapter
therefore does not use a shared store: it maps each canonical materialization (exact
authorized IDs + fresh hashes) to a distinct pre-provisioned local instance.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .policy import Authorization
from .retrieval import PrefilterUnsupported, RetrievalError


class MaterializationMismatch(PrefilterUnsupported):
    """The exact grant/hash materialization is stale, absent, or contradicted."""


@dataclass(frozen=True)
class ExactGrantMaterialization:
    allowed_ids: tuple[str, ...]
    hashes: tuple[tuple[str, str], ...]
    isolation_key: str

    @classmethod
    def from_authorization(cls, auth: Authorization, index: Mapping) -> "ExactGrantMaterialization":
        allowed = tuple(sorted(auth.allowed_skills))
        hashes = []
        for sid in allowed:
            entry = index.get(sid) if isinstance(index, Mapping) else None
            digest = entry.get("sha256") if isinstance(entry, Mapping) else None
            if not isinstance(digest, str) or len(digest) != 64:
                raise MaterializationMismatch(f"No fresh hash for authorized skill {sid!r}")
            hashes.append((sid, digest.lower()))
        canonical = json.dumps({"ids": allowed, "hashes": hashes}, separators=(",", ":"), sort_keys=True)
        return cls(allowed, tuple(hashes), hashlib.sha256(canonical.encode()).hexdigest())


class HTTPAdapterDisabled(PrefilterUnsupported):
    """The deprecated HTTP adapter refuses to run: its reference_id mapping is wrong.

    The real LightRAG 1.5.7 ``/query/data`` contract returns ``reference_id`` as a
    per-response ORDINAL, not a skill id. Correctly joining over HTTP requires
    ``file_path`` + a trusted ingestion manifest plus a manifest-aware HTTP server;
    until such an adapter exists, this class is configured-route DISABLED and every
    query fails closed with this explicit reason. It must never be presented as a
    working selectable route. Use ``skill_resolver.lightrag_store`` (embedded real
    LightRAG), which implements the manifest mapping and is covered by real tests.
    """


class LightRAGHttpExactGrantBackend:
    """DISABLED (fail-closed). Kept only as the future HTTP seam.

    Every :meth:`query` call raises :class:`HTTPAdapterDisabled` BEFORE any network
    I/O. ``_query_insecure`` retains the old (WRONG, reference_id-based) logic for
    audit/reference only and is never called by :meth:`query`.
    """

    trusted_exact_candidate_enforcement = True
    disabled_reason = (
        "deprecated HTTP adapter is fail-closed: reference_id is a per-response "
        "ordinal in the real LightRAG 1.5.7 contract, not a skill id; a future HTTP "
        "deployment must map via file_path + trusted ingestion manifest as "
        "lightrag_store.EmbeddedLightRAGExactGrantBackend does"
    )

    def __init__(self, instance_urls: Mapping[str, str], materializations: Mapping[str, ExactGrantMaterialization], *, timeout_seconds: float = 5.0):
        self._urls = dict(instance_urls or {})
        self._materializations = dict(materializations or {})
        self._timeout = timeout_seconds
        self.calls = []

    def query(self, corpus_id, query, top_k, *, allowed_ids):
        # FAIL CLOSED, before any request: this adapter cannot correctly map the
        # real LightRAG /query/data response and must not be selectable as if working.
        raise HTTPAdapterDisabled(self.disabled_reason)

    def _query_insecure(self, corpus_id, query, top_k, *, allowed_ids):
        """OLD, KNOWN-WRONG reference_id mapping. NEVER CALLED by :meth:`query`."""
        materialization = self._materializations.get(corpus_id)
        if materialization is None or corpus_id not in self._urls:
            raise MaterializationMismatch("No separately configured exact-grant LightRAG instance")
        if tuple(sorted(allowed_ids)) != materialization.allowed_ids:
            raise MaterializationMismatch("Caller grant does not match the materialized store")
        if not isinstance(query, str):
            raise RetrievalError("Query must be text")
        payload = {"query": query, "mode": "naive", "only_need_context": True,
                   "include_chunk_content": False, "top_k": max(1, min(len(allowed_ids), int(top_k)))}
        raw = json.dumps(payload).encode("utf-8")
        request = Request(self._urls[corpus_id].rstrip("/") + "/query/data", data=raw,
                          headers={"Content-Type": "application/json", "Accept": "application/json"}, method="POST")
        self.calls.append((corpus_id, tuple(allowed_ids)))
        try:
            with urlopen(request, timeout=self._timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            exc.status_code = exc.code
            raise exc
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            raise RetrievalError("Local isolated LightRAG query unavailable") from exc
        try:
            refs = data["data"].get("references", [])
        except (AttributeError, KeyError, TypeError) as exc:
            raise RetrievalError("LightRAG query/data response has no usable references") from exc
        ids = []
        for ref in refs:
            sid = ref.get("reference_id") if isinstance(ref, dict) else None
            if not isinstance(sid, str):
                raise MaterializationMismatch("LightRAG materialization returned malformed reference")
            if sid not in materialization.allowed_ids:
                raise MaterializationMismatch("LightRAG materialization returned a forbidden candidate")
            if sid not in ids:
                ids.append(sid)
        return ids[:max(0, int(top_k))]
