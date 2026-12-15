"""MF-1 / NIT-6 regression: full-inventory history must be prunable in code.

Every commit_client_inventory stores a COMPLETE snapshot per generation; without a
prune path the db grows ~7 MB per generation forever (production: 319 generations, three
manual bak-* surgeries). Pruning must (a) keep the newest N generations, (b) purge
forgotten skills from the retained window, (c) purge generation-0 orphan companion
rows while keeping the sentinel rows (`_edit_times`, `_conflict_resolutions`),
and (d) preserve conflict-resolution semantics: the earliest committed_at of every
(skill, sha) AND the per-client current-hash run start must survive in the
skill_first_seen summary, because CentralResolverCore._per_skill_edit_times derives
origin edit times AND holder/winner attribution by walking history (review item 7:
prune + restart must leave the complete sync-status payload identical).
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from multi_client_resolver.central_core import CentralResolverCore  # noqa: E402
from multi_client_resolver.central_store import CentralSkillStore, SkillSnapshot  # noqa: E402

CLIENT = "prune-client"


def snap(skill_id: str, body: str) -> SkillSnapshot:
    return SkillSnapshot(skill_id=skill_id, skill_name=skill_id, skill_md=body)


def md(tag: str) -> str:
    return f"---\nname: {tag}\ndescription: {tag}\n---\nbody {tag}\n"


class StoreHistoryPruneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "s.db"
        self.store = CentralSkillStore(self.db)
        # generations 1..4: skill-a changes hash at gen 2 and stays from gen 2 on
        self._commit([snap("skill-a", md("a1"))])                       # gen 1
        self._commit([snap("skill-a", md("a2"))])                       # gen 2
        self._commit([snap("skill-a", md("a2"))])                       # gen 3
        self._commit([snap("skill-a", md("a2"))])                       # gen 4
        # pin distinct committed_at per generation (CURRENT_TIMESTAMP has 1 s resolution)
        with sqlite3.connect(self.db) as conn:
            for gen, stamp in ((1, "2026-01-01 00:00:01"), (2, "2026-01-01 00:00:02"),
                               (3, "2026-01-01 00:00:03"), (4, "2026-01-01 00:00:04")):
                conn.execute("UPDATE client_revisions SET committed_at=? WHERE client_id=? AND generation=?",
                             (stamp, CLIENT, gen))
            # legacy gen-0 orphan companion rows for a REAL client (NIT-6): dead rows
            conn.execute("INSERT INTO skill_companion_files VALUES (?,?,?,?,?,?)",
                         (CLIENT, 0, "skill-a", "legacy.bin", b"x", "0" * 64))
            # sentinel rows must NEVER be pruned (edit times / conflict decisions)
            conn.execute("INSERT INTO skill_companion_files VALUES (?,?,?,?,?,?)",
                         ("_edit_times", 0, "skill-a", f"{CLIENT}/{'2'*64}", b"{}", "1" * 64))
            conn.commit()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _commit(self, snapshots) -> int:
        gen = self.store.get_client_generation(CLIENT)
        return self.store.commit_client_inventory(CLIENT, gen, snapshots).new_generation

    def _origin(self) -> dict:
        core = CentralResolverCore(store=self.store, ranker=_NoopRanker(), registry={})
        with sqlite3.connect(f"file:{self.db}?mode=ro", uri=True) as conn:
            core._per_skill_edit_times(conn.cursor(), [CLIENT])
        return dict(core.__dict__.get("_edit_origin") or {})

    def test_retention_holds_per_commit_without_explicit_prune(self):
        # default retention_generations=3: the 4th commit itself drops generation 1
        self._commit([snap("skill-a", md("a4"))])  # gen 5, yet another hash
        with sqlite3.connect(self.db) as conn:
            gens = {r[0] for r in conn.execute(
                "SELECT DISTINCT generation FROM client_skills WHERE client_id=?", (CLIENT,))}
        self.assertEqual(gens, {3, 4, 5})

    def test_prune_keeps_last_n_generations(self):
        self.store.prune_history(keep_generations=2)
        with sqlite3.connect(self.db) as conn:
            gens = {r[0] for r in conn.execute(
                "SELECT DISTINCT generation FROM client_skills WHERE client_id=?", (CLIENT,))}
            revs = {r[0] for r in conn.execute(
                "SELECT generation FROM client_revisions WHERE client_id=?", (CLIENT,))}
        self.assertEqual(gens, {3, 4})
        self.assertEqual(revs, {3, 4})

    def test_prune_purges_forgotten_skill_from_retained_history(self):
        self._commit([snap("skill-b", md("b1"))])  # gen 5: skill-a forgotten
        self.store.prune_history(keep_generations=2)
        with sqlite3.connect(self.db) as conn:
            n = conn.execute("SELECT COUNT(*) FROM client_skills WHERE skill_id='skill-a'").fetchone()[0]
            ncf = conn.execute(
                "SELECT COUNT(*) FROM skill_companion_files WHERE skill_id='skill-a' "
                "AND client_id NOT IN ('_edit_times','_conflict_resolutions')").fetchone()[0]
        self.assertEqual(n, 0)
        self.assertEqual(ncf, 0)

    def test_prune_purges_gen0_orphans_but_keeps_sentinels(self):
        self.store.prune_history(keep_generations=2)
        with sqlite3.connect(self.db) as conn:
            orphan = conn.execute(
                "SELECT COUNT(*) FROM skill_companion_files WHERE client_id=? AND generation=0",
                (CLIENT,)).fetchone()[0]
            sentinel = conn.execute(
                "SELECT COUNT(*) FROM skill_companion_files WHERE client_id='_edit_times' AND generation=0",
                ).fetchone()[0]
        self.assertEqual(orphan, 0)
        self.assertEqual(sentinel, 1)

    def test_prune_preserves_edit_time_semantics_for_pruned_history(self):
        # pre-prune: the current hash (a2) started at generation 2 -> origin 00:00:02
        self.assertEqual(self._origin().get(("skill-a", self._sha("a2"))), "2026-01-01 00:00:02")
        self.store.prune_history(keep_generations=2)
        # a NEW process (fresh walk over only gens 3..4) must still derive 00:00:02
        self.assertEqual(self._origin().get(("skill-a", self._sha("a2"))), "2026-01-01 00:00:02")

    def test_prune_persists_current_hash_run_start(self):
        # the current hash (a2) started at gen 2; prune to keep only gens 3..4 and
        # the summary must still carry the TRUE run start (gen 2, 00:00:02) — that
        # is what holder/winner selection reads after a restart (review item 7).
        self.store.prune_history(keep_generations=2)
        with sqlite3.connect(self.db) as conn:
            row = conn.execute(
                "SELECT run_start_generation, run_start_committed_at FROM skill_first_seen "
                "WHERE client_id=? AND skill_id='skill-a' AND sha256=?",
                (CLIENT, self._sha("a2"))).fetchone()
        self.assertEqual(tuple(row), (2, "2026-01-01 00:00:02"))

    def test_prune_run_start_survives_restart_with_return_to_old_hash(self):
        # a1 -> a2 -> a1 again: the run start of the CURRENT hash is the RETURN
        # generation (3), not the earliest-ever a1 generation (1). Republish a1
        # past the retention window so even the return generation is pruned; the
        # seeded reconstruction must still report generation 3 / 00:00:03.
        db2 = Path(self.tmp.name) / "return.db"  # fresh db: setUp already committed
        st = CentralSkillStore(db2, retention_generations=1000)

        def put(snapshots):
            gen = st.get_client_generation(CLIENT)
            st.commit_client_inventory(CLIENT, gen, snapshots)

        put([snap("skill-a", md("a1"))])                      # gen 1
        put([snap("skill-a", md("a2"))])                      # gen 2
        put([snap("skill-a", md("a1"))])                      # gen 3: back to a1
        put([snap("skill-a", md("a1"))])                      # gen 4
        put([snap("skill-a", md("a1"))])                      # gen 5
        put([snap("skill-a", md("a1"))])                      # gen 6
        with sqlite3.connect(db2) as conn:
            for gen, stamp in ((1, "2026-01-01 00:00:01"), (2, "2026-01-01 00:00:02"),
                               (3, "2026-01-01 00:00:03"), (4, "2026-01-01 00:00:04"),
                               (5, "2026-01-01 00:00:05"), (6, "2026-01-01 00:00:06")):
                conn.execute("UPDATE client_revisions SET committed_at=? "
                             "WHERE client_id=? AND generation=?", (stamp, CLIENT, gen))
            conn.commit()

        def run_start():
            core = CentralResolverCore(store=st, ranker=_NoopRanker(), registry={})
            with sqlite3.connect(f"file:{db2}?mode=ro", uri=True) as conn:
                edited = core._per_skill_edit_times(conn.cursor(), [CLIENT])
            return edited[CLIENT]["skill-a"]

        self.assertEqual(run_start(), ("2026-01-01 00:00:03", 3))
        st.prune_history(keep_generations=2)  # keeps gens 5..6 only
        self.assertEqual(run_start(), ("2026-01-01 00:00:03", 3))

    def test_prune_dry_run_changes_nothing(self):
        before = self._db_counts()
        stats = self.store.prune_history(keep_generations=2, dry_run=True)
        self.assertEqual(self._db_counts(), before)
        self.assertGreater(stats["skills_rows"], 0)

    def test_legacy_null_committed_at_does_not_break_commits(self):
        # legacy garbage: a revision with NULL committed_at must not poison the
        # summary insert (a NULL MIN() inside the commit transaction used to be
        # able to fail every subsequent full-inventory commit) (should-fix 6).
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE client_revisions SET committed_at=NULL "
                         "WHERE client_id=? AND generation=3", (CLIENT,))
            conn.commit()
        gen = self.store.get_client_generation(CLIENT)
        result = self.store.commit_client_inventory(CLIENT, gen, [snap("skill-a", md("a2"))])
        self.assertEqual(result.new_generation, 5)

    def test_startup_prune_failure_is_logged_and_flagged(self):
        # A maintenance failure used to be recorded only in prune_status — invisible
        # in the logs, so an unpruned growing db hid until manual surgery (should-fix 6).
        calls = {"n": 0}

        def boom(*a, **k):
            calls["n"] += 1
            raise sqlite3.OperationalError("database is locked (simulated)")

        with self.assertLogs("multi_client_resolver.central_store", level="ERROR") as captured:
            import multi_client_resolver.central_store as cs_mod
            orig = cs_mod.CentralSkillStore.prune_history
            cs_mod.CentralSkillStore.prune_history = boom
            try:
                store = CentralSkillStore(Path(self.tmp.name) / "broken.db")
            finally:
                cs_mod.CentralSkillStore.prune_history = orig
        self.assertEqual(calls["n"], 1)
        self.assertTrue(store.prune_status.startswith("failed:"))
        self.assertTrue(any("startup prune FAILED" in line for line in captured.output))

    def _sha(self, tag: str) -> str:
        import hashlib
        return hashlib.sha256(md(tag).encode("utf-8")).hexdigest()

    def _db_counts(self) -> dict:
        with sqlite3.connect(self.db) as conn:
            return {
                "skills": conn.execute("SELECT COUNT(*) FROM client_skills").fetchone()[0],
                "companions": conn.execute("SELECT COUNT(*) FROM skill_companion_files").fetchone()[0],
                "revisions": conn.execute("SELECT COUNT(*) FROM client_revisions").fetchone()[0],
            }


class PruneSyncStatusInvarianceTests(unittest.TestCase):
    """Review item 7: prune + restart must not change ANY sync-status attribution.

    alpha authors V1, beta pulls V1, alpha republishes unchanged many times (its
    run-start generation falls out of the retention window), gamma holds a
    different older hash. A fresh core after the prune used to restart alpha's
    run at its oldest RETAINED generation and re-attribute V1 to beta
    (latest.last_client_id, conflict winner, shared_to_me owner all flipped).
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "s.db"
        # large retention while building, then an explicit prune simulates steady state
        self.store = CentralSkillStore(self.db, retention_generations=1000)
        st = self.store

        def put(cid, snaps):
            st.commit_client_inventory(cid, st.get_client_generation(cid), snaps)

        seq = []
        put("alpha", [snap("s", md("V1"))]); seq.append(("alpha", 1))     # alpha authors V1
        put("beta", [snap("s", md("V1"))]); seq.append(("beta", 1))       # beta pulls V1
        for i in range(2, 7):                                             # alpha republishes
            put("alpha", [snap("s", md("V1")), snap("helper", md("aux1"))])
            seq.append(("alpha", i))
        put("gamma", [snap("s", md("V0-old"))]); seq.append(("gamma", 1))
        with sqlite3.connect(self.db) as conn:
            for n, (cid, g) in enumerate(seq):
                conn.execute("UPDATE client_revisions SET committed_at=? "
                             "WHERE client_id=? AND generation=?",
                             ("2026-01-01 00:00:%02d" % (n + 1), cid, g))
            conn.execute("UPDATE client_revisions SET committed_at='2025-12-31 00:00:00' "
                         "WHERE client_id='gamma'")
            conn.commit()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _status(self, store=None) -> dict:
        core = CentralResolverCore(store=store or self.store, ranker=_NoopRanker(), registry={})
        return json.loads(json.dumps(
            core._handle_sync_status({"client_id": "gamma"}, {}), sort_keys=True))

    def test_full_sync_status_invariant_across_prune_and_restart(self):
        before = self._status()
        long_running = self._status()  # same store, fresh core each call: deterministic
        self.assertEqual(before, long_running)

        stats = self.store.prune_history(keep_generations=3)
        self.assertGreater(stats["skills_rows"], 0)  # alpha's history really shrank

        after = self._status()
        self.assertEqual(before, after)  # prune alone changes nothing observable

        # restart: a brand-new store instance (constructor prune = no-op) + fresh core
        restarted_store = CentralSkillStore(self.db, retention_generations=1000)
        after_restart = self._status(restarted_store)
        self.assertEqual(before, after_restart)

    def test_pruned_run_start_is_reseeded_not_restarted(self):
        self.store.prune_history(keep_generations=3)
        with sqlite3.connect(self.db) as conn:
            row = conn.execute(
                "SELECT run_start_generation, run_start_committed_at FROM skill_first_seen "
                "WHERE client_id='alpha' AND skill_id='s' AND sha256=?",
                (_sha_of("V1"),)).fetchone()
        # alpha's V1 run began at gen 1 (00:00:01) — pruned away, but the summary
        # must carry the TRUE run start, not the oldest retained generation (4).
        self.assertEqual(tuple(row), (1, "2026-01-01 00:00:01"))


