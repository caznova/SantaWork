#!/usr/bin/env python3
"""Family routing regression for app.embedder (e5 vs embeddinggemma-2).

Runs the REAL embed_texts against a fake model + fake tokenizer injected at
the _load_model seam, so the prompt building, MRL truncation, normalisation
and dims guard in app/embedder.py are exercised for real. No MLX, no HF, no
network: the fake tokenizer records the texts it sees and the fake model
returns deterministic arrays. mlx.core is stubbed as an asarray passthrough
only for the gemma path (the embedder hands mlx arrays straight to the model,
which the fake ignores).

Run:  .venv/bin/python -m pytest tests/test_embedder_family.py -q
"""

from __future__ import annotations

import importlib
import os
import sys
import types

import pytest

pytest.importorskip("numpy")
import numpy as np  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.embedder as embedder  # noqa: E402

E5_MODEL = "mlx-community/multilingual-e5-large-mlx"
GEMMA_MODEL = "mlx-community/embeddinggemma-2-bf16"

_ENV_VARS = ("WM_EMBED_MODEL", "WM_EMBED_FAMILY", "WM_EMBED_DIMS",
             "WM_EMBED_MAX_TOKENS", "WM_EMBED_DEVICE")


@pytest.fixture(autouse=True)
def _fresh_module():
    """Reload embedder with WM_EMBED_* cleared before/after every test.

    Env save/restore is done here directly (not via monkeypatch) because the
    teardown reload must see the cleaned environment regardless of fixture
    teardown order -- a module-level ValueError (bad WM_EMBED_FAMILY) must not
    leak into the next test.
    """
    saved = {var: os.environ.get(var) for var in _ENV_VARS}

    def _reload_clean():
        for var in _ENV_VARS:
            os.environ.pop(var, None)
        importlib.reload(embedder)

    _reload_clean()
    yield
    try:
        _reload_clean()
    finally:
        for var, value in saved.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value


@pytest.fixture
def fake_mlx(monkeypatch):
    """Stand-in for mlx.core: array() is an asarray passthrough."""
    core = types.ModuleType("mlx.core")
    core.array = np.asarray
    mlx = types.ModuleType("mlx")
    mlx.core = core
    monkeypatch.setitem(sys.modules, "mlx", mlx)
    monkeypatch.setitem(sys.modules, "mlx.core", core)
    return core


class FakeTokenizer:
    """Stands in for the HF tokenizer; records every call it sees."""

    def __init__(self):
        self.calls = []  # (method, texts, kwargs)

    def _encoded(self, texts):
        ones = np.ones((len(texts), 4), dtype="int64")
        return {"input_ids": ones, "attention_mask": ones}

    def batch_encode_plus(self, texts, **kwargs):
        self.calls.append(("batch_encode_plus", list(texts), kwargs))
        return self._encoded(texts)

    def __call__(self, texts, **kwargs):
        self.calls.append(("__call__", list(texts), kwargs))
        return self._encoded(texts)

    @property
    def last(self):
        return self.calls[-1]


class FakeModel:
    """Returns deterministic (n, width) embeddings with distinct rows/dims."""

    def __init__(self, width=768):
        self.width = width
        self.calls = []      # (args, kwargs) per __call__
        self.last_embeds = None

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if args:
            n = int(np.asarray(args[0]).shape[0])
        else:
            n = int(np.asarray(kwargs["input_ids"]).shape[0])
        vecs = np.arange(1.0, self.width + 1.0, dtype=np.float32)
        vecs = np.tile(vecs, (n, 1))
        vecs += np.arange(n, dtype=np.float32)[:, None] * 0.5
        self.last_embeds = vecs
        return types.SimpleNamespace(text_embeds=vecs)


def install_fakes(monkeypatch, model, tok):
    """Route _ensure_loaded through the loader seam to the fakes."""
    monkeypatch.setattr(embedder, "_load_model", lambda model_id, family: (model, tok))
    monkeypatch.setattr(embedder, "_model", None)
    monkeypatch.setattr(embedder, "_tokenizer", None)


# ------------------------------------------------------- family selection

def test_family_inferred_from_model_id(monkeypatch):
    monkeypatch.setenv("WM_EMBED_MODEL", GEMMA_MODEL)
    importlib.reload(embedder)
    assert embedder.FAMILY == "embeddinggemma2"
    assert embedder.MAX_TOKENS == 2048

    monkeypatch.setenv("WM_EMBED_MODEL", E5_MODEL)
    importlib.reload(embedder)
    assert embedder.FAMILY == "e5"
    assert embedder.MAX_TOKENS == 512


def test_family_default_model_is_e5(monkeypatch):
    monkeypatch.delenv("WM_EMBED_MODEL", raising=False)
    importlib.reload(embedder)
    assert embedder.FAMILY == "e5"
    assert embedder.MODEL_ID == E5_MODEL
    assert embedder.EMBED_DIMS == 1024


