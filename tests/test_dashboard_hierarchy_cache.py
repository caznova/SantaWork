"""Regression: /api/hierarchy recomputed get_hierarchy() on every poll and serialized on _db_lock, so the
Boss band (polling every 3 s from every open session) timed out (39 s measured, 511 BrokenPipeErrors).

The route must serve a snapshot immediately and refresh it with ONE single-flight background thread on content change or the 30-second age limit; a failing refresh keeps the last good snapshot and surfaces `error` until the next success.
"""
from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

# server.py creates ~/.santaclaude/events.db at import; point HOME at a throwaway dir first.
# HOME is restored right after import: leaving it hijacked pollutes every later module
# (Path.home() is called at runtime by pipeline_files() etc.).
_tmp_home = tempfile.TemporaryDirectory()
_prev_home = os.environ.get("HOME")
os.environ["HOME"] = _tmp_home.name

SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
spec = importlib.util.spec_from_file_location("dashboard_server_hierarchy_cache", SERVER)
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

if _prev_home is not None:
    os.environ["HOME"] = _prev_home

FAKE_BASE = 5_000_000.0  # generated_at values, far from any real epoch


class CountingFake:
    """Stand-in for get_hierarchy: distinct generated_at per call, optional failure mode."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls = 0
        self.fail: str | None = None

    def __call__(self) -> dict:
        with self.lock:
            self.calls += 1
            n = self.calls
            err = self.fail
        time.sleep(0.3)  # a real compute takes seconds; 0.3 s keeps the tests quick but racy enough
        if err:
            raise RuntimeError(err)
        return {"projects": [], "window_s": srv.GRAPH_WINDOW_S, "generated_at": FAKE_BASE + n}


class HierarchyCacheTests(unittest.TestCase):
    """hierarchy_snapshot must serve instantly, single-flight its refresh, and never drop the last good body."""

    def setUp(self) -> None:
        self.fake = CountingFake()
        self.patcher = mock.patch.object(srv, "get_hierarchy", self.fake)
        self.patcher.start()
        self.key_patch = mock.patch.object(srv, "_hier_change_key", return_value=("fixture",), create=True)
        self.key_patch.start()
        with srv._hier_lock:
            srv._hier_snapshot = None
            srv._hier_at = 0.0
            srv._hier_refreshing = False
            srv._hier_error = None
            srv._hier_error_logged.clear()
        self.t0 = srv.time.time()

    def tearDown(self) -> None:
        self.patcher.stop()
        self.key_patch.stop()

    def wait_refresh(self, want_calls: int, timeout: float = 5.0) -> None:
        """Until the fake has been called `want_calls` times AND the background refresh that caused it is over."""
        deadline = time.monotonic() + timeout
        while True:
            with self.fake.lock:
                calls = self.fake.calls
            refreshing = srv._hier_refreshing
            if calls >= want_calls and not refreshing:
                return
            if time.monotonic() > deadline:
                self.fail(f"refresh not done: fake called {calls}x (want {want_calls}), refreshing={refreshing}")
            time.sleep(0.01)

    def generated(self, resp: dict) -> float:
        return resp["generated_at"]

    def test_a_first_request_computes_once_then_ttl_reuses_it(self) -> None:
        r1 = srv.hierarchy_snapshot(now=self.t0)
        self.assertEqual(self.generated(r1), FAKE_BASE + 1)
        self.assertEqual(self.fake.calls, 1)
        self.assertIn("cached_at", r1)
        self.assertEqual(r1["stale_s"], round(self.t0 - r1["cached_at"], 1))

        r2 = srv.hierarchy_snapshot(now=self.t0 + 1.0)   # inside the 2 s TTL: same body, no compute
        r3 = srv.hierarchy_snapshot(now=self.t0 + 1.9)
        self.assertEqual(self.generated(r2), FAKE_BASE + 1)
        self.assertEqual(self.generated(r3), FAKE_BASE + 1)
        self.assertEqual(self.fake.calls, 1)

    def test_b_stale_request_serves_old_body_at_once_and_refreshes_single_flight(self) -> None:
        srv.hierarchy_snapshot(now=self.t0)              # warm: fake call #1
        stale_now = self.t0 + 31.0                       # far past HIERARCHY_TTL_S

        t = time.perf_counter()
        r1 = srv.hierarchy_snapshot(now=stale_now)       # kicks off the background refresh, returns the old body
        self.assertLess(time.perf_counter() - t, 0.1)
        self.assertEqual(self.generated(r1), FAKE_BASE + 1)

        barrier = threading.Barrier(5)
        results: list[tuple[float, float]] = []

        def poll() -> None:
            barrier.wait()
            s = time.perf_counter()
            r = srv.hierarchy_snapshot(now=stale_now)
            results.append((self.generated(r), time.perf_counter() - s))

        threads = [threading.Thread(target=poll) for _ in range(5)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual([g for g, _ in results], [FAKE_BASE + 1] * 5)   # every poller got the old body
        self.assertTrue(all(e < 0.1 for _, e in results), results)       # none of them waited for a compute

        self.wait_refresh(2)                             # exactly ONE extra compute despite 6 concurrent pollers
        self.assertEqual(self.fake.calls, 2)

        r2 = srv.hierarchy_snapshot()                    # now within the new snapshot's TTL
        self.assertEqual(self.generated(r2), FAKE_BASE + 2)

    def test_c_failed_refresh_keeps_last_good_body_and_error_clears_on_success(self) -> None:
        srv.hierarchy_snapshot(now=self.t0)              # warm: fake call #1, good snapshot
        stale_now = self.t0 + 31.0
        self.fake.fail = "boom"

        r1 = srv.hierarchy_snapshot(now=stale_now)       # triggers the failing refresh, still serves the good body
        self.assertEqual(self.generated(r1), FAKE_BASE + 1)
        self.assertNotIn("error", r1)
        self.wait_refresh(2)
        srv._hier_attempt_at = time.monotonic() - srv.HIERARCHY_TTL_S

        r2 = srv.hierarchy_snapshot(now=stale_now)       # error is now visible on the served copy
        self.assertEqual(self.generated(r2), FAKE_BASE + 1)              # last good snapshot survived
        self.assertEqual(r2["error"], "RuntimeError: boom")
        self.assertEqual(len(srv._hier_error_logged), 1)                 # logged once per distinct message
        self.wait_refresh(3)                             # this call re-armed the refresh; it fails the same way
        self.assertEqual(len(srv._hier_error_logged), 1)

        self.fake.fail = None
        srv._hier_attempt_at = time.monotonic() - srv.HIERARCHY_TTL_S
        r3 = srv.hierarchy_snapshot(now=stale_now)       # still the old body, refresh armed again
        self.assertEqual(self.generated(r3), FAKE_BASE + 1)
        self.wait_refresh(4)                             # this one succeeds: call #4 is the new snapshot body

        r4 = srv.hierarchy_snapshot()                    # successful refresh swapped the new body in
        self.assertEqual(self.generated(r4), FAKE_BASE + 4)
        self.assertNotIn("error", r4)
        self.assertIsNone(srv._hier_error)


class HierarchyRouteTests(unittest.TestCase):
    """The real HTTP route must answer 200 with projects/cached_at/stale_s, served from the cache."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = srv._ThreadedServer(("127.0.0.1", 0), srv.SantaDashboardHandler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self) -> None:
        self.fake = CountingFake()
        self.patcher = mock.patch.object(srv, "get_hierarchy", self.fake)
        self.patcher.start()
        self.key_patch = mock.patch.object(srv, "_hier_change_key", return_value=("fixture",), create=True)
        self.key_patch.start()
        with srv._hier_lock:
            srv._hier_snapshot = None
            srv._hier_at = 0.0
            srv._hier_refreshing = False
            srv._hier_error = None
            srv._hier_error_logged.clear()

    def tearDown(self) -> None:
        self.patcher.stop()
        self.key_patch.stop()

    def get_hierarchy(self) -> tuple[int, dict]:
        with urllib.request.urlopen(self.base + "/api/hierarchy", timeout=10) as r:
            return r.status, json.loads(r.read())

    def test_route_returns_200_with_cached_body_and_metadata(self) -> None:
        status, data = self.get_hierarchy()
        self.assertEqual(status, 200)
        self.assertEqual(data["projects"], [])
        self.assertIn("cached_at", data)
        self.assertIn("stale_s", data)
        self.assertEqual(data["generated_at"], FAKE_BASE + 1)

        status2, data2 = self.get_hierarchy()            # second poll inside the TTL: same body, no recompute
        self.assertEqual(status2, 200)
        self.assertEqual(data2["generated_at"], FAKE_BASE + 1)
        self.assertEqual(self.fake.calls, 1)


