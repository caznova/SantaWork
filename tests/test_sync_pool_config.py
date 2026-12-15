"""Tests for scripts/sync-pool-config.py.

The remote side is a LocalSide on a temp directory (the script's remote
abstraction); SshSide is exercised through a stub ``ssh`` executable that runs
the remote command locally, so the real command strings are executed.
"""
from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sync-pool-config.py"
spec = importlib.util.spec_from_file_location("sync_pool_config", SCRIPT)
assert spec is not None and spec.loader is not None
sync = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = sync
spec.loader.exec_module(sync)

NOW = 1_800_000_000
OLD = NOW - 1000
NEWER = NOW - 500


def cfg(tag: str) -> bytes:
    return json.dumps({"mode_routes": {"tag": tag}}).encode()


class Env:
    def __init__(self, root: Path) -> None:
        self.local_path = root / "local" / "santaclaude.json"
        self.remote_path = root / "remote" / "santaclaude.json"
        self.state = root / "state"
        self.local_path.parent.mkdir()
        self.remote_path.parent.mkdir()
        self.local = sync.LocalSide("mac", self.local_path)
        self.remote = sync.LocalSide("remote", self.remote_path)

    def put(self, path: Path, data: bytes, mtime: int) -> None:
        path.write_bytes(data)
        os.utime(path, (mtime, mtime))

    def run(self, **kw: Any) -> int:
        kw.setdefault("now", NOW)
        return sync.run(self.local, self.remote, self.state, **kw)

    def backups(self) -> list[Path]:
        return sorted((self.state / "backups").glob("*.json"))

    def log(self) -> str:
        return (self.state / "sync.log").read_text()


