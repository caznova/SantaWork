"""Built-in Code Index: structural symbols + CPU semantic search + MCP JSON-RPC (zero external).

Designed for non-blocking concurrency:
- Batch passage embeddings per file outside the SQLite lock so ONNX CPU work never holds DB locks.
- Cooperative `yield_s` micro-sleep between files during background walks so HTTP handlers stay <5ms.
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path

import numpy as np

from .cpu_embedder import CpuEmbedder
from .vector_store import VectorStore

MAX_FILE_BYTES = 256 * 1024
MAX_CHUNK_LINES = 120
FALLBACK_CHUNK_LINES = 40
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", ".worktrees", "dist", "build", ".build",
             "__pycache__", ".cache", ".tox", ".mypy_cache", ".pytest_cache", "target",
             ".gradle", "Pods", "DerivedData", "Library"}
BINARY_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".icns", ".pdf", ".zip", ".gz",
               ".tar", ".jar", ".class", ".o", ".so", ".dylib", ".dll", ".exe", ".bin",
               ".woff", ".woff2", ".ttf", ".eot", ".mp3", ".mp4", ".mov", ".sqlite",
               ".db", ".pyc", ".onnx", ".pt", ".pkl", ".safetensors", ".gguf"}

SYMBOL_RE = re.compile(
    r"^\s*(?:pub\s+|export\s+|public\s+|private\s+|protected\s+|static\s+|async\s+|final\s+|"
    r"declare\s+|default\s+)*"
    r"(def|class|function|interface|type|struct|enum|func|fn|protocol|trait|impl|extension)\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)")


def _tokenize(text: str) -> set:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _gitignore_patterns(root: Path) -> list:
    patterns = []
    gi = root / ".gitignore"
    try:
        for line in gi.read_text(errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("!"):
                continue
            patterns.append(line.rstrip("/"))
    except OSError:
        pass
    return patterns


def _ignored(rel: str, name: str, patterns: list) -> bool:
    for pat in patterns:
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(name, pat) or pat in rel.split("/"):
            return True
    return False


class BuiltinCodeIndex:
    def __init__(self, state_dir, embedder=None):
        self.state_dir = Path(state_dir)
        central = self.state_dir / "central"
        central.mkdir(parents=True, exist_ok=True)
        self.db_path = central / "code_index.db"
        self.embedder = embedder or CpuEmbedder()
        self.vectors = VectorStore(self.db_path)
        self._db_lock = threading.RLock()
        self._con = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        with self._db_lock:
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.execute("PRAGMA synchronous=NORMAL")
            self._con.executescript("""
                CREATE TABLE IF NOT EXISTS files (
                    project_id TEXT NOT NULL, worktree_id TEXT NOT NULL, path TEXT NOT NULL,
                    sha256 TEXT NOT NULL, size INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL, PRIMARY KEY (project_id, worktree_id, path));
                CREATE TABLE IF NOT EXISTS chunks (
                    chunk_key TEXT PRIMARY KEY, project_id TEXT NOT NULL, worktree_id TEXT NOT NULL,
                    path TEXT NOT NULL, start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
                    symbol TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT '',
                    sha256 TEXT NOT NULL, snippet TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS chunks_project ON chunks(project_id, worktree_id, path);
                CREATE TABLE IF NOT EXISTS chunk_vectors (
                    sha256 TEXT PRIMARY KEY, vector BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS sync_generations (
                    generation TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                    worktree_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
                    created_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS sync_files (
                    generation TEXT NOT NULL, path TEXT NOT NULL, sha256 TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '', PRIMARY KEY (generation, path));
            """)
            self._con.commit()
        self.watcher = None

    def _extract(self, path: str, text: str) -> tuple:
        lines = text.splitlines()
        if not lines:
            return [], []
        marks = []
        for i, line in enumerate(lines):
            m = SYMBOL_RE.match(line)
            if m:
                marks.append((i, m.group(2), m.group(1)))
        chunks, symbols = [], []
        boundaries = [m[0] for m in marks] + [len(lines)]
        first = boundaries[0] if marks else 0
        for start in range(0, first, FALLBACK_CHUNK_LINES):
            end = min(start + FALLBACK_CHUNK_LINES, first)
            chunks.append(self._make_chunk(path, lines, start, end, "", ""))
        for mi, (start, name, kind) in enumerate(marks):
            end = min(boundaries[mi + 1], start + MAX_CHUNK_LINES)
            chunks.append(self._make_chunk(path, lines, start, end, name, kind))
            symbols.append({"path": path, "symbol": name, "kind": kind, "line": start + 1})
        return chunks, symbols

    @staticmethod
    def _make_chunk(path: str, lines: list, start: int, end: int, symbol: str, kind: str) -> dict:
        body = "\n".join(lines[start:end])
        snippet = body[:300]
        return {"path": path, "start_line": start + 1, "end_line": end,
                "symbol": symbol, "kind": kind, "text": body, "snippet": snippet,
                "sha256": hashlib.sha256(body.encode(errors="replace")).hexdigest()}

    def _store_file(self, project_id: str, worktree_id: str, path: str, text: str) -> dict:
        sha = hashlib.sha256(text.encode(errors="replace")).hexdigest()
        with self._db_lock:
            prev = self._con.execute(
                "SELECT sha256 FROM files WHERE project_id=? AND worktree_id=? AND path=?",
                (project_id, worktree_id, path)).fetchone()
        if prev and prev[0] == sha:
            return {"embedded": 0, "chunks": 0, "symbols": 0, "unchanged": 1}

        chunks, symbols = self._extract(path, text)
        unique_shas = list({c["sha256"] for c in chunks})
        cached_blobs: dict[str, bytes] = {}
        if unique_shas:
            with self._db_lock:
                for start in range(0, len(unique_shas), 200):
                    batch = unique_shas[start:start + 200]
                    qmarks = ",".join("?" for _ in batch)
                    for csha, blob in self._con.execute(
                            f"SELECT sha256, vector FROM chunk_vectors WHERE sha256 IN ({qmarks})",
                            batch).fetchall():
                        cached_blobs[csha] = blob

        # Compute uncached embeddings OUTSIDE self._db_lock in one vectorized batch.
        missing_chunks = []
        seen_missing: set[str] = set()
        for c in chunks:
            if c["sha256"] not in cached_blobs and c["sha256"] not in seen_missing:
                seen_missing.add(c["sha256"])
                missing_chunks.append(c)

        new_cache_rows = []
        if missing_chunks:
            texts = [f"{c['path']}\n{c['symbol']}\n{c['text'][:2000]}" for c in missing_chunks]
            vecs = self.embedder.embed(texts, kind="passage")
            for c, vec in zip(missing_chunks, vecs):
                blob = np.asarray(vec, dtype=np.float32).tobytes()
                cached_blobs[c["sha256"]] = blob
                new_cache_rows.append((c["sha256"], blob))

        now = time.time()
        chunk_rows = []
        vec_items = []
        for chunk in chunks:
            blob = cached_blobs[chunk["sha256"]]
            chunk_key = f"{project_id}:{worktree_id}:{path}:{chunk['start_line']}:{chunk['sha256'][:12]}"
            chunk_rows.append((chunk_key, project_id, worktree_id, path, chunk["start_line"],
                               chunk["end_line"], chunk["symbol"], chunk["kind"], chunk["sha256"],
                               chunk["snippet"], now))
            vec_items.append((chunk_key, np.frombuffer(blob, dtype=np.float32),
                              {"project_id": project_id, "worktree_id": worktree_id,
                               "path": path, "start_line": chunk["start_line"],
                               "end_line": chunk["end_line"], "symbol": chunk["symbol"],
                               "kind": chunk["kind"]}))

        with self._db_lock, self._con:
            old_keys = [r[0] for r in self._con.execute(
                "SELECT chunk_key FROM chunks WHERE project_id=? AND worktree_id=? AND path=?",
                (project_id, worktree_id, path)).fetchall()]
            if new_cache_rows:
                self._con.executemany(
                    "INSERT OR REPLACE INTO chunk_vectors (sha256, vector) VALUES (?,?)",
                    new_cache_rows)
            self._con.execute(
                "DELETE FROM chunks WHERE project_id=? AND worktree_id=? AND path=?",
                (project_id, worktree_id, path))
            self._con.execute(
                "INSERT OR REPLACE INTO files (project_id, worktree_id, path, sha256, size,"
                " updated_at) VALUES (?,?,?,?,?,?)",
                (project_id, worktree_id, path, sha, len(text), now))
            if chunk_rows:
                self._con.executemany(
                    "INSERT OR REPLACE INTO chunks (chunk_key, project_id, worktree_id, path,"
                    " start_line, end_line, symbol, kind, sha256, snippet, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)", chunk_rows)
        self.vectors.delete_many("code", old_keys)
        self.vectors.upsert_many("code", vec_items)
        return {"embedded": len(missing_chunks), "chunks": len(chunks),
                "symbols": len(symbols), "unchanged": 0}

    def _drop_file(self, project_id: str, worktree_id: str, path: str) -> None:
        with self._db_lock, self._con:
            keys = [r[0] for r in self._con.execute(
                "SELECT chunk_key FROM chunks WHERE project_id=? AND worktree_id=? AND path=?",
                (project_id, worktree_id, path)).fetchall()]
            self._con.execute("DELETE FROM chunks WHERE project_id=? AND worktree_id=? AND path=?",
                              (project_id, worktree_id, path))
            self._con.execute("DELETE FROM files WHERE project_id=? AND worktree_id=? AND path=?",
                              (project_id, worktree_id, path))
        self.vectors.delete_many("code", keys)

    def index_local_project(self, project_id: str, root_path: str, worktree_id: str = "local",
                            yield_s: float = 0.0, stop_event: threading.Event | None = None) -> dict:
        import os as _os
        root = Path(root_path).expanduser().resolve()
        if not root.is_dir():
            return {"status": "error", "error": f"not a directory: {root}"}
        project_id = str(project_id or "").strip()
        worktree_id = str(worktree_id or "local")
        patterns = _gitignore_patterns(root)
        totals = {"files": 0, "chunks": 0, "symbols": 0, "embedded": 0,
                  "unchanged": 0, "skipped": 0}
        for dirpath, dirnames, filenames in _os.walk(root):
            if stop_event is not None and stop_event.is_set():
                return {"status": "stopped", "project_id": project_id, **totals}
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
            rel_dir = _os.path.relpath(dirpath, root)
            for name in sorted(filenames):
                if stop_event is not None and stop_event.is_set():
                    return {"status": "stopped", "project_id": project_id, **totals}
                rel = name if rel_dir == "." else f"{rel_dir}/{name}"
                path = Path(dirpath) / name
                if name.startswith(".") or path.suffix.lower() in BINARY_EXTS or _ignored(rel, name, patterns):
                    totals["skipped"] += 1
                    continue
                try:
                    if path.stat().st_size > MAX_FILE_BYTES:
                        totals["skipped"] += 1
                        continue
                    raw = path.read_bytes()
                except OSError:
                    totals["skipped"] += 1
                    continue
                if b"\x00" in raw[:8192]:
                    totals["skipped"] += 1
                    continue
                text = raw.decode("utf-8", errors="replace")
                stats = self._store_file(project_id, worktree_id, rel, text)
                totals["files"] += 1
                totals["chunks"] += stats["chunks"]
                totals["symbols"] += stats["symbols"]
                totals["embedded"] += stats["embedded"]
                totals["unchanged"] += stats["unchanged"]
                if yield_s > 0 and stats["embedded"] > 0:
                    time.sleep(yield_s)
        return {"status": "ok", "project_id": project_id, "worktree_id": worktree_id,
                "root": str(root), **totals}

    def sync_begin(self, body: dict) -> tuple:
        project_id = str((body or {}).get("project_id") or "")
        worktree_id = str(body.get("worktree_id") or "main")
        if not project_id:
            return 400, {"error": "project_id required"}
        generation = "gen_" + secrets.token_hex(8)
        with self._db_lock, self._con:
            self._con.execute(
                "INSERT INTO sync_generations (generation, project_id, worktree_id, created_at)"
                " VALUES (?,?,?,?)", (generation, project_id, worktree_id, time.time()))
            base_files = {r[0]: r[1] for r in self._con.execute(
                "SELECT path, sha256 FROM files WHERE project_id=? AND worktree_id=?",
                (project_id, worktree_id)).fetchall()}
        return 200, {"generation": generation, "base_files": base_files,
                     "delta_supported": True, "status": "ok"}

    def sync_files(self, body: dict) -> tuple:
        body = body or {}
        generation = str(body.get("generation") or "")
        with self._db_lock:
            exists = self._con.execute("SELECT 1 FROM sync_generations WHERE generation=?",
                                       (generation,)).fetchone()
        if not exists:
            return 404, {"error": "unknown generation; call /sync/begin first"}
        rows = []
        for f in body.get("files") or []:
            if not isinstance(f, dict) or not f.get("path"):
                continue
            content_b64 = str(f.get("content_b64") or "")
            try:
                text = base64.b64decode(content_b64).decode("utf-8", errors="replace") \
                    if content_b64 else str(f.get("content") or "")
            except (ValueError, TypeError):
                return 400, {"error": f"bad content_b64 for {f.get('path')}"}
            sha = str(f.get("sha256") or hashlib.sha256(text.encode(errors="replace")).hexdigest())
            rows.append((generation, str(f["path"])[:1024], sha, text))
        if rows:
            with self._db_lock, self._con:
                self._con.executemany(
                    "INSERT OR REPLACE INTO sync_files (generation, path, sha256, content)"
                    " VALUES (?,?,?,?)", rows)
        return 200, {"status": "ok", "generation": generation, "accepted": len(rows)}

    def sync_commit(self, body: dict) -> tuple:
        body = body or {}
        generation = str(body.get("generation") or "")
        with self._db_lock:
            row = self._con.execute("SELECT project_id, worktree_id FROM sync_generations WHERE generation=?",
                                    (generation,)).fetchone()
            if not row:
                return 404, {"error": "unknown generation; call /sync/begin first"}
            project_id, worktree_id = row
            staged = self._con.execute(
                "SELECT path, sha256, content FROM sync_files WHERE generation=?",
                (generation,)).fetchall()
        manifest = body.get("manifest") or {}
        manifest_files = manifest.get("files") or {}
        totals = {"files": 0, "chunks": 0, "symbols": 0, "embedded": 0, "unchanged": 0}
        for path, _sha, content in staged:
            stats = self._store_file(project_id, worktree_id, path, content)
            totals["files"] += 1
            totals["chunks"] += stats["chunks"]
            totals["symbols"] += stats["symbols"]
            totals["embedded"] += stats["embedded"]
            totals["unchanged"] += stats["unchanged"]
            if stats["embedded"] > 0:
                time.sleep(0.001)
        if isinstance(manifest_files, dict) and manifest_files:
            with self._db_lock:
                known = {r[0] for r in self._con.execute(
                    "SELECT path FROM files WHERE project_id=? AND worktree_id=?",
                    (project_id, worktree_id)).fetchall()}
            for path in sorted(known - set(manifest_files)):
                self._drop_file(project_id, worktree_id, path)
            with self._db_lock, self._con:
                for path, sha in manifest_files.items():
                    db_sha = self._con.execute(
                        "SELECT sha256 FROM files WHERE project_id=? AND worktree_id=? AND path=?",
                        (project_id, worktree_id, path)).fetchone()
                    if db_sha and db_sha[0] != sha:
                        self._con.execute(
                            "UPDATE files SET sha256=? WHERE project_id=? AND worktree_id=? AND path=?",
                            (sha, project_id, worktree_id, path))
        with self._db_lock, self._con:
            self._con.execute("UPDATE sync_generations SET status='ready' WHERE generation=?",
                              (generation,))
            self._con.execute("DELETE FROM sync_files WHERE generation=?", (generation,))
        return 200, {"status": "ready", "generation": generation,
                     "project_id": project_id, "worktree_id": worktree_id, **totals}

    def sync_inventory(self, body: dict) -> tuple:
        body = body or {}
        project_id = str(body.get("project_id") or "")
        worktree_id = str(body.get("worktree_id") or "main")
        with self._db_lock:
            gen = self._con.execute(
                "SELECT generation FROM sync_generations WHERE project_id=? AND worktree_id=?"
                " AND status='ready' ORDER BY created_at DESC LIMIT 1",
                (project_id, worktree_id)).fetchone()
            files = {r[0]: r[1] for r in self._con.execute(
                "SELECT path, sha256 FROM files WHERE project_id=? AND worktree_id=?",
                (project_id, worktree_id)).fetchall()}
        return 200, {"status": "ok", "generation": gen[0] if gen else None,
                     "files": files, "project_id": project_id, "worktree_id": worktree_id}

    def _chunk_rows(self, project_id: str) -> list:
        with self._db_lock:
            rows = self._con.execute(
                "SELECT chunk_key, project_id, worktree_id, path, start_line, end_line, symbol,"
                " kind, snippet FROM chunks WHERE project_id=?", (project_id,)).fetchall()
        return [{"chunk_key": r[0], "project_id": r[1], "worktree_id": r[2], "path": r[3],
                 "start_line": r[4], "end_line": r[5], "symbol": r[6], "kind": r[7],
                 "snippet": r[8]} for r in rows]

    def search(self, body: dict) -> tuple:
        body = body or {}
        project_id = str(body.get("project_id") or "")
        query = str(body.get("query") or "").strip()
        mode = str(body.get("mode") or "hybrid")
        if mode not in ("structural", "semantic", "hybrid"):
            mode = "hybrid"
        if not project_id or not query:
            return 400, {"error": "project_id and query required"}
        try:
            limit = max(1, min(int(body.get("limit") or 10), 50))
        except (TypeError, ValueError):
            limit = 10
        rows = self._chunk_rows(project_id)
        q_tokens = _tokenize(query)
        scores = {}
        if mode in ("structural", "hybrid"):
            for row in rows:
                hay = _tokenize(f"{row['path']} {row['symbol']} {row['kind']} {row['snippet']}")
                struct = len(q_tokens & hay) / max(len(q_tokens), 1)
                if row["symbol"] and row["symbol"].lower() in query.lower():
                    struct = min(1.0, struct + 0.5)
                scores[row["chunk_key"]] = struct if mode == "structural" else 0.4 * struct
        if mode in ("semantic", "hybrid"):
            try:
                hits = self.vectors.search(
                    "code", self.embedder.embed([query], kind="query")[0], limit=max(limit * 4, 20),
                    filter_fn=lambda meta: meta.get("project_id") == project_id)
                for item_id, score, _ in hits:
                    if mode == "semantic":
                        scores[item_id] = score
                    else:
                        scores[item_id] = scores.get(item_id, 0.0) + 0.6 * score
            except Exception:
                pass
        ranked = sorted(scores.items(), key=lambda kv: -kv[1])[:limit]
        by_key = {r["chunk_key"]: r for r in rows}
        results = []
        for key, score in ranked:
            row = by_key.get(key)
            if not row:
                continue
            results.append({"path": row["path"], "start_line": row["start_line"],
                            "end_line": row["end_line"], "symbol": row["symbol"],
                            "snippet": row["snippet"][:300], "score": round(float(score), 6),
                            "mode": mode})
        return 200, {"project_id": project_id, "query": query, "mode": mode,
                     "results": results, "total": len(results)}

    def symbol_search(self, body: dict) -> tuple:
        body = body or {}
        project_id = str(body.get("project_id") or "")
        query = str(body.get("query") or "").strip().lower()
        if not project_id or not query:
            return 400, {"error": "project_id and query required"}
        with self._db_lock:
            rows = self._con.execute(
                "SELECT path, start_line, end_line, symbol, kind FROM chunks"
                " WHERE project_id=? AND symbol != '' ORDER BY path, start_line",
                (project_id,)).fetchall()
        results = [{"path": r[0], "start_line": r[1], "end_line": r[2], "symbol": r[3],
                    "kind": r[4], "score": 1.0 if query == r[3].lower() else 0.7,
                    "mode": "structural"}
                   for r in rows if query in r[3].lower()]
        results.sort(key=lambda r: -r["score"])
        return 200, {"project_id": project_id, "query": query,
                     "results": results[:50], "total": len(results)}

    def projects(self) -> tuple:
        with self._db_lock:
            rows = self._con.execute(
                "SELECT project_id, worktree_id, COUNT(*), MAX(updated_at) FROM files"
                " GROUP BY project_id, worktree_id ORDER BY project_id").fetchall()
            out = []
            for pid, wt, nfiles, updated_at in rows:
                nchunks = self._con.execute(
                    "SELECT COUNT(*) FROM chunks WHERE project_id=? AND worktree_id=?",
                    (pid, wt)).fetchone()[0]
                nsymbols = self._con.execute(
                    "SELECT COUNT(*) FROM chunks WHERE project_id=? AND worktree_id=? AND symbol != ''",
                    (pid, wt)).fetchone()[0]
                out.append({"project_id": pid, "worktree_id": wt, "files": nfiles,
                            "chunks": nchunks, "symbols": nsymbols, "updated_at": updated_at})
        return 200, {"projects": out}

    def delete_project(self, body: dict) -> tuple:
        project_id = str((body or {}).get("project_id") or "")
        if not project_id:
            return 400, {"error": "project_id required"}
        with self._db_lock, self._con:
            keys = [r[0] for r in self._con.execute(
                "SELECT chunk_key FROM chunks WHERE project_id=?", (project_id,)).fetchall()]
            self._con.execute("DELETE FROM chunks WHERE project_id=?", (project_id,))
            self._con.execute("DELETE FROM files WHERE project_id=?", (project_id,))
        self.vectors.delete_many("code", keys)
        return 200, {"status": "ok", "project_id": project_id, "deleted_chunks": len(keys)}

    def purge_stale_generations(self, max_age_s: float = 3600.0) -> int:
        cutoff = time.time() - max_age_s
        with self._db_lock, self._con:
            stale = [r[0] for r in self._con.execute(
                "SELECT generation FROM sync_generations WHERE status='open' AND created_at < ?",
                (cutoff,)).fetchall()]
            for gen in stale:
                self._con.execute("DELETE FROM sync_files WHERE generation=?", (gen,))
                self._con.execute("UPDATE sync_generations SET status='expired' WHERE generation=?", (gen,))
        return len(stale)

    def index_status(self, body: dict) -> tuple:
        project_id = str((body or {}).get("project_id") or "")
        with self._db_lock:
            files = self._con.execute("SELECT COUNT(*) FROM files WHERE project_id=?", (project_id,)).fetchone()[0]
            symbols = self._con.execute("SELECT COUNT(*) FROM chunks WHERE project_id=? AND symbol != ''",
                                        (project_id,)).fetchone()[0]
            gen = self._con.execute(
                "SELECT generation FROM sync_generations WHERE project_id=? AND status='ready'"
                " ORDER BY created_at DESC LIMIT 1", (project_id,)).fetchone()
        watched = next((f for f in (self.watcher.cfg["folders"] if self.watcher else [])
                        if f.get("project_id") == project_id), None)
        state = (watched or {}).get("status") if watched and watched.get("status") in ("indexing", "error") \
            else ("ready" if files else "empty")
        return 200, {"project_id": project_id, "state": state,
                     "ready_generation": gen[0] if gen else ("local" if files else None),
                     "ready": {"source_instance": "builtin-cpu", "branch": None},
                     "structural_counts": {"files": files, "symbols": symbols, "edges": 0},
                     "last_error": (watched or {}).get("last_error"),
                     "supported_modes": ["structural", "semantic", "hybrid"]}

    def _watcher_post(self, subpath: str, body: dict) -> tuple:
        w = self.watcher
        if w is None:
            return 503, {"error": "watcher not running"}
        try:
            if subpath == "add":
                # Async by default over HTTP so adding a large repository never blocks the dashboard server.
                sync_wait = bool(body.get("sync_wait"))
                res = w.add_folder(body.get("path"), body.get("project_id") or None,
                                   index_now=body.get("index_now", True) is not False,
                                   async_index=not sync_wait)
            elif subpath == "remove":
                res = w.remove_folder(body.get("path") or body.get("project_id"),
                                      delete_index=bool(body.get("delete_index")))
            elif subpath == "sync":
                sync_wait = bool(body.get("sync_wait"))
                if sync_wait:
                    res = {"status": "ok", "results": w.sync(body.get("path") or body.get("project_id"))}
                else:
                    res = {"status": "ok", "results": w.enqueue_sync(body.get("path") or body.get("project_id"))}
            elif subpath == "settings":
                res = {"status": "ok", "settings": w.update_settings(body)}
            elif subpath == "purge_stale":
                res = {"status": "ok", "purged": self.purge_stale_generations(0.0)}
            else:
                return 404, {"error": "not_found"}
        except (TypeError, ValueError) as exc:
            return 400, {"error": str(exc)}
        return (400 if res.get("status") == "error" else 200), res

    def file_outline(self, body: dict) -> tuple:
        body = body or {}
        project_id = str(body.get("project_id") or "")
        path = str(body.get("path") or "")
        with self._db_lock:
            rows = self._con.execute(
                "SELECT start_line, end_line, symbol, kind FROM chunks"
                " WHERE project_id=? AND path=? AND symbol != '' ORDER BY start_line",
                (project_id, path)).fetchall()
        return 200, {"project_id": project_id, "path": path,
                     "symbols": [{"symbol": r[2], "kind": r[3], "start_line": r[0],
                                  "end_line": r[1]} for r in rows]}

    def _mcp_text(self, payload) -> str:
        return json.dumps(payload, ensure_ascii=False)

    def mcp(self, body: dict) -> tuple:
        body = body or {}
        req_id = body.get("id")
        method = str(body.get("method") or "")
        if method == "tools/list":
            tools = [
                {"name": "search_code", "description": "Semantic+structural code search",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"},
                                                "query": {"type": "string"},
                                                "mode": {"type": "string"},
                                                "limit": {"type": "integer"}}}},
                {"name": "symbol_search", "description": "Structural symbol search",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"},
                                                "query": {"type": "string"}}}},
                {"name": "file_outline", "description": "Symbols of one file",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"},
                                                "path": {"type": "string"}}}},
                {"name": "list_projects", "description": "Indexed projects",
                 "inputSchema": {"type": "object", "properties": {}}},
                {"name": "index_project", "description": "Index a local directory",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"},
                                                "path": {"type": "string"}}}},
                {"name": "status", "description": "Index status",
                 "inputSchema": {"type": "object", "properties": {}}},
                {"name": "index_status", "description": "Per-project index status",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"}}}},
            ]
            return 200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}
        if method != "tools/call":
            return 200, {"jsonrpc": "2.0", "id": req_id,
                         "error": {"code": -32601, "message": f"unknown method '{method}'"}}
        params = body.get("params") or {}
        tool = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if tool == "search_code":
            status, res = self.search(args)
        elif tool == "symbol_search":
            status, res = self.symbol_search(args)
        elif tool == "file_outline":
            status, res = self.file_outline(args)
        elif tool == "list_projects":
            status, res = self.projects()
        elif tool == "index_project":
            res = self.index_local_project(str(args.get("project_id") or ""),
                                           str(args.get("path") or ""), yield_s=0.002)
            status = 400 if res.get("status") == "error" else 200
        elif tool == "status":
            status, res = self.projects()
        elif tool == "index_status":
            status, res = self.index_status(args)
        else:
            return 200, {"jsonrpc": "2.0", "id": req_id,
                         "error": {"code": -32602, "message": f"unknown tool '{tool}'"}}
        if status >= 400:
            return 200, {"jsonrpc": "2.0", "id": req_id,
                         "result": {"content": [{"type": "text", "text": self._mcp_text(res)}],
                                    "isError": True}}
        return 200, {"jsonrpc": "2.0", "id": req_id,
                     "result": {"content": [{"type": "text", "text": self._mcp_text(res)}]}}

    def handle(self, method: str, subpath: str, query: dict, body: dict) -> tuple:
        method = (method or "GET").upper()
        subpath = (subpath or "").strip("/")
        body = body or {}
        if method == "GET":
            if subpath == "health":
                return 200, {"status": "ok", "mode": "builtin-cpu",
                             "embedder": self.embedder.status()}
            if subpath == "api/v1/projects":
                return self.projects()
            if subpath == "api/v1/search":
                return self.search(dict(query or {}))
            if subpath == "api/v1/watchers":
                return (200, self.watcher.status()) if self.watcher else (503, {"error": "watcher not running"})
        elif method == "POST":
            if subpath.startswith("api/v1/watchers/"):
                return self._watcher_post(subpath.rsplit("/", 1)[-1], body)
            if subpath == "api/v1/search":
                return self.search(body)
            if subpath == "api/v1/index_local":
                return 200, self.index_local_project(str(body.get("project_id") or ""),
                                                     str(body.get("path") or ""), yield_s=0.002)
            if subpath == "api/v1/admin/delete_project":
                return self.delete_project(body)
            if subpath == "api/v1/admin/purge_stale":
                return 200, {"status": "ok", "purged": self.purge_stale_generations(0.0)}
            if subpath == "sync/begin":
                return self.sync_begin(body)
            if subpath == "sync/files":
                return self.sync_files(body)
            if subpath == "sync/commit":
                return self.sync_commit(body)
            if subpath == "sync/inventory":
                return self.sync_inventory(body)
            if subpath == "mcp":
                return self.mcp(body)
        return 404, {"error": "not_found"}
