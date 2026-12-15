"""SantaClaude JIT must use its own store, never another client's inventory.

Regression: learn_skill also overwrote rows in another client's inventory, and the
hash-less resolve path ranked that inventory (bundled + hub skills), so unrelated
skills of the other agent (antigravity-cli, agent-skill-authoring) were injected.
"""
from __future__ import annotations

import base64
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from multi_client_resolver.central_core import CentralResolverCore, CoreError  # noqa: E402
from multi_client_resolver.central_store import CentralSkillStore  # noqa: E402


class PassThroughRanker:
    """Embedding service stand-in: returns candidates in store order (store selection is under test)."""
    def rank(self, query, candidates, top_k=10):
        return [{"id": c["id"], "description": c["description"], "sha256": c["sha256"], "score": 1.0}
                for c in candidates[:top_k]]


class BrokenRanker:
    """Embedding service down, or a body past max_body_chars: ranking raises."""
    def rank(self, query, candidates, top_k=10):
        raise RuntimeError("embedding service unavailable")


def md(name: str) -> str:
    return f"---\nname: {name}\ndescription: {name} skill\n---\nbody {name}\n"


class SantaClaudeStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CentralSkillStore(Path(self.tmp.name) / "s.db")
        self.store.upsert_single_skill("other-agent", "antigravity-cli", "antigravity-cli", md("antigravity-cli"))
        self.store.upsert_single_skill("other-agent", "tripo-cli", "tripo-cli", md("tripo-cli-other"))
        self.core = CentralResolverCore(store=self.store, ranker=PassThroughRanker(), registry={})

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def rpc(self, action, payload):
        return self.core.handle(None, action, payload)

    def test_learn_skill_does_not_touch_other_inventory(self) -> None:
        res = self.rpc("learn_skill", {"skill_id": "tripo-cli", "skill_md": md("tripo-cli-santa")})
        self.assertEqual(res["status"], "ok")
        other = {s["id"]: s for s in self.store.list_client_skills("other-agent")}
        self.assertIn("tripo-cli-other", self.store.export_skill("x", "other-agent", "tripo-cli")["skill_md"])
        self.assertEqual(set(other), {"antigravity-cli", "tripo-cli"})

    def test_resolve_ranks_only_santaclaude_store(self) -> None:
        self.rpc("learn_skill", {"skill_id": "tripo-cli", "skill_md": md("tripo-cli")})
        ids = [s["id"] for s in self.rpc("resolve", {"query": "antigravity cli tripo", "limit": 5})["skills"]]
        self.assertEqual(ids, ["tripo-cli"])

    def test_forget_skill_removes_from_santaclaude_only(self) -> None:
        self.rpc("learn_skill", {"skill_id": "tripo-cli", "skill_md": md("tripo-cli")})
        res = self.rpc("forget_skill", {"skill_id": "tripo-cli"})
        self.assertTrue(res["removed"])
        self.assertEqual(self.rpc("resolve", {"query": "tripo", "limit": 5})["skills"], [])
        self.assertIn("tripo-cli", {s["id"] for s in self.store.list_client_skills("other-agent")})

    def test_ranker_failure_injects_nothing(self) -> None:
        # Regression: the fallback scored every candidate 1.0, which beat the client's minScore (0.52)
        self.rpc("learn_skill", {"skill_id": "tripo-cli", "skill_md": md("tripo-cli")})
        core = CentralResolverCore(store=self.store, ranker=BrokenRanker(), registry={})
        res = core.handle(None, "resolve", {"query": "tripo", "limit": 1})
        self.assertEqual(res["skills"], [])
        self.assertEqual(res["degraded"], "ranker_error")

    def assertRejected(self, skill_id: str, skill_md: str) -> None:
        res = self.rpc("learn_skill", {"skill_id": skill_id, "skill_md": skill_md})
        self.assertIsInstance(res, CoreError)
        self.assertEqual(res.status_code, 400)
        self.assertNotIn(skill_id, {s["id"] for s in self.store.list_client_skills("santaclaude")})

    def test_learn_skill_rejects_secret(self) -> None:
        # Regression: learn_skill skipped the secret scan inventory_put applies
        self.assertRejected("leaky", md("leaky") + "token: " + "ghp_" + "A1b2C3d4" * 4 + "\n")

    def test_learn_skill_rejects_oversized_body(self) -> None:
        self.assertRejected("huge", md("huge") + "x" * (300 * 1024))

    def test_learn_skill_rejects_unsafe_id(self) -> None:
        self.assertRejected("../escape", md("escape"))