@pytest.fixture()
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def test_equal_hash_is_noop_even_with_different_mtime(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.put(env.local_path, cfg("a"), OLD)
    env.put(env.remote_path, cfg("a"), NEWER)
    assert env.run() == 0
    assert int(env.local_path.stat().st_mtime) == OLD
    assert int(env.remote_path.stat().st_mtime) == NEWER
    assert env.backups() == []
    assert "noop identical" in env.log()


def test_local_newer_overwrites_remote_with_backup_and_mtime(env: Env) -> None:
    env.put(env.local_path, cfg("local"), NEWER)
    env.put(env.remote_path, cfg("remote"), OLD)
    assert env.run() == 0
    assert env.remote_path.read_bytes() == cfg("local")
    assert int(env.remote_path.stat().st_mtime) == NEWER
    backups = env.backups()
    assert len(backups) == 1
    assert backups[0].name.startswith("remote-") and backups[0].name.endswith("Z.json")
    assert backups[0].read_bytes() == cfg("remote")
    assert env.local_path.read_bytes() == cfg("local")


def test_remote_newer_overwrites_local_with_backup_and_mtime(env: Env) -> None:
    env.put(env.local_path, cfg("local"), OLD)
    env.put(env.remote_path, cfg("remote"), NEWER)
    assert env.run() == 0
    assert env.local_path.read_bytes() == cfg("remote")
    assert int(env.local_path.stat().st_mtime) == NEWER
    backups = env.backups()
    assert len(backups) == 1 and backups[0].name.startswith("mac-")
    assert backups[0].read_bytes() == cfg("local")


def test_second_run_is_noop_after_sync(env: Env) -> None:
    env.put(env.local_path, cfg("local"), NEWER)
    env.put(env.remote_path, cfg("remote"), OLD)
    assert env.run() == 0
    lines_before = env.log().count("\n")
    assert env.run() == 0
    assert len(env.backups()) == 1
    assert env.log().splitlines()[-1].split(" ", 1)[1].startswith("noop identical")
    assert env.log().count("\n") == lines_before + 1


def test_backups_are_pruned_to_keep(env: Env) -> None:
    bdir = env.state / "backups"
    bdir.mkdir(parents=True)
    base = int(time.time()) - 100_000  # real clock: the new backup gets a real mtime
    for i in range(55):
        p = bdir / f"remote-old{i:03d}.json"
        p.write_text("{}")
        os.utime(p, (base + i, base + i))
    env.put(env.local_path, cfg("local"), NEWER)
    env.put(env.remote_path, cfg("remote"), OLD)
    assert env.run() == 0
    files = env.backups()
    assert len(files) == 50
    assert not (bdir / "remote-old000.json").exists()
    assert any(p.read_bytes() == cfg("remote") for p in files)


def test_invalid_winner_is_not_copied(env: Env) -> None:
    for bad in (b"{not json", b'{"other": 1}', b"[1, 2]"):
        env.put(env.local_path, bad, NEWER)
        env.put(env.remote_path, cfg("remote"), OLD)
        assert env.run() == 1
        assert env.remote_path.read_bytes() == cfg("remote")
        assert env.local_path.read_bytes() == bad
        assert env.backups() == []
        assert "invalid" in env.log()


def test_missing_remote_is_copied_without_backup(env: Env) -> None:
    env.put(env.local_path, cfg("local"), OLD)
    assert env.run() == 0
    assert env.remote_path.read_bytes() == cfg("local")
    assert int(env.remote_path.stat().st_mtime) == OLD
    assert env.backups() == []


def test_missing_local_is_copied_without_backup(env: Env) -> None:
    env.put(env.remote_path, cfg("remote"), OLD)
    assert env.run() == 0
    assert env.local_path.read_bytes() == cfg("remote")
    assert int(env.local_path.stat().st_mtime) == OLD
    assert env.backups() == []


def test_missing_invalid_source_not_copied(env: Env) -> None:
    env.put(env.remote_path, b"garbage", OLD)
    assert env.run() == 1
    assert not env.local_path.exists()


@pytest.mark.parametrize("fresh_side", ["local", "remote"])
def test_fresh_side_skips_everything(env: Env, fresh_side: str) -> None:
    env.put(env.local_path, cfg("local"), OLD)
    env.put(env.remote_path, cfg("remote"), OLD)
    fresh = env.local_path if fresh_side == "local" else env.remote_path
    env.put(fresh, cfg(fresh_side + "-fresh"), NOW - 1)
    before = (env.local_path.read_bytes(), env.remote_path.read_bytes())
    assert env.run() == 0
    assert (env.local_path.read_bytes(), env.remote_path.read_bytes()) == before
    assert env.backups() == []
    assert "skip" in env.log()


def test_equal_mtime_different_content_changes_nothing(env: Env) -> None:
    env.put(env.local_path, cfg("a"), OLD)
    env.put(env.remote_path, cfg("b"), OLD)
    assert env.run() == 1
    assert env.local_path.read_bytes() == cfg("a")
    assert env.remote_path.read_bytes() == cfg("b")


def test_log_never_contains_file_contents(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.put(env.local_path, cfg("SECRET-LOCAL"), NEWER)
    env.put(env.remote_path, cfg("SECRET-REMOTE"), OLD)
    env.run()
    out = capsys.readouterr().out + env.log()
    assert "SECRET" not in out and "mode_routes" not in out
    assert "overwrite mac -> remote" in out


def test_concurrent_run_is_skipped_by_flock(env: Env) -> None:
    env.put(env.local_path, cfg("local"), NEWER)
    env.put(env.remote_path, cfg("remote"), OLD)
    env.state.mkdir()
    with open(env.state / "sync.lock", "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert env.run() == 0
    assert env.remote_path.read_bytes() == cfg("remote")
    assert "lock" in env.log()
    assert env.run() == 0  # lock released, now it syncs
    assert env.remote_path.read_bytes() == cfg("local")


# ---- SshSide through a stub ssh ------------------------------------------

STUB = """#!/bin/sh
# stub ssh: records argv, then runs the remote command locally
printf '%s\\n' "$*" >> "$STUB_SSH_LOG"
[ -n "$STUB_SSH_FAIL" ] && { echo "ssh: connect timed out" >&2; exit 255; }
while [ "$1" = "-o" ]; do shift 2; done
shift  # host
exec sh -c "$1"
"""


@pytest.fixture()
def stub_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "bin" / "ssh"
    path.parent.mkdir()
    path.write_text(STUB)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("STUB_SSH_LOG", str(tmp_path / "ssh.log"))
    monkeypatch.delenv("STUB_SSH_FAIL", raising=False)
    return path


def ssh_env(env: Env, stub: Path) -> None:
    env.remote = sync.SshSide("remote", "remote-host", str(env.remote_path), connect_timeout=3, ssh_bin=str(stub))


def test_ssh_side_syncs_both_directions_and_uses_batchmode(env: Env, stub_ssh: Path, tmp_path: Path) -> None:
    ssh_env(env, stub_ssh)
    env.put(env.local_path, cfg("local"), NEWER)
    env.put(env.remote_path, cfg("remote"), OLD)
    assert env.run() == 0
    assert env.remote_path.read_bytes() == cfg("local")
    assert int(env.remote_path.stat().st_mtime) == NEWER
    assert env.backups()[0].read_bytes() == cfg("remote")
    assert env.run() == 0
    assert len(env.backups()) == 1
    argv_log = (tmp_path / "ssh.log").read_text()
    assert "BatchMode=yes" in argv_log and "ConnectTimeout=3" in argv_log

    env.put(env.remote_path, cfg("remote2"), NEWER + 100)
    assert env.run() == 0
    assert env.local_path.read_bytes() == cfg("remote2")
    assert int(env.local_path.stat().st_mtime) == NEWER + 100


def test_ssh_side_missing_remote_copied_with_spaces_in_path(env: Env, stub_ssh: Path, tmp_path: Path) -> None:
    env.remote_path = tmp_path / "re mote dir" / "sub" / "santaclaude.json"
    ssh_env(env, stub_ssh)
    env.put(env.local_path, cfg("local"), OLD)
    assert env.run() == 0
    assert env.remote_path.read_bytes() == cfg("local")
    assert int(env.remote_path.stat().st_mtime) == OLD


def test_ssh_failure_warns_nonzero_and_modifies_nothing(env: Env, stub_ssh: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ssh_env(env, stub_ssh)
    env.put(env.local_path, cfg("local"), NEWER)
    env.put(env.remote_path, cfg("remote"), OLD)
    monkeypatch.setenv("STUB_SSH_FAIL", "1")
    assert env.run() == 1
    assert env.local_path.read_bytes() == cfg("local")
    assert env.remote_path.read_bytes() == cfg("remote")
    assert int(env.remote_path.stat().st_mtime) == OLD
    assert env.backups() == []
    assert "WARN" in env.log()


def test_ssh_binary_missing_is_a_failure_not_a_crash(env: Env, tmp_path: Path) -> None:
    ssh_env(env, tmp_path / "does-not-exist")
    env.put(env.local_path, cfg("local"), OLD)
    assert env.run() == 1
    assert env.local_path.read_bytes() == cfg("local")
