"""SF-4 / MF-2(sync) regression: the production_sync queue must actually be
idempotent, must not crash the drain, and must not accumulate done rows forever.

SQLite treats NULL != NULL inside a UNIQUE constraint, so the legacy table-level
UNIQUE(kind, skill_id, content_hash, done_at) never deduplicated two pending
enqueues of the same event — and when run_once later stamped the whole batch done
with ONE time.time() value, the two rows became byte-identical and the UNIQUE
constraint raised sqlite3.IntegrityError straight out of the sync pass. Done rows
were also never pruned. The desired corpus generation must additionally change when
the embedding identity changes (MF-2), or a digest drift never triggers a rebuild.
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from skill_resolver.production_sync import ProductionSyncService  # noqa: E402

LEGACY_SCHEMA = """
CREATE TABLE IF NOT EXISTS queue (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  skill_id TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  enqueued_at REAL NOT NULL,
  done_at REAL,
  UNIQUE(kind, skill_id, content_hash, done_at)
);
CREATE TABLE IF NOT EXISTS state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


class SyncQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        root.mkdir(exist_ok=True)
        (root / "skills" / "s1").mkdir(parents=True)
        (root / "skills" / "s1" / "SKILL.md").write_text(
            "---\nname: s1\ndescription: s1 skill\n---\nbody\n")
        self.root = root
        self.svc = self._service()

    def tearDown(self):
        self.tmp.cleanup()

    def _service(self, *, state_path=None, done_retention_seconds=None, **kw
                 ) -> ProductionSyncService:
        root = self.root
        if done_retention_seconds is not None:
            kw["done_retention_seconds"] = done_retention_seconds
        return ProductionSyncService(
            canonical_roots=[root / "skills"],
            catalog_md_path=root / "out" / "catalog.md",
            manifest_path=root / "out" / "manifest.json",
            state_path=state_path or (root / "out" / "state.db"), **kw)

    def test_enqueue_is_idempotent_while_pending(self):
        self.svc.enqueue("skill_manage", "s1", "a" * 64)
        self.svc.enqueue("skill_manage", "s1", "a" * 64)
        self.assertEqual(self.svc.pending_count(), 1)

    def test_run_once_marks_done_and_is_rerunnable(self):
        self.svc.enqueue("skill_manage", "s1", "a" * 64)
        self.svc.enqueue("skill_manage", "s1", "a" * 64)  # the duplicate that used to crash
        out = self.svc.run_once()
        self.assertEqual(out["drift"]["adds"], ["s1"])
        self.assertEqual(self.svc.pending_count(), 0)
        self.svc.run_once()  # a second pass must not raise either
        self.assertEqual(self.svc.run_once()["drift"]["adds"], [])

    def test_done_rows_are_pruned_after_retention(self):
        with sqlite3.connect(self.svc.state_path) as conn:
            conn.execute("INSERT INTO queue(kind, skill_id, content_hash, enqueued_at, done_at)"
                         " VALUES ('k', 's', 'h', ?, ?)",
                         (time.time() - 90 * 86400, time.time() - 89 * 86400))
            conn.commit()
        svc = self._service(done_retention_seconds=30 * 86400)
        svc.run_once()
        with sqlite3.connect(self.svc.state_path) as conn:
            n = conn.execute("SELECT COUNT(*) FROM queue WHERE done_at IS NOT NULL AND done_at < ?",
                             (time.time() - 40 * 86400,)).fetchone()[0]
        self.assertEqual(n, 0)

    def test_legacy_db_with_duplicate_pending_rows_migrates_and_drains(self):
        legacy_path = self.root / "out" / "legacy.db"
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(legacy_path)
        conn.executescript(LEGACY_SCHEMA)
        for _ in range(2):  # the duplicate the legacy UNIQUE could not prevent
            conn.execute("INSERT INTO queue(kind, skill_id, content_hash, enqueued_at)"
                         " VALUES ('skill_manage', 's1', ?, ?)", ("a" * 64, time.time()))
        conn.commit()
        conn.close()
        svc = self._service(state_path=legacy_path)
        self.assertEqual(svc.pending_count(), 1)  # migrated: deduplicated pending rows
        svc.run_once()  # must not raise IntegrityError out of the drain
        self.assertEqual(svc.pending_count(), 0)

    def test_interrupted_migration_rolls_back_and_retries_on_restart(self):
        # review should-fix 1: DDL does not run in an implicit transaction, so the
        # migration used `with self._db:` and committed the RENAME immediately —
        # an interruption after the rename stranded pending events in queue_legacy
        # while the next open created a fresh EMPTY queue. The migration must be
        # one explicit transaction: interrupted -> nothing changed -> restart
        # retries the whole migration and preserves the events.
        import skill_resolver.production_sync as ps
        legacy_path = self.root / "out" / "legacy-crash.db"
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(legacy_path)
        conn.executescript(LEGACY_SCHEMA)
        for _ in range(2):
            conn.execute("INSERT INTO queue(kind, skill_id, content_hash, enqueued_at)"
                         " VALUES ('skill_manage', 's1', ?, ?)", ("a" * 64, time.time()))
        conn.commit()
        conn.close()

        real_connect = ps.sqlite3.connect
        seen = {"crashed": False}

        class CrashyConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *a, **k):
                if not seen["crashed"] and sql.lstrip().upper().startswith(
                        ("CREATE TABLE", "CREATE UNIQUE", "INSERT OR IGNORE INTO queue")):
                    seen["crashed"] = True  # die right after the RENAME was issued
                    raise sqlite3.OperationalError("simulated kill -9 mid-migration")
                return self._inner.execute(sql, *a, **k)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        def crashing_connect(*a, **k):
            return CrashyConn(real_connect(*a, **k))

        with mock.patch.object(ps.sqlite3, "connect", side_effect=crashing_connect):
            with self.assertRaises(sqlite3.OperationalError):
                self._service(state_path=legacy_path)
        self.assertTrue(seen["crashed"])

        # "restart": a plain open must retry the migration and keep every event
        svc = self._service(state_path=legacy_path)
        self.assertEqual(svc.pending_count(), 1)  # both pending copies, deduplicated
        with sqlite3.connect(legacy_path) as c:
            tables = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            legacy_hanging_around = "queue_legacy" in tables
        self.assertFalse(legacy_hanging_around, "interrupted migration stranded rows")
        svc.run_once()
        self.assertEqual(svc.pending_count(), 0)

    def test_embedding_identity_changes_desired_generation(self):
        g1 = self.svc.run_once(corpus_identity={"embedding_model": "m", "embedding_digest": "d1"})
        g2 = self._service().run_once(corpus_identity={"embedding_model": "m", "embedding_digest": "d2"})
        self.assertNotEqual(g1["corpus_generation"], g2["corpus_generation"])
        g3 = self._service().run_once(corpus_identity={"embedding_model": "m", "embedding_digest": "d1"})
        self.assertEqual(g1["corpus_generation"], g3["corpus_generation"])


if __name__ == "__main__":
    unittest.main()