def companion(rel_path: str, content: bytes) -> dict:
    return {"rel_path": rel_path, "content_base64": base64.b64encode(content).decode("ascii")}


class LearnSkillCompanionTests(unittest.TestCase):
    """learn_skill uploads a skill's whole folder and export hands it back.

    Regression: learn_skill accepted companion_files but stored only SKILL.md, so a staged
    skill reached the worker without the scripts it tells the worker to run.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CentralSkillStore(Path(self.tmp.name) / "s.db")
        self.core = CentralResolverCore(store=self.store, ranker=PassThroughRanker(),
                                        registry={"hermes-token": {"client_id": "hermes", "profile": "default",
                                                                   "read_allowed": True, "write_allowed": True}})

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def learn(self, files):
        return self.core.handle(None, "learn_skill", {"skill_id": "render", "skill_md": md("render"),
                                                      "companion_files": files})

    def exported(self, owner="santaclaude"):
        res = self.core.handle(None, "export", {"skill_id": "render", "owner_client_id": owner})
        return {cf["rel_path"]: base64.b64decode(cf["content_base64"]) for cf in res["companion_files"]}

    def test_learn_skill_stores_companions_and_export_returns_them(self) -> None:
        png = bytes(range(256))
        res = self.learn([companion("scripts/render_ui.sh", b"#!/bin/sh\necho hi\n"),
                          companion("assets/frame.png", png)])
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["companion_count"], 2)
        self.assertEqual(self.exported(), {"scripts/render_ui.sh": b"#!/bin/sh\necho hi\n", "assets/frame.png": png})

    def test_relearn_replaces_the_whole_companion_set(self) -> None:
        self.learn([companion("scripts/a.sh", b"a"), companion("scripts/b.sh", b"b")])
        self.learn([companion("scripts/b.sh", b"b2")])
        self.assertEqual(self.exported(), {"scripts/b.sh": b"b2"})

    def test_forget_then_relearn_leaves_no_stale_companions(self) -> None:
        self.learn([companion("scripts/a.sh", b"a")])
        self.assertTrue(self.core.handle(None, "forget_skill", {"skill_id": "render"})["removed"])
        self.learn([])
        self.assertEqual(self.exported(), {})

    def assertLearnRejected(self, files) -> None:
        res = self.learn(files)
        self.assertIsInstance(res, CoreError)
        self.assertEqual(res.status_code, 400)
        self.assertNotIn("render", {s["id"] for s in self.store.list_client_skills("santaclaude")})

    def test_rejects_secret_in_companion(self) -> None:
        self.assertLearnRejected([companion("scripts/env.sh", b"export GH=ghp_" + b"A1b2C3d4" * 4 + b"\n")])

    def test_rejects_traversal_path(self) -> None:
        self.assertLearnRejected([companion("../escape.sh", b"x")])

    def test_rejects_sensitive_file(self) -> None:
        self.assertLearnRejected([companion("scripts/.env", b"A=1")])

    def test_rejects_malformed_base64(self) -> None:
        self.assertLearnRejected([{"rel_path": "scripts/a.sh", "content_base64": "not base64!"}])

    def test_inventory_put_still_stores_companions(self) -> None:
        # inventory_put shares the companion parser with learn_skill
        res = self.core.handle("hermes-token", "inventory_put", {"expected_generation": 0, "skills": [
            {"skill_id": "render", "skill_md": md("render"), "companion_files": [companion("scripts/a.sh", b"a")]}]})
        self.assertEqual(res["new_generation"], 1)
        self.assertEqual(self.exported(owner="hermes"), {"scripts/a.sh": b"a"})


if __name__ == "__main__":
    unittest.main()
