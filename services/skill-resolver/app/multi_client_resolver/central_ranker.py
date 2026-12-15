"""Centralized vector ranker for full skill-md bodies."""

from __future__ import annotations

import hashlib
import math
import threading
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union


class RankerError(Exception):
    """Base exception for central ranker errors."""


class RankerUnavailable(RankerError):
    """Raised when ranking fails, embedder fails/returns invalid output, or bounds are exceeded."""


class FullBodyRanker:
    """Ranks candidates using vector embeddings over full-body markdown chunks.

    Candidates must already be authorized/hash-verified by the server.
    Only returns metadata (id, description, sha256, score) - never raw bodies.
    """

    def __init__(
        self,
        embedder: Any,
        model_identity: str,
        chunk_chars: int = 2000,
        chunk_overlap: Optional[int] = None,
        max_cache_entries: int = 2000,
        max_query_chars: int = 4000,
        max_candidates: int = 200,
        max_body_chars: int = 500_000,
        embedding_digest: Optional[str] = None,
    ) -> None:
        if not model_identity or not isinstance(model_identity, str):
            raise ValueError("model_identity must be a non-empty string")
        if chunk_chars <= 0:
            raise ValueError("chunk_chars must be positive")
        if chunk_overlap is None:
            chunk_overlap = min(200, chunk_chars // 5)
        if chunk_overlap < 0 or chunk_overlap >= chunk_chars:
            raise ValueError("chunk_overlap must be non-negative and less than chunk_chars")
        if max_cache_entries <= 0:
            raise ValueError("max_cache_entries must be positive")

        self.embedder = embedder
        self.model_identity = model_identity
        # Manifest digest of the exact embedding model (e.g. from Ollama /api/tags).
        # The model NAME alone does not identify the vector space: a tag re-pull or
        # a config switch to another same-dim model must not silently reuse chunk
        # vectors embedded by the old weights (audit MF-2).
        self.embedding_digest = embedding_digest or ""
        self.chunk_chars = chunk_chars
        self.chunk_overlap = chunk_overlap
        self.max_cache_entries = max_cache_entries
        self.max_query_chars = max_query_chars
        self.max_candidates = max_candidates
        self.max_body_chars = max_body_chars

        # LRU cache: cache_key -> list of normalized float vectors (one per chunk)
        self._cache: OrderedDict[str, List[List[float]]] = OrderedDict()
        self._cache_lock = threading.Lock()

    def _make_cache_key(self, body_bytes: bytes) -> str:
        body_sha256 = hashlib.sha256(body_bytes).hexdigest()
        key_raw = (f"{body_sha256}:{self.model_identity}:{self.embedding_digest}:"
                   f"{self.chunk_chars}:{self.chunk_overlap}")
        return hashlib.sha256(key_raw.encode("utf-8")).hexdigest()

    def clear_cache(self) -> None:
        """Drop every cached chunk vector (identity change, forget/learn maintenance)."""
        with self._cache_lock:
            self._cache.clear()

    def _chunk_text(self, text: str) -> List[str]:
        if not text:
            return [""]
        chunks: List[str] = []
        step = self.chunk_chars - self.chunk_overlap
        if step <= 0:
            step = self.chunk_chars

        idx = 0
        text_len = len(text)
        while idx < text_len:
            end = min(idx + self.chunk_chars, text_len)
            chunks.append(text[idx:end])
            if end >= text_len:
                break
            idx += step
        return chunks if chunks else [text]

    def _validate_and_normalize_vector(self, vec: Sequence[Any], expected_dim: Optional[int] = None) -> Tuple[List[float], int]:
        if not isinstance(vec, (list, tuple)):
            raise RankerUnavailable(f"Vector is not a list/tuple: {type(vec)}")
        dim = len(vec)
        if dim == 0:
            raise RankerUnavailable("Vector has zero dimension")
        if expected_dim is not None and dim != expected_dim:
            raise RankerUnavailable(f"Dimension mismatch: expected {expected_dim}, got {dim}")

        norm_sq = 0.0
        float_vec: List[float] = []
        for val in vec:
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                raise RankerUnavailable(f"Invalid non-numeric value in vector: {val!r}")
            f_val = float(val)
            if not math.isfinite(f_val):
                raise RankerUnavailable(f"Non-finite value in vector: {f_val}")
            float_vec.append(f_val)
            norm_sq += f_val * f_val

        norm = math.sqrt(norm_sq)
        if norm <= 1e-15 or not math.isfinite(norm):
            raise RankerUnavailable(f"Vector has zero or non-finite norm: {norm}")

        normalized = [val / norm for val in float_vec]
        return normalized, dim

    def _embed_texts(self, texts: List[str], expected_dim: Optional[int] = None) -> Tuple[List[List[float]], int]:
        if not texts:
            return [], (expected_dim or 0)
        try:
            # Call embedder outside global lock
            raw_vectors = self.embedder(texts)
        except Exception as exc:
            raise RankerUnavailable(f"Embedder failed or timed out: {exc}") from exc

        if hasattr(raw_vectors, "tolist"):
            raw_vectors = raw_vectors.tolist()
        elif hasattr(raw_vectors, "__array__"):
            import numpy as np
            raw_vectors = np.asarray(raw_vectors).tolist()

        if not isinstance(raw_vectors, (list, tuple)):
            raise RankerUnavailable(f"Embedder returned non-list output: {type(raw_vectors)}")
        if len(raw_vectors) != len(texts):
            raise RankerUnavailable(
                f"Embedder returned {len(raw_vectors)} vectors for {len(texts)} texts"
            )

        validated: List[List[float]] = []
        target_dim = expected_dim
        for raw_vec in raw_vectors:
            if hasattr(raw_vec, "tolist"):
                raw_vec = raw_vec.tolist()
            norm_vec, dim = self._validate_and_normalize_vector(raw_vec, target_dim)
            if target_dim is None:
                target_dim = dim
            validated.append(norm_vec)

        return validated, (target_dim or 0)

    def rank(
        self,
        query: str,
        candidates: List[Dict[str, Any]],
        top_k: int = 10,
    ) -> List[Dict[str, Any]]:
        """Rank candidates against query using full body embeddings.

        Args:
            query: user search query.
            candidates: list of dicts with keys 'id', 'description', 'sha256', 'skill_md'.
            top_k: number of top results to return (must be positive integer).

        Returns:
            list of dicts containing only 'id', 'description', 'sha256', 'score'.
        """
        if not isinstance(top_k, int) or top_k <= 0:
            raise RankerUnavailable(f"top_k must be a positive integer, got: {top_k!r}")

        if not isinstance(query, str):
            raise RankerUnavailable(f"query must be a string, got: {type(query)}")

        query_str = query.strip()
        if len(query_str) > self.max_query_chars:
            # Audit SF-2: 774/774 ranker failures in 37 days on the live service were
            # prompts past the cap, and each one silently lost embedding ranking. The
            # signal is in the prompt prefix; over-long queries are truncated, not
            # rejected. (One extra query embed; the corpus is cached.)
            query_str = query_str[: self.max_query_chars]

        if not isinstance(candidates, list):
            raise RankerUnavailable("candidates must be a list")

        if len(candidates) > self.max_candidates:
            raise RankerUnavailable(
                f"Candidates count {len(candidates)} exceeds max_candidates {self.max_candidates}"
            )

        if not candidates:
            return []

        # Validate candidate structures and bodies
        validated_candidates: List[Tuple[str, str, str, bytes, List[str], str]] = []
        for idx, cand in enumerate(candidates):
            if not isinstance(cand, dict):
                raise RankerUnavailable(f"Candidate {idx} is not a dict")
            for field in ("id", "description", "sha256", "skill_md"):
                if field not in cand:
                    raise RankerUnavailable(f"Candidate {idx} missing required field '{field}'")

            c_id = str(cand["id"])
            c_desc = str(cand["description"])
            c_sha256 = str(cand["sha256"])
            skill_md = cand["skill_md"]
            if not isinstance(skill_md, str):
                raise RankerUnavailable(f"Candidate {c_id} skill_md must be str")

            if len(skill_md) > self.max_body_chars:
                raise RankerUnavailable(
                    f"Candidate {c_id} skill_md length exceeds max_body_chars {self.max_body_chars}"
                )

            body_bytes = skill_md.encode("utf-8")
            actual_sha256 = hashlib.sha256(body_bytes).hexdigest()
            if actual_sha256.lower() != c_sha256.lower():
                raise RankerUnavailable(
                    f"Candidate {c_id} SHA256 mismatch: expected {c_sha256}, got {actual_sha256}"
                )

            cache_key = self._make_cache_key(body_bytes)
            chunks = self._chunk_text(skill_md)
            validated_candidates.append((c_id, c_desc, c_sha256, body_bytes, chunks, cache_key))

        # Check cache for candidate chunks
        chunks_to_embed: List[str] = []
        # Mapping from (cand_idx, chunk_idx) -> index in chunks_to_embed
        needed_chunk_map: List[Tuple[int, int]] = []
        candidate_chunk_vectors: List[List[Optional[List[float]]]] = []

        with self._cache_lock:
            for cand_idx, (_, _, _, _, chunks, cache_key) in enumerate(validated_candidates):
                cached_vecs = self._cache.get(cache_key)
                if cached_vecs is not None and len(cached_vecs) == len(chunks):
                    # Cache hit - refresh LRU order
                    self._cache.move_to_end(cache_key)
                    candidate_chunk_vectors.append(list(cached_vecs))
                else:
                    slot_list: List[Optional[List[float]]] = [None] * len(chunks)
                    candidate_chunk_vectors.append(slot_list)
                    for chunk_idx, chunk_text in enumerate(chunks):
                        needed_chunk_map.append((cand_idx, chunk_idx))
                        chunks_to_embed.append(chunk_text)

        # 1. Embed query (outside cache lock)
        q_vectors, query_dim = self._embed_texts([query_str])
        query_vec = q_vectors[0]

        # 2. Embed missing chunks (outside cache lock)
        if chunks_to_embed:
            new_vectors, _ = self._embed_texts(chunks_to_embed, expected_dim=query_dim)

            # Assign newly embedded vectors into candidate slots
            for (cand_idx, chunk_idx), vec in zip(needed_chunk_map, new_vectors):
                candidate_chunk_vectors[cand_idx][chunk_idx] = vec

            # Update cache safely under lock
            with self._cache_lock:
                for cand_idx, (_, _, _, _, chunks, cache_key) in enumerate(validated_candidates):
                    # Check if all chunks for this candidate are now resolved
                    chunk_vecs = candidate_chunk_vectors[cand_idx]
                    if all(v is not None for v in chunk_vecs):
                        full_vecs = [v for v in chunk_vecs if v is not None]
                        self._cache[cache_key] = full_vecs
                        self._cache.move_to_end(cache_key)
                        # Enforce LRU capacity
                        while len(self._cache) > self.max_cache_entries:
                            self._cache.popitem(last=False)

        # Compute cosine scores: vectors are normalized, so cosine similarity = dot product
        scored_candidates: List[Dict[str, Any]] = []
        for cand_idx, (c_id, c_desc, c_sha256, _, _, _) in enumerate(validated_candidates):
            chunk_vecs = candidate_chunk_vectors[cand_idx]
            max_sim = -1.0
            for v in chunk_vecs:
                if v is None:
                    raise RankerUnavailable(f"Missing vector for candidate {c_id}")
                # Dot product between normalized query_vec and normalized chunk v
                sim = sum(q * c for q, c in zip(query_vec, v))
                if sim > max_sim:
                    max_sim = sim

            scored_candidates.append({
                "id": c_id,
                "description": c_desc,
                "sha256": c_sha256,
                "score": float(max_sim),
            })

        # Sort primarily by score descending, secondary tie-break deterministic by id ascending
        scored_candidates.sort(key=lambda item: (-item["score"], str(item["id"])))

        return scored_candidates[:top_k]
