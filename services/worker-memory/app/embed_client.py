"""Embedding client used by the gateway process.

The gateway runs on python3.10 (firewall-signed interpreter) and therefore
cannot import MLX. It calls the loopback MLX service instead. This module is a
drop-in replacement for embedder.embed_texts on the gateway side.

Fail-closed: any transport or model error raises. There is deliberately NO
deterministic/hash fallback -- returning fake vectors would silently corrupt
the index and produce meaningless "semantic" results.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import List

import numpy as np

EMBED_URL = os.environ.get("WM_EMBED_URL", "http://127.0.0.1:19640")
EMBED_KEY = os.environ.get("WM_EMBED_KEY", "")
EMBED_DIMS = int(os.environ.get("WM_EMBED_DIMS", "1024"))
TIMEOUT = float(os.environ.get("WM_EMBED_TIMEOUT", "30"))


class EmbeddingUnavailable(RuntimeError):
    """Raised when real vectors cannot be produced. Never substituted."""


def embed_texts(texts: List[str], kind: str = "query") -> np.ndarray:
    if not texts:
        return np.zeros((0, EMBED_DIMS), dtype=np.float32)
    payload = json.dumps({"texts": list(texts), "kind": kind}).encode()
    req = urllib.request.Request(EMBED_URL.rstrip("/") + "/embed", data=payload,
                                 method="POST")
    req.add_header("Content-Type", "application/json")
    if EMBED_KEY:
        req.add_header("X-Embed-Key", EMBED_KEY)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = json.loads(r.read())
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise EmbeddingUnavailable(f"embedding service unavailable: {type(exc).__name__}")
    vecs = np.asarray(data["vectors"], dtype=np.float32)
    if vecs.ndim != 2 or vecs.shape[1] != EMBED_DIMS:
        raise EmbeddingUnavailable(f"bad embedding shape {vecs.shape}")
    return vecs


def health() -> dict:
    with urllib.request.urlopen(EMBED_URL.rstrip("/") + "/healthz", timeout=5) as r:
        return json.loads(r.read())
