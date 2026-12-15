"""Regression: get_projects() / project_name() forked 1-2 `git rev-parse` per events row on every call.

Old behaviour (dashboard/server.py): get_projects() called _git_root() for every (cwd, source_app) row with no
cache (duplicate cwd rows re-probed, every poll re-probed everything), and project_name() kept a forever-cache
in a separate dict that get_projects() never filled. Now a shared TTL cache (_cached_git_root, ROOT_CACHE_TTL_S)
makes a cold pass cost <= 1 _git_root per distinct path, a warm pass 0, and expires negatives/positives.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

# server.py creates ~/.santaclaude/events.db at import; HOME is restored right after import (see neighbours).
_tmp_home = tempfile.TemporaryDirectory()
_prev_home = os.environ.get("HOME")
os.environ["HOME"] = _tmp_home.name
SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
spec = importlib.util.spec_from_file_location("dashboard_server_projects_cache", SERVER)
srv = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(srv)
finally:  # restore on every exit, including an import error (and when HOME was originally unset)
    if _prev_home is None:
        os.environ.pop("HOME", None)
    else:
        os.environ["HOME"] = _prev_home

REAL_GIT, REAL_GIT_ROOT, REAL_MONO = srv._git, srv._git_root, time.monotonic

def init_repo(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(p)], check=True, capture_output=True)

class ProjectsRootCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.home = base / "home"
        self.cwds: list[str] = []
        for r in range(3):  # 3 real repos x (root + 4 subdirs) = 15 distinct cwds
            repo = base / f"repo{r}"
            init_repo(repo)
            for sub in ("", "a", "a/b", "c", "d"):
                (repo / sub).mkdir(parents=True, exist_ok=True)
                self.cwds.append(str(repo / sub))
        for i in range(15):  # 15 plain non-git dirs
            (base / f"plain{i}").mkdir()
            self.cwds.append(str(base / f"plain{i}"))
        init_repo(self.home / "projects" / "legacyrepo")  # legacy rows: cwd NULL -> ~/projects/<source_app>
        with srv._db_lock, srv._db() as conn:
            conn.execute("DELETE FROM events")
            now = time.time()
            for c in self.cwds:  # duplicate cwd rows: same cwd under two source_apps survive GROUP BY
                for app in ("appA", "appB"):
                    conn.execute("INSERT INTO events (ts, event_type, source_app, cwd) VALUES (?,?,?,?)", (now, "x", app, c))
            for app in ("legacyrepo", "ghost"):
                conn.execute("INSERT INTO events (ts, event_type, source_app, cwd) VALUES (?,?,?,NULL)", (now, "x", app))
        self.distinct = len(self.cwds) + 2  # + legacy repo path + nonexistent ghost path
        self.root_calls: list[str] = []  # root resolutions (_git_root); each forks 1-2 `git` subprocesses
        self.git_calls = 0               # actual `git` subprocesses (_git)
        self.offset = 0.0
        self.addCleanup(self.tmp.cleanup)
        for p in (mock.patch.dict(os.environ, {"HOME": str(self.home)}),
                  mock.patch.object(srv, "_git", self._git),
                  mock.patch.object(srv, "_git_root", self._git_root),
                  # monotonic = real + offset, so subprocess/threading timeouts stay sane while TTL can be jumped
                  mock.patch.object(srv.time, "monotonic", lambda: REAL_MONO() + self.offset)):
            self.addCleanup(p.stop)  # register before start so a failing start cannot leak earlier patches
            p.start()
        srv._root_cache.clear()

    def _git(self, args, cwd, timeout=2.5):
        self.git_calls += 1
        return REAL_GIT(args, cwd, timeout)

    def _git_root(self, path):
        self.root_calls.append(path)
        return REAL_GIT_ROOT(path)

    def expire(self) -> None:
        self.offset += getattr(srv, "ROOT_CACHE_TTL_S", 600) + 1

    def uncached(self) -> list[dict]:
        """Reference result: every lookup goes straight to the real _git_root."""
        srv._root_cache.clear()
        with mock.patch.object(srv, "_cached_git_root", REAL_GIT_ROOT, create=True):  # old code: uses _git_root directly
            res = srv.get_projects()
        srv._root_cache.clear()
        return res

    def test_cold_probes_each_path_once_warm_probes_nothing_and_results_match_uncached(self) -> None:
        want = self.uncached()
        self.root_calls.clear(); self.git_calls = 0
        t0 = time.perf_counter(); cold = srv.get_projects(); t_cold = time.perf_counter() - t0
        cold_roots, cold_git = list(self.root_calls), self.git_calls
        self.root_calls.clear(); self.git_calls = 0
        t0 = time.perf_counter(); warm = srv.get_projects(); t_warm = time.perf_counter() - t0
        print(f"\n[projects cache] distinct={self.distinct} cold: {t_cold*1000:.0f} ms, {len(cold_roots)} root lookups, "
              f"{cold_git} git calls | warm: {t_warm*1000:.1f} ms, {len(self.root_calls)} root lookups, {self.git_calls} git calls")
        # Old code: 2 rows per cwd -> ~62 _git_root calls cold (> 32 distinct), and the same again warm.
        self.assertLessEqual(len(cold_roots), self.distinct)
        self.assertEqual(len(cold_roots), len(set(cold_roots)))  # no path probed twice
        self.assertLessEqual(cold_git, 2 * self.distinct)
        self.assertEqual((self.root_calls, self.git_calls), ([], 0))
        self.assertEqual(cold, want)
        self.assertEqual(warm, want)
        self.expire()
        self.assertEqual(srv.get_projects(), want)
        self.assertEqual(len(self.root_calls), self.distinct)
        self.assertEqual(self.git_calls, cold_git)
        self.assertEqual({p["name"] for p in want} - {srv.SANTA_ROOT.name}, {"repo0", "repo1", "repo2", "legacyrepo"})

    def test_project_name_shares_the_cache_filled_by_get_projects(self) -> None:
        srv.get_projects()
        self.root_calls.clear(); self.git_calls = 0
        self.assertEqual(srv.project_name(self.cwds[1], "fb"), "repo0")
        self.assertEqual(srv.project_name(self.cwds[-1], "fb"), "fb")  # plain dir -> fallback
        self.assertEqual((self.root_calls, self.git_calls), ([], 0))  # old: separate dict -> re-probes both

    def test_negative_entry_becomes_repo_after_ttl(self) -> None:
        plain = Path(self.cwds[-1])
        self.assertEqual(srv.project_name(str(plain), "fb"), "fb")
        init_repo(plain)
        self.expire()
        self.assertEqual(srv.project_name(str(plain), "fb"), plain.name)  # old: negative cached forever -> "fb"
        self.assertIn(plain.name, {p["name"] for p in srv.get_projects()})

    def test_deleted_repo_disappears_after_ttl(self) -> None:
        repo = Path(self.cwds[0])
        self.assertEqual(srv.project_name(str(repo), "fb"), "repo0")
        srv.get_projects()
        shutil.rmtree(repo)
        self.expire()
        self.assertEqual(srv.project_name(str(repo), "fb"), "fb")  # old: stale "repo0" forever
        self.assertNotIn("repo0", {p["name"] for p in srv.get_projects()})

    def test_concurrent_cold_lookups_of_one_path_run_one_probe(self) -> None:
        gate = threading.Event()
        def slow(path):
            self.root_calls.append(path)
            gate.wait(5)
            return REAL_GIT_ROOT(path)
        out: list = []
        with mock.patch.object(srv, "_git_root", slow):
            ts = [threading.Thread(target=lambda: out.append(srv._cached_git_root(self.cwds[0]))) for _ in range(8)]
            for t in ts: t.start()
            time.sleep(0.3); gate.set()
            for t in ts: t.join(10)
        self.assertEqual(len(self.root_calls), 1)
        self.assertEqual(len(out), 8)
        self.assertEqual(len(set(out)), 1)

    def test_probe_exception_releases_the_single_flight_slot(self) -> None:
        def boom(path):
            raise RuntimeError("git exploded")
        with mock.patch.object(srv, "_git_root", boom):
            with self.assertRaises(RuntimeError):
                srv._cached_git_root(self.cwds[0])
        out: list = []
        t = threading.Thread(target=lambda: out.append(srv._cached_git_root(self.cwds[0])))
        t.start(); t.join(5)
        self.assertFalse(t.is_alive(), "in-flight marker leaked: next lookup hangs")
        self.assertEqual(os.path.basename(out[0]), "repo0")  # failure was not cached as a negative

if __name__ == "__main__":
    unittest.main()
