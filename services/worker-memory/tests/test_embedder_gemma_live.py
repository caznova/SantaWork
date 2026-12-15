#!/usr/bin/env python3
"""Live embeddinggemma-2 checks against the real MLX model. Opt-in only.

Skipped unless WM_EMBED_LIVE=1 AND mlx_vlm is importable, so the ordinary
offline suite never loads weights. The model comes from the local HF cache
(HF_HUB_OFFLINE is set by app.embedder itself); nothing here touches the
live DB, Qdrant, or the network.

Run:  WM_EMBED_LIVE=1 workermem-embed-g2/bin/python -m pytest \\
          tests/test_embedder_gemma_live.py -q
"""

from __future__ import annotations

import os
import sys

import pytest

pytest.importorskip("numpy")
import numpy as np  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.embedder as embedder  # noqa: E402

if os.environ.get("WM_EMBED_LIVE") != "1":
    pytest.skip("set WM_EMBED_LIVE=1 to run the live Gemma-2 checks",
                allow_module_level=True)
pytest.importorskip("mlx_vlm")

_PASSAGE_REPO_POLICY = (
    "SantaWork repo (example/SantaWork) is operator's private project: do not "
    "open PRs; after tests pass, fast-forward/merge finished work straight "
    "into main and push (operator, 2026-10-05)."
)
_PASSAGE_UI_TASTE = ("operator prefers a refined, clean minimalist light UI "
                     "aesthetic for projects.")
_QUERY_THAI = "ไม่ pr merge push เลย"


def test_live_shape_unit_norm_finite():
    texts = ["สวัสดี", "merge the branch", "qdrant migration"]
    vecs = embedder.embed_texts(texts, kind="passage")
    assert vecs.shape == (len(texts), 768)
    assert vecs.dtype == np.float32
    assert np.isfinite(vecs).all()
    np.testing.assert_allclose(np.linalg.norm(vecs, axis=1), 1.0, rtol=1e-5)


def test_live_ranking_smoke():
    passages = [_PASSAGE_REPO_POLICY, _PASSAGE_UI_TASTE]
    passage_vecs = embedder.embed_texts(passages, kind="passage")
    query_vec = embedder.embed_texts([_QUERY_THAI], kind="query")[0]
    scores = passage_vecs @ query_vec
    # The Thai "don't open PRs, merge straight to main" query must rank the
    # repo-policy passage above the unrelated UI-taste one.
    assert scores[0] > scores[1], f"ranking broken: {scores}"
