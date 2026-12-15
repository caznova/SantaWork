"""Real embedded LightRAG 1.5.7 exact-grant store: provisioning + query.

Why embedded, per-grant stores
------------------------------
LightRAG 1.5.7 exposes no ``allowed_ids`` restriction on query, and its
``LIGHTRAG-WORKSPACE`` header is a namespace, not an ACL. The only way to make the
*searchable candidate universe* equal the authorized grant is to materialize a
disposable store that contains **only** the authorized skill bodies, and to key that
store by the exact (ids + fresh content hashes) isolation key. A different grant, a
different project, a narrower named scope, or a changed corpus source produces a
different key and therefore a different store — never a shared store with
fetch-then-filter.

Verified LightRAG API facts (observed on the installed 1.5.7 source, not assumed)
--------------------------------------------------------------------------------
* ``LightRAG.ainsert(texts, file_paths=..., ids=...)`` ingests documents.
* ``LightRAG.aquery_data(query, param=QueryParam(mode="naive", top_k=n))`` returns
  ``{"status","message","data":{"entities","relationships","chunks","references"},...}``.
* **``reference_id`` is a per-response ORDINAL string ("1", "2", ...), NOT a document
  id and NOT a skill id.** Any adapter that treats ``reference_id`` as a skill id is
  wrong. The stable join key is ``file_path``, which LightRAG reduces to the
  *basename* of the ingested path. This module therefore ingests each skill under a
  unique flat basename and maps back through a trusted ingestion manifest built at
  provisioning time — retrieval output is never trusted to name a skill directly.

Embedding / LLM providers are injected. Staging uses explicitly synthetic
deterministic providers (see :mod:`skill_resolver.synthetic_providers`); that proves
integration mechanics only, never semantic retrieval quality.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

from .lightrag_backend import ExactGrantMaterialization, MaterializationMismatch
from .policy import Authorization
from .retrieval import RetrievalError


class ProvisioningError(RetrievalError):
    """A disposable exact-grant store could not be materialized."""


def _ingest_basename(skill_id: str) -> str:
    """Unique flat basename for a skill. LightRAG keeps only the basename of file_path."""
    if not isinstance(skill_id, str) or not skill_id or "/" in skill_id or skill_id in {".", ".."}:
        raise ProvisioningError(f"Unsafe skill id for ingestion: {skill_id!r}")
    return f"{skill_id}.SKILL.md"


@dataclass(frozen=True)
class GrantStore:
    """A materialized, disposable LightRAG store for exactly one grant."""

    isolation_key: str
    working_dir: Path
    #: trusted ingestion manifest: ingested basename -> skill id. The ONLY sanctioned
    #: way to turn a LightRAG ``file_path`` back into a skill id.
    manifest: Mapping[str, str]
    allowed_ids: tuple
    corpus_hashes: tuple


class EmbeddedLightRAGProvisioner:
    """Materializes and caches per-grant embedded LightRAG stores under a staging root.

    Local-only: writes under *root* (a temp dir in staging) and nowhere else. No
    network, no shared instance, no global config.
    """

    def __init__(self, root, embedding_func, llm_model_func, *, embedding_dim: int):
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)
        self._embedding_func = embedding_func
        self._llm_model_func = llm_model_func
        self._embedding_dim = int(embedding_dim)
        # LightRAG's shared storage namespaces are PROCESS-GLOBAL and keyed by workspace.
        # Two provisioners (e.g. two tests) using the same isolation key would otherwise
        # collide on stale in-process state, so each provisioner gets its own nonce.
        self._nonce = uuid.uuid4().hex[:8]
        # Deliberately UNBOUNDED store map and on-disk dirs (review item 5, round-2
        # decision): eviction would rmtree a store another request may still be
        # querying, and a second provisioner over the same root cannot tell its dead
        # generations from a live instance's. Correctness needs leases/refcounting —
        # deferred until that protocol exists; until then growth is bounded in
        # practice by how often grants change, and a rebuild is always possible.
        self._stores: dict = {}
        self.provisioned_keys: list = []

    # -- helpers ---------------------------------------------------------------
    @staticmethod
    def materialization(auth: Authorization, index: Mapping) -> ExactGrantMaterialization:
        return ExactGrantMaterialization.from_authorization(auth, index)

    def has(self, isolation_key: str) -> bool:
        return isolation_key in self._stores

    def get(self, isolation_key: str) -> Optional[GrantStore]:
        return self._stores.get(isolation_key)

    # -- provisioning ----------------------------------------------------------
    def provision(self, auth: Authorization, index: Mapping, bodies: Mapping) -> GrantStore:
        """Create (or reuse) the disposable store for this exact grant materialization.

        *bodies* maps skill_id -> canonical text already verified by the loader. Every
        authorized id must be present and must hash to the index value; a mismatch is a
        corpus-source invalidation and fails closed.
        """
        mat = self.materialization(auth, index)

        manifest: dict = {}
        texts, paths, ids = [], [], []
        for skill_id, digest in mat.hashes:
            body = bodies.get(skill_id)
            if not isinstance(body, str) or not body:
                raise ProvisioningError(f"No canonical body available for {skill_id!r}")
            actual = hashlib.sha256(body.encode("utf-8")).hexdigest()
            if actual != digest:
                raise MaterializationMismatch(
                    f"Corpus source for {skill_id!r} does not match the trusted index hash"
                )
            base = _ingest_basename(skill_id)
            manifest[base] = skill_id
            texts.append(body)
            paths.append(base)
            ids.append(skill_id)

        existing = self._stores.get(mat.isolation_key)
        if existing is not None:
            # Reuse only after the supplied bodies were re-validated against the trusted
            # index hashes above, so a mutated corpus can never ride a cache hit.
            return existing

        working_dir = self._root / mat.isolation_key[:32]
        if working_dir.exists():
            shutil.rmtree(working_dir)
        working_dir.mkdir(parents=True)
        (working_dir / "ingestion-manifest.json").write_text(
            json.dumps({"isolation_key": mat.isolation_key, "manifest": manifest,
                        "hashes": [list(h) for h in mat.hashes]}, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        self._run_ingest(working_dir, texts, paths, ids)
        # Audit MF-3: `ainsert` can complete WITHOUT an exception while one document
        # never reached `status == "processed"` (Ollama hiccup, dim error, timeout
        # inside LightRAG's pipeline). The sibling shortlist path refuses exactly this
        # via _verified_counts; here the half-built store used to be cached and served
        # with partial recall forever, indistinguishable from a healthy store because
        # its manifest claims the full set. Verify BEFORE caching — on failure the dir
        # stays unregistered and the rmtree-on-reprovision above cleans it on retry.
        self._verify_ingest(working_dir, ids)

        store = GrantStore(
            isolation_key=mat.isolation_key,
            working_dir=working_dir,
            manifest=dict(manifest),
            allowed_ids=mat.allowed_ids,
            corpus_hashes=mat.hashes,
        )
        self._stores[mat.isolation_key] = store
        self.provisioned_keys.append(mat.isolation_key)
        return store

    def _workspace_for(self, working_dir: Path) -> str:
        """The ONE workspace derivation, shared by _make_rag and _verify_ingest."""
        return f"{self._nonce}-{Path(working_dir).name}"

    def _doc_status_path(self, working_dir: Path) -> Path:
        """Where LightRAG 1.5.7 persists doc status for this working dir.

        Verified against the pinned dependency (lightrag-hku 1.5.7,
        lightrag/kg/json_doc_status_impl.py.__post_init__): a non-empty workspace
        nests the store INSIDE working_dir — ``<working_dir>/<workspace>/`` — and
        the file is ``kv_store_<namespace>.json`` (namespace ``doc_status``).
        """
        return Path(working_dir) / self._workspace_for(working_dir) / "kv_store_doc_status.json"

    def _verify_ingest(self, working_dir: Path, ids) -> None:
        """Require every ingested id to be ``status == "processed"`` in LightRAG's
        doc-status store; raise ProvisioningError otherwise (audit MF-3)."""
        status_path = self._doc_status_path(working_dir)
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ProvisioningError(
                "Embedded LightRAG ingestion could not be verified: doc status unreadable"
            ) from exc
        if not isinstance(status, dict):
            raise ProvisioningError(
                "Embedded LightRAG ingestion could not be verified: malformed doc status")
        unprocessed = sorted(
            str(i) for i in ids
            if not (isinstance(status.get(str(i)), dict)
                    and status[str(i)].get("status") == "processed"))
        if unprocessed:
            shown = ", ".join(unprocessed[:5]) + ("…" if len(unprocessed) > 5 else "")
            raise ProvisioningError(
                f"Embedded LightRAG ingestion incomplete: {len(unprocessed)} document(s)"
                f" not processed ({shown}); refusing to serve a partially embedded store"
            )

    # -- real LightRAG plumbing -------------------------------------------------
    def _make_rag(self, working_dir: Path):
        from lightrag import LightRAG
        from lightrag.utils import EmbeddingFunc

        return LightRAG(
            working_dir=str(working_dir),
            # Distinct workspace per store: LightRAG's shared storage namespaces are
            # PROCESS-GLOBAL, so two stores sharing the default workspace would collide
            # in one process (observed: the second store's documents were treated as
            # already processed and its queries returned no chunks).
            workspace=self._workspace_for(working_dir),
            embedding_func=EmbeddingFunc(embedding_dim=self._embedding_dim,
                                         func=self._embedding_func),
            llm_model_func=self._llm_model_func,
            vector_storage="NanoVectorDBStorage",
        )

    def _run_ingest(self, working_dir: Path, texts, paths, ids) -> None:
        async def _go():
            from lightrag.kg.shared_storage import initialize_pipeline_status

            rag = self._make_rag(working_dir)
            await rag.initialize_storages()
            await initialize_pipeline_status(workspace=rag.workspace)
            try:
                await rag.ainsert(texts, file_paths=paths, ids=ids)
            finally:
                await rag.finalize_storages()

        try:
            asyncio.run(_go())
        except MaterializationMismatch:
            raise
        except Exception as exc:  # real ingestion failure
            raise ProvisioningError(
                f"Embedded LightRAG ingestion failed: {type(exc).__name__}"
            ) from exc

    def raw_query_data(self, store: GrantStore, query: str, top_k: int) -> dict:
        """Run a REAL ``aquery_data`` against the materialized store; return raw JSON."""
        async def _go():
            from lightrag import QueryParam
            from lightrag.kg.shared_storage import initialize_pipeline_status

            rag = self._make_rag(store.working_dir)
            await rag.initialize_storages()
            await initialize_pipeline_status(workspace=rag.workspace)
            try:
                return await rag.aquery_data(
                    query,
                    param=QueryParam(mode="naive", top_k=max(1, int(top_k)),
                                     enable_rerank=False),
                )
            finally:
                await rag.finalize_storages()

        try:
            return asyncio.run(_go())
        except Exception as exc:
            raise RetrievalError(
                f"Embedded LightRAG query failed: {type(exc).__name__}"
            ) from exc


class EmbeddedLightRAGExactGrantBackend:
    """Backend contract object consumed by :class:`IsolatedCorpusRetriever`.

    ``query`` accepts the exact ``allowed_ids`` set and refuses unless the caller's grant
    is byte-identical to the provisioned materialization. Returned ``file_path`` values
    are translated to skill ids ONLY through the trusted ingestion manifest; an
    unmappable or out-of-grant path is a violation, not a filtered result.
    """

    trusted_exact_candidate_enforcement = True

    def __init__(self, provisioner: EmbeddedLightRAGProvisioner,
                 corpus_stores: Mapping):
        self._provisioner = provisioner
        #: corpus_id -> GrantStore (corpus_id is the grant isolation key)
        self._stores = dict(corpus_stores or {})
        self.calls: list = []

    def register(self, corpus_id: str, store: GrantStore) -> None:
        self._stores[corpus_id] = store

    def query(self, corpus_id, query, top_k, *, allowed_ids):
        store = self._stores.get(corpus_id)
        if store is None:
            raise MaterializationMismatch(
                "No materialized exact-grant LightRAG store for this corpus id"
            )
        if tuple(sorted(allowed_ids)) != tuple(store.allowed_ids):
            raise MaterializationMismatch(
                "Caller grant does not match the materialized store"
            )
        if not isinstance(query, str) or not query.strip():
            raise RetrievalError("Query must be non-empty text")

        self.calls.append((corpus_id, tuple(sorted(allowed_ids))))
        data = self._provisioner.raw_query_data(store, query, top_k)
        if not isinstance(data, dict):
            raise RetrievalError("LightRAG aquery_data returned a non-object response")
        if data.get("status") != "success":
            # LightRAG reports an empty retrieval as an explicit no_results failure
            # envelope; that is a legitimate empty result, not a protocol error.
            meta = data.get("metadata")
            if isinstance(meta, dict) and meta.get("failure_reason") == "no_results":
                return []
            raise RetrievalError("LightRAG aquery_data returned a failure envelope")
        payload = data.get("data")
        if not isinstance(payload, dict):
            raise RetrievalError("LightRAG aquery_data response has no data object")

        ordered: list = []
        # Chunks preserve retrieval order; references are the citation table. Both are
        # joined by file_path — never by reference_id, which is only an ordinal.
        for item in list(payload.get("chunks") or []) + list(payload.get("references") or []):
            if not isinstance(item, dict):
                raise MaterializationMismatch("LightRAG returned a malformed retrieval item")
            file_path = item.get("file_path")
            if not isinstance(file_path, str) or not file_path:
                raise MaterializationMismatch("LightRAG retrieval item has no usable file_path")
            skill_id = store.manifest.get(Path(file_path).name)
            if skill_id is None:
                raise MaterializationMismatch(
                    "LightRAG returned a document outside the trusted ingestion manifest"
                )
            if skill_id not in store.allowed_ids:
                raise MaterializationMismatch(
                    "LightRAG returned a forbidden candidate for this grant"
                )
            if skill_id not in ordered:
                ordered.append(skill_id)
        return ordered[: max(0, int(top_k))]
