"""Built-in CPU-only neural embedding engine.

Runs a real ONNX transformer strictly on CPU: `CUDA_VISIBLE_DEVICES` is cleared and the
InferenceSession is constructed with `providers=["CPUExecutionProvider"]` only (verified after
load). Zero Ollama, zero Qdrant, zero GPU/Metal/CUDA. Default model: Xenova/multilingual-e5-small
(384-dim, Thai/English/Code), downloaded on first use via huggingface_hub into
`~/.santawork/models/multilingual-e5-small` (override with SANTAWORK_MODELS_DIR /
SANTAWORK_EMBED_MODEL).

Texts are embedded with asymmetric E5 prefixes ('query: ' / 'passage: '), attention-mask mean
pooling and L2 normalization -> np.ndarray (N, dim) float32. `embed_fn` can be injected for fast
deterministic unit tests.
"""
from __future__ import annotations

import os

os.environ["CUDA_VISIBLE_DEVICES"] = ""

import threading
from pathlib import Path

import numpy as np

DEFAULT_MODEL = "Xenova/multilingual-e5-small"
DEFAULT_DIM = 384
E5_PREFIXES = {"query": "query: ", "passage": "passage: "}


def _l2_normalize(mat: np.ndarray) -> np.ndarray:
    mat = np.asarray(mat, dtype=np.float32)
    if mat.ndim != 2:
        raise ValueError("embedding matrix must be 2-D")
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0.0] = 1.0
    return (mat / norms).astype(np.float32)


class CpuEmbedder:
    """Thread-safe lazy-loading CPU embedding engine (one ONNX session + tokenizer)."""

    def __init__(self, model_id: str | None = None, cache_dir: str | None = None,
                 embed_fn=None, onnx_path: str | None = None, tokenizer_path: str | None = None,
                 dim: int | None = None):
        self.model_id = model_id or os.environ.get("SANTAWORK_EMBED_MODEL") or DEFAULT_MODEL
        base = Path(os.environ.get("SANTAWORK_MODELS_DIR") or Path.home() / ".santawork" / "models")
        self.cache_dir = Path(cache_dir) if cache_dir else base / self.model_id.split("/")[-1]
        self._embed_fn = embed_fn
        self._onnx_path = Path(onnx_path) if onnx_path else None
        self._tokenizer_path = Path(tokenizer_path) if tokenizer_path else None
        self.dim = int(dim or DEFAULT_DIM)
        self._session = None
        self._tokenizer = None
        self._input_names: set = set()
        self._output_name = ""
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ loading

    def _download(self, *filenames: str) -> Path:
        for name in filenames:
            local = self.cache_dir / name
            if local.is_file():
                return local
            try:
                from huggingface_hub import hf_hub_download
                return Path(hf_hub_download(repo_id=self.model_id, filename=name,
                                            local_dir=str(self.cache_dir)))
            except Exception:
                continue
        raise RuntimeError(f"cannot obtain any of {filenames} for {self.model_id} "
                           f"under {self.cache_dir} (offline and not cached?)")

    def ensure_loaded(self) -> None:
        with self._lock:
            if self._embed_fn is not None or self._session is not None:
                return
            import onnxruntime
            from tokenizers import Tokenizer

            onnx_path = self._onnx_path or self._download("onnx/model_quantized.onnx",
                                                          "onnx/model.onnx")
            tok_path = self._tokenizer_path or self._download("tokenizer.json")
            sess_options = onnxruntime.SessionOptions()
            session = onnxruntime.InferenceSession(str(onnx_path), sess_options,
                                                   providers=["CPUExecutionProvider"])
            providers = session.get_providers()
            if providers != ["CPUExecutionProvider"]:
                raise RuntimeError(f"CPU-only enforcement failed, session providers={providers}")
            self._output_name = session.get_outputs()[0].name
            self._input_names = {i.name for i in session.get_inputs()}
            out_shape = session.get_outputs()[0].shape
            if out_shape and isinstance(out_shape[-1], int):
                self.dim = int(out_shape[-1])
            self._tokenizer = Tokenizer.from_file(str(tok_path))
            self._session = session

    def unload(self) -> None:
        """Release the ONNX session and tokenizer from RAM (Follower delegating to a Mesh Master)."""
        with self._lock:
            self._session = None
            self._tokenizer = None

    def status(self) -> dict:
        with self._lock:
            loaded = self._embed_fn is not None or self._session is not None
            return {"loaded": bool(loaded), "device": "cpu", "provider": "CPUExecutionProvider",
                    "model_id": self.model_id, "dim": self.dim, "cache_dir": str(self.cache_dir)}

    # ------------------------------------------------------------------ embedding

    def embed(self, texts, kind: str = "query") -> np.ndarray:
        texts = [str(t) for t in texts]
        prefix = E5_PREFIXES["passage"] if kind == "passage" else E5_PREFIXES["query"]
        if self._embed_fn is not None:
            vecs = np.asarray(self._embed_fn([prefix + t for t in texts]), dtype=np.float32)
            return _l2_normalize(vecs)
        self.ensure_loaded()
        with self._lock:
            encodings = self._tokenizer.encode_batch([prefix + t for t in texts]) \
                if texts else self._tokenizer.encode_batch(["query: "])
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        max_len = max(len(e.ids) for e in encodings) or 1
        input_ids = np.zeros((len(encodings), max_len), dtype=np.int64)
        attn = np.zeros((len(encodings), max_len), dtype=np.int64)
        for row, enc in enumerate(encodings):
            ids, mask = enc.ids, enc.attention_mask
            if not ids:
                attn[row, 0] = 1  # never divide by zero in the pooling below
                continue
            input_ids[row, :len(ids)] = ids
            attn[row, :len(mask)] = mask
        feed = {"input_ids": input_ids}
        if "attention_mask" in self._input_names:
            feed["attention_mask"] = attn
        if "token_type_ids" in self._input_names:
            feed["token_type_ids"] = np.zeros_like(input_ids)
        hidden = self._session.run([self._output_name], feed)[0].astype(np.float32)
        mask = attn.astype(np.float32)
        pooled = (hidden * mask[..., None]).sum(axis=1) / np.maximum(mask.sum(axis=1, keepdims=True), 1e-9)
        return _l2_normalize(pooled)
