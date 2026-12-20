"""Embedded SQLite WAL + NumPy float32 cosine vector index (zero Qdrant dependency).

Vectors are stored as float32 blobs in a `vectors` table and cached per collection as one
normalized in-memory matrix, so search is a single `matrix @ query_vec` top-k over dot products
(= cosine for normalized vectors) with optional metadata filter callbacks.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time

import numpy as np


class VectorStore:
    def __init__(self, db_path):
        self._lock = threading.RLock()
        self._con = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)
        with self._lock:
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.execute("PRAGMA synchronous=NORMAL")
            self._con.execute(
                "CREATE TABLE IF NOT EXISTS vectors ("
                "collection TEXT NOT NULL, item_id TEXT NOT NULL,"
                "vector BLOB NOT NULL, metadata_json TEXT NOT NULL DEFAULT '{}',"
                "updated_at REAL NOT NULL, PRIMARY KEY (collection, item_id))")
            self._con.execute(
                "CREATE TABLE IF NOT EXISTS vector_meta ("
                "collection TEXT PRIMARY KEY, model_id TEXT NOT NULL,"
                "dim INTEGER NOT NULL, updated_at REAL NOT NULL)")
            self._con.commit()
        self._cache: dict = {}
        self._gen: dict[str, int] = {}

    def collection_signature(self, collection: str) -> tuple[str, int] | None:
        with self._lock:
            meta = self._con.execute(
                "SELECT model_id, dim FROM vector_meta WHERE collection=?",
                (collection,),
            ).fetchone()
            if meta is not None:
                return str(meta[0]), int(meta[1])
            legacy = self._con.execute(
                "SELECT length(vector) FROM vectors WHERE collection=? LIMIT 1",
                (collection,),
            ).fetchone()
            if legacy is not None and legacy[0]:
                return "legacy", int(legacy[0]) // 4
            return None

    def set_collection_signature(self, collection: str, model_id: str, dim: int) -> None:
        with self._lock:
            self._con.execute(
                "INSERT OR REPLACE INTO vector_meta (collection, model_id, dim, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (collection, str(model_id), int(dim), time.time()),
            )
            self._con.commit()

    def _dirty(self, collection: str) -> None:
        self._gen[collection] = self._gen.get(collection, 0) + 1
        entry = self._cache.get(collection)
        if entry is not None:
            entry["dirty"] = True

    def upsert(self, collection: str, item_id: str, vector, metadata: dict | None = None) -> None:
        vec = np.asarray(vector, dtype=np.float32).reshape(-1)
        if not np.isfinite(vec).all():
            raise ValueError("vector must be finite")
        blob = vec.astype(np.float32).tobytes()
        with self._lock:
            self._con.execute(
                "INSERT OR REPLACE INTO vectors (collection, item_id, vector, metadata_json, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (collection, item_id, blob, json.dumps(metadata or {}, ensure_ascii=False), time.time()))
            self._con.commit()
            self._dirty(collection)

    def upsert_many(self, collection: str, items: list[tuple[str, object, dict | None]]) -> None:
        if not items:
            return
        now = time.time()
        rows = []
        for item_id, vector, metadata in items:
            vec = np.asarray(vector, dtype=np.float32).reshape(-1)
            if not np.isfinite(vec).all():
                continue
            rows.append((collection, item_id, vec.tobytes(),
                         json.dumps(metadata or {}, ensure_ascii=False), now))
        if not rows:
            return
        with self._lock:
            self._con.executemany(
                "INSERT OR REPLACE INTO vectors (collection, item_id, vector, metadata_json, updated_at)"
                " VALUES (?, ?, ?, ?, ?)", rows)
            self._con.commit()
            self._dirty(collection)

    def delete(self, collection: str, item_id: str) -> None:
        with self._lock:
            self._con.execute("DELETE FROM vectors WHERE collection=? AND item_id=?",
                              (collection, item_id))
            self._con.commit()
            self._dirty(collection)

    def delete_many(self, collection: str, item_ids: list[str]) -> None:
        if not item_ids:
            return
        with self._lock:
            self._con.executemany("DELETE FROM vectors WHERE collection=? AND item_id=?",
                                  [(collection, iid) for iid in item_ids])
            self._con.commit()
            self._dirty(collection)

    def clear_collection(self, collection: str) -> None:
        with self._lock:
            self._con.execute("DELETE FROM vectors WHERE collection=?", (collection,))
            self._con.commit()
            self._dirty(collection)

    def replace_collection(self, collection: str, items: list[tuple[str, object, dict | None]],
                           model_id: str | None = None, dim: int | None = None) -> None:
        now = time.time()
        rows = []
        for item_id, vector, metadata in items or ():
            vec = np.asarray(vector, dtype=np.float32).reshape(-1)
            if not np.isfinite(vec).all():
                continue
            rows.append((collection, item_id, vec.tobytes(),
                         json.dumps(metadata or {}, ensure_ascii=False), now))
        with self._lock:
            self._con.execute("DELETE FROM vectors WHERE collection=?", (collection,))
            if rows:
                self._con.executemany(
                    "INSERT OR REPLACE INTO vectors (collection, item_id, vector, metadata_json, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)", rows)
            if model_id is not None and dim is not None:
                self._con.execute(
                    "INSERT OR REPLACE INTO vector_meta (collection, model_id, dim, updated_at)"
                    " VALUES (?, ?, ?, ?)",
                    (collection, str(model_id), int(dim), now))
            self._con.commit()
            self._dirty(collection)

    def count(self, collection: str) -> int:
        with self._lock:
            row = self._con.execute("SELECT COUNT(*) FROM vectors WHERE collection=?",
                                    (collection,)).fetchone()
            return int(row[0])

    def _matrix(self, collection: str) -> dict:
        with self._lock:
            cur_gen = self._gen.get(collection, 0)
            entry = self._cache.get(collection)
            if entry is not None and not entry["dirty"] and entry.get("gen") == cur_gen:
                return entry
            rows = self._con.execute(
                "SELECT item_id, vector, metadata_json FROM vectors WHERE collection=? ORDER BY item_id",
                (collection,)).fetchall()
        ids = []
        metas = []
        vecs = []
        expected_dim = None
        for item_id, blob, meta_raw in rows:
            arr = np.frombuffer(blob, dtype=np.float32)
            if arr.size == 0:
                continue
            if expected_dim is None:
                expected_dim = arr.size
            elif arr.size != expected_dim:
                continue
            ids.append(item_id)
            metas.append(json.loads(meta_raw or "{}"))
            vecs.append(arr)
        if vecs:
            mat = np.stack(vecs).astype(np.float32)
            norms = np.linalg.norm(mat, axis=1, keepdims=True)
            norms[norms == 0.0] = 1.0
            mat = mat / norms
        else:
            mat = np.zeros((0, 0), dtype=np.float32)
        with self._lock:
            stale = self._gen.get(collection, 0) != cur_gen
            entry = {"ids": ids, "metas": metas, "mat": mat, "dirty": stale, "gen": cur_gen}
            if not stale or collection not in self._cache:
                self._cache[collection] = entry
        return entry

    def search(self, collection: str, query_vec, limit: int = 10, filter_fn=None) -> list:
        """Top-k [(item_id, score, metadata)] by cosine similarity, best first."""
        q = np.asarray(query_vec, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(q))
        if norm > 0:
            q = q / norm
        entry = self._matrix(collection)
        mat = entry["mat"]
        if mat.shape[0] == 0:
            return []
        if q.shape[0] != mat.shape[1]:
            raise ValueError(f"query dim {q.shape[0]} != index dim {mat.shape[1]}")
        scores = mat @ q
        idx = np.arange(len(entry["ids"]))
        if filter_fn is not None:
            idx = np.array([i for i in idx if filter_fn(entry["metas"][i])], dtype=np.int64)
            if idx.size == 0:
                return []
            scores = scores[idx]
        limit = max(1, int(limit))
        if idx.size > limit:
            top = np.argpartition(scores, -limit)[-limit:]
            idx, scores = idx[top], scores[top]
        order = np.argsort(-scores)
        return [(entry["ids"][int(idx[k])], float(scores[int(idx[k])]), entry["metas"][int(idx[k])])
                for k in order]
