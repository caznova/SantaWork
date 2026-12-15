"""Retention faults through the real watcher and durable spool offsets."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from test_agent_bus_causal_sender import Sender, T, ingest_at, sender, spool_record


def test_U1_failed_retention_unlink_keeps_registration(sender: Sender) -> None:
    sender.w.spool_retain = 10
    sender.w.spool.write_bytes(spool_record("Stop"))
    ingest_at(sender, T)
    older = next(sender.w.root.glob("spool.*.ingest"))
    sender.w.spool.write_bytes(spool_record("UserPromptSubmit"))
    ingest_at(sender, T + 9)
    query = "SELECT rowid, name, off, renamed_at FROM spool_files ORDER BY rowid"
    before = [dict(r) for r in sender.w.db.q(query)]
    real_unlink = Path.unlink

    def fail_one(path, *args, **kwargs):
        if path == older:
            raise PermissionError("retention fixture denied unlink")
        return real_unlink(path, *args, **kwargs)

    with patch.object(Path, "unlink", fail_one):
        assert ingest_at(sender, T + 11) == []
        assert [dict(r) for r in sender.w.db.q(query)] == before
        assert "spool" in sender.w._st["last_error"]
        with sender.w.db.tx() as c:
            c.execute("DELETE FROM spool_seen")
        assert ingest_at(sender, T + 12) == []
        assert [dict(r) for r in sender.w.db.q(query)] == before
    assert ingest_at(sender, T + 13) == []
    assert not older.exists()
    assert [dict(r) for r in sender.w.db.q(query)] == before[1:]


def test_U2_retention_file_already_gone_removes_registration(sender: Sender) -> None:
    sender.w.spool_retain = 10
    sender.w.spool.write_bytes(spool_record("Stop"))
    ingest_at(sender, T)
    older = next(sender.w.root.glob("spool.*.ingest"))
    real_unlink = Path.unlink

    def vanished(path, *args, **kwargs):
        assert path == older
        real_unlink(path)
        raise FileNotFoundError(str(path))

    with patch.object(Path, "unlink", vanished):
        assert ingest_at(sender, T + 11) == []
    assert not older.exists()
    assert sender.w.db.q("SELECT * FROM spool_files") == []
