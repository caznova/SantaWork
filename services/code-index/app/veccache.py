"""Bounded on-disk vector cache (chunk_hash -> embedding).

Why: reuse of already-paid embeddings must not require scrolling an entire
Qdrant collection *with vectors* into RAM. This keeps a sqlite-backed,
size-capped cache next to the server state. Lookups are done in bounded
batches; nothing unbounded is ever held in memory.

Vectors are stored as float32 little-endian blobs (2560 dims = 10 KB),
which is both compact and lossless enough for cosine reuse of the exact
same text (the alternative is re-paying for the same embedding).
"""
from __future__ import annotations

import array
import sqlite3
import threading
import time
from pathlib import Path

DEFAULT_MAX_ENTRIES = 400_000  # ~4 GB on disk at 2560 dims; pruned by LRU


class VectorCache:
    def __init__(self, path: Path, max_entries: int = DEFAULT_MAX_ENTRIES):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS vec ("
            " h TEXT PRIMARY KEY, dim INTEGER NOT NULL,"
            " v BLOB NOT NULL, used REAL NOT NULL)")
        self._db.commit()
        self.hits = 0
        self.misses = 0

    @staticmethod
    def _pack(v: list[float]) -> bytes:
        return array.array("f", v).tobytes()

    @staticmethod
    def _unpack(b: bytes) -> list[float]:
        a = array.array("f")
        a.frombytes(b)
        return list(a)

    def get_many(self, hashes: list[str]) -> dict[str, list[float]]:
        """Bounded lookup: caller passes a batch, we return what we have."""
        out: dict[str, list[float]] = {}
        if not hashes:
            return out
        now = time.time()
        with self._lock:
            for i in range(0, len(hashes), 500):
                part = hashes[i:i + 500]
                q = ",".join("?" * len(part))
                for h, blob in self._db.execute(
                        f"SELECT h, v FROM vec WHERE h IN ({q})", part):
                    out[h] = self._unpack(blob)
                if out:
                    self._db.execute(
                        f"UPDATE vec SET used=? WHERE h IN ({q})", [now, *part])
            self._db.commit()
        self.hits += len(out)
        self.misses += len(hashes) - len(out)
        return out

    def put_many(self, items: dict[str, list[float]]) -> None:
        if not items:
            return
        now = time.time()
        with self._lock:
            self._db.executemany(
                "INSERT OR REPLACE INTO vec(h, dim, v, used) VALUES(?,?,?,?)",
                [(h, len(v), self._pack(v), now) for h, v in items.items()])
            self._db.commit()
            self._prune_locked()

    def _prune_locked(self) -> None:
        n = self._db.execute("SELECT COUNT(*) FROM vec").fetchone()[0]
        if n <= self.max_entries:
            return
        drop = n - self.max_entries
        self._db.execute(
            "DELETE FROM vec WHERE h IN (SELECT h FROM vec ORDER BY used ASC LIMIT ?)",
            (drop,))
        self._db.commit()

    def count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM vec").fetchone()[0]

    def stats(self) -> dict:
        return {"entries": self.count(), "hits": self.hits, "misses": self.misses,
                "max_entries": self.max_entries}
