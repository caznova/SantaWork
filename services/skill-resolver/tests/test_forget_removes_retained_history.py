"""Review item 8 / audit MF-1 regression: explicit forget removes retained history.

delete_single_skill used to delete only the CURRENT generation's rows: with a
multi-generation client, the forgotten skill's full SKILL.md and companion blobs
stayed readable in every older retained generation until some UNRELATED later
inventory commit happened to run a prune. The deletion guarantee must not depend
on a later unrelated write: forget removes the (client, skill) bodies from ALL
generations, atomically, without disturbing concurrent inventory CAS semantics.
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from multi_client_resolver.central_core import CentralResolverCore  # noqa: E402
from multi_client_resolver.central_store import (  # noqa: E402
    CentralSkillStore, CompanionFile, SkillSnapshot,
)

CLIENT = "santaclaude"  # the store the core's forget path operates on


def snap(skill_id: str, body: str, companion: bytes = b"") -> SkillSnapshot:
    cfs = [CompanionFile(rel_path="assets/note.txt", content=companion)] if companion else []
    return SkillSnapshot(skill_id=skill_id, skill_name=skill_id, skill_md=body,
                         companion_files=cfs)


def md(tag: str) -> str:
    return f"---\nname: {tag}\ndescription: {tag}\n---\nbody {tag}\n"


class ForgetRemovesRetainedHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "s.db"
        # default retention (3) and exactly 3 generations: EVERY generation
        # retains the body. No custom constructor args, so the file runs against
        # main's constructor too and the assertions below fail on main's
        # BEHAVIOUR (retained bodies), not on a missing keyword argument.
        self.store = CentralSkillStore(self.db)
        for i in range(3):
            gen = self.store.get_client_generation(CLIENT)
            self.store.commit_client_inventory(CLIENT, gen, [
                snap("secret", md(f"SECRET v{i}"), companion=f"companion v{i}".encode()),
                snap("keeper", md("keeper")),
            ])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _bodies(self) -> list:
        with sqlite3.connect(self.db) as conn:
            return conn.execute(
                "SELECT generation, skill_md FROM client_skills "
                "WHERE client_id=? AND skill_id='secret' ORDER BY generation",
                (CLIENT,)).fetchall()

    def _companions(self) -> list:
        with sqlite3.connect(self.db) as conn:
            return conn.execute(
                "SELECT generation, rel_path, content FROM skill_companion_files "
                "WHERE client_id=? AND skill_id='secret' ORDER BY generation",
                (CLIENT,)).fetchall()

    def test_core_forget_removes_bodies_from_all_generations(self):
        core = CentralResolverCore(store=self.store, ranker=_NoopRanker(), registry={})
        out = core._handle_forget_skill({"client_id": CLIENT}, {"skill_id": "secret"})
        self.assertEqual(out["removed"], True)
        self.assertEqual(self._bodies(), [])       # gens 1 and 2 kept SECRET v0/v1 before
        self.assertEqual(self._companions(), [])   # companion blobs gone too

    def test_store_delete_is_scoped_and_keeps_other_data(self):
        self.assertTrue(self.store.delete_single_skill(CLIENT, "secret"))
        with sqlite3.connect(self.db) as conn:
            keepers = conn.execute(
                "SELECT COUNT(*) FROM client_skills WHERE skill_id='keeper'").fetchone()[0]
            secret = conn.execute(
                "SELECT COUNT(*) FROM client_skills WHERE skill_id='secret'").fetchone()[0]
        self.assertEqual(secret, 0)
        self.assertEqual(keepers, 3)  # untouched skill's history intact

    def test_forget_does_not_disturb_inventory_cas(self):
        self.assertTrue(self.store.delete_single_skill(CLIENT, "secret"))
        gen = self.store.get_client_generation(CLIENT)
        self.assertEqual(gen, 3)
        # a concurrent inventory publisher CAS-commits against the SAME generation
        result = self.store.commit_client_inventory(CLIENT, gen, [snap("keeper", md("keeper"))])
        self.assertEqual(result.new_generation, 4)
        self.assertEqual(result.previous_generation, gen)

    def test_later_inventory_upload_is_an_intentional_relearn(self):
        self.assertTrue(self.store.delete_single_skill(CLIENT, "secret"))
        gen = self.store.get_client_generation(CLIENT)
        self.store.commit_client_inventory(CLIENT, gen, [
            snap("keeper", md("keeper")), snap("secret", md("SECRET v2"))])
        with sqlite3.connect(self.db) as conn:
            rows = conn.execute(
                "SELECT generation FROM client_skills WHERE skill_id='secret'").fetchall()
        self.assertEqual([r[0] for r in rows], [4])  # re-learned ONLY at the new generation


class _NoopRanker:
    def rank(self, query, candidates, top_k=10):
        return []


if __name__ == "__main__":
    unittest.main()
