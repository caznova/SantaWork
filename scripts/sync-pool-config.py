#!/usr/bin/env python3
"""Two-way sync of the live pool config between local and remote hosts.

The pool editor writes ``config/santawork.json`` (untracked, per host). This
script keeps the local copy and the remote copy converged. Run it locally,
by hand or from a LaunchAgent:

    python3 scripts/sync-pool-config.py
    python3 scripts/sync-pool-config.py --remote-host master --remote-path /abs/path.json

Host and paths are configurable with flags or the environment variables
SANTA_SYNC_LOCAL_PATH, SANTA_SYNC_REMOTE_HOST, SANTA_SYNC_REMOTE_PATH,
SANTA_SYNC_STATE_DIR.

Each run, under a local ``flock`` (a concurrent run exits 0 without acting):

1. Fetch mtime (nanosecond precision) and sha256 of both sides. The remote side is
   reached over ``ssh -o BatchMode=yes -o ConnectTimeout=N``; Python 3 is
   required on the remote host.
2. Equal hash: no-op, even if the mtimes differ.
3. One side missing: the other is copied over (no backup, nothing to lose).
4. Otherwise the side with the newer mtime wins. Equal mtime with different
   content cannot be decided: warn, exit nonzero, change nothing.
5. The winner must parse as a JSON object containing ``mode_routes``; an
   invalid winner is never copied (warn, exit nonzero, change nothing).
6. The loser is backed up to
   ``<state-dir>/backups/<host>-<UTC timestamp>.json`` (newest 50 kept across
   the directory), then replaced atomically (temp file + rename in the same
   directory) and given the winner's mtime, so the next run sees equal hashes
   and does nothing.

Safety rules:

* ssh failure (or any unreadable side): warning, exit 1, no modifications.
* A side modified less than 3 seconds ago (or with an mtime in the future) is
  treated as mid-write: the whole run is skipped (exit 0, retry next run).
* Contents are re-hashed when read; if a file changed between stat and read the
  run aborts instead of copying a torn view.

Limitations, by design:

* Simultaneous edits on both hosts: the older edit is overwritten. It is not
  merged. It survives only in the backup of the loser, so look there to
  recover it.
* "Newer" is decided by file mtimes taken from two different machines. NTP
  clock skew between local and remote hosts can therefore pick the wrong winner, or
  make a fresh edit look older than a stale one. Keep both hosts on NTP;
  backups are the safety net when it goes wrong.
* The remote install is atomic on the remote filesystem but the
  stat -> read -> install window is not locked across hosts; the post-install
  hash check reports (nonzero) if the result is not what was meant.

Every action is logged as one line to ``<state-dir>/sync.log`` and stdout. Log
lines never include file contents.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

try:  # Protocol is in typing from 3.8
    from typing import Protocol
except ImportError:  # pragma: no cover
    Protocol = object  # type: ignore[assignment,misc]

DEFAULT_LOCAL_PATH = "~/projects/SantaWork/config/santawork.json"
DEFAULT_REMOTE_HOST = "master"
DEFAULT_REMOTE_PATH = "~/projects/SantaWork/config/santawork.json"
DEFAULT_STATE_DIR = "~/.santawork/config-sync"
DEFAULT_CONNECT_TIMEOUT = 5
MIN_AGE_SECONDS = 3.0
KEEP_BACKUPS = 50
REQUIRED_KEY = "mode_routes"


class SideError(Exception):
    """A side could not be inspected, read or written (ssh down, I/O error)."""


@dataclass(frozen=True)
class FileInfo:
    mtime: int  # nanoseconds since epoch
    sha256: str


class Side(Protocol):
    """One copy of the config. Tests can substitute LocalSide on a temp dir."""

    name: str

    def stat(self) -> Optional[FileInfo]: ...

    def read(self) -> bytes: ...

    def install(self, data: bytes, mtime: int) -> None: ...


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class LocalSide:
    """A config file on the local filesystem."""

    def __init__(self, name: str, path: "os.PathLike[str] | str") -> None:
        self.name = name
        self.path = Path(path).expanduser()

    def stat(self) -> Optional[FileInfo]:
        try:
            st = self.path.stat()
            data = self.path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SideError(f"{self.name}: cannot stat {self.path}: {exc}") from exc
        return FileInfo(mtime=st.st_mtime_ns, sha256=sha256_hex(data))

    def read(self) -> bytes:
        try:
            return self.path.read_bytes()
        except OSError as exc:
            raise SideError(f"{self.name}: cannot read {self.path}: {exc}") from exc

    def install(self, data: bytes, mtime: int) -> None:
        tmp_name = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                mode = self.path.stat().st_mode & 0o777
            except FileNotFoundError:
                mode = 0o644
            fd, tmp_name = tempfile.mkstemp(prefix=self.path.name + ".sync-", dir=str(self.path.parent))
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_name, mode)
            os.utime(tmp_name, ns=(mtime, mtime))
            os.replace(tmp_name, self.path)
            tmp_name = None
        except OSError as exc:
            raise SideError(f"{self.name}: cannot install {self.path}: {exc}") from exc
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass


class SshSide:
    """A config file on a remote host, reached with non-interactive ssh."""

    def __init__(
        self,
        name: str,
        host: str,
        path: str,
        connect_timeout: int = DEFAULT_CONNECT_TIMEOUT,
        ssh_bin: str = "ssh",
        command_timeout: float = 30.0,
    ) -> None:
        self.name = name
        self.host = host
        self.path = path
        self.connect_timeout = connect_timeout
        self.ssh_bin = ssh_bin
        self.command_timeout = command_timeout

    def _run(self, remote_cmd: str, stdin: Optional[bytes] = None) -> bytes:
        argv = [
            self.ssh_bin,
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={self.connect_timeout}",
            self.host,
            remote_cmd,
        ]
        try:
            proc = subprocess.run(
                argv,
                input=stdin if stdin is not None else b"",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=self.command_timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SideError(f"{self.name}: ssh to {self.host} failed: {type(exc).__name__}") from exc
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            tail = f": {detail[-1][:160]}" if detail else ""
            raise SideError(f"{self.name}: ssh to {self.host} exited {proc.returncode}{tail}")
        return proc.stdout

    def _quoted_path(self) -> str:
        if self.path.startswith("~/"):
            return '"$HOME"/' + shlex.quote(self.path[2:])
        return shlex.quote(self.path)

    def stat(self) -> Optional[FileInfo]:
        p = self._quoted_path()
        code = ("import hashlib,os,sys; p=os.path.expanduser(sys.argv[1]); "
                "f=open(p,'rb'); data=f.read(); st=os.fstat(f.fileno()); "
                "print(st.st_mtime_ns,hashlib.sha256(data).hexdigest())")
        cmd = f"if [ -e {p} ]; then python3 -c {shlex.quote(code)} {p}; else echo MISSING; fi"
        out = self._run(cmd).decode("utf-8", "replace").strip()
        if out == "MISSING":
            return None
        parts = out.split()
        if len(parts) != 2 or not parts[0].isdigit() or len(parts[1]) != 64:
            raise SideError(f"{self.name}: unparseable stat reply from {self.host}")
        return FileInfo(mtime=int(parts[0]), sha256=parts[1])

    def read(self) -> bytes:
        return self._run(f"cat -- {self._quoted_path()}")

    def install(self, data: bytes, mtime: int) -> None:
        p = self._quoted_path()
        code = ("import os,sys,tempfile; p=os.path.expanduser(sys.argv[1]); "
                "parent=os.path.dirname(p); os.makedirs(parent,exist_ok=True); "
                "fd,t=tempfile.mkstemp(prefix=os.path.basename(p)+'.sync-',dir=parent); "
                "data=sys.stdin.buffer.read(); f=os.fdopen(fd,'wb'); f.write(data); f.close(); "
                "os.chmod(t, (os.stat(p).st_mode & 0o777) if os.path.exists(p) else 0o644); "
                "n=int(sys.argv[2]); os.utime(t,ns=(n,n)); os.replace(t,p)")
        self._run(f"python3 -c {shlex.quote(code)} {p} {mtime}", stdin=data)



@dataclass
class SyncOutcome:
    action: str
    exit_code: int


def validate_config(data: bytes) -> Optional[str]:
    """Return None if ``data`` is a JSON object with ``mode_routes``, else a reason (no content)."""
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "not valid JSON"
    if not isinstance(doc, dict):
        return "top level is not a JSON object"
    if REQUIRED_KEY not in doc:
        return f"missing {REQUIRED_KEY}"
    return None


def _utc_stamp(now: float) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))


def write_backup(backup_dir: Path, host: str, data: bytes, now: float) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    base = f"{host}-{_utc_stamp(now)}"
    for n in range(1000):
        dest = backup_dir / (f"{base}.json" if n == 0 else f"{base}-{n}.json")
        try:
            fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        return dest
    raise OSError("could not allocate a unique backup name")


def prune_backups(backup_dir: Path, keep: int) -> int:
    files = [p for p in backup_dir.glob("*.json") if p.is_file()]
    files.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    removed = 0
    for old in files[keep:]:
        try:
            old.unlink()
            removed += 1
        except OSError as exc:
            raise OSError(f"cannot prune backup {old}: {exc}") from exc
    return removed


def sync_once(
    local: Side,
    remote: Side,
    backup_dir: Path,
    log: Callable[[str], None],
    *,
    now: Optional[float] = None,
    min_age: float = MIN_AGE_SECONDS,
    keep: int = KEEP_BACKUPS,
) -> SyncOutcome:
    """One sync pass between two sides. Never modifies anything on error paths."""
    now = time.time() if now is None else now

    def fail(msg: str) -> SyncOutcome:
        log(f"WARN {msg}")
        return SyncOutcome("warn", 1)

    try:
        linfo = local.stat()
        rinfo = remote.stat()
    except SideError as exc:
        return fail(f"stat failed, nothing changed: {exc}")

    if linfo is None and rinfo is None:
        log("noop both sides missing")
        return SyncOutcome("noop", 0)

    for side, info in ((local, linfo), (remote, rinfo)):
        if info is not None and now - info.mtime / 1_000_000_000 < min_age:
            log(f"skip {side.name} modified within {min_age:g}s (or in the future), retry next run")
            return SyncOutcome("skip-fresh", 0)

    if linfo is not None and rinfo is not None and linfo.sha256 == rinfo.sha256:
        log(f"noop identical sha256={linfo.sha256[:12]}")
        return SyncOutcome("noop", 0)

    if linfo is None or rinfo is None:
        src, src_info, dst = (remote, rinfo, local) if linfo is None else (local, linfo, remote)
        loser_info: Optional[FileInfo] = None
    else:
        if linfo.mtime == rinfo.mtime:
            return fail("differing content with identical mtime, cannot pick a winner, nothing changed")
        if linfo.mtime > rinfo.mtime:
            src, src_info, dst, loser_info = local, linfo, remote, rinfo
        else:
            src, src_info, dst, loser_info = remote, rinfo, local, linfo
    assert src_info is not None

    try:
        data = src.read()
    except SideError as exc:
        return fail(f"read failed, nothing changed: {exc}")
    if sha256_hex(data) != src_info.sha256:
        return fail(f"{src.name} changed while syncing, nothing changed")
    reason = validate_config(data)
    if reason is not None:
        return fail(f"{src.name} is the newer side but invalid ({reason}); not copied, nothing changed")

    if loser_info is not None:
        try:
            old = dst.read()
            if sha256_hex(old) != loser_info.sha256:
                return fail(f"{dst.name} changed while syncing, nothing changed")
            backup = write_backup(backup_dir, dst.name, old, now)
        except (SideError, OSError) as exc:
            return fail(f"backup of {dst.name} failed, nothing changed: {exc}")
        log(f"backup {dst.name} -> {backup}")
        try:
            removed = prune_backups(backup_dir, keep)
        except OSError as exc:
            return fail(f"backup pruning failed: {exc}")
        if removed:
            log(f"prune removed {removed} old backups (keep {keep})")

    try:
        dst.install(data, src_info.mtime)
        after = dst.stat()
    except SideError as exc:
        return fail(f"install on {dst.name} failed: {exc}")
    if after is None or after.sha256 != src_info.sha256:
        return fail(f"{dst.name} does not match {src.name} after install")

    verb = "copy" if loser_info is None else "overwrite"
    log(f"{verb} {src.name} -> {dst.name} sha256={src_info.sha256[:12]} mtime={src_info.mtime}")
    return SyncOutcome(verb, 0)


def make_logger(state_dir: Path) -> Callable[[str], None]:
    log_path = state_dir / "sync.log"

    def log(msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}"
        print(line, flush=True)
        try:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:
            print(f"WARN cannot write {log_path}: {exc}", file=sys.stderr)

    return log


def run(
    local: Side,
    remote: Side,
    state_dir: Path,
    *,
    now: Optional[float] = None,
    min_age: float = MIN_AGE_SECONDS,
    keep: int = KEEP_BACKUPS,
) -> int:
    """Take the local flock, then run one sync pass. Returns the process exit code."""
    state_dir.mkdir(parents=True, exist_ok=True)
    log = make_logger(state_dir)
    lock_fh = open(state_dir / "sync.lock", "a+")
    try:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("skip another sync run holds the lock")
            return 0
        return sync_once(local, remote, state_dir / "backups", log, now=now, min_age=min_age, keep=keep).exit_code
    finally:
        lock_fh.close()  # releases the flock


def main(argv: Optional[Sequence[str]] = None) -> int:
    env = os.environ.get
    ap = argparse.ArgumentParser(description="Sync config/santawork.json between local and remote hosts.")
    root = env("SANTAWORK_ROOT") or env("SANTACLAUDE_ROOT")
    state = env("SANTAWORK_HOME")
    ap.add_argument("--local-path", default=env("SANTA_SYNC_LOCAL_PATH", str(Path(root) / "config/santawork.json") if root else DEFAULT_LOCAL_PATH))
    ap.add_argument("--remote-host", default=env("SANTA_SYNC_REMOTE_HOST", DEFAULT_REMOTE_HOST))
    ap.add_argument("--remote-path", default=env("SANTA_SYNC_REMOTE_PATH", DEFAULT_REMOTE_PATH))
    ap.add_argument("--state-dir", default=env("SANTA_SYNC_STATE_DIR", str(Path(state) / "config-sync") if state else DEFAULT_STATE_DIR))
    ap.add_argument("--connect-timeout", type=int, default=DEFAULT_CONNECT_TIMEOUT)
    ap.add_argument("--ssh-bin", default="ssh")
    ap.add_argument("--local-name", default=socket.gethostname().split(".")[0] or "local")
    ap.add_argument("--min-age", type=float, default=MIN_AGE_SECONDS)
    ap.add_argument("--keep", type=int, default=KEEP_BACKUPS)
    args = ap.parse_args(argv)

    local = LocalSide(args.local_name, args.local_path)
    remote = SshSide(
        args.remote_host, args.remote_host, args.remote_path,
        connect_timeout=args.connect_timeout, ssh_bin=args.ssh_bin,
    )
    return run(local, remote, Path(args.state_dir).expanduser(), min_age=args.min_age, keep=args.keep)


if __name__ == "__main__":
    sys.exit(main())