def test_family_env_wins_over_model_id(monkeypatch):
    monkeypatch.setenv("WM_EMBED_MODEL", E5_MODEL)
    monkeypatch.setenv("WM_EMBED_FAMILY", "embeddinggemma2")
    importlib.reload(embedder)
    assert embedder.FAMILY == "embeddinggemma2"


def test_unknown_family_fails_loud(monkeypatch):
    monkeypatch.setenv("WM_EMBED_FAMILY", "bge-m3")
    with pytest.raises(ValueError, match="WM_EMBED_FAMILY"):
        importlib.reload(embedder)


def test_max_tokens_env_override(monkeypatch):
    monkeypatch.setenv("WM_EMBED_MODEL", GEMMA_MODEL)
    monkeypatch.setenv("WM_EMBED_MAX_TOKENS", "777")
    importlib.reload(embedder)
    assert embedder.MAX_TOKENS == 777


# ------------------------------------------------------------ e5 path

def test_e5_prefixes_and_call_contract_unchanged(monkeypatch):
    tok, model = FakeTokenizer(), FakeModel(width=1024)
    install_fakes(monkeypatch, model, tok)

    vecs = embedder.embed_texts(["hello world", "second doc"], kind="passage")

    method, texts, kwargs = tok.last
    assert method == "batch_encode_plus"
    assert texts == ["passage: hello world", "passage: second doc"]
    assert kwargs["return_tensors"] == "mlx"
    assert kwargs["max_length"] == 512
    assert kwargs["padding"] is True and kwargs["truncation"] is True

    args, model_kwargs = model.calls[0]
    assert len(args) == 1  # input_ids positional, as the real e5 call does
    assert "attention_mask" in model_kwargs

    assert vecs.shape == (2, embedder.EMBED_DIMS)
    assert vecs.dtype == np.float32
    np.testing.assert_allclose(np.linalg.norm(vecs, axis=1), 1.0, rtol=1e-6)

    embedder.embed_texts(["lookup"], kind="query")
    assert tok.last[1] == ["query: lookup"]


def test_e5_dims_mismatch_raises(monkeypatch):
    tok, model = FakeTokenizer(), FakeModel(width=768)  # e5 is 1024-wide
    install_fakes(monkeypatch, model, tok)
    with pytest.raises(RuntimeError, match="embedding dim 768 != configured 1024"):
        embedder.embed_texts(["x"], kind="query")


def test_zero_norm_guard(monkeypatch):
    class ZeroFirstRowModel(FakeModel):
        def __call__(self, *args, **kwargs):
            out = super().__call__(*args, **kwargs)
            out.text_embeds = out.text_embeds.copy()
            out.text_embeds[0] = 0.0
            return out

    tok, model = FakeTokenizer(), ZeroFirstRowModel(width=1024)
    install_fakes(monkeypatch, model, tok)
    vecs = embedder.embed_texts(["a", "b"], kind="query")
    assert np.isfinite(vecs).all()
    assert (vecs[0] == 0.0).all()
    assert abs(np.linalg.norm(vecs[1]) - 1.0) < 1e-6


def test_empty_input_short_circuits(monkeypatch):
    def _boom(model_id, family):
        raise AssertionError("loader must not run for empty input")

    monkeypatch.setattr(embedder, "_load_model", _boom)
    monkeypatch.setattr(embedder, "_model", None)
    out = embedder.embed_texts([], kind="query")
    assert out.shape == (0, embedder.EMBED_DIMS)
    assert out.dtype == np.float32


# ------------------------------------------------------ embeddinggemma-2

def test_gemma_prompts_applied_per_kind(fake_mlx, monkeypatch):
    monkeypatch.setenv("WM_EMBED_MODEL", GEMMA_MODEL)
    monkeypatch.setenv("WM_EMBED_DIMS", "768")
    importlib.reload(embedder)
    tok, model = FakeTokenizer(), FakeModel(width=768)
    install_fakes(monkeypatch, model, tok)

    embedder.embed_texts(["hello world"], kind="query")
    method, texts, kwargs = tok.last
    assert method == "__call__"
    assert texts == ["task: search result | query: hello world"]
    assert kwargs["return_tensors"] == "np"
    assert kwargs["max_length"] == 2048
    assert kwargs["padding"] is True and kwargs["truncation"] is True
    args, model_kwargs = model.calls[-1]
    assert not args and "input_ids" in model_kwargs

    embedder.embed_texts(["doc body"], kind="passage")
    assert tok.last[1] == ["title: none | text: doc body"]


