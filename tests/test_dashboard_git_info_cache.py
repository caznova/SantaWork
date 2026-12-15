"""Git metadata cache exercises the real dashboard against disposable repositories."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import pytest

_tmp_home = tempfile.TemporaryDirectory()
SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
with mock.patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location("dashboard_server_git_cache", SERVER)
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(srv, "SANTA_ROOT", tmp_path)
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()
    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (tmp_path / "tracked").write_text("one\n")
    git("add", "tracked")
    git("commit", "-qm", "initial")
    return tmp_path, git


def test_unchanged_spawns_no_more_git(repo):
    with mock.patch.object(srv.subprocess, "check_output", wraps=subprocess.check_output) as calls:
        first = srv.get_git_info()
        assert calls.call_count == 3
        second = srv.get_git_info()
        assert second == first
        assert calls.call_count == 3, "unchanged second call must spawn zero git processes"


@pytest.mark.parametrize("worktree", [False, True])
def test_commit_checkout_stage_and_packed_refs_invalidate(repo, monkeypatch, worktree):
    root, git = repo
    if worktree:
        root = root / "linked"
        git("worktree", "add", "-b", "linked", str(root))
        monkeypatch.setattr(srv, "SANTA_ROOT", root)
    def run(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True).strip()
    first = srv.get_git_info()
    (root / "tracked").write_text("two\n")
    run("add", "tracked")
    assert srv.get_git_info()["dirty"] is True
    run("commit", "-qm", "second")
    committed = srv.get_git_info()
    assert committed["head"] != first["head"]
    assert committed["dirty"] is False
    run("pack-refs", "--all", "--prune")
    assert srv.get_git_info() == committed
    run("checkout", "--detach", "HEAD~1")
    assert srv.get_git_info()["head"] == first["head"]
    assert srv.get_git_info()["branch"] == "detached"


def test_max_age_refreshes_unstaged_changes(repo):
    root, _ = repo
    with mock.patch.object(srv.time, "monotonic", return_value=100) as clock:
        assert srv.get_git_info()["dirty"] is False
        (root / "tracked").write_text("unstaged\n")
        assert srv.get_git_info()["dirty"] is False
        clock.return_value = 131
        with mock.patch.object(srv.subprocess, "check_output", wraps=subprocess.check_output) as calls:
            assert srv.get_git_info()["dirty"] is True
            assert calls.call_count == 3


def test_slow_refresh_cannot_overwrite_newer_result(repo):
    root, git = repo
    entered, release = threading.Event(), threading.Event()
    real_read = srv._read_git_info
    def slow_read():
        result = real_read()
        if threading.current_thread().name.startswith("slow"):
            entered.set()
            assert release.wait(5)
        return result
    with mock.patch.object(srv, "_read_git_info", side_effect=slow_read):
        with ThreadPoolExecutor(1, thread_name_prefix="slow") as pool:
            future = pool.submit(srv.get_git_info)
            try:
                assert entered.wait(5)
                assert srv._git_info_lock.acquire(timeout=0.5), "lock held across git subprocesses"
                srv._git_info_lock.release()
                (root / "tracked").write_text("new commit\n")
                git("add", "tracked")
                git("commit", "-qm", "new")
                current = srv.get_git_info()
            finally:
                release.set()
            assert future.result(timeout=5)["head"] != current["head"]
    with mock.patch.object(srv.subprocess, "check_output", wraps=subprocess.check_output) as calls:
        assert srv.get_git_info() == current
        assert calls.call_count == 0
