"""MF-3 regression (review item 1): a half-ingested LightRAG store must fail
closed, and the verification must read the doc status LightRAG 1.5.7 ACTUALLY writes.

`ainsert` can complete without an exception while documents never reached
`status == "processed"` (a non-raising embedder fault — wrong-dim/None/NaN vectors —
was verified against real lightrag-hku 1.5.7 to leave docs `failed` while ainsert
returned normally). The provisioner used to cache and serve such a store forever —
partial recall with no error, indistinguishable from a healthy store because its
manifest exists. The sibling path (shortlist_service._verified_counts) already
refuses exactly this.

Review item 1: LightRAG 1.5.7 (json_doc_status_impl.__post_init__) nests the store
INSIDE working_dir for a non-empty workspace — ``<working_dir>/<workspace>/
kv_store_doc_status.json`` — where workspace is what _make_rag passed. Verification
must derive that path from the SAME derivation as _make_rag, and the fixtures here
write through that shared derivation.

Round-2 decision on SF-1 (review item 5): LRU eviction and the startup sweep were
REVERTED to main's unbounded-but-correct behaviour — eviction rmtreed stores that
another request could still be querying, with no lease/refcount protocol. The
corresponding bounded-eviction tests were dropped with the feature.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))
from skill_resolver.lightrag_store import (  # noqa: E402
    EmbeddedLightRAGProvisioner,
    ProvisioningError,
)
from skill_resolver.policy import Authorization  # noqa: E402


def body(tag: str) -> str:
    return f"---\nname: {tag}\ndescription: {tag}\n---\nbody {tag}\n"


def index_for(ids) -> dict:
    return {i: {"sha256": hashlib.sha256(body(i).encode("utf-8")).hexdigest()} for i in ids}


AUTH = Authorization(project="p", role="r", scope_label=None,
                     allowed_skills=("s1", "s2"), mandatory_skills=(),
                     permitted_roots=("/tmp",))
BODIES = {"s1": body("s1"), "s2": body("s2")}


def _write_doc_status(provisioner: EmbeddedLightRAGProvisioner, workdir: Path,
                      statuses: dict) -> Path:
    """Write doc status EXACTLY where LightRAG 1.5.7 would put it: through the
    provisioner's own workspace derivation (the same one _make_rag hands to
    LightRAG). The round-1 fixture wrote to working_dir directly — the wrong
    layout the review rejected, which made real healthy ingests raise."""
    status_path = provisioner._doc_status_path(workdir)
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(
        json.dumps({sid: {"status": st} for sid, st in statuses.items()}), encoding="utf-8")
    return status_path


class PartialIngestProvisioner(EmbeddedLightRAGProvisioner):
    """LightRAG pipeline stand-in: s2's embedding faulted inside ainsert (no
    exception raised to the caller) — the audited silent-partial shape."""

    def _run_ingest(self, working_dir, texts, paths, ids):
        _write_doc_status(self, working_dir,
                          {ids[0]: "processed", ids[1]: "failed"} if len(ids) > 1
                          else {ids[0]: "failed"})


class HealthyIngestProvisioner(EmbeddedLightRAGProvisioner):
    def _run_ingest(self, working_dir, texts, paths, ids):
        _write_doc_status(self, working_dir, {sid: "processed" for sid in ids})


class ProvisionVerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_partial_ingest_is_refused_and_not_cached(self):
        p = PartialIngestProvisioner(self.root / "stage", None, None, embedding_dim=8)
        key = EmbeddedLightRAGProvisioner.materialization(AUTH, index_for(("s1", "s2"))).isolation_key
        with self.assertRaises(ProvisioningError):
            p.provision(AUTH, index_for(("s1", "s2")), BODIES)
        self.assertFalse(p.has(key))  # a half-built store must never be served

    def test_verification_reads_the_real_lightrag_layout(self):
        # the healthy status file lives at <working_dir>/<workspace>/ — NOT at the
        # root-level path the round-1 fixture (and round-1 verifier) used.
        p = HealthyIngestProvisioner(self.root / "stage", None, None, embedding_dim=8)
        store = p.provision(AUTH, index_for(("s1", "s2")), BODIES)
        nested = p._doc_status_path(store.working_dir)
        self.assertTrue(nested.is_file())
        self.assertNotEqual(nested.parent, Path(store.working_dir))
        self.assertEqual(nested.parent.name, p._workspace_for(store.working_dir))
        with self.assertRaises(ProvisioningError):
            # no doc-status file at the derivation path -> unverified, refused
            # (on main this provisioned and cached happily — no verification)
            NoStatus = type(
                "NS", (EmbeddedLightRAGProvisioner,),
                {"_run_ingest": lambda self, wd, t, pth, ids: None})
            NoStatus(self.root / "stage3", None, None, embedding_dim=8).provision(
                AUTH, index_for(("s1", "s2")), BODIES)

    def test_workspace_derivation_is_shared_with_make_rag(self):
        # the exact property review item 1 demands: one derivation for both
        p = HealthyIngestProvisioner(self.root / "stage", None, None, embedding_dim=8)
        wd = self.root / "stage" / ("a" * 32)
        self.assertEqual(p._doc_status_path(wd),
                         wd / p._workspace_for(wd) / "kv_store_doc_status.json")
        src = Path(__file__).resolve().parents[1] / "app" / "skill_resolver" / "lightrag_store.py"
        text = src.read_text(encoding="utf-8")
        self.assertIn("workspace=self._workspace_for(working_dir)", text)
        self.assertIn("status_path = self._doc_status_path(working_dir)", text)


# ---------------------------------------------------------------------------
# Real-dependency integration (review item 1): run the repo's REAL provision()
# against REAL lightrag-hku 1.5.7 in a subprocess interpreter that has it
# installed. The project venv cannot install it (Requires-Python >=3.10), so the
# test shells out to a dedicated interpreter; set SANTA_LIGHTRAG_PYTHON or keep
# the default ~/.santaclaude/venvs/lightrag-1.5.7. Healthy ingest succeeds and
# every doc is `processed` at the REAL layout; a non-raising embedder fault
# leaves docs unprocessed and provision() must refuse and not cache.
# ---------------------------------------------------------------------------

_LIGHTRAG_PYTHON = os.environ.get(
    "SANTA_LIGHTRAG_PYTHON",
    str(Path.home() / ".santaclaude" / "venvs" / "lightrag-1.5.7" / "bin/python"))

_WORKER = r'''
import asyncio, hashlib, json, sys
from pathlib import Path
app = sys.argv[1]; mode = sys.argv[2]
sys.path.insert(0, app)
import numpy as np
from skill_resolver.lightrag_store import EmbeddedLightRAGProvisioner, ProvisioningError
from skill_resolver.policy import Authorization

DIM = 8
def body(tag): return "---\nname: %s\ndescription: %s\n---\nbody %s\n" % (tag, tag, tag)
AUTH = Authorization(project="p", role="r", scope_label=None,
                     allowed_skills=("s1", "s2"), mandatory_skills=(),
                     permitted_roots=("/tmp",))

async def embed(texts, **_kw):
    if mode == "partial":
        # non-raising wrong-dim fault returned RAW (no array coercion): verified
        # against real lightrag-hku 1.5.7 to leave docs `failed` while ainsert
        # completes WITHOUT an exception — the audited silent-partial shape.
        return [[0.5] * 3 if "poison" in t else [1.0] * DIM for t in texts]
    return np.asarray([[1.0] * DIM for _ in texts], dtype=np.float32)

def real_status_path(working_dir, workspace):
    # LightRAG 1.5.7's own rule (kg/json_doc_status_impl.__post_init__): a
    # non-empty workspace nests the store inside working_dir. Derived here
    # INDEPENDENTLY of the repo API so the worker reports the same truth on
    # main and on the fix branch.
    return Path(working_dir) / workspace / "kv_store_doc_status.json"

bodies = {"s1": body("s1"), "s2": body("s2 poison" if mode == "partial" else "s2")}
idx = {i: {"sha256": hashlib.sha256(bodies[i].encode()).hexdigest()} for i in bodies}
tmp = Path(sys.argv[3])
p = EmbeddedLightRAGProvisioner(tmp, embed,
                                lambda *a, **k: asyncio.sleep(0, result="<|COMPLETE|>"),
                                embedding_dim=DIM)
try:
    store = p.provision(AUTH, idx, bodies)
except ProvisioningError as exc:
    key = EmbeddedLightRAGProvisioner.materialization(AUTH, idx).isolation_key
    print(json.dumps({"rejected": True, "not_cached": not p.has(key),
                      "message": str(exc)[:160]}))
    sys.exit(0)
sp = real_status_path(store.working_dir, "%s-%s" % (p._nonce, store.working_dir.name))
st = json.loads(sp.read_text())
print(json.dumps({"rejected": False, "statuses": {k: v.get("status") for k, v in st.items()},
                  "layout": str(sp.relative_to(store.working_dir)),
                  "cached": p.has(store.isolation_key)}))
'''


class RealLightRAGLayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def _run_mode(self, mode: str) -> dict:
        proc = subprocess.run(
            [_LIGHTRAG_PYTHON, "-I", "-c", _WORKER, str(APP), mode, self.tmp.name],
            capture_output=True, text=True, timeout=600)
        lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
        self.assertTrue(lines, f"worker produced no result: stderr={proc.stderr[-800:]}")
        return json.loads(lines[-1])

    @unittest.skipIf(not Path(_LIGHTRAG_PYTHON).exists(),
                     f"lightrag-hku==1.5.7 interpreter not available at {_LIGHTRAG_PYTHON}"
                     " (set SANTA_LIGHTRAG_PYTHON)")
    def test_real_lightrag_healthy_ingest_succeeds_at_real_layout(self):
        out = self._run_mode("healthy")
        self.assertFalse(out["rejected"], out.get("message"))
        self.assertEqual(out["cached"], True)
        self.assertEqual(out["statuses"], {"s1": "processed", "s2": "processed"})
        # the REAL file landed at the workspace-nested path (review item 1)
        self.assertTrue(str(out["layout"]).endswith("/kv_store_doc_status.json"),
                        f"unexpected layout: {out['layout']}")
        self.assertNotIn(out["layout"].split("/")[0],
                         ("kv_store_doc_status.json",))

    @unittest.skipIf(not Path(_LIGHTRAG_PYTHON).exists(),
                     f"lightrag-hku==1.5.7 interpreter not available at {_LIGHTRAG_PYTHON}"
                     " (set SANTA_LIGHTRAG_PYTHON)")
    def test_real_lightrag_partial_ingest_is_refused_and_not_cached(self):
        # non-raising embedder fault through REAL ainsert: docs end `failed` while
        # ainsert completes — exactly the silent partial audit MF-3 describes.
        # (On main this FAILS: provision() had no verification and cached+served
        # the store.) The worker runs the repo's REAL provision() from the tree
        # this test file lives in.
        out = self._run_mode("partial")
        self.assertTrue(out["rejected"], "a half-embedded store was served")
        self.assertTrue(out["not_cached"])
        self.assertIn("not processed", out["message"])


if __name__ == "__main__":
    unittest.main()
