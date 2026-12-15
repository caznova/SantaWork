"""EXPLICITLY SYNTHETIC, deterministic embedding/LLM providers for staging only.

These are declared test providers. They exercise real LightRAG ingestion, real vector
storage and the real ``aquery_data`` retrieval path with reproducible vectors. They
carry NO semantic quality: a hash-bucketed bag-of-words embedding says nothing about
Thai (or any) semantic retrieval quality, and the LLM stub performs no reasoning.

Never present results produced with these providers as evidence of retrieval quality.
They are also never used to fabricate a retrieval API response — LightRAG itself
produces every response body in these tests.
"""
from __future__ import annotations

import hashlib
import json
import re

import numpy as np

SYNTHETIC_PROVIDER = True
EMBEDDING_DIM = 64

_TOKEN = re.compile(r"[a-z0-9]+")


def _vector(text: str) -> np.ndarray:
    vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)
    for token in set(_TOKEN.findall(str(text).lower())):
        bucket = int(hashlib.sha256(token.encode("utf-8")).hexdigest(), 16) % EMBEDDING_DIM
        vec[bucket] += 1.0
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm else vec


async def synthetic_embed(texts, **_kwargs):
    """Deterministic hashed bag-of-words embedding. Declared synthetic test provider."""
    return np.array([_vector(t) for t in texts])


async def synthetic_llm(prompt, system_prompt=None, history_messages=None, **_kwargs):
    """Deterministic stub. Returns the keyword JSON LightRAG expects; no reasoning."""
    return json.dumps({"high_level_keywords": [], "low_level_keywords": []})