@pytest.mark.parametrize("dims", [512, 256, 128])
def test_gemma_mrl_truncation_renormalised(fake_mlx, monkeypatch, dims):
    monkeypatch.setenv("WM_EMBED_MODEL", GEMMA_MODEL)
    monkeypatch.setenv("WM_EMBED_DIMS", str(dims))
    importlib.reload(embedder)
    tok, model = FakeTokenizer(), FakeModel(width=768)
    install_fakes(monkeypatch, model, tok)

    vecs = embedder.embed_texts(["a", "b"], kind="query")

    assert vecs.shape == (2, dims)
    assert vecs.dtype == np.float32
    np.testing.assert_allclose(np.linalg.norm(vecs, axis=1), 1.0, rtol=1e-6)
    expected = model.last_embeds[:, :dims]
    expected = expected / np.linalg.norm(expected, axis=1, keepdims=True)
    np.testing.assert_allclose(vecs, expected, rtol=1e-6, atol=1e-7)


def test_gemma_dims_mismatch_raises(fake_mlx, monkeypatch):
    monkeypatch.setenv("WM_EMBED_MODEL", GEMMA_MODEL)
    monkeypatch.setenv("WM_EMBED_DIMS", "300")  # native 768, not an MRL width
    importlib.reload(embedder)
    tok, model = FakeTokenizer(), FakeModel(width=768)
    install_fakes(monkeypatch, model, tok)
    with pytest.raises(RuntimeError, match="embedding dim 768 != configured 300"):
        embedder.embed_texts(["x"], kind="query")


def test_gemma_native_width_needs_no_truncation(fake_mlx, monkeypatch):
    monkeypatch.setenv("WM_EMBED_MODEL", GEMMA_MODEL)
    monkeypatch.setenv("WM_EMBED_DIMS", "768")
    importlib.reload(embedder)
    tok, model = FakeTokenizer(), FakeModel(width=768)
    install_fakes(monkeypatch, model, tok)

    vecs = embedder.embed_texts(["x"], kind="query")

    assert vecs.shape == (1, 768)
    assert abs(np.linalg.norm(vecs[0]) - 1.0) < 1e-6
    expected = model.last_embeds / np.linalg.norm(model.last_embeds, axis=1,
                                                  keepdims=True)
    np.testing.assert_allclose(vecs, expected, rtol=1e-6, atol=1e-7)


# ---------------------------------------------------------- device selection

def test_device_cpu_sets_default_device_and_cache_limit(monkeypatch):
    calls = []
    core = types.ModuleType("mlx.core")
    core.array = np.asarray
    core.cpu = object()
    core.gpu = object()
    core.set_default_device = lambda dev: calls.append(("device", dev))
    core.set_cache_limit = lambda n: calls.append(("cache", n))
    mlx = types.ModuleType("mlx")
    mlx.core = core
    monkeypatch.setitem(sys.modules, "mlx", mlx)
    monkeypatch.setitem(sys.modules, "mlx.core", core)

    monkeypatch.setenv("WM_EMBED_MODEL", GEMMA_MODEL)
    monkeypatch.setenv("WM_EMBED_DIMS", "768")
    monkeypatch.setenv("WM_EMBED_DEVICE", "cpu")
    importlib.reload(embedder)
    assert embedder.DEVICE == "cpu"

    tok, model = FakeTokenizer(), FakeModel(width=768)
    install_fakes(monkeypatch, model, tok)
    vecs = embedder.embed_texts(["hello cpu"], kind="query")
    assert vecs.shape == (1, 768)
    assert calls == [("device", core.cpu), ("cache", embedder.MLX_CACHE_LIMIT_MB * 1024 * 1024)]


def test_device_gpu_sets_default_device_and_cache_limit(monkeypatch):
    calls = []
    core = types.ModuleType("mlx.core")
    core.array = np.asarray
    core.cpu = object()
    core.gpu = object()
    core.set_default_device = lambda dev: calls.append(("device", dev))
    core.set_cache_limit = lambda n: calls.append(("cache", n))
    mlx = types.ModuleType("mlx")
    mlx.core = core
    monkeypatch.setitem(sys.modules, "mlx", mlx)
    monkeypatch.setitem(sys.modules, "mlx.core", core)

    monkeypatch.setenv("WM_EMBED_MODEL", GEMMA_MODEL)
    monkeypatch.setenv("WM_EMBED_DIMS", "768")
    monkeypatch.setenv("WM_EMBED_DEVICE", "GPU")
    importlib.reload(embedder)
    assert embedder.DEVICE == "gpu"

    tok, model = FakeTokenizer(), FakeModel(width=768)
    install_fakes(monkeypatch, model, tok)
    embedder.embed_texts(["hello gpu"], kind="query")
    assert calls == [("device", core.gpu), ("cache", embedder.MLX_CACHE_LIMIT_MB * 1024 * 1024)]


def test_unknown_device_fails_loud(monkeypatch):
    monkeypatch.setenv("WM_EMBED_DEVICE", "tpu")
    with pytest.raises(ValueError, match="WM_EMBED_DEVICE"):
        importlib.reload(embedder)
