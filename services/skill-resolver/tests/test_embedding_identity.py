"""MF-2 / SF-2 / SF-6 regression: embedding identity must gate every vector cache.

A tag re-pull of the same model name (same dim, new weights) or a config switch to
another same-dim model used to mix embedding spaces silently: published corpora kept
old-model vectors, queries were embedded with the new model, and the ranker LRU kept
serving old-model chunk vectors because its cache key carried the model NAME only.
Dim changes were already caught; same-dim drift was not. Also: queries past
max_query_chars used to hard-fail ranking (774/774 ranker failures in production were
exactly this), and the deploy config could not bound the embed timeout.

Round-2 (review items 2/3): the identity rechecker must be installed EVEN WHEN the
embedder is down at startup, embedding ranking stays gated until a successful
identity check, and the pinned-shortlist query path must validate the ACTUAL
serving identity (ping) — not the configured assertion — before scoring published
vectors, falling back to the MD catalog on mismatch/unverified.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))

from multi_client_resolver import embedding_identity  # noqa: E402
from multi_client_resolver.central_core import CentralResolverCore  # noqa: E402
from multi_client_resolver.central_ranker import FullBodyRanker  # noqa: E402
from skill_resolver.production_sync import ScanResult, generation_key  # noqa: E402
from skill_resolver.shortlist_service import (  # noqa: E402
    MetadataShortlistService,
    corpus_key,
)

RUN_SERVER = APP / "deploy" / "centralized" / "local-smoke" / "run_server.py"


def entries(*pairs) -> tuple:
    return tuple({"id": i, "sha256": s, "path": f"/tmp/{i}/SKILL.md", "description": i}
                 for i, s in pairs)


class IdentityKeyTests(unittest.TestCase):
    E = entries(("a", "1" * 64), ("b", "2" * 64))

    def test_identity_changes_corpus_key(self):
        base = corpus_key(self.E)
        self.assertNotEqual(base, corpus_key(self.E, embedding_model="qwen3-embedding:0.6b",
                                             embedding_digest="d1"))
        self.assertNotEqual(corpus_key(self.E, embedding_model="m", embedding_digest="d1"),
                            corpus_key(self.E, embedding_model="m", embedding_digest="d2"))
        self.assertNotEqual(corpus_key(self.E, embedding_model="m1", embedding_digest="d"),
                            corpus_key(self.E, embedding_model="m2", embedding_digest="d"))

    def test_identity_key_deterministic(self):
        self.assertEqual(corpus_key(self.E, embedding_model="m", embedding_digest="d"),
                         corpus_key(self.E, embedding_model="m", embedding_digest="d"))

    def test_generation_key_stays_in_sync_with_corpus_key(self):
        self.assertEqual(generation_key(self.E), corpus_key(self.E))
        self.assertEqual(generation_key(self.E, embedding_model="m", embedding_digest="d"),
                         corpus_key(self.E, embedding_model="m", embedding_digest="d"))


class _FakeEmbedding:
    """LoopbackEmbedding stand-in: ping returns a controllable digest."""

    def __init__(self, digests, model="m"):
        self.model = model
        self.expected_dim = 8
        self._digests = list(digests)

    def ping(self):
        return {"digest": self._digests.pop(0) if self._digests else "d-final", "dim": 8}


class PublishIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self.tmp.name) / "meta-store"
        self.store_dir.mkdir()
        self.scan = ScanResult(entries(("a", "1" * 64)), (), ())

    def tearDown(self):
        self.tmp.cleanup()

    def _service(self, digests):
        svc = MetadataShortlistService(
            store_dir=self.store_dir, manifest_path=self.store_dir / "manifest.json",
            catalog_md_path=self.store_dir / "catalog.md", embedding=_FakeEmbedding(digests))
        svc._ingest = lambda workdir, es, workspace: self._write_status(workdir, workspace, len(es))
        return svc

    @staticmethod
    def _write_status(workdir, workspace, n):
        d = workdir / workspace
        d.mkdir(parents=True, exist_ok=True)
        (d / "kv_store_doc_status.json").write_text(json.dumps(
            {f"id{i}": {"status": "processed"} for i in range(n)}))

    def test_digest_change_forces_rebuild_despite_unchanged_entries(self):
        svc = self._service(["d1", "d1", "d2"])
        meta1 = svc.publish_corpus(self.scan, None)
        ingests = {"n": 0}
        orig = svc._ingest

        def counting(*a, **k):
            ingests["n"] += 1
            return orig(*a, **k)
        svc._ingest = counting
        # unchanged corpus + unchanged digest: reuse, no rebuild
        meta2 = svc.publish_corpus(self.scan, {"corpus": meta1})
        self.assertEqual(meta2["corpus_key"], meta1["corpus_key"])
        self.assertEqual(ingests["n"], 0)
        # SAME entries, but the model digest drifted (tag re-pull): must rebuild
        meta3 = svc.publish_corpus(self.scan, {"corpus": meta2})
        self.assertEqual(ingests["n"], 1)
        self.assertNotEqual(meta3["corpus_key"], meta2["corpus_key"])
        self.assertEqual(meta3["embedding_digest"], "d2")


class _CountingEmbedder:
    """Records every embedded TEXT (the query is re-embedded by design; chunk
    vectors are the cache under test)."""

    def __init__(self):
        self.texts = []

    def __call__(self, texts):
        self.texts.extend(str(t) for t in texts)
        return [[1.0] + [0.0] * 7 for _ in texts]

    def chunk_embeds(self) -> int:
        return self.texts.count(BODY["skill_md"])


BODY = {"id": "s", "description": "s", "sha256": None, "skill_md": "body of the skill"}
BODY["sha256"] = __import__("hashlib").sha256(BODY["skill_md"].encode()).hexdigest()


class RankerIdentityTests(unittest.TestCase):
    def test_digest_drift_invalidates_cached_vectors(self):
        ce = _CountingEmbedder()
        r = FullBodyRanker(embedder=ce, model_identity="m", embedding_digest="d1",
                           chunk_chars=100, chunk_overlap=10)
        r.rank("q1", [dict(BODY)], top_k=1)
        self.assertEqual(ce.chunk_embeds(), 1)
        r.rank("q2", [dict(BODY)], top_k=1)
        self.assertEqual(ce.chunk_embeds(), 1)  # warm cache: body not re-embedded
        # Identity drift handled WITHOUT clearing the cache (defense in depth):
        # the digest is part of the cache key, so old-model vectors can never be
        # served against a new-model query space.
        r.embedding_digest = "d2"
        r.rank("q3", [dict(BODY)], top_k=1)
        self.assertEqual(ce.chunk_embeds(), 2)

    def test_clear_cache_forces_reembed(self):
        ce = _CountingEmbedder()
        r = FullBodyRanker(embedder=ce, model_identity="m", embedding_digest="d",
                           chunk_chars=100, chunk_overlap=10)
        r.rank("q1", [dict(BODY)], top_k=1)
        self.assertEqual(ce.chunk_embeds(), 1)
        r.clear_cache()  # the run_server identity-mismatch handler
        r.rank("q2", [dict(BODY)], top_k=1)
        self.assertEqual(ce.chunk_embeds(), 2)


class LongQueryTests(unittest.TestCase):
    def test_overlong_query_is_ranked_not_rejected(self):
        r = FullBodyRanker(embedder=_CountingEmbedder(), model_identity="m", embedding_digest="d")
        out = r.rank("x" * 5000, [dict(BODY)], top_k=1)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["id"], "s")


class VerifyIdentityTests(unittest.TestCase):
    """run_server.verify_embedding_identity: mismatch fails closed; an embedder
    down at start does NOT block startup but leaves the gate CLOSED and the
    periodic rechecker INSTALLED (review item 2), so recovery is always checked."""

    class _Ok:
        model = "m"

        def ping(self):
            return {"digest": "d", "dim": 8}

    class _Mismatch:
        model = "m"

        def ping(self):
            raise ValueError("embedding digest mismatch")

    class _Unreachable:
        model = "m"

        def ping(self):
            raise ConnectionError("connection refused")

    def _load(self):
        spec = importlib.util.spec_from_file_location("sr_run_server", RUN_SERVER)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_mismatch_fails_closed_at_startup(self):
        mod = self._load()
        with self.assertRaises(SystemExit):
            mod.verify_embedding_identity(self._Mismatch())

    def test_unreachable_embedder_returns_closed_gate_and_does_not_block_startup(self):
        mod = self._load()
        gate = mod.verify_embedding_identity(self._Unreachable())
        self.assertIsNotNone(gate)
        self.assertFalse(gate.allow())
        self.assertEqual(gate.state, "unverified")

    def test_verified_identity_opens_the_gate(self):
        mod = self._load()
        gate = mod.verify_embedding_identity(self._Ok())
        self.assertTrue(gate.allow())
        self.assertEqual(gate.digest, "d")

    def test_down_at_start_watcher_recovers_and_opens_gate(self):
        # embedder down for the startup ping, healthy afterwards: the rechecker
        # MUST be installed anyway; the first successful ping opens the gate and
        # fires on_verified (which re-warms the ranker in the entrypoints).
        embedder = _ScriptedEmbedder([ConnectionError("down"), {"digest": "d-recovered", "dim": 8}])
        verified = threading.Event()
        gate = embedding_identity.verify_embedding_identity(
            embedder, recheck_seconds=0.05, on_verified=verified.set)
        self.assertFalse(gate.allow())  # closed until the first successful check
        self.assertTrue(verified.wait(timeout=5), "watcher was not installed on a"
                        " down-at-start embedder — recovery would never be checked")
        self.assertTrue(gate.allow())
        self.assertEqual(gate.digest, "d-recovered")

    def test_down_at_start_recovery_to_mismatched_model_fails_closed(self):
        # review item 2's exact scenario: embedder comes back AFTER startup with a
        # DIFFERENT same-dimensional model. The watcher must catch it, clear the
        # ranker cache, mark the gate failed and exit — without exiting the runner.
        embedder = _ScriptedEmbedder([
            ConnectionError("down"),
            ValueError("embedding digest mismatch"),
        ])
        mismatches = []
        exits = []
        gate = embedding_identity.verify_embedding_identity(
            embedder, recheck_seconds=0.05, on_mismatch=lambda: mismatches.append(1))
        self.assertFalse(gate.allow())
        deadline = threading.Event()
        with mock.patch.object(embedding_identity, "_exit",
                               side_effect=lambda code=1: (exits.append(code),
                                                           deadline.set())):
            self.assertTrue(deadline.wait(timeout=5),
                            "mismatched recovery was never detected")
        self.assertEqual(mismatches, [1])   # ranker cache cleared before exit
        self.assertEqual(exits, [1])        # fail closed
        self.assertEqual(gate.state, "failed")


class _ScriptedEmbedder:
    """ping() returns scripted outcomes in order; last one repeats."""

    def __init__(self, script):
        self.model = "m"
        self._script = list(script)

    def ping(self):
        outcome = self._script.pop(0) if len(self._script) > 1 else self._script[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class GateWiringTests(unittest.TestCase):
    """CentralResolverCore must consult the identity gate before ANY embedding
    ranking — warm-up and resolve both (review item 2: gated until verified)."""

    BODY = {"id": "s", "description": "s", "sha256": None, "skill_md": "body"}
    BODY["sha256"] = __import__("hashlib").sha256(BODY["skill_md"].encode()).hexdigest()

    class _StubStore:
        def get_all_skills_for_ranking(self, client_id=None, limit=1000):
            return [dict(GateWiringTests.BODY)]

    def _core(self, gate):
        ranker = _CountingRanker()
        core = CentralResolverCore(store=self._StubStore(), ranker=ranker,
                                   registry={}, identity_gate=gate)
        return core, ranker

    def test_unverified_gate_disables_ranking_and_warmup(self):
        gate = embedding_identity.EmbeddingIdentityGate()
        core, ranker = self._core(gate)
        self.assertIsNone(core._rank_store("q", [dict(self.BODY)], top_k=1))
        self.assertEqual(ranker.calls, 0)
        core.warm_ranker()
        self.assertEqual(ranker.calls, 0)
        self.assertIn("gated", core.warm_status)

    def test_verified_gate_allows_ranking(self):
        gate = embedding_identity.EmbeddingIdentityGate()
        gate.mark_verified("d")
        core, ranker = self._core(gate)
        self.assertIsNotNone(core._rank_store("q", [dict(self.BODY)], top_k=1))
        self.assertEqual(ranker.calls, 1)
        core.warm_ranker()
        self.assertEqual(ranker.calls, 2)
        self.assertEqual(core.warm_status, "ok")

    def test_warm_vectors_stop_being_used_when_gate_fails_mid_uptime(self):
        # drift detected while ranker vectors are warm: on_mismatch clears the
        # cache and the gate closes — the next resolve must NOT rank.
        gate = embedding_identity.EmbeddingIdentityGate()
        gate.mark_verified("d1")
        core, ranker = self._core(gate)
        core.warm_ranker()
        self.assertEqual(ranker.calls, 1)
        # exactly what the watcher's on_mismatch path does at runtime:
        ranker.clear_cache()
        gate.mark_failed()
        self.assertIsNone(core._rank_store("q", [dict(self.BODY)], top_k=1))
        self.assertEqual(ranker.calls, 1)  # no further embeds with the drifted space

    def test_no_gate_keeps_legacy_behaviour(self):
        core, ranker = self._core(None)
        self.assertIsNotNone(core._rank_store("q", [dict(self.BODY)], top_k=1))
        self.assertEqual(ranker.calls, 1)


class _CountingRanker:
    def __init__(self):
        self.calls = 0
        self._cache = []

    def clear_cache(self):
        self._cache.clear()

    def rank(self, query, candidates, top_k=10):
        self.calls += 1
        return [{"id": c["id"]} for c in candidates[:top_k]]


class QueryIdentityTests(unittest.TestCase):
    """Review item 3: the pinned-shortlist query path must validate the ACTUAL
    serving identity via ping() before scoring published vectors, and fall back
    to the MD catalog on mismatch / unverified. A digest recorded in the store
    metadata does not prove the CURRENT model still has that digest."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.parent = Path(self.tmp.name)
        self.store_dir = self.parent / "meta-store"
        self.store_dir.mkdir()
        (self.parent / "catalog.md").write_text("- alpha: first skill\n")
        self.scan = ScanResult(({"id": "alpha", "sha256": "1" * 64,
                                 "path": "/x/SKILL.md", "description": "first skill"},), (), ())

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _write_status(workdir, workspace, n_processed=1):
        d = workdir / workspace
        d.mkdir(parents=True, exist_ok=True)
        statuses = {f"id{i}": {"status": "processed"} for i in range(n_processed)}
        (d / "kv_store_doc_status.json").write_text(json.dumps(statuses), encoding="utf-8")

    def _publish(self, digest="d1"):
        svc = MetadataShortlistService(
            store_dir=self.store_dir, manifest_path=self.parent / "manifest.json",
            catalog_md_path=self.parent / "catalog.md",
            embedding=_FixedPingEmbedding(digest))
        svc._ingest = lambda workdir, es, workspace: self._write_status(workdir, workspace)
        return svc.publish_corpus(self.scan, None)

    def _query_service(self, embedder):
        return MetadataShortlistService(
            store_dir=self.store_dir, manifest_path=self.parent / "manifest.json",
            catalog_md_path=self.parent / "catalog.md", embedding=embedder)

    def _fake_query(self, asserts_not_called):
        def fake_run(coro, *a, **k):
            coro.close()
            asserts_not_called.append(1)
            return {"status": "success",
                    "data": {"chunks": [{"file_path": "alpha.SKILL.md"}]}}
        return fake_run

    def test_serving_digest_match_serves_the_store(self):
        meta = self._publish("d1")
        self.assertEqual(meta["embedding_digest"], "d1")
        svc = self._query_service(_FixedPingEmbedding("d1"))
        calls = []
        with mock.patch("asyncio.run", side_effect=self._fake_query(calls)):
            out = svc.shortlist("find alpha")
        self.assertEqual(out["ids"], ["alpha"])
        self.assertEqual(out["reason"], "shortlist_ok")
        self.assertEqual(len(calls), 1)  # LightRAG boundary reached exactly once

    def test_serving_digest_drift_falls_back_to_md(self):
        # same model tag re-pulled to different weights: ping reports d2, the
        # published vectors are d1 — the query MUST NOT score them.
        self._publish("d1")
        svc = self._query_service(_FixedPingEmbedding("d2"))
        calls = []
        with mock.patch("asyncio.run", side_effect=self._fake_query(calls)):
            out = svc.shortlist("find alpha")
        self.assertEqual(out["ids"], [])
        self.assertEqual(out["reason"], "store_stale")
        self.assertTrue(out["audit"]["fallback"])
        self.assertEqual(calls, [])  # the vector store was never touched

    def test_pinned_config_cannot_substitute_for_the_serving_model(self):
        # the round-1 bug: expected_digest (configuration) was trusted as the
        # actual identity, so a d1-pinned config served a d2-replaced tag.
        self._publish("d1")

        class PinnedButReplacedEmbedder(_FixedPingEmbedding):
            """Configuration pins d1; the SERVING model actually is d2."""

            def __init__(self):
                super().__init__("d2")
                self.expected_digest = "d1"

            def ping(self):
                if self.digest != self.expected_digest:
                    raise ValueError("embedding digest mismatch")
                return {"digest": self.digest, "dim": 8}

        svc = self._query_service(PinnedButReplacedEmbedder())
        calls = []
        with mock.patch("asyncio.run", side_effect=self._fake_query(calls)):
            out = svc.shortlist("find alpha")
        self.assertEqual(out["ids"], [])
        self.assertEqual(out["reason"], "store_stale")
        self.assertEqual(calls, [])

    def test_same_dimension_model_switch_falls_back(self):
        # a different model, SAME dim (ping dim matches), different digest
        self._publish("d1")
        svc = self._query_service(_FixedPingEmbedding("other-model-digest", dim=8))
        calls = []
        with mock.patch("asyncio.run", side_effect=self._fake_query(calls)):
            out = svc.shortlist("find alpha")
        self.assertEqual(out["reason"], "store_stale")
        self.assertEqual(calls, [])

    def test_embedding_unavailable_falls_back_to_md(self):
        self._publish("d1")

        class DownEmbedder(_FixedPingEmbedding):
            def ping(self):
                raise ConnectionError("connection refused")

        svc = self._query_service(DownEmbedder("d1"))
        calls = []
        with mock.patch("asyncio.run", side_effect=self._fake_query(calls)):
            out = svc.shortlist("find alpha")
        self.assertEqual(out["reason"], "embedding_unavailable")
        self.assertTrue(out["audit"]["fallback"])
        self.assertEqual(calls, [])

    def test_publishing_model_name_change_falls_back(self):
        # same digest but the corpus was published by ANOTHER model name
        self._publish("d1")
        svc = self._query_service(_FixedPingEmbedding("d1", model="other-model"))
        calls = []
        with mock.patch("asyncio.run", side_effect=self._fake_query(calls)):
            out = svc.shortlist("find alpha")
        self.assertEqual(out["reason"], "store_stale")
        self.assertEqual(calls, [])


