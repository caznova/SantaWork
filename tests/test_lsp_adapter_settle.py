"""Regression tests for the typescript settle-poll in lsp_adapter.

tsserver answers requests from a still-loading project: measured on the remote
code-index snapshot, lsp_definition on an imported symbol returned the import
site ~0.3s after didOpen and the real declaration only after ~1s, so a single
early request silently resolved through the import. These tests drive the
adapter's REAL _run pipeline (snapshot copy, hash pinning, didOpen, request,
kill/reap) against a scripted language server (fake_ts_lsp.py) that reproduces
that early-answer behaviour deterministically."""
from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

APP_DIR = Path(__file__).resolve().parents[1] / "services" / "code-index" / "app"
sys.path.insert(0, str(APP_DIR))

import lsp_adapter  # noqa: E402  (path set above)

FAKE = Path(__file__).resolve().parent / "fake_ts_lsp.py"
MOD_TS = "src/mod.ts"
MOD_TEXT = "import { helper } from './helpers';\nconst x = helper();\n"
HELPERS_TEXT = "export function helper(): number {\n  return 1;\n}\n"


class SettleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # _open_root walks from "/" with O_NOFOLLOW, so the mirror must sit under a
        # symlink-free path: /var is a symlink to /private/var on macOS.
        base = Path(self._tmp.name).resolve()
        mirror = base / "mirror"
        (mirror / "src").mkdir(parents=True)
        (mirror / "src" / "mod.ts").write_text(MOD_TEXT)
        (mirror / "src" / "helpers.ts").write_text(HELPERS_TEXT)
        manifest = {MOD_TS: hashlib.sha256(MOD_TEXT.encode()).hexdigest(),
                    "src/helpers.ts": hashlib.sha256(HELPERS_TEXT.encode()).hexdigest()}
        self.pr = SimpleNamespace(project_id="t", worktree_id="main",
                                  mirror_dir=str(base))
        self.ready = {"generation": "g1", "mirror": str(mirror), "_lsp_hashes": manifest}
        saved = lsp_adapter.LSP_SERVERS["typescript"]["cmd"]
        lsp_adapter.LSP_SERVERS["typescript"]["cmd"] = [sys.executable, str(FAKE)]
        self.addCleanup(
            lambda: lsp_adapter.LSP_SERVERS["typescript"].__setitem__("cmd", saved))

    def test_definition_settles_past_the_early_import_site_answer(self) -> None:
        out = lsp_adapter.tool_definition(self.pr, dict(self.ready),
                                          {"path": MOD_TS, "line": 2, "col_utf16": 10})
        self.assertEqual(out["definitions"], [{
            "path": "src/helpers.ts", "start_line": 1, "start_col_utf16": 16,
            "end_line": 1, "end_col_utf16": 22,
            "file_sha256": out["definitions"][0]["file_sha256"]}])
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["dropped_out_of_scope_count"], 0)
        self.assertTrue(out["settle"]["stable"], out["settle"])
        self.assertGreaterEqual(out["settle"]["polls"], 2)

    def test_hover_settles_past_the_early_import_answer(self) -> None:
        out = lsp_adapter.tool_hover(self.pr, dict(self.ready),
                                     {"path": MOD_TS, "line": 2, "col_utf16": 10})
        self.assertEqual(out["hover"]["value"], "function helper(): number")
        self.assertTrue(out["hover_available"])
        self.assertTrue(out["settle"]["stable"], out["settle"])

    def test_first_answer_alone_is_not_trusted_even_when_repeated_early(self) -> None:
        # Two early agreeing answers inside the minimum span must NOT settle: the
        # poll only accepts stability after TS_SETTLE_MIN_SPAN_S has elapsed.
        import os
        old = os.environ.get("FAKE_TS_LSP_WRONG_N")
        os.environ["FAKE_TS_LSP_WRONG_N"] = "2"
        try:
            out = lsp_adapter.tool_definition(self.pr, dict(self.ready),
                                              {"path": MOD_TS, "line": 2, "col_utf16": 10})
        finally:
            if old is None:
                os.environ.pop("FAKE_TS_LSP_WRONG_N", None)
            else:
                os.environ["FAKE_TS_LSP_WRONG_N"] = old
        self.assertEqual(out["definitions"][0]["path"], "src/helpers.ts")
        self.assertTrue(out["settle"]["stable"], out["settle"])


if __name__ == "__main__":
    unittest.main()
