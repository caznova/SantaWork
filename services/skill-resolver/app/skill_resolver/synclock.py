"""Cross-process advisory lock for production sync writers.

Only ONE writer may mutate the sync work dir at a time. The dashboard's
in-process threading lock cannot see the launchd watcher (a separate
process), so both go through THIS file lock at a canonical path inside
the work dir:

    <work_dir>/sync-writer.lock        flock(LOCK_EX|LOCK_NB)
    <work_dir>/sync-writer.lock.holder best-effort sidecar {pid, purpose}

Rules:
  * acquire is NONBLOCKING by default (poll-retry with a bounded timeout
    is opt-in). A conflicted caller reports ``SyncLockHeld`` with the
    current holder instead of silently queueing.
  * the lock is HELD FOR A SINGLE PASS ONLY (run_once), not for the whole
    watch loop: between passes the watcher sleeps without the lock, so a
    dashboard-triggered one-shot can safely interleave.
  * release happens in ``finally``; a crashed/killed holder has its flock
    released by the OS, so the lock never wedges on failure.
  * ``rollout_guard_blocked`` covers the upgrade window: an OLD watcher
    (built before this lock existed) may already be running and knows
    nothing about the lock. The parent creates
    ``<work_dir>/rollout-no-second-writer`` BEFORE starting any new
    component and removes it only after the old watcher is confirmed
    upgraded/stopped. While present, every new writer refuses to start.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

LOCK_NAME = "sync-writer.lock"
HOLDER_SUFFIX = ".holder"
GUARD_NAME = "rollout-no-second-writer"


class SyncLockHeld(RuntimeError):
    """Another process holds the writer lock (or the rollout guard is up)."""

    def __init__(self, holder: dict, *, reason: str = "sync_locked"):
        self.holder = holder
        self.reason = reason
        super().__init__(f"{reason}: held by {holder.get('pid')}")


@dataclass
class SyncLock:
    path: Path

    def __post_init__(self):
        self.path = Path(self.path)
        self._fd: Optional[int] = None

    # -- rollout guard (old, lock-unaware watcher may be running) ---------
    @property
    def guard_path(self) -> Path:
        return self.path.parent / GUARD_NAME

    def guard_blocked(self) -> Optional[str]:
        """Return the guard notice if second writers are forbidden."""
        try:
            return self.guard_path.read_text(encoding="utf-8").strip() or GUARD_NAME
        except OSError:
            return None

    # -- holder sidecar ----------------------------------------------------
    @property
    def holder_path(self) -> Path:
        return self.path.with_name(self.path.name + HOLDER_SUFFIX)

    def holder_info(self) -> dict:
        """Best-effort info about the current holder (never raises)."""
        info: dict = {"locked": self._fd is not None}
        if self._fd is not None:
            info.update({"pid": os.getpid(), "purpose": getattr(self, "_purpose", "?"),
                         "mine": True})
            return info
        # someone else may hold it: probe nonblocking
        fd = self._open()
        if fd is None:
            side = {}
            try:
                side = json.loads(self.holder_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                side = {}
            info.update({"locked": True, "pid": side.get("pid"),
                         "purpose": side.get("purpose"), "mine": False,
                         "source": "sidecar"})
            return info
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            side = {}
            try:
                side = json.loads(self.holder_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                side = {}
            info.update({"locked": True, "pid": side.get("pid"),
                         "purpose": side.get("purpose"), "mine": False,
                         "source": "flock+sidecar"})
        finally:
            os.close(fd)
        return info

    # -- acquire / release -------------------------------------------------
    def _open(self) -> Optional[int]:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            return os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return None

    def try_acquire(self, purpose: str = "sync") -> bool:
        """Nonblocking. True => we hold the lock."""
        if self._fd is not None:
            return True
        guard = self.guard_blocked()
        if guard:
            raise SyncLockHeld({"guard": guard}, reason="watcher_rollout_guard")
        fd = self._open()
        if fd is None:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return False
            raise
        self._fd = fd
        self._purpose = purpose
        try:  # sidecar is informational only; flock is the authority
            self.holder_path.write_text(json.dumps(
                {"pid": os.getpid(), "purpose": purpose,
                 "since": time.time()}), encoding="utf-8")
        except OSError:
            pass
        return True

    def acquire(self, purpose: str = "sync", *, timeout: float = 0.0,
                poll: float = 0.2) -> bool:
        """Poll-retry up to ``timeout`` seconds (0 => single attempt)."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if self.try_acquire(purpose):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll)

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
        try:  # remove sidecar only if it is ours
            side = json.loads(self.holder_path.read_text(encoding="utf-8"))
            if side.get("pid") == os.getpid():
                self.holder_path.unlink()
        except (OSError, ValueError):
            pass

    def __enter__(self):
        if not self.try_acquire():
            raise SyncLockHeld(self.holder_info())
        return self

    def __exit__(self, *exc):
        self.release()
        return False

    def held(self) -> bool:
        return self.holder_info()["locked"]