class MigrationRunStartReconstructionTests(unittest.TestCase):
    """Round-2 review must-fix: FIRST prune of an existing main-written database.

    A database created by main carries the complete history and NO run-start
    summaries (main has no skill_first_seen table at all — it never prunes, so
    it never writes one). Opening that database with the branch's default
    constructor immediately prunes to the retention window, and the run-start
    persistence must reconstruct each client's true current-hash run start from
    the COMPLETE pre-delete history — skipping the about-to-be-deleted
    generations used to start alpha's run at its oldest RETAINED generation
    (4), and the first deployment then re-attributed owner/winner from alpha
    to beta.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "s.db"
        # Build the history through the real commit path with unbounded
        # retention (main never prunes), then erase every summary row: what
        # remains is equivalent to a main-written database — full history,
        # empty skill_first_seen.
        self.store = CentralSkillStore(self.db, retention_generations=1000)
        st = self.store

        def put(cid, snaps):
            st.commit_client_inventory(cid, st.get_client_generation(cid), snaps)

        seq = []
        put("alpha", [snap("s", md("V1"))]); seq.append(("alpha", 1))  # alpha authors V1
        put("beta", [snap("s", md("V1"))]); seq.append(("beta", 1))    # beta pulls V1
        for i in range(2, 7):                                          # alpha republishes V1
            put("alpha", [snap("s", md("V1"))])
            seq.append(("alpha", i))
        put("gamma", [snap("s", md("V0-old"))]); seq.append(("gamma", 1))
        with sqlite3.connect(self.db) as conn:
            for n, (cid, g) in enumerate(seq):
                conn.execute("UPDATE client_revisions SET committed_at=? "
                             "WHERE client_id=? AND generation=?",
                             ("2026-01-01 00:00:%02d" % (n + 1), cid, g))
            conn.execute("UPDATE client_revisions SET committed_at='2025-12-31 00:00:00' "
                         "WHERE client_id='gamma'")
            conn.execute("DELETE FROM skill_first_seen")  # main-compatible: no summaries
            conn.commit()
        self.before = self._status(self.store)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _status(self, store) -> dict:
        core = CentralResolverCore(store=store, ranker=_NoopRanker(), registry={})
        return json.loads(json.dumps(
            core._handle_sync_status({"client_id": "gamma"}, {}), sort_keys=True))

    def test_first_constructor_prune_keeps_attribution_and_true_run_start(self):
        before = self.before
        # sanity: alpha authors V1 and owns it before any prune
        self.assertEqual(before["latest"]["s"]["last_client_id"], "alpha")
        self.assertEqual(before["conflicted"][0]["winner"]["client_id"], "alpha")
        self.assertEqual(before["shared_to_me"][0]["owner_client_id"], "alpha")

        # FIRST open with the branch's DEFAULT constructor: the startup prune
        # runs right here, on a main-shaped database.
        migrated = CentralSkillStore(self.db)
        after = self._status(migrated)
        # Complete sync-status invariance: latest client, winner, shared owner,
        # hash, edited_at — the whole payload must be deep-equal.
        self.assertEqual(before, after)

        with sqlite3.connect(self.db) as conn:
            gens = sorted(r[0] for r in conn.execute(
                "SELECT DISTINCT generation FROM client_skills WHERE client_id='alpha'"))
            row = conn.execute(
                "SELECT run_start_generation, run_start_committed_at FROM skill_first_seen "
                "WHERE client_id='alpha' AND skill_id='s' AND sha256=?",
                (_sha_of("V1"),)).fetchone()
        self.assertEqual(gens, [4, 5, 6])  # the migration prune really happened ...
        # ... and the summary carries the TRUE run start (gen 1), not gen 4.
        self.assertEqual(tuple(row), (1, "2026-01-01 00:00:01"))

        # another restart: fresh default-constructor store + fresh core
        restarted = CentralSkillStore(self.db)
        self.assertEqual(before, self._status(restarted))

    def test_migration_reconstructs_return_to_old_hash_run_start(self):
        # V1 -> V2 -> back to V1: the true run start of the current hash is the
        # RETURN generation (3), not alpha's oldest retained generation (4).
        db2 = Path(self.tmp.name) / "return.db"
        st = CentralSkillStore(db2, retention_generations=1000)

        def put(cid, snaps):
            st.commit_client_inventory(cid, st.get_client_generation(cid), snaps)

        seq = []
        put("alpha", [snap("s", md("V1"))]); seq.append(("alpha", 1))
        put("beta", [snap("s", md("V1"))]); seq.append(("beta", 1))
        put("alpha", [snap("s", md("V2"))]); seq.append(("alpha", 2))
        put("alpha", [snap("s", md("V1"))]); seq.append(("alpha", 3))  # return to V1
        for i in range(4, 7):
            put("alpha", [snap("s", md("V1"))]); seq.append(("alpha", i))
        put("gamma", [snap("s", md("V0-old"))]); seq.append(("gamma", 1))
        with sqlite3.connect(db2) as conn:
            for n, (cid, g) in enumerate(seq):
                conn.execute("UPDATE client_revisions SET committed_at=? "
                             "WHERE client_id=? AND generation=?",
                             ("2026-01-01 00:00:%02d" % (n + 1), cid, g))
            conn.execute("UPDATE client_revisions SET committed_at='2025-12-31 00:00:00' "
                         "WHERE client_id='gamma'")
            conn.execute("DELETE FROM skill_first_seen")
            conn.commit()
        before = self._status(st)

        migrated = CentralSkillStore(db2)  # default constructor auto-prunes
        self.assertEqual(before, self._status(migrated))
        with sqlite3.connect(db2) as conn:
            row = conn.execute(
                "SELECT run_start_generation, run_start_committed_at FROM skill_first_seen "
                "WHERE client_id='alpha' AND skill_id='s' AND sha256=?",
                (_sha_of("V1"),)).fetchone()
        # V1's current run began at the RETURN generation 3 (committed 00:00:04,
        # the 4th chronological commit), even though generations 1..2 are about
        # to be deleted by this prune.
        self.assertEqual(tuple(row), (3, "2026-01-01 00:00:04"))


def _sha_of(tag: str) -> str:
    import hashlib
    return hashlib.sha256(md(tag).encode("utf-8")).hexdigest()


class _NoopRanker:
    def rank(self, query, candidates, top_k=10):
        return []


if __name__ == "__main__":
    unittest.main()