class PipelineReadCacheTests(unittest.TestCase):
    """Pipeline JSON files must be parsed once per stat change, never retain finished live_log bloat, and never mutate cached dicts."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.pipelines_dir = self.home / ".santaclaude" / "pipelines"
        self.pipelines_dir.mkdir(parents=True)
        self.prev_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        with srv._pipeline_cache_lock:
            srv._hier_pipelines.clear()
        with srv._history_cache_lock:
            srv._history_states.clear()

    def tearDown(self) -> None:
        if self.prev_home is not None:
            os.environ["HOME"] = self.prev_home
        else:
            os.environ.pop("HOME", None)
        with srv._pipeline_cache_lock:
            srv._hier_pipelines.clear()
        with srv._history_cache_lock:
            srv._history_states.clear()
        self.tmp.cleanup()

    def _write_pipeline(self, name: str, payload: dict) -> Path:
        p = self.pipelines_dir / f"{name}.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        return p

    def test_shared_cache_parses_once_and_strips_finished_live_log(self) -> None:
        pipe = self._write_pipeline("pipe_shared", {
            "pipelineId": "pipe_shared",
            "name": "Shared Cache Test",
            "status": "running",
            "runner_pid": os.getpid(),
            "session_id": "sess-12345678",
            "cwd": str(self.home),
            "tasks": [
                {"id": "done-1", "title": "Finished", "status": "completed", "live_log": ["x" * 10000]},
                {"id": "fail-1", "title": "Failed", "status": "failed", "live_log": ["y" * 10000]},
                {"id": "run-1", "title": "Active", "status": "running", "live_log": ["alive line"]},
            ],
        })
        orig_read = srv._read_json
        reads: list[Path] = []

        def counting_read(path: Path):
            reads.append(path)
            return orig_read(path)

        with mock.patch.object(srv, "_read_json", side_effect=counting_read):
            srv._hier_change_key()
            live = srv.running_workers()
            cards = srv._load_pipeline_cards(pipe, time.time())
            cards_again = srv._load_pipeline_cards(pipe, time.time())

        self.assertEqual([p for p in reads if p == pipe], [pipe])
        self.assertIn(("sess-12345678", "run-1"), live)
        self.assertEqual([c["id"] for c in cards], ["run-1"])
        self.assertEqual(cards[0]["live_log"], ["alive line"])
        self.assertEqual(cards[0]["pipeline_id"], "pipe_shared")
        self.assertEqual(cards_again[0]["pipeline_id"], "pipe_shared")

        cached_tasks = {t["id"]: t for t in srv._hier_pipelines[pipe][1]["tasks"]}
        self.assertNotIn("live_log", cached_tasks["done-1"])
        self.assertNotIn("live_log", cached_tasks["fail-1"])
        self.assertEqual(cached_tasks["run-1"]["live_log"], ["alive line"])
        # _load_pipeline_cards must copy task dicts instead of mutating cached entries in place.
        self.assertNotIn("pipeline_id", cached_tasks["run-1"])
        self.assertNotIn("worktree_exists", cached_tasks["run-1"])

    def test_file_update_invalidates_shared_and_history_caches_without_leaking_versions(self) -> None:
        pipe = self._write_pipeline("pipe_mut", {
            "pipelineId": "pipe_mut",
            "name": "Mutating",
            "status": "running",
            "runner_pid": os.getpid(),
            "session_id": "sess-mut",
            "tasks": [
                {"id": "t1", "title": "Step 1", "status": "running", "prompt": "big prompt", "live_log": ["line 1"]},
            ],
        })
        self.assertEqual(len(srv._load_pipeline_cards(pipe, time.time())), 1)

        st1 = pipe.stat()
        h1 = srv._history_state(pipe.resolve(), st1.st_mtime_ns, st1.st_size)
        self.assertNotIn("live_log", h1["tasks"][0])
        self.assertNotIn("prompt", h1["tasks"][0])
        self.assertEqual(len(srv._history_states), 1)

        # Rewrite pipeline with updated status and different size -> invalidates both caches cleanly.
        self._write_pipeline("pipe_mut", {
            "pipelineId": "pipe_mut",
            "name": "Mutating",
            "status": "completed",
            "runner_pid": os.getpid(),
            "session_id": "sess-mut",
            "tasks": [
                {"id": "t1", "title": "Step 1 completed", "status": "completed", "prompt": "big prompt v2", "live_log": ["done"]},
            ],
        })
        self.assertEqual(srv._load_pipeline_cards(pipe, time.time()), [])
        self.assertEqual(srv.running_workers(), set())

        st2 = pipe.stat()
        h2 = srv._history_state(pipe.resolve(), st2.st_mtime_ns, st2.st_size)
        self.assertEqual(h2["status"], "completed")
        self.assertNotIn("live_log", h2["tasks"][0])
        self.assertNotIn("prompt", h2["tasks"][0])
        # Updating the same pipeline path replaces its entry instead of accumulating old snapshots.
        self.assertEqual(len(srv._history_states), 1)


if __name__ == "__main__":
    unittest.main()
