"""Production shortlist service: full-canonical-body vector retrieval with
metadata-only pre-LLM output (default k=10) and MD-catalog fallback.

Architecture (per production correction): task text -> loopback embedding -> LightRAG
naive retrieval over full canonical SKILL.md documents -> ranked skill ids -> canonical
``- id: description`` rows only.  The vector corpus deliberately includes the full body
so task terms absent from frontmatter can rank; chunks, raw bodies and generated snippets
never cross the shortlist output boundary.  The worker later calls canonical skill_view.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.request
import uuid
from pathlib import Path
from typing import List, Mapping, Optional, Sequence, Tuple

from .production_sync import ScanResult, _atomic_write

#: fixed reason codes (audit-safe; never backend text)
REASON_CODES = frozenset({
    "shortlist_ok",
    "embedding_unavailable",
    "store_unavailable",
    "store_stale",
    "store_corrupt",
    "shortlist_empty",
    "shortlist_timeout",
})


def _reason(code: str) -> str:
    return code if code in REASON_CODES else "store_unavailable"


class LoopbackEmbedding:
    """Synchronous loopback Ollama /api/embed client (no egress beyond localhost)."""

    def __init__(self, base_url: str, model: str, *, timeout: float = 120.0,
                 expected_dim: int = 1024, expected_digest: Optional[str] = None,
                 num_gpu: Optional[int] = None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.expected_dim = expected_dim
        self.expected_digest = expected_digest
        if num_gpu is not None:
            if isinstance(num_gpu, bool) or not isinstance(num_gpu, int) or num_gpu < 0:
                raise ValueError(f"num_gpu must be a non-negative integer, got {num_gpu!r}")
        self.num_gpu = num_gpu

    def _tags_digest(self) -> Optional[str]:
        """Resolve the model's manifest digest from /api/tags.

        Ollama >= 0.34 does NOT return `digest` from /api/show, so digest pinning
        based on /api/show alone can never match and turns every configured
        expected_digest into a permanent ValueError. /api/tags still carries the
        real per-model manifest digest, so identity is verified there.
        Ollama reports an untagged alias as `<name>:latest`; that documented
        equivalence is accepted, an explicitly versioned tag is never rewritten.
        """
        req = urllib.request.Request(self.base_url + "/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            tags = json.load(r)
        wanted = {self.model}
        if ":" not in self.model:
            wanted.add(self.model + ":latest")
        for m in (tags.get("models") or []):
            if m.get("name") in wanted:
                return m.get("digest")
        return None

    def ping(self) -> dict:
        """Verify model presence + digest/dim against the recorded store metadata."""
        req = urllib.request.Request(self.base_url + "/api/show", method="POST",
                                     data=json.dumps({"model": self.model}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            info = json.load(r)
        details = info.get("details") or {}
        dim = details.get("embedding_length")
        if dim is None:
            # 0.34 moved the embedding width into model_info as "<family>.embedding_length".
            for key, value in (info.get("model_info") or {}).items():
                if key.endswith(".embedding_length"):
                    dim = value
                    break
        digest = info.get("digest") or self._tags_digest()
        if dim is not None and self.expected_dim is not None and int(dim) != int(self.expected_dim):
            raise ValueError("embedding dim mismatch")
        if self.expected_digest:
            # Fail closed: an unresolvable digest is NOT treated as agreement.
            if not digest:
                raise ValueError("embedding digest unavailable")
            if digest != self.expected_digest:
                raise ValueError("embedding digest mismatch")
        return {"digest": digest, "dim": dim}

    #: Ollama rejects oversized /api/embed batches with HTTP 400 (observed
    #: failing at 512 inputs, succeeding at 256 on qwen3-embedding:0.6b). The
    #: full-body ranker legitimately submits ~750 chunks for a real canonical
    #: corpus, so requests are split here. Splitting is internal only: the
    #: return contract (one row per input text, in order) is unchanged.
    MAX_EMBED_BATCH = 128

    def _embed_batch(self, batch: List[str]):
        payload: dict = {"model": self.model, "input": list(batch),
                         "truncate": False}
        if self.num_gpu is not None:
            payload["options"] = {"num_gpu": self.num_gpu}
        body = json.dumps(payload).encode()
        req = urllib.request.Request(self.base_url + "/api/embed", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            out = json.load(r)
        embs = out.get("embeddings")
        if not isinstance(embs, list) or len(embs) != len(batch):
            raise ValueError("embedding response malformed")
        return embs

    def __call__(self, texts: List[str]):
        import numpy as np

        texts = list(texts)
        embs: List = []
        for start in range(0, len(texts), self.MAX_EMBED_BATCH):
            embs.extend(self._embed_batch(texts[start:start + self.MAX_EMBED_BATCH]))
        if len(embs) != len(texts):
            raise ValueError("embedding response malformed")
        arr = np.asarray(embs, dtype=np.float32)
        if self.expected_dim is not None and arr.shape != (len(texts), self.expected_dim):
            raise ValueError("embedding dim mismatch")
        return arr


def metadata_doc(entry: dict) -> str:
    """One skill = one metadata-only doc (id + ORIGINAL canonical description)."""
    return f"{entry['id']}\n{entry['description']}\n"


def full_body_doc(entry: dict) -> str:
    """Return the canonical full SKILL.md body for indexing, after hash verification.

    The manifest is the trusted source map.  Re-hashing here closes the interval between
    reconciliation and corpus construction: source drift is refused rather than indexed.
    This text is vector-store input only; :meth:`shortlist` returns canonical metadata rows.
    """
    path = Path(entry["path"])
    # Hash the RAW BYTES, matching scan_canonical_roots() and the client's
    # _sha256_file. Re-reading with read_text() applies universal-newline
    # translation, so every CRLF SKILL.md hashed differently here than in the
    # manifest and was rejected as "canonical-source-drift" even though the file
    # was untouched — which killed the whole corpus build, not just that entry.
    raw = path.read_bytes()
    body = raw.decode("utf-8")
    actual = hashlib.sha256(raw).hexdigest()
    if actual != entry.get("sha256"):
        raise RuntimeError("canonical-source-drift")
    return body


def corpus_key(entries: Sequence[dict], embedding_model: Optional[str] = None,
               embedding_digest: Optional[str] = None) -> str:
    """Stable corpus version: hash over sorted (id, sha256) pairs + embedding identity.

    The vector space is defined by the MODEL, not just the documents (audit MF-2): a
    tag re-pull of the same model name or a switch to another same-dim model makes
    old-model vectors meaningless against new-model queries, and dim checks cannot
    see it. ``embedding_model`` + ``embedding_digest`` therefore belong in the key so
    an identity change forces a rebuild. Called without identity (legacy callers,
    production_sync parity) the hash is unchanged.
    """
    h = hashlib.sha256()
    if embedding_model is not None or embedding_digest is not None:
        h.update(b"embedding\0")
        h.update((embedding_model or "").encode()); h.update(b"\0")
        h.update((embedding_digest or "").encode()); h.update(b"\0")
    for e in sorted(entries, key=lambda x: x["id"]):
        h.update(e["id"].encode()); h.update(b"\0")
        h.update(e["sha256"].encode()); h.update(b"\0")
    return h.hexdigest()


class MetadataShortlistService:
    """Owns one embedded LightRAG metadata store + MD fallback for one profile scope."""

    #: Legacy fixed workspace.  Still used to reopen stores published before the
    #: per-publication workspace fix (their corpus-meta.json has no "workspace").
    WORKSPACE = "prodmeta"

    #: Prefix for per-publication workspaces.  LightRAG's shared-storage namespaces
    #: (notably ``doc_status``) are PROCESS-GLOBAL and keyed by workspace name, so a
    #: second publish in the same process that reuses the name re-attaches to the
    #: previous ingest's in-memory doc_status.  Every document is then rejected as
    #: ``[DUPLICATE:filename]``, nothing is embedded, and the swapped-in store has no
    #: vdb_chunks -> naive retrieval returns 0 chunks -> permanent shortlist_empty.
    WORKSPACE_PREFIX = "prodmeta-"

    def __init__(self, *, store_dir, manifest_path, catalog_md_path,
                 embedding: LoopbackEmbedding, top_k: int = 10,
                 policy_filter=None, stale_after_seconds: float = 3600.0):
        self.store_dir = Path(store_dir)
        self.manifest_path = Path(manifest_path)
        self.catalog_md_path = Path(catalog_md_path)
        self.embedding = embedding
        self.top_k = int(top_k)
        self.policy_filter = policy_filter  # callable(ids)->ids (trusted narrowing)
        self.stale_after_seconds = stale_after_seconds
        self._rag = None
        # No startup sweep of crash-leftover build dirs (review item 6, round-2
        # decision): a second service instance initializing mid-build deleted the
        # first one's active build, and the glob crosses unrelated stores sharing
        # one parent; the configured store named `corpus-*` deleted itself. Safe
        # sweeping needs build ownership/leases — deferred; leftover `corpus-*`
        # temp dirs from a SIGKILLed publish are inert and bounded by publish
        # frequency (unbounded-but-correct over bounded-but-racy).

    # -- corpus ------------------------------------------------------------
    def publish_corpus(self, scan: ScanResult, prev: Optional[dict]) -> dict:
        """(Bounded initial implementation: FULL REBUILD per changed corpus version.)

        The embedded LightRAG 1.7-style store has no trusted per-doc incremental
        upsert/delete API surface we rely on, so a changed corpus (any
        add/update/delete) rebuilds the whole metadata store in a temp dir and
        atomically swaps it in. Cost: O(#skills) embeddings per change set — with
        ~200 skills x ~30-token docs this is seconds on the loopback model. The
        MD catalog is ALWAYS refreshed (by ProductionSyncService) regardless.
        """
        entries = [e for e in scan.entries]
        if self.policy_filter is not None:
            keep = set(self.policy_filter([e["id"] for e in entries]))
            entries = [e for e in entries if e["id"] in keep]
        # Ping FIRST (audit MF-2): the old code reused prev_corpus["embedding_digest"]
        # on the unchanged-corpus early return and never verified the model again, so
        # a tag re-pull of the same model name kept serving stale-model vectors. The
        # freshly verified digest is part of the corpus key, so an identity change
        # forces a rebuild even when the entries are byte-identical.
        digest = (self.embedding.ping()).get("digest")
        key = corpus_key(entries, embedding_model=self.embedding.model,
                         embedding_digest=digest)
        prev_corpus = (prev or {}).get("corpus") if isinstance(prev, dict) else None
        prev_ws = prev_corpus.get("workspace") if isinstance(prev_corpus, dict) else None
        meta = {"corpus_key": key, "entry_count": len(entries),
                "embedding_model": self.embedding.model,
                "embedding_dim": self.embedding.expected_dim,
                "embedding_digest": digest, "published_at": time.time(),
                "workspace": prev_ws or self._workspace_name()}
        # files live under store_dir/<workspace>/ in lightrag 1.5.7
        if isinstance(prev_corpus, dict) \
                and prev_corpus.get("corpus_key") == key \
                and prev_corpus.get("embedding_model") == self.embedding.model \
                and prev_corpus.get("embedding_digest") == digest \
                and self._workspace_dir().joinpath("kv_store_doc_status.json").exists():
            return meta  # unchanged corpus AND unchanged embedding identity
        # Fresh, never-before-used workspace for this rebuild (see WORKSPACE_PREFIX).
        workspace = self.WORKSPACE_PREFIX + uuid.uuid4().hex[:16]
        meta["workspace"] = workspace

        import shutil
        import tempfile
        self.store_dir.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="corpus-", dir=str(self.store_dir.parent)))
        try:
            self._ingest(tmp, entries, workspace)
            # Audit SF-5: verify the NEW store while the previous good one is still
            # published. The old order swapped first and verified after — a partial
            # embed destroyed the good store and left the broken one serving.
            counts = self._verified_counts(tmp, workspace, len(entries))
            meta["verified_doc_count"] = counts
            (tmp / "corpus-meta.json").write_text(json.dumps(meta), encoding="utf-8")
            # swap: build a fresh dir then atomic directory swap
            final = self.store_dir
            old = self.store_dir.parent / (self.store_dir.name + ".old")
            if old.exists():
                shutil.rmtree(old)
            if final.exists():
                final.rename(old)
            tmp.rename(final)
            if old.exists():
                shutil.rmtree(old)
            self._rag = None  # force reopen against the verified store
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
        return meta

    def _ingest(self, workdir: Path, entries: Sequence[dict], workspace: str) -> None:
        import asyncio

        async def aembed(texts, **_kw):
            return self.embedding(list(texts))

        async def go():
            from lightrag import LightRAG
            from lightrag.kg.shared_storage import initialize_pipeline_status
            from lightrag.utils import EmbeddingFunc

            rag = LightRAG(
                working_dir=str(workdir),
                workspace=workspace,
                embedding_func=EmbeddingFunc(embedding_dim=self.embedding.expected_dim,
                                             func=aembed),
                llm_model_func=lambda *a, **k: asyncio.sleep(0, result="<|COMPLETE|>"),
                vector_storage="NanoVectorDBStorage",
            )
            await rag.initialize_storages()
            await initialize_pipeline_status(workspace=rag.workspace)
            try:
                await rag.ainsert(
                    [full_body_doc(e) for e in entries],
                    file_paths=[f"{e['id']}.SKILL.md" for e in entries],
                    ids=[e["id"] for e in entries],
                )
            finally:
                await rag.finalize_storages()

        asyncio.run(go())

    def _corpus_meta(self) -> dict:
        """Published corpus metadata, or {} when no store has been published."""
        meta_p = self.store_dir / "corpus-meta.json"
        try:
            meta = json.loads(meta_p.read_text())
        except (OSError, ValueError):
            return {}
        return meta if isinstance(meta, dict) else {}

    def _workspace_name(self) -> str:
        """Workspace recorded by the publishing run (legacy stores: fixed name)."""
        ws = self._corpus_meta().get("workspace")
        if isinstance(ws, str) and ws:
            return ws
        return self.WORKSPACE

    def _workspace_dir(self) -> Path:
        return self.store_dir / self._workspace_name()

    def _verified_counts(self, store_root: Path, workspace: str, expected: int) -> int:
        """Count docs LightRAG marks ``processed``; refuse anything else (audit MF-3
        family: 'nothing is embedded' must fail the build, not serve silently)."""
        status = json.loads(
            (Path(store_root) / workspace / "kv_store_doc_status.json").read_text())
        n = len([1 for v in status.values()
                 if isinstance(v, dict) and v.get("status") == "processed"])
        if n != expected:
            raise RuntimeError(f"corpus verify failed: {n} != {expected} processed docs")
        return n

    # -- query ---------------------------------------------------------------
    def shortlist(self, query: str) -> dict:
        """Return {ids, rows, reason, generation, audit}. Falls back per contract."""
        try:
            ids = self._query_store(query)
        except _ShortlistFailure as exc:
            reason = _reason(exc.code)
            rows, gen = self._fallback_rows()
            return {"ids": [], "rows": rows, "reason": reason,
                    "generation": gen, "audit": {"fallback": True, "reason": reason}}
        if not ids:
            rows, gen = self._fallback_rows()
            return {"ids": [], "rows": rows, "reason": "shortlist_empty",
                    "generation": gen, "audit": {"fallback": True,
                                                 "reason": "shortlist_empty"}}
        rows = self._rows_for(ids)
        return {"ids": ids, "rows": rows, "reason": "shortlist_ok",
                "generation": self._generation_label(),
                "audit": {"fallback": False, "reason": "shortlist_ok",
                          "k": len(ids)}}

    def _generation_label(self) -> str:
        meta = self._corpus_meta()
        if meta:
            return f"corpus:{str(meta.get('corpus_key', '?'))[:12]}"
        return "corpus:unknown"

    def _query_store(self, query: str) -> List[str]:
        import asyncio
        meta_p = self.store_dir / "corpus-meta.json"
        if not meta_p.exists():
            raise _ShortlistFailure("store_unavailable")
        meta = json.loads(meta_p.read_text())
        # Audit MF-2 (review item 3): validate the ACTUAL serving identity before
        # scoring published vectors — a pinned expected_digest asserts CONFIGURATION,
        # not what is live; the same tag re-pulled to new weights (same name, same
        # dim) must not score d1-built vectors against a d2-embedded query. ping()
        # verifies the serving model against the config pin (dim + digest) and
        # fails closed; its verified digest must then match the corpus the store
        # was built with, as must the publishing model name/dim. Any mismatch — or
        # an unverifiable embedder — falls back to the MD catalog.
        try:
            ident = self.embedding.ping()
        except ValueError as exc:
            # Serving model contradicts the configured identity: the vectors this
            # store was built with are not the vectors the server would embed now.
            raise _ShortlistFailure("store_stale") from exc
        except Exception as exc:
            raise _ShortlistFailure("embedding_unavailable") from exc
        actual = (ident or {}).get("digest")
        if not actual or meta.get("embedding_digest") != actual \
                or meta.get("embedding_model") != self.embedding.model:
            raise _ShortlistFailure("store_stale")
        try:
            meta_dim = meta.get("embedding_dim")
            serving_dim = (ident or {}).get("dim")
            if meta_dim is not None and serving_dim is not None \
                    and int(meta_dim) != int(serving_dim):
                raise _ShortlistFailure("store_stale")
        except (TypeError, ValueError):
            # corrupt metadata/dim: treat the store as unverified, not a crash
            raise _ShortlistFailure("store_corrupt") from None
        workspace = self._workspace_name()
        if time.time() - float(meta.get("published_at", 0)) > self.stale_after_seconds:
            # stale only if the canonical manifest moved on
            try:
                fresh = json.loads(self.manifest_path.read_text())
                if fresh.get("corpus", {}) and fresh["corpus"].get("corpus_key") != meta.get("corpus_key"):
                    raise _ShortlistFailure("store_stale")
            except (OSError, ValueError):
                pass

        async def go():
            from lightrag import LightRAG, QueryParam
            from lightrag.kg.shared_storage import initialize_pipeline_status
            from lightrag.utils import EmbeddingFunc

            async def aembed(texts, **_kw):
                return self.embedding(list(texts))

            rag = LightRAG(
                working_dir=str(self.store_dir),
                workspace=workspace,
                embedding_func=EmbeddingFunc(embedding_dim=self.embedding.expected_dim,
                                             func=aembed),
                llm_model_func=lambda *a, **k: asyncio.sleep(0, result="<|COMPLETE|>"),
                vector_storage="NanoVectorDBStorage",
            )
            await rag.initialize_storages()
            await initialize_pipeline_status(workspace=rag.workspace)
            try:
                return await rag.aquery_data(
                    query, param=QueryParam(mode="naive", top_k=self.top_k * 8,
                                            chunk_top_k=self.top_k * 8,
                                            enable_rerank=False))
            finally:
                await rag.finalize_storages()

        try:
            data = asyncio.run(go())
        except TimeoutError:
            raise _ShortlistFailure("shortlist_timeout")
        except Exception as exc:
            name = type(exc).__name__
            code = "store_unavailable"
            if "connect" in str(exc).lower() or name in {"URLError", "ConnectionError"}:
                code = "embedding_unavailable"
            raise _ShortlistFailure(code)

        if not isinstance(data, dict) or data.get("status") != "success":
            meta_fail = (data or {}).get("metadata") if isinstance(data, dict) else None
            if isinstance(meta_fail, dict) and meta_fail.get("failure_reason") == "no_results":
                return []
            raise _ShortlistFailure("store_corrupt")
        chunks = ((data.get("data") or {}).get("chunks")) or []
        ids: List[str] = []
        for ch in chunks:
            if not isinstance(ch, dict):
                continue
            name = Path(str(ch.get("file_path", ""))).name
            sid = re.sub(r"\.SKILL\.md$", "", name)
            if sid and sid not in ids:
                ids.append(sid)
            if len(ids) >= self.top_k:
                break
        if self.policy_filter is not None:
            keep = set(self.policy_filter(ids))
            ids = [i for i in ids if i in keep]
        return ids

    # -- fallback -------------------------------------------------------------
    def _fallback_rows(self) -> Tuple[str, str]:
        """CURRENT local generated MD catalog rows, policy-filtered. No synthesis."""
        try:
            text = self.catalog_md_path.read_text(encoding="utf-8")
        except OSError:
            return ("", "catalog-missing")
        rows = [ln for ln in text.splitlines() if ln.startswith("- ")]
        if self.policy_filter is not None:
            keep = set(self.policy_filter([r[2:].split(":", 1)[0] for r in rows]))
            rows = [r for r in rows if r[2:].split(":", 1)[0] in keep]
        return ("\n".join(rows), "md-catalog")

    def _rows_for(self, ids: Sequence[str]) -> str:
        text = self.catalog_md_path.read_text(encoding="utf-8")
        by_id = {}
        for ln in text.splitlines():
            if ln.startswith("- "):
                sid = ln[2:].split(":", 1)[0]
                by_id[sid] = ln
        return "\n".join(by_id[i] for i in ids if i in by_id)


class _ShortlistFailure(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code
