"""SantaClaude JIT selection: every store skill is a candidate, Jev picks one or none, embeddings are the fallback.

Regressions:
- the LIKE + LIMIT 10 prefilter hid the right skill when the prompt shared no word with its name, or other
  names filled the 10 slots first ("deploy webapp ขึ้น VM ด้วย git" injected webapp-service-dev, because
  five github-* skills matched "git" and webapp-git-vm-deploy never reached the ranker)
- Jev's pick must survive with a choice probability below the embedding cutoff, and Jev "none" injects nothing
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from multi_client_resolver.central_core import CentralResolverCore  # noqa: E402
from multi_client_resolver.central_store import CentralSkillStore  # noqa: E402
from multi_client_resolver import jev_choice  # noqa: E402
from multi_client_resolver.jev_choice import NO_SKILL, JevChoiceSelector, JevUnavailable  # noqa: E402


def md(name: str, desc: str) -> str:
    return f"---\nname: {name}\ndescription: {desc}\n---\nbody {name}\n"


class BodyWordRanker:
    """Embedding stand-in: score 1.0 when every query word is in the body, else 0.1."""
    def __init__(self) -> None:
        self.calls = 0

    def rank(self, query, candidates, top_k=10):
        self.calls += 1
        words = query.lower().split()
        scored = [{"id": c["id"], "description": c["description"], "sha256": c["sha256"],
                   "score": 1.0 if all(w in c["skill_md"].lower() for w in words) else 0.1} for c in candidates]
        scored.sort(key=lambda r: (-r["score"], r["id"]))
        return scored[:top_k]


class FakeJev:
    """TypeSafe HTTP boundary: records requests, answers with a fixed choice (or raises)."""
    def __init__(self, choice=None, prob=0.9, error=None) -> None:
        self.choice, self.prob, self.error = choice, prob, error
        self.requests = []

    def __call__(self, url, body, headers, timeout_s):
        self.requests.append({"url": url, "body": json.loads(body), "headers": dict(headers), "timeout": timeout_s})
        if self.error:
            raise self.error
        return {"model": "jev-1.13.0", "answers": {"skill": {
            "type": "choice", "choice": self.choice, "probabilities": {self.choice: self.prob}, "confidence": 0.5}},
            "usage": {"input_tokens": 1, "output_tokens": 1}}


class JitSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CentralSkillStore(Path(self.tmp.name) / "s.db")
        for i in range(5):
            self.store.upsert_single_skill("santaclaude", f"github-{i}", f"github-{i}", md(f"github-{i}", "github work"))
        for name in ("webapp-service-dev", "webapp-backend-service", "webapp-worker-queue",
                     "webapp-public-api", "webapp-python-fastapi-backend", "webapp-core-system"):
            self.store.upsert_single_skill("santaclaude", name, name, md(name, "webapp service"))
        # 12th skill: sorts after the github-*/webapp-* rows that LIKE '%git%' / '%webapp%' matched first
        self.store.upsert_single_skill("santaclaude", "vm-rollout", "vm-rollout",
                                       md("vm-rollout", "deploy webapp to the VM with git pull"))
        self.ranker = BodyWordRanker()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def resolve(self, jev=None, query="deploy webapp git vm", warm=True):
        core = CentralResolverCore(store=self.store, ranker=self.ranker, registry={}, jev=jev)
        if warm:
            core.warm_ranker()  # production runs this on a thread at start
        return core.handle(None, "resolve", {"query": query, "limit": 1})

    def test_embedding_ranks_every_store_skill(self) -> None:
        # Old code: LIKE matched 11 github-*/webapp-* rows, LIMIT 10 cut vm-rollout before ranking
        res = self.resolve()
        self.assertEqual(res["selector"], "embedding")
        self.assertEqual([s["id"] for s in res["skills"]], ["vm-rollout"])
        self.assertEqual(res["skills"][0]["selector"], "embedding")

    def test_jev_pick_is_returned_with_its_probability(self) -> None:
        jev = FakeJev(choice="vm-rollout", prob=0.41)
        res = self.resolve(JevChoiceSelector("k", transport=jev))
        self.assertEqual(res["selector"], "jev_choice")
        self.assertEqual(res["skills"], [{"id": "vm-rollout", "description": "vm-rollout",
                                          "sha256": res["skills"][0]["sha256"], "score": 0.41,
                                          "selector": "jev_choice"}])
        # 12 store skills < top_k 20: all of them (by frontmatter description) plus the no-skill option
        q = jev.requests[0]["body"]["questions"]["skill"]
        self.assertEqual(q["type"], "choice")
        self.assertEqual(len(q["criteria"]), 13)
        self.assertEqual(q["criteria"]["vm-rollout"], "deploy webapp to the VM with git pull")
        self.assertIn(NO_SKILL, q["criteria"])
        self.assertEqual(jev.requests[0]["body"]["state"], {"user_message": "deploy webapp git vm"})
        self.assertEqual(jev.requests[0]["headers"]["Authorization"], "Bearer k")

    def test_jev_none_injects_nothing(self) -> None:
        res = self.resolve(JevChoiceSelector("k", transport=FakeJev(choice=NO_SKILL, prob=0.99)))
        self.assertEqual((res["selector"], res["skills"]), ("jev_choice", []))

    def test_jev_sees_only_the_embedding_top_k(self) -> None:
        # Regression: Jev got every store skill, so the request grew with the store and broke past 254 skills
        jev = FakeJev(choice="vm-rollout")
        res = self.resolve(JevChoiceSelector("k", transport=jev, top_k=3))
        self.assertEqual(res["selector"], "jev_choice")
        self.assertEqual(set(jev.requests[0]["body"]["questions"]["skill"]["criteria"]),
                         {"vm-rollout", "github-0", "github-1", NO_SKILL})  # embedding order, ties by id

    def test_cold_ranker_does_not_hold_up_jev(self) -> None:
        # Regression: right after a restart the first rank embeds every store body (~18 s for 34 skills),
        # so the top-k prefilter held every JIT turn past the hook's 1.5 s budget until warm-up finished
        jev = FakeJev(choice="vm-rollout")
        res = self.resolve(JevChoiceSelector("k", transport=jev, top_k=3), warm=False)
        self.assertEqual(res["selector"], "jev_choice")
        self.assertEqual(self.ranker.calls, 0)
        self.assertEqual(len(jev.requests[0]["body"]["questions"]["skill"]["criteria"]), 13)
        # Jev down while cold: the embedding fallback still ranks
        res = self.resolve(JevChoiceSelector("k", transport=FakeJev(error=JevUnavailable("http_503"))), warm=False)
        self.assertEqual((res["selector"], [s["id"] for s in res["skills"]]), ("embedding", ["vm-rollout"]))
        self.assertEqual(self.ranker.calls, 1)

    def test_jev_sees_every_skill_when_embeddings_are_down(self) -> None:
        class DownRanker:
            def rank(self, query, candidates, top_k=10):
                raise RuntimeError("embedding service unavailable")
        self.ranker = DownRanker()
        jev = FakeJev(choice="vm-rollout")
        res = self.resolve(JevChoiceSelector("k", transport=jev, top_k=3))
        self.assertEqual([s["id"] for s in res["skills"]], ["vm-rollout"])
        self.assertEqual(len(jev.requests[0]["body"]["questions"]["skill"]["criteria"]), 13)
        # and with Jev down too, nothing is injected
        res = self.resolve(JevChoiceSelector("k", transport=FakeJev(error=JevUnavailable("http_503"))))
        self.assertEqual((res["skills"], res["degraded"]), ([], "ranker_error"))

    def test_jev_failure_falls_back_to_embeddings_and_says_so(self) -> None:
        for jev in (FakeJev(error=JevUnavailable("transport_TimeoutError")),
                    FakeJev(choice="not-a-skill"),          # answer outside the options
                    FakeJev(choice=None)):                   # malformed answer
            res = self.resolve(JevChoiceSelector("k", transport=jev))
            self.assertEqual(res["selector"], "embedding")
            self.assertIn("jev_fallback", res)
            self.assertEqual([s["id"] for s in res["skills"]], ["vm-rollout"])

    def test_selector_repr_hides_key(self) -> None:
        self.assertNotIn("secret-key", repr(JevChoiceSelector("secret-key", transport=FakeJev())))


class KeyLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.key_file = Path(self.tmp.name) / "typesafe.key"
        self.key_file.write_text("file-key\n")
        self.saved = (os.environ.pop("TYPESAFE_API_KEY", None), jev_choice.keychain_key)
        jev_choice.keychain_key = lambda service: None  # headless host: Keychain unreachable

    def tearDown(self) -> None:
        env, jev_choice.keychain_key = self.saved
        if env is not None:
            os.environ["TYPESAFE_API_KEY"] = env
        self.tmp.cleanup()

    def cfg(self, **kw):
        return {"jev_choice": {"enabled": True, "key_file": str(self.key_file), **kw}}

    def test_key_file_mode_600_enables_jev(self) -> None:
        os.chmod(self.key_file, 0o600)
        self.assertIsInstance(jev_choice.from_config(self.cfg()), JevChoiceSelector)

    def test_group_readable_key_file_is_refused(self) -> None:
        os.chmod(self.key_file, 0o644)
        self.assertIsNone(jev_choice.from_config(self.cfg()))

    def test_disabled_or_keyless_means_embeddings_only(self) -> None:
        os.chmod(self.key_file, 0o600)
        self.assertIsNone(jev_choice.from_config({"jev_choice": {"enabled": False, "key_file": str(self.key_file)}}))
        self.assertIsNone(jev_choice.from_config(self.cfg(key_file=str(self.key_file) + ".missing")))

    def test_top_k_from_config(self) -> None:
        os.chmod(self.key_file, 0o600)
        self.assertEqual(jev_choice.from_config(self.cfg()).top_k, 20)
        self.assertEqual(jev_choice.from_config(self.cfg(top_k=5)).top_k, 5)
        for bad in (0, 255, "x"):
            self.assertIsNone(jev_choice.from_config(self.cfg(top_k=bad)))

    def test_unusable_ca_file_means_embeddings_only(self) -> None:
        os.chmod(self.key_file, 0o600)
        self.assertIsNone(jev_choice.from_config(self.cfg(ca_file=str(self.key_file) + ".missing.pem")))
        # the default (macOS system bundle when present) builds a working TLS context
        self.assertIsInstance(jev_choice.from_config(self.cfg()), JevChoiceSelector)


if __name__ == "__main__":
    unittest.main()
