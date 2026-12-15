#!/usr/bin/env python3
"""Build a separate mem0 collection and atomically switch authority pointers.

Run build/sync against a stopped-or-independent indexing process with a dedicated
history database. A crash after a vector add but before the map is saved can
leave an orphan in the new collection; the authority will never publish it.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import os
import socket
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import db

DEFAULT_COLLECTION = "worker_memory_mem0"
DEFAULT_HISTORY = ROOT / "var/mem0_history.db"


def live_collection() -> str:
    # The indexing process overrides WM_MEM0_COLLECTION; use the gateway config.
    path = Path(os.environ.get("WM_GATEWAY_ENV_FILE", str(ROOT / "etc/gateway.env")))
    collection = DEFAULT_COLLECTION
    try:
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].lstrip()
                if not line.startswith("WM_MEM0_COLLECTION="):
                    continue
                value = line[len("WM_MEM0_COLLECTION="):].strip()
                if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
                    value = value[1:-1]
                collection = value
    except FileNotFoundError:
        return DEFAULT_COLLECTION
    except OSError:
        raise ValueError("cannot read gateway collection configuration") from None
    return collection


def db_path(override: Optional[str] = None) -> Path:
    return Path(override or os.environ.get("WM_DB_PATH", str(ROOT / "var/authority.db"))).resolve()


def read_only_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _guard_build(collection: str) -> tuple[str, int]:
    if not collection or collection == live_collection():
        raise ValueError("refusing live or empty collection")
    if os.environ.get("WM_MEM0_COLLECTION") != collection:
        raise ValueError("WM_MEM0_COLLECTION must match the requested collection")
    for name in ("WM_EMBED_URL", "WM_EMBED_DIMS", "WM_MEM0_HISTORY_DB"):
        if not os.environ.get(name):
            raise ValueError(f"{name} must be set")
    if Path(os.environ["WM_MEM0_HISTORY_DB"]).resolve() == DEFAULT_HISTORY.resolve():
        raise ValueError("history database must not be the default")
    dims = int(os.environ["WM_EMBED_DIMS"])
    if dims <= 0:
        raise ValueError("embedding dimensions must be positive")
    return os.environ.get("WM_EMBED_MODEL", "unspecified"), dims


def _engine(engine: Any) -> Any:
    return engine if engine is not None else importlib.import_module("app.mem0_engine")


def _count_points(engine: Any, collection: str) -> Optional[int]:
    if callable(getattr(engine, "count_points", None)):
        return int(engine.count_points(collection))
    if callable(getattr(engine, "memory", None)):
        vector_store = engine.memory().vector_store
        client = getattr(vector_store, "client", None)
        if callable(getattr(client, "count", None)):
            return int(client.count(collection_name=collection, exact=True).count)
    return None


def _write_json(path: Path, data: Dict[str, Any], *, exclusive: bool = False) -> None:
    """Durably replace a map, or create a backup without overwriting one."""
    path = path.resolve()
    if exclusive:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
    else:
        fd, name = tempfile.mkstemp(prefix=".reindex-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, path)
        finally:
            if os.path.exists(name):
                os.unlink(name)
    directory = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _load_map(path: Path) -> Dict[str, Any]:
    with path.open(encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        raise ValueError("invalid reindex map")
    for mid, entry in data["entries"].items():
        if (not isinstance(mid, str) or not isinstance(entry, dict)
                or type(entry.get("revision")) is not int
                or not isinstance(entry.get("vector_id"), str) or not entry["vector_id"]):
            raise ValueError("invalid reindex map entry")
    return data


def _prepare_map(collection: str, path: Path, engine: Any, *, create: bool) -> Dict[str, Any]:
    model, dims = _guard_build(collection)
    if path.exists():
        data = _load_map(path)
        if (data.get("collection"), data.get("model"), data.get("dims")) != (collection, model, dims):
            raise ValueError("map collection, model or dimensions do not match")
        return data
    if not create:
        raise ValueError("sync requires an existing map")
    count = _count_points(engine, collection)
    if count is None:
        print("Warning: engine has no point-count API; collection emptiness cannot be verified.")
    elif count:
        raise ValueError("collection already contains points; refusing a new map")
    data = {"collection": collection, "model": model, "dims": dims,
            "built_at": datetime.now(timezone.utc).isoformat(), "entries": {}}
    _write_json(path, data)
    return data


def _add(engine: Any, row: sqlite3.Row) -> str:
    result = engine.add(mem_id=row["mem_id"], text=row["text"], scope=row["scope"],
                        project=row["project"], revision=row["revision"],
                        lineage_id=row["lineage_id"])
    if not isinstance(result, str) or not result:
        raise ValueError("engine returned an invalid vector id")
    return result


def build(collection: str, map_path: Path, *, database: Optional[str] = None,
          engine: Any = None) -> Dict[str, int]:
    _guard_build(collection)
    engine = _engine(engine)
    path = Path(map_path)
    data = _prepare_map(collection, path, engine, create=True)
    added = skipped = 0
    with contextlib.closing(read_only_db(db_path(database))) as conn:
        rows = conn.execute("SELECT * FROM memories WHERE status='approved'").fetchall()
    for row in rows:
        entry = data["entries"].get(row["mem_id"])
        if entry and entry["revision"] == row["revision"]:
            skipped += 1
            continue
        if entry:
            raise ValueError("map contains changed revisions; run sync")
        data["entries"][row["mem_id"]] = {"revision": row["revision"],
                                                  "vector_id": _add(engine, row)}
        _write_json(path, data)
        added += 1
    result = {"added": added, "skipped": skipped}
    print(f"build: added={added} skipped={skipped}")
    return result


def sync(collection: str, map_path: Path, *, database: Optional[str] = None,
         engine: Any = None) -> Dict[str, int]:
    _guard_build(collection)
    engine = _engine(engine)
    path = Path(map_path)
    data = _prepare_map(collection, path, engine, create=False)
    with contextlib.closing(read_only_db(db_path(database))) as conn:
        rows = conn.execute("SELECT * FROM memories WHERE status='approved'").fetchall()
    approved = {row["mem_id"]: row for row in rows}
    added = deleted = skipped = 0
    for mid, entry in list(data["entries"].items()):
        row = approved.get(mid)
        if row is None or row["revision"] != entry["revision"]:
            engine.delete_vector(entry["vector_id"])
            del data["entries"][mid]
            _write_json(path, data)
            deleted += 1
    for mid, row in approved.items():
        if mid in data["entries"]:
            skipped += 1
            continue
        data["entries"][mid] = {"revision": row["revision"], "vector_id": _add(engine, row)}
        _write_json(path, data)
        added += 1
    result = {"added": added, "deleted": deleted, "skipped": skipped}
    print(f"sync: added={added} deleted={deleted} skipped={skipped}")
    return result


def _guard_gateway(stopped: bool) -> None:
    if not stopped:
        raise ValueError("--gateway-stopped is required")
    host = os.environ.get("WM_GATEWAY_HOST", "127.0.0.1")
    port = int(os.environ.get("WM_GATEWAY_PORT", "19642"))
    try:
        with socket.create_connection((host, port), timeout=1):
            pass
    except (ConnectionRefusedError, TimeoutError):
        return
    raise RuntimeError("gateway is listening; stop it before switching pointers")


def _write_conn(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _audit(conn: sqlite3.Connection, action: str, counts: Dict[str, int]) -> None:
    # db.audit commits independently and uses a global DB path, so insert its
    # equivalent on this connection to keep audit and pointer changes atomic.
    conn.execute("INSERT INTO audit (ts, actor_kind, action, ok, detail) VALUES (?, ?, ?, ?, ?)",
                 (time.time(), "admin", action, 1, json.dumps(counts)))


def apply(map_path: Path, backup_path: Path, *, gateway_stopped: bool = False,
          database: Optional[str] = None) -> Dict[str, int]:
    _guard_gateway(gateway_stopped)
    data = _load_map(Path(map_path))
    if not data.get("collection") or data["collection"] == live_collection():
        raise ValueError("invalid target collection")
    conn = _write_conn(db_path(database))
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT mem_id, revision, status, vector_id, indexed FROM memories").fetchall()
        backup = {"created_at": datetime.now(timezone.utc).isoformat(),
                  "rows": [dict(row) for row in rows if row["vector_id"] is not None or row["indexed"] == 1]}
        _write_json(Path(backup_path), backup, exclusive=True)
        swapped = cleared = 0
        for row in rows:
            if row["status"] != "approved":
                continue
            entry = data["entries"].get(row["mem_id"])
            if entry and entry["revision"] == row["revision"]:
                conn.execute("UPDATE memories SET vector_id=?, indexed=1 WHERE mem_id=?", (entry["vector_id"], row["mem_id"]))
                swapped += 1
            else:
                conn.execute("UPDATE memories SET vector_id=NULL, indexed=0 WHERE mem_id=?", (row["mem_id"],))
                cleared += 1
        result = {"swapped": swapped, "cleared": cleared}
        _audit(conn, "memory.reindex.apply", result)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    print(f"apply: swapped={swapped} cleared={cleared}")
    return result


def rollback(backup_path: Path, *, gateway_stopped: bool = False,
             database: Optional[str] = None) -> Dict[str, int]:
    _guard_gateway(gateway_stopped)
    with Path(backup_path).open(encoding="utf-8") as f:
        backup = json.load(f)
    if not isinstance(backup, dict) or not isinstance(backup.get("rows"), list):
        raise ValueError("invalid backup")
    saved = {}
    for row in backup["rows"]:
        if (not isinstance(row, dict) or not isinstance(row.get("mem_id"), str)
                or type(row.get("revision")) is not int or not isinstance(row.get("status"), str)
                or (row.get("vector_id") is not None and not isinstance(row["vector_id"], str))
                or row.get("indexed") not in (0, 1) or row["mem_id"] in saved):
            raise ValueError("invalid backup row")
        saved[row["mem_id"]] = row
    conn = _write_conn(db_path(database))
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT mem_id, revision, status FROM memories").fetchall()
        restored = cleared = 0
        for row in rows:
            old = saved.get(row["mem_id"])
            if old and old["status"] == row["status"] and old["revision"] == row["revision"]:
                conn.execute("UPDATE memories SET vector_id=?, indexed=? WHERE mem_id=?",
                             (old["vector_id"], old["indexed"], row["mem_id"]))
                restored += 1
            elif row["status"] == "approved":
                conn.execute("UPDATE memories SET vector_id=NULL, indexed=0 WHERE mem_id=?", (row["mem_id"],))
                cleared += 1
        result = {"restored": restored, "cleared": cleared}
        _audit(conn, "memory.reindex.rollback", result)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    print(f"rollback: restored={restored} cleared={cleared}")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "sync"):
        p = sub.add_parser(name)
        p.add_argument("--collection", required=True)
        p.add_argument("--map", required=True, type=Path)
        p.add_argument("--db")
    p = sub.add_parser("apply")
    p.add_argument("--map", required=True, type=Path)
    p.add_argument("--backup", required=True, type=Path)
    p.add_argument("--gateway-stopped", action="store_true")
    p.add_argument("--db")
    p = sub.add_parser("rollback")
    p.add_argument("--backup", required=True, type=Path)
    p.add_argument("--gateway-stopped", action="store_true")
    p.add_argument("--db")
    args = parser.parse_args()
    if args.command in ("build", "sync"):
        (build if args.command == "build" else sync)(args.collection, args.map, database=args.db)
    elif args.command == "apply":
        apply(args.map, args.backup, gateway_stopped=args.gateway_stopped, database=args.db)
    else:
        rollback(args.backup, gateway_stopped=args.gateway_stopped, database=args.db)


if __name__ == "__main__":
    main()
