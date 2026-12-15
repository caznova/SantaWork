"""Cold-start budget tests for lsp_adapter (C# staged route, fake slow LSP).

The bug: a cold csharp-ls pays spawn + initialize + project load on EVERY
one-shot request. wait_ready() could report ready:false after its wait and
_run then STILL issued the real request, which blocked to the 35s wall
deadline and surfaced as a generic 503 after cleanup - past the client's
40s budget, so the CLI timed out blind and only an immediate manual retry
(warm OS caches) succeeded.

Contract now: the server answers WITHIN its wall budget on every path.
When the backend is not ready (readiness wait exhausted, or the deadline
fires during initialize), _run returns a clean
{"ready": False, "retry_after_s": ...} result without sending the request.
These tests drive the REAL _run pipeline against fake_slow_lsp.py with the
budgets shrunk to seconds."""
from __future__ import annotations

import hashlib
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

APP_DIR = Path(__file__).resolve().parents[1] / "services" / "code-index" / "app"
sys.path.insert(0, str(APP_DIR))

import lsp_adapter  # noqa: E402  (path set above)

FAKE = Path(__file__).resolve().parent / "fake_slow_lsp.py"
FLOW = "src/Flow.cs"
FLOW_TEXT = "namespace N {\n  class Flow {\n    Model Make() => null;\n  }\n}\n"
MODEL_TEXT = "namespace N {\n  public class Model {}\n}\n"
ARGS = {"path": FLOW, "line": 3, "col_utf16": 4}


class ReadyBudgetTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # _open_root walks from "/" with O_NOFOLLOW: mirror under a resolved path.
        base = Path(self._tmp.name).resolve()
        mirror = base / "mirror"
        (mirror / "src").mkdir(parents=True)
        (mirror / "src" / "Flow.cs").write_text(FLOW_TEXT)
        (mirror / "src" / "Model.cs").write_text(MODEL_TEXT)
        manifest = {FLOW: hashlib.sha256(FLOW_TEXT.encode()).hexdigest(),
                    "src/Model.cs": hashlib.sha256(MODEL_TEXT.encode()).hexdigest()}
        self.pr = SimpleNamespace(project_id="t", worktree_id="main",
                                  mirror_dir=str(base))
        self.ready = {"generation": "g1", "mirror": str(mirror),
                      "_lsp_hashes": manifest}
        self.log = base / "fake-requests.log"
        self.mode = "cold"

        # Shrink the budgets to seconds; production values are asserted below.
        self._saved_budget = (lsp_adapter.WALL_TIMEOUT_S,
                              getattr(lsp_adapter, "CLEANUP_RESERVE_S", None),
                              dict(getattr(lsp_adapter,
                                           "READY_WAIT_MAX_S_BY_BACKEND", {})),
                              lsp_adapter.READY_WAIT_MAX_S)
        lsp_adapter.WALL_TIMEOUT_S = 6
        lsp_adapter.CLEANUP_RESERVE_S = 2
        lsp_adapter.READY_WAIT_MAX_S_BY_BACKEND = {"csharp": 0.6}
        lsp_adapter.READY_WAIT_MAX_S = 0.6  # pre-fix name, same shrink

        # Route the staged csharp backend at the fake, bypassing pinned
        # operator binaries (their verification is covered elsewhere).
        ctx = lsp_adapter._ctx
        self._saved_ctx = {name: getattr(ctx, name) for name in (
            "load_operator_config", "select_context", "require_covered",
            "verify_backend", "recheck_backend", "backend_spec",
            "render_csharp", "reference_copies", "check_no_collision")}

        def backend_spec(name, cfg, home):
            return {"cmd": [sys.executable, str(FAKE)],
                    "env": {"FAKE_SLOW_LSP_MODE": self.mode,
                            "FAKE_SLOW_LSP_LOG": str(self.log),
                            "PATH": "/usr/bin:/bin"},
                    "init_options": {}, "ready": "diagnostics",
                    "target_framework": "net10.0"}

        ctx.load_operator_config = lambda *a, **k: {"backends": {}, "contexts": {}}
        ctx.select_context = lambda *a, **k: None
        ctx.require_covered = lambda *a, **k: None
        ctx.verify_backend = lambda *a, **k: {}
        ctx.recheck_backend = lambda *a, **k: None
        ctx.backend_spec = backend_spec
        ctx.render_csharp = lambda *a, **k: {}
        ctx.reference_copies = lambda *a, **k: {}
        ctx.check_no_collision = lambda *a, **k: None
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        (lsp_adapter.WALL_TIMEOUT_S, lsp_adapter.CLEANUP_RESERVE_S,
         lsp_adapter.READY_WAIT_MAX_S_BY_BACKEND,
         lsp_adapter.READY_WAIT_MAX_S) = self._saved_budget
        for name, fn in self._saved_ctx.items():
            setattr(lsp_adapter._ctx, name, fn)

    def _requests_seen(self) -> list:
        return self.log.read_text().split() if self.log.exists() else []

    def test_production_budgets_leave_room_for_cleanup_and_the_client(self) -> None:
        wall, reserve, ready = self._saved_budget[:3]
        # Backend work stops at wall-reserve so kill/reap + snapshot cleanup
        # still answer inside the wall; csharp/rust readiness (measured
        # ~2.7s idle, ~17s cold on remote server) fits with request time to spare.
        self.assertEqual((wall, reserve), (35, 5))
        for lang in ("csharp", "rust"):
            self.assertLessEqual(ready[lang] + 5, wall - reserve, lang)
        self.assertGreater(lsp_adapter.RETRY_AFTER_S, 0)

    def test_cold_backend_answers_ready_false_within_budget(self) -> None:
        self.mode = "cold"
        t0 = time.monotonic()
        out = lsp_adapter.tool_definition(self.pr, dict(self.ready), dict(ARGS))
        elapsed = time.monotonic() - t0
        self.assertIs(out["ready"], False, out)
        self.assertEqual(out["retry_after_s"], lsp_adapter.RETRY_AFTER_S)
        self.assertEqual(out["phase"], "readiness")
        self.assertEqual(out["language_server"], "csharp")
        self.assertIs(out["readiness"]["ready"], False)
        # Answered at the readiness budget, nowhere near the 6s wall.
        self.assertLess(elapsed, 4, f"took {elapsed:.2f}s")
        # The real request was NOT sent to a backend that isn't ready.
        self.assertNotIn("textDocument/definition", self._requests_seen())

    def test_hung_initialize_answers_ready_false_within_budget(self) -> None:
        self.mode = "hang-init"
        t0 = time.monotonic()
        out = lsp_adapter.tool_definition(self.pr, dict(self.ready), dict(ARGS))
        elapsed = time.monotonic() - t0
        self.assertIs(out["ready"], False, out)
        self.assertEqual(out["phase"], "initialize")
        # Backend deadline is wall-reserve=4s; cleanup must keep us < wall.
        self.assertLess(elapsed, 6, f"took {elapsed:.2f}s")
        self.assertNotIn("textDocument/definition", self._requests_seen())

    def test_warm_backend_answers_the_definition(self) -> None:
        self.mode = "warm"
        out = lsp_adapter.tool_definition(self.pr, dict(self.ready), dict(ARGS))
        self.assertIs(out["ready"], True, out)
        self.assertEqual(out["count"], 1)
        loc = out["definitions"][0]
        self.assertEqual((loc["path"], loc["start_line"], loc["start_col_utf16"]),
                         ("src/Model.cs", 2, 15))
        self.assertEqual(loc["position_check"], "verified")
        self.assertIn("textDocument/definition", self._requests_seen())


if __name__ == "__main__":
    unittest.main()