class _FixedPingEmbedding:
    model = "m"
    expected_dim = 8

    def __init__(self, digest, dim=8, model="m"):
        self.digest = digest
        self.expected_dim = dim
        self.model = model

    def ping(self):
        return {"digest": self.digest, "dim": self.expected_dim}


class EmbedTimeoutConfigTests(unittest.TestCase):
    def _load(self):
        spec = importlib.util.spec_from_file_location("sr_run_server", RUN_SERVER)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_embedding_timeout_flows_from_config(self):
        mod = self._load()
        cfg = mod.embedder_config({"embedding_timeout": 5})
        self.assertEqual(cfg["timeout"], 5.0)
        self.assertEqual(mod.embedder_config({})["timeout"], 120.0)
        self.assertIsNone(cfg["expected_digest"])
        self.assertEqual(mod.embedder_config({"embedding_digest": "ab"})["expected_digest"], "ab")


if __name__ == "__main__":
    unittest.main()


class CorruptMetaFallbackTests(unittest.TestCase):
    """A corrupt published dim must fall back, not crash the query path."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.parent = Path(self.tmp.name)
        self.store_dir = self.parent / "meta-store"
        self.store_dir.mkdir()
        (self.parent / "catalog.md").write_text("- alpha: first skill\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_corrupt_embedding_dim_falls_back(self):
        meta = {"corpus_key": "k", "embedding_digest": "d1", "embedding_model": "m",
                "embedding_dim": "not-a-number", "published_at": 0.0,
                "workspace": "prodmeta-x"}
        (self.store_dir / "corpus-meta.json").write_text(json.dumps(meta))
        svc = MetadataShortlistService(
            store_dir=self.store_dir, manifest_path=self.parent / "manifest.json",
            catalog_md_path=self.parent / "catalog.md",
            embedding=_FixedPingEmbedding("d1"))
        calls = []

        def fake_run(coro, *a, **k):
            coro.close()
            calls.append(1)
            return {"status": "success", "data": {"chunks": [{"file_path": "a.SKILL.md"}]}}

        with mock.patch("asyncio.run", side_effect=fake_run):
            out = svc.shortlist("q")
        self.assertEqual(out["ids"], [])
        self.assertEqual(out["reason"], "store_corrupt")
        self.assertEqual(calls, [])


class EmbedNumGpuConfigTests(unittest.TestCase):
    def test_num_gpu_flows_into_ollama_embed_payload(self):
        cfg = embedding_identity.embedder_config({"embedding_num_gpu": 0})
        self.assertEqual(cfg["num_gpu"], 0)
        self.assertIsNone(embedding_identity.embedder_config({})["num_gpu"])
        with self.assertRaises(ValueError):
            embedding_identity.embedder_config({"embedding_num_gpu": -1})
        with self.assertRaises(ValueError):
            embedding_identity.embedder_config({"embedding_num_gpu": True})

        from skill_resolver.shortlist_service import LoopbackEmbedding
        emb = LoopbackEmbedding("http://127.0.0.1:11435", "m", num_gpu=0)
        seen = []

        class _FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({"embeddings": [[0.1, 0.2]]}).encode()

        def _fake_urlopen(req, timeout=None):
            seen.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            emb._embed_batch(["hello"])
        self.assertEqual(seen[0]["options"], {"num_gpu": 0})
