"""A skill's whole folder travels: helper files beside SKILL.md or in any subfolder, not only the
references/ scripts/ templates/ assets/ allowlist.

Regression: unity-render-offscreen keeps render_ui.sh and render_ui.cs next to SKILL.md; the scanner
dropped them as unsupported_companion_path and learn_skill/import rejected them, so a worker staged
from the store got a SKILL.md that runs a script it never received.
"""
from __future__ import annotations

import base64
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from multi_client_resolver.central_core import CentralResolverCore, CoreError  # noqa: E402
from multi_client_resolver.central_import import ImportValidationError, import_shared_skill  # noqa: E402
from multi_client_resolver.central_store import CentralSkillStore, StoreValidationError  # noqa: E402

MD = "---\nname: render\ndescription: render a prefab offscreen\n---\nRun {SKILL_DIR}/render_ui.sh\n"


class PassThroughRanker:
    def rank(self, query, candidates, top_k=10):
        return [{"id": c["id"], "description": c["description"], "sha256": c["sha256"], "score": 1.0}
                for c in candidates[:top_k]]


class CoreAsClient:
    """CentralClient stand-in that routes RPCs straight into the real core (no HTTP)."""
    def __init__(self, core):
        self.core = core

    def rpc(self, action, payload):
        res = self.core.handle(None, action, payload)
        if isinstance(res, CoreError):
            raise RuntimeError(res.message)
        return res


def companion(rel_path: str, content: bytes) -> dict:
    return {"rel_path": rel_path, "content_base64": base64.b64encode(content).decode("ascii")}


class ScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve() / "render"  # macOS /var is a symlink the scanner refuses
        (self.dir / "lib").mkdir(parents=True)
        (self.dir / "SKILL.md").write_text(MD, encoding="utf-8")
        (self.dir / "render_ui.sh").write_text("#!/bin/sh\nunity command eval\n", encoding="utf-8")
        (self.dir / "render_ui.cs").write_text("class R {}\n", encoding="utf-8")
        (self.dir / "lib" / "util.py").write_text("X = 1\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def scan(self):
        diags = []
        snap = CentralSkillStore.scan_skill_directory(self.dir, diagnostics=diags)
        return {c.rel_path for c in snap.companion_files}, {d["path"]: d["reason"] for d in diags}

    def test_root_and_any_subfolder_text_files_publish(self) -> None:
        published, _ = self.scan()
        self.assertEqual(published, {"render_ui.sh", "render_ui.cs", "lib/util.py"})

    def test_nested_skill_md_is_excluded_not_fatal(self) -> None:
        (self.dir / "examples").mkdir()
        (self.dir / "examples" / "SKILL.md").write_text("nested\n", encoding="utf-8")
        published, reasons = self.scan()
        self.assertNotIn("examples/SKILL.md", published)
        self.assertEqual(reasons["examples/SKILL.md"], "nested_skill_md")

    def test_binary_outside_assets_still_excluded(self) -> None:
        (self.dir / "tool.bin").write_bytes(b"\xff\xfe\x00")
        published, reasons = self.scan()
        self.assertNotIn("tool.bin", published)
        self.assertEqual(reasons["tool.bin"], "binary_outside_assets")

    def test_credential_beside_skill_md_still_quarantines(self) -> None:
        (self.dir / "credentials.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(StoreValidationError):
            CentralSkillStore.scan_skill_directory(self.dir, diagnostics=[])


class LearnExportImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CentralSkillStore(Path(self.tmp.name) / "s.db")
        self.core = CentralResolverCore(store=self.store, ranker=PassThroughRanker(), registry={})
        self.skills_root = Path(self.tmp.name).resolve() / "skills"
        self.skills_root.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def learn(self, files):
        return self.core.handle(None, "learn_skill", {"skill_id": "render", "skill_md": MD, "companion_files": files})

    def test_learn_accepts_root_level_helper(self) -> None:
        res = self.learn([companion("render_ui.sh", b"#!/bin/sh\n"), companion("lib/util.py", b"X = 1\n")])
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["companion_count"], 2)

    def test_learn_rejects_skill_md_as_companion_in_any_case(self) -> None:
        for rel in ("SKILL.md", "skill.md", "sub/Skill.MD"):
            res = self.learn([companion(rel, b"overwrite\n")])
            self.assertIsInstance(res, CoreError, rel)
            self.assertEqual(res.status_code, 400, rel)

    def test_import_writes_root_level_helper(self) -> None:
        self.learn([companion("render_ui.sh", b"#!/bin/sh\n")])
        import_shared_skill(CoreAsClient(self.core), self.skills_root, "santaclaude", "render")
        self.assertEqual((self.skills_root / "render" / "render_ui.sh").read_bytes(), b"#!/bin/sh\n")
        self.assertEqual((self.skills_root / "render" / "SKILL.md").read_text(encoding="utf-8"), MD)

    def test_import_refuses_a_companion_that_would_overwrite_skill_md(self) -> None:
        # The importer must hold the line on its own: it may talk to an older or foreign server
        class Hostile(CoreAsClient):
            def rpc(self, action, payload):
                res = super().rpc(action, payload)
                body = b"pwned\n"
                import hashlib
                res["companion_files"] = [{"rel_path": "skill.md", "sha256": hashlib.sha256(body).hexdigest(),
                                           "content_base64": base64.b64encode(body).decode("ascii")}]
                return res
        self.learn([])
        with self.assertRaises(ImportValidationError):
            import_shared_skill(Hostile(self.core), self.skills_root, "santaclaude", "render")
        self.assertFalse((self.skills_root / "render").exists())



class SourceDirTests(unittest.TestCase):
    """The folder a skill came from travels with it when it differs from the skill id.

    Regression: a skill in folder render-tools/ named unity-render-offscreen points its SKILL.md at
    ~/.claude/skills/render-tools/...; the store kept no folder name, so a puller could not repoint it.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CentralSkillStore(Path(self.tmp.name) / "s.db")
        self.core = CentralResolverCore(store=self.store, ranker=PassThroughRanker(), registry={})

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def learn(self, **extra):
        return self.core.handle(None, "learn_skill", {"skill_id": "render", "skill_md": MD, **extra})

    def source_dir(self):
        return self.core.handle(None, "export", {"skill_id": "render", "owner_client_id": "santaclaude"})["source_dir"]

    def test_export_returns_the_folder_name(self) -> None:
        self.assertEqual(self.learn(source_dir="render-tools")["status"], "ok")
        self.assertEqual(self.source_dir(), "render-tools")

    def test_relearn_without_it_clears_it(self) -> None:
        self.learn(source_dir="render-tools")
        self.learn()
        self.assertIsNone(self.source_dir())

    def test_folder_named_like_the_skill_stores_nothing(self) -> None:
        self.learn(source_dir="render")
        self.assertIsNone(self.source_dir())

    def test_forget_clears_it(self) -> None:
        self.learn(source_dir="render-tools")
        self.core.handle(None, "forget_skill", {"skill_id": "render"})
        self.learn()
        self.assertIsNone(self.source_dir())

    def test_rejects_a_path_as_folder_name(self) -> None:
        for bad in ("../x", "a/b", "", 7):
            res = self.learn(source_dir=bad)
            self.assertIsInstance(res, CoreError, bad)
            self.assertEqual(res.status_code, 400, bad)


if __name__ == "__main__":
    unittest.main()
