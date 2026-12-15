"""Local MLX embedding backend (python3.11 process only).

This module runs ONLY inside the embed service. It deliberately does NOT import
mem0: the gateway (python3.10) owns the mem0 integration and reaches this model
over loopback HTTP via app.embed_client. Importing mem0 here would add an
unnecessary dependency to the model process and tempt a cross-runtime import
that cannot work (MLX requires 3.11, the gateway is 3.10).

Model families (WM_EMBED_FAMILY, inferred from WM_EMBED_MODEL when unset):
  * e5             -- mlx-community/multilingual-e5-large-mlx, 1024 dims, loaded
                      via mlx_embeddings, asymmetric 'query: '/'passage: '
                      prefixes.
  * embeddinggemma2 -- mlx-community/embeddinggemma-2-bf16, 768 dims, loaded via
                      mlx-vlm, task prompts instead of prefixes, natively
                      Matryoshka (EMBED_DIMS 512/256/128 keep the leading dims).

Hard requirements enforced here:
  * Real model vectors only. No deterministic/hash/demo embeddings anywhere.
  * No network model fetch at runtime (HF offline mode), no telemetry.
  * Never cast to float16; model output is converted to float32.
"""

from __future__ import annotations

import os
import threading
from typing import List, Tuple

import numpy as np

# Outbound kill-switches must be set before transformers/HF import.
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

MODEL_ID = os.environ.get("WM_EMBED_MODEL", "mlx-community/multilingual-e5-large-mlx")
EMBED_DIMS = int(os.environ.get("WM_EMBED_DIMS", "1024"))

# E5 needs the tokens budget trimmed hard; Gemma-2 takes longer passages.
_DEFAULT_MAX_TOKENS = {"e5": 512, "embeddinggemma2": 2048}


def _infer_family(model_id: str) -> str:
    """Family from the model id; the env var wins when it is set."""
    if "embeddinggemma-2" in model_id:
        return "embeddinggemma2"
    return "e5"


_FAMILY = os.environ.get("WM_EMBED_FAMILY") or _infer_family(MODEL_ID)
if _FAMILY not in _DEFAULT_MAX_TOKENS:
    raise ValueError(f"unknown WM_EMBED_FAMILY {_FAMILY!r} (expected e5 or embeddinggemma2)")
FAMILY = _FAMILY
MAX_TOKENS = int(os.environ.get("WM_EMBED_MAX_TOKENS",
                                str(_DEFAULT_MAX_TOKENS[FAMILY])))

# E5 asymmetric prefixes: 'passage:' for stored documents, 'query:' for
# lookups. Gemma-2 takes natural-language task prompts instead. The wrong one
# silently degrades recall, exactly like the wrong E5 prefix.
_E5_PREFIX = {"query": "query: ", "passage": "passage: "}
_GEMMA_PROMPT = {
    "query": "task: search result | query: {text}",
    "passage": "title: none | text: {text}",
}

# EMBED_DIMS values the Gemma Matryoshka truncation supports natively.
_MRL_DIMS = (512, 256, 128)

# Cap MLX Metal allocator cache so freed buffers do not accumulate into multi-GB
# of wired GPU memory on long-lived embed processes. Override via
# WM_EMBED_MLX_CACHE_LIMIT_MB (0 = disable cache retention, <0 = MLX default).
MLX_CACHE_LIMIT_MB = int(os.environ.get("WM_EMBED_MLX_CACHE_LIMIT_MB", "256"))

# Execution device for MLX: "auto" (MLX default), "gpu", or "cpu".
# Setting WM_EMBED_DEVICE=cpu avoids allocating Metal GPU buffers or contending
# with Metal LLM/vision workloads on unified-memory Apple Silicon hosts.
_VALID_DEVICES = ("auto", "gpu", "cpu")
DEVICE = (os.environ.get("WM_EMBED_DEVICE") or "auto").strip().lower()
if DEVICE not in _VALID_DEVICES:
    raise ValueError(
        f"unknown WM_EMBED_DEVICE {DEVICE!r} (expected auto, gpu, or cpu)"
    )

_lock = threading.RLock()
_model = None
_tokenizer = None
_mlx_runtime_configured = False


