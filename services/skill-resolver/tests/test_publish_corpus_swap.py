"""SF-5 regression: corpus publication must verify the NEW store BEFORE swapping.

The old order was build-in-tmp -> final.rename(old) -> tmp.rename(final) -> rmtree(old)
-> verify. A verification failure (partial embed) therefore destroyed the previous
good store and left the unverified store as what queries read, with corpus-meta.json
already describing it.

Round-2 decision (review item 6): the STARTUP SWEEP half of the round-1 fix was
REVERTED to main's behaviour — a second service instance initializing mid-build
deleted the first one's active build, the `corpus-*` glob crossed unrelated stores
sharing one parent, and a configured store named `corpus-*` deleted itself. Safe
sweeping needs build ownership/leases (deferred); SIGKILLed publishes therefore
still leave inert `corpus-*` temp dirs behind, exactly as on main. The
verify-before-swap order — the part that protects the good store — stays.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from skill_resolver.production_sync import ScanResult  # noqa: E402
from skill_resolver.shortlist_service import MetadataShortlistService  # noqa: E402


class _FakeEmbedding:
    model = "m"
    expected_dim = 8

    def __init__(self, digest: str = "d"):
        self._digest = digest

    def ping(self):
        return {"digest": self._digest, "dim": 8}


def _write_status(workdir: Path, workspace: str, n_processed: int) -> None:
    d = workdir / workspace
    d.mkdir(parents=True, exist_ok=True)
    statuses = {f"id{i}": {"status": "processed"} for i in range(n_processed)}
    if n_processed == 0:  # simulate one doc stuck unprocessed
        statuses["id0"] = {"status": "pending"}
    (d / "kv_store_doc_status.json").write_text(json.dumps(statuses), encoding="utf-8")


class PublishSwapSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.parent = Path(self.tmp.name)
        self.store_dir = self.parent / "meta-store"
        self.store_dir.mkdir()
        self.scan = ScanResult(({"id": "a", "sha256": "1" * 64, "path": "/x/SKILL.md",
                                 "description": "a"},), (), ())
        self.ingests = {"n": 0}

    def tearDown(self):
        self.tmp.cleanup()

    def _service(self, processed: int, digest: str = "d") -> MetadataShortlistService:
        svc = MetadataShortlistService(
            store_dir=self.store_dir, manifest_path=self.parent / "manifest.json",
            catalog_md_path=self.parent / "catalog.md", embedding=_FakeEmbedding(digest))

        def ingest(workdir, entries, workspace):
            self.ingests["n"] += 1
            _write_status(workdir, workspace, processed)
        svc._ingest = ingest
        return svc

    def test_failed_verification_keeps_previous_good_store(self):
        good = self._service(1)
        meta1 = good.publish_corpus(self.scan, None)
        self.assertEqual(meta1["verified_doc_count"], 1)
        on_disk = json.loads((self.store_dir / "corpus-meta.json").read_text())
        self.assertEqual(on_disk["corpus_key"], meta1["corpus_key"])

        bad = self._service(0, digest="d2")  # drifted identity + half-embedded build
        with self.assertRaises(RuntimeError):
            bad.publish_corpus(self.scan, {"corpus": meta1})
        # the previous good store is still what is published on disk
        after = json.loads((self.store_dir / "corpus-meta.json").read_text())
        self.assertEqual(after, on_disk)
        self.assertEqual(after["corpus_key"], meta1["corpus_key"])

    def test_no_startup_sweep_service_init_keeps_sibling_builds(self):
        # review item 6: init must NOT delete directories it does not own — a
        # sibling service's active build dir and stale .old copies stay put.
        junk = self.parent / "corpus-deadbeef"
        junk.mkdir()
        (junk / "partial.bin").write_bytes(b"x")
        stale_old = self.parent / "meta-store.old"
        stale_old.mkdir()
        (stale_old / "junk").write_text("x")
        self._service(1)
        self.assertTrue(junk.exists())
        self.assertTrue(stale_old.exists())


if __name__ == "__main__":
    unittest.main()