def _configure_mlx_runtime() -> None:
    global _mlx_runtime_configured
    if _mlx_runtime_configured:
        return
    try:
        import mlx.core as mx
    except ImportError:
        if DEVICE in ("cpu", "gpu"):
            raise RuntimeError(f"WM_EMBED_DEVICE={DEVICE!r} requires mlx.core")
        return

    if DEVICE == "cpu":
        setter_dev = getattr(mx, "set_default_device", None)
        cpu_dev = getattr(mx, "cpu", None)
        if setter_dev is None or cpu_dev is None:
            raise RuntimeError("mlx.core does not expose set_default_device/cpu")
        setter_dev(cpu_dev)
    elif DEVICE == "gpu":
        setter_dev = getattr(mx, "set_default_device", None)
        gpu_dev = getattr(mx, "gpu", None)
        if setter_dev is None or gpu_dev is None:
            raise RuntimeError("mlx.core does not expose set_default_device/gpu")
        setter_dev(gpu_dev)

    # Even in mx.cpu mode on Apple Silicon, MLX uses its unified buffer
    # allocator, so still enforce the cache limit to bound retained buffers.
    if MLX_CACHE_LIMIT_MB >= 0:
        setter = getattr(mx, "set_cache_limit", None) or getattr(
            getattr(mx, "metal", None), "set_cache_limit", None
        )
        if setter is not None:
            setter(MLX_CACHE_LIMIT_MB * 1024 * 1024)
    _mlx_runtime_configured = True


def _configure_mlx_cache() -> None:
    """Backward-compatible alias for _configure_mlx_runtime()."""
    _configure_mlx_runtime()


def _load_e5(model_id: str) -> Tuple:
    from mlx_embeddings import load

    return load(model_id)


def _load_embeddinggemma2(model_id: str) -> Tuple:
    # Lazy imports: mlx-vlm drags in transformers and a large dependency tree,
    # and e5 deployments must be able to import this module without it.
    from transformers import AutoTokenizer

    from mlx_vlm.embedding_loader import load_embedding_model
    from mlx_vlm.utils import get_model_path

    path = get_model_path(model_id)
    model = load_embedding_model(path)
    tokenizer = AutoTokenizer.from_pretrained(path)
    return model, tokenizer


_LOADERS = {"e5": _load_e5, "embeddinggemma2": _load_embeddinggemma2}


def _load_model(model_id: str, family: str) -> Tuple:
    """Loader seam: return (model, tokenizer) for the family. Tests inject here."""
    return _LOADERS[family](model_id)


def _ensure_loaded():
    """Load the MLX model once. Thread-safe; MLX calls are serialised by _lock."""
    global _model, _tokenizer
    if _model is None:
        _configure_mlx_runtime()
        _model, _tokenizer = _load_model(MODEL_ID, FAMILY)
    return _model, _tokenizer


def _renormalise(vecs: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return vecs / norms


def _embed_e5(model, tok, texts: List[str], kind: str) -> np.ndarray:
    prefix = _E5_PREFIX.get(kind, _E5_PREFIX["query"])
    batch = tok.batch_encode_plus(
        [prefix + t for t in texts],
        return_tensors="mlx",
        padding=True,
        truncation=True,
        max_length=MAX_TOKENS,
    )
    out = model(batch["input_ids"], attention_mask=batch["attention_mask"])
    return np.array(out.text_embeds, dtype=np.float32)


def _embed_embeddinggemma2(model, tok, texts: List[str], kind: str) -> np.ndarray:
    import mlx.core as mx

    prompt = _GEMMA_PROMPT.get(kind, _GEMMA_PROMPT["query"])
    batch = tok(
        [prompt.format(text=t) for t in texts],
        padding=True,
        truncation=True,
        max_length=MAX_TOKENS,
        return_tensors="np",
    )
    out = model(**{k: mx.array(v) for k, v in batch.items()})
    return np.array(out.text_embeds, dtype=np.float32)


_EMBED = {"e5": _embed_e5, "embeddinggemma2": _embed_embeddinggemma2}


def embed_texts(texts: List[str], kind: str = "query") -> np.ndarray:
    """Return L2-normalised float32 vectors of shape (len(texts), EMBED_DIMS).

    E5 models require an asymmetric prefix; 'passage:' for stored documents and
    'query:' for lookups. EmbeddingGemma-2 replaces the prefix with a task
    prompt per kind. Using the wrong one silently degrades recall. Gemma is
    natively Matryoshka: when the model is wider than EMBED_DIMS and EMBED_DIMS
    is one of the supported truncation widths, the leading dims are kept and
    L2-renormalised.
    """
    if not texts:
        return np.zeros((0, EMBED_DIMS), dtype=np.float32)
    embed = _EMBED[FAMILY]
    with _lock:
        model, tok = _ensure_loaded()
        vecs = np.asarray(embed(model, tok, texts, kind), dtype=np.float32)
        if (vecs.shape[1] != EMBED_DIMS and vecs.shape[1] > EMBED_DIMS
                and EMBED_DIMS in _MRL_DIMS):
            vecs = _renormalise(vecs[:, :EMBED_DIMS])
    vecs = _renormalise(vecs)
    if vecs.shape[1] != EMBED_DIMS:
        raise RuntimeError(f"embedding dim {vecs.shape[1]} != configured {EMBED_DIMS}")
    return vecs.astype(np.float32)
