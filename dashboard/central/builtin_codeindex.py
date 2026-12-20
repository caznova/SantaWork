"""Built-in Code Index: structural symbols + CPU semantic search + MCP JSON-RPC (zero external).

Designed for non-blocking concurrency:
- Batch passage embeddings per file outside the SQLite lock so ONNX CPU work never holds DB locks.
- Cooperative `yield_s` micro-sleep between files during background walks so HTTP handlers stay <5ms.
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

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
IMPORT_RE = re.compile(
    r"^\s*(?:from\s+([A-Za-z0-9_./-]+)\s+import\b|import\s+(?:type\s+)?(?:[^'\";\n]+\s+from\s+)?['\"]?([A-Za-z0-9_./@-]+)['\"]?|"
    r"use\s+([A-Za-z0-9_:]+)|using\s+(?:static\s+)?([A-Za-z0-9_.]+)\s*;)")
IDENT_QUERY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:/-]*$")
_LSP_LOCK = threading.Lock()
_LSP_MODULES: tuple | None = None


def _safe_rel_path(rel: str) -> str | None:
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel or ":" in rel:
        return None
    if rel.startswith("/") or any(p in ("", ".", "..") for p in rel.split("/")):
        return None
    return rel


def _load_lsp_modules(state_dir: Path):
    global _LSP_MODULES
    with _LSP_LOCK:
        if not os.environ.get("CODEINDEX_LSP_CONFIG"):
            candidates = [
                state_dir / "central" / "lsp-operator.json",
                state_dir / "code-index" / "etc" / "lsp-operator.json",
            ]
            if os.environ.get("CODEINDEX_ROOT"):
                candidates.append(Path(os.environ["CODEINDEX_ROOT"]) / "etc" / "lsp-operator.json")
            candidates.append(Path.home() / "services" / "code-index" / "etc" / "lsp-operator.json")
            candidates.append(Path("/opt/santawork/code-index/etc/lsp-operator.json"))
            for cand in candidates:
                try:
                    resolved = cand.expanduser().resolve()
                    if resolved.is_file():
                        os.environ["CODEINDEX_LSP_CONFIG"] = str(resolved)
                        break
                except OSError:
                    continue
        if _LSP_MODULES is not None:
            return _LSP_MODULES
        app_dir = Path(__file__).resolve().parents[2] / "services" / "code-index" / "app"
        if str(app_dir) not in sys.path:
            sys.path.insert(0, str(app_dir))
        import indexer as _lsp_indexer
        import lsp_adapter as _lsp_adapter
        import lsp_context as _lsp_ctx

        # Allow PATH-installed language servers on standalone hosts without staged tools dir
        node_bin = shutil.which("node")
        for key, bin_name in (("swift", "sourcekit-lsp"),
                              ("typescript", "typescript-language-server"),
                              ("python", "pyright-langserver")):
            spec = _lsp_adapter.LSP_SERVERS.get(key)
            if not spec:
                continue
            if all(Path(p).is_file() for p in spec["cmd"] if not p.startswith("--")):
                continue
            found = shutil.which(bin_name)
            if not found:
                continue
            real_bin = str(Path(found).resolve())
            if key == "swift":
                spec["cmd"] = [real_bin]
            elif node_bin:
                spec["cmd"] = [str(Path(node_bin).resolve()), real_bin, "--stdio"]
        _LSP_MODULES = (_lsp_adapter, _lsp_ctx, _lsp_indexer.Fail)
        return _LSP_MODULES


def _pkg_version(pkg_json: Path, prefix: str) -> str | None:
    try:
        ver = json.loads(pkg_json.read_text(encoding="utf-8")).get("version")
        return f"{prefix} {ver}" if isinstance(ver, str) and ver else None
    except (OSError, ValueError):
        return None


def _tokenize(text: str) -> set:
    low = (text or "").lower()
    toks = set(re.findall(r"[a-z0-9]+", low))
    for run in re.findall(r"[\u0e00-\u0e7f]{2,}", low):
        toks.add(run)
        if len(run) >= 3:
            toks.update(run[i:i + 3] for i in range(len(run) - 2))
    return toks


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
        self.mirrors_dir = central / "mirrors"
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
        self._synced_sig: tuple[str, int] | None = None
        self._reindexing_bg = False
        self.watcher = None

    def _current_code_signature(self) -> tuple[str, int] | None:
        cur_sig = self.vectors.collection_signature("code")
        if cur_sig is not None:
            return cur_sig
        with self._db_lock:
            row = self._con.execute("SELECT length(vector) FROM chunk_vectors LIMIT 1").fetchone()
        if row is not None and row[0]:
            return "legacy", int(row[0]) // 4
        return None

    def _reindex_mirrors_background(self, pending_files: list[tuple[str, str, str]]) -> None:
        try:
            for pid, wid, rel_path in pending_files:
                safe = _safe_rel_path(rel_path)
                if not safe:
                    continue
                f = self._mirror_root(pid, wid) / safe
                if not f.is_file():
                    continue
                try:
                    txt = f.read_text(encoding="utf-8", errors="replace")
                    self._store_file(pid, wid, safe, txt)
                except Exception:
                    pass
                time.sleep(0.005)
        finally:
            self._reindexing_bg = False

    def _ensure_vectors_current(self, allow_bg_rebuild: bool = True) -> None:
        sig_fn = getattr(self.embedder, "signature", None)
        cur_sig = self._current_code_signature()
        if cur_sig is None:
            return
        self.embedder.ensure_loaded()
        target_sig = sig_fn() if callable(sig_fn) else (self.embedder.model_id, int(self.embedder.dim))
        if self._synced_sig == target_sig and cur_sig == target_sig:
            return
        pending_files: list[tuple[str, str, str]] = []
        with self._db_lock:
            if cur_sig != target_sig:
                pending_files = list(self._con.execute(
                    "SELECT project_id, worktree_id, path FROM files").fetchall())
                self.vectors.clear_collection("code")
                with self._con:
                    self._con.execute("DELETE FROM chunk_vectors")
                    self._con.execute("UPDATE files SET sha256 = ''")
            self.vectors.set_collection_signature("code", *target_sig)
            self._synced_sig = target_sig
        if allow_bg_rebuild and pending_files and not self._reindexing_bg:
            self._reindexing_bg = True
            threading.Thread(
                target=self._reindex_mirrors_background,
                args=(pending_files,),
                name="codeindex-model-reindex",
                daemon=True,
            ).start()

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
        self._ensure_vectors_current(allow_bg_rebuild=False)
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
        if vec_items:
            sig_fn = getattr(self.embedder, "signature", None)
            target_sig = sig_fn() if callable(sig_fn) else (self.embedder.model_id, int(self.embedder.dim))
            if self._synced_sig != target_sig:
                self.vectors.set_collection_signature("code", *target_sig)
                self._synced_sig = target_sig
        return {"embedded": len(missing_chunks), "chunks": len(chunks),
                "symbols": len(symbols), "unchanged": 0}

    def _mirror_root(self, project_id: str, worktree_id: str) -> Path:
        safe_pid = re.sub(r"[^A-Za-z0-9._-]+", "_", project_id or "default").strip("._") or "default"
        safe_wt = re.sub(r"[^A-Za-z0-9._-]+", "_", worktree_id or "main").strip("._") or "main"
        return self.mirrors_dir / safe_pid / safe_wt

    def _write_mirror_file(self, project_id: str, worktree_id: str, rel: str, text: str) -> None:
        safe = _safe_rel_path(rel)
        if not safe:
            return
        root = self._mirror_root(project_id, worktree_id)
        try:
            root.mkdir(parents=True, exist_ok=True)
            root_res = root.resolve()
            target = (root_res / safe)
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.parent.resolve().is_relative_to(root_res):
                return
            if target.is_symlink():
                target.unlink()
            target.write_bytes(text.encode("utf-8", errors="replace"))
        except OSError:
            pass

    def _delete_mirror_file(self, project_id: str, worktree_id: str, rel: str) -> None:
        safe = _safe_rel_path(rel)
        if not safe:
            return
        root = self._mirror_root(project_id, worktree_id)
        target = root / safe
        try:
            if target.is_file() or target.is_symlink():
                target.unlink()
        except OSError:
            pass

    def _watched_root(self, project_id: str) -> Path | None:
        if not self.watcher:
            return None
        for f in self.watcher.cfg.get("folders") or []:
            if isinstance(f, dict) and f.get("project_id") == project_id and f.get("path"):
                try:
                    p = Path(f["path"]).expanduser().resolve()
                    if p.is_dir():
                        return p
                except OSError:
                    continue
        return None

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
        self._delete_mirror_file(project_id, worktree_id, path)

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
        seen_rels: set[str] = set()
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
                seen_rels.add(rel)
                stats = self._store_file(project_id, worktree_id, rel, text)
                totals["files"] += 1
                totals["chunks"] += stats["chunks"]
                totals["symbols"] += stats["symbols"]
                totals["embedded"] += stats["embedded"]
                totals["unchanged"] += stats["unchanged"]
                if yield_s > 0 and stats["embedded"] > 0:
                    time.sleep(yield_s)
        with self._db_lock:
            gone = [r[0] for r in self._con.execute(
                "SELECT path FROM files WHERE project_id=? AND worktree_id=?",
                (project_id, worktree_id)).fetchall() if r[0] not in seen_rels]
        for rel in gone:
            self._drop_file(project_id, worktree_id, rel)
        totals["deleted"] = len(gone)
        return {"status": "ok", "project_id": project_id, "worktree_id": worktree_id,
                "root": str(root), **totals}

    def sync_begin(self, body: dict) -> tuple:
        project_id = str((body or {}).get("project_id") or "")
        worktree_id = str(body.get("worktree_id") or "main")
        if not project_id:
            return 400, {"error": "project_id required"}
        generation = "gen_" + secrets.token_hex(8)
        has_local_watch = self._watched_root(project_id) is not None
        mirror_root = self._mirror_root(project_id, worktree_id)
        has_mirror_dir = mirror_root.is_dir()
        with self._db_lock, self._con:
            self._con.execute(
                "INSERT INTO sync_generations (generation, project_id, worktree_id, created_at)"
                " VALUES (?,?,?,?)", (generation, project_id, worktree_id, time.time()))
            rows = self._con.execute(
                "SELECT path, sha256 FROM files WHERE project_id=? AND worktree_id=?",
                (project_id, worktree_id)).fetchall()
        if has_local_watch:
            base_files = {r[0]: r[1] for r in rows}
        elif not has_mirror_dir:
            base_files = {}
        else:
            base_files = {r[0]: r[1] for r in rows if (mirror_root / r[0]).is_file()}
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
            self._write_mirror_file(project_id, worktree_id, path, content)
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

    def _effective_worktree(self, project_id: str, requested_wt: str | None = None) -> str | None:
        req = str(requested_wt or "").strip()
        with self._db_lock:
            wts = [r[0] for r in self._con.execute(
                "SELECT DISTINCT worktree_id FROM chunks WHERE project_id=?", (project_id,)).fetchall()]
        if not wts:
            return req or None
        if len(wts) == 1:
            return wts[0]
        if req and req in wts:
            return req
        if "local" in wts and self._watched_root(project_id) is not None:
            return "local"
        if "main" in wts:
            return "main"
        return sorted(wts)[0]

    def _chunk_rows(self, project_id: str, worktree_id: str | None = None) -> list:
        eff_wt = self._effective_worktree(project_id, worktree_id)
        with self._db_lock:
            if eff_wt:
                rows = self._con.execute(
                    "SELECT chunk_key, project_id, worktree_id, path, start_line, end_line, symbol,"
                    " kind, snippet FROM chunks WHERE project_id=? AND worktree_id=?",
                    (project_id, eff_wt)).fetchall()
            else:
                rows = self._con.execute(
                    "SELECT chunk_key, project_id, worktree_id, path, start_line, end_line, symbol,"
                    " kind, snippet FROM chunks WHERE project_id=?", (project_id,)).fetchall()
        return [{"chunk_key": r[0], "project_id": r[1], "worktree_id": r[2], "path": r[3],
                 "start_line": r[4], "end_line": r[5], "symbol": r[6], "kind": r[7],
                 "snippet": r[8]} for r in rows]

    def search(self, body: dict) -> tuple:
        body = body or {}
        project_id = str(body.get("project_id") or "")
        req_wt = str(body.get("worktree_id") or "").strip() or None
        eff_wt = self._effective_worktree(project_id, req_wt) if project_id else None
        query = str(body.get("query") or "").strip()
        mode_req = str(body.get("mode") or "hybrid")
        if mode_req == "auto":
            mode = "hybrid" if IDENT_QUERY_RE.match(query) else "semantic"
        elif mode_req in ("structural", "semantic", "hybrid"):
            mode = mode_req
        else:
            mode = "hybrid"
        if not project_id or not query:
            return 400, {"error": "project_id and query required"}
        try:
            limit = max(1, min(int(body.get("limit") or 10), 50))
        except (TypeError, ValueError):
            limit = 10
        rows = self._chunk_rows(project_id, eff_wt)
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
                self._ensure_vectors_current(allow_bg_rebuild=True)
                hits = self.vectors.search(
                    "code", self.embedder.embed([query], kind="query")[0], limit=max(limit * 4, 20),
                    filter_fn=lambda meta: meta.get("project_id") == project_id
                    and (not eff_wt or meta.get("worktree_id") == eff_wt))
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
                            "name": row["symbol"] or None, "kind": row["kind"] or None,
                            "snippet": row["snippet"][:300], "score": round(float(score), 6),
                            "mode": mode})
        return 200, {"project_id": project_id, "query": query, "mode": mode,
                     "mode_used": mode, "results": results, "total": len(results)}

    def symbol_search(self, body: dict) -> tuple:
        body = body or {}
        project_id = str(body.get("project_id") or "")
        req_wt = str(body.get("worktree_id") or "").strip() or None
        eff_wt = self._effective_worktree(project_id, req_wt) if project_id else None
        raw_q = str(body.get("name") if body.get("name") is not None else (body.get("query") or "")).strip()
        query = raw_q.lower()
        kind_filter = str(body.get("kind") or "").strip().lower()
        fuzzy = bool(body.get("fuzzy", "name" not in body))
        try:
            limit = max(1, min(int(body.get("limit") or 50), 200))
        except (TypeError, ValueError):
            limit = 50
        if not project_id or not query:
            return 400, {"error": "project_id and name/query required"}
        with self._db_lock:
            if eff_wt:
                rows = self._con.execute(
                    "SELECT path, start_line, end_line, symbol, kind FROM chunks"
                    " WHERE project_id=? AND worktree_id=? AND symbol != '' ORDER BY path, start_line",
                    (project_id, eff_wt)).fetchall()
            else:
                rows = self._con.execute(
                    "SELECT path, start_line, end_line, symbol, kind FROM chunks"
                    " WHERE project_id=? AND symbol != '' ORDER BY path, start_line",
                    (project_id,)).fetchall()
        results = []
        for r in rows:
            sym_l = r[3].lower()
            kind_l = (r[4] or "").lower()
            if kind_filter and kind_l != kind_filter:
                continue
            if sym_l == query:
                score = 1.0
            elif fuzzy and query in sym_l:
                score = 0.7
            else:
                continue
            results.append({"path": r[0], "start_line": r[1], "end_line": r[2],
                            "symbol": r[3], "name": r[3], "kind": r[4],
                            "score": score, "mode": "structural"})
        results.sort(key=lambda r: (-r["score"], r["path"], r["start_line"]))
        return 200, {"project_id": project_id, "query": raw_q, "name": raw_q,
                     "results": results[:limit], "total": len(results)}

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
        safe_pid = re.sub(r"[^A-Za-z0-9._-]+", "_", project_id).strip("._")
        if safe_pid:
            shutil.rmtree(self.mirrors_dir / safe_pid, ignore_errors=True)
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

    def _project_generation(self, project_id: str, worktree_id: str = "main") -> str | None:
        with self._db_lock:
            gen = self._con.execute(
                "SELECT generation FROM sync_generations WHERE project_id=? AND worktree_id=?"
                " AND status='ready' ORDER BY created_at DESC LIMIT 1",
                (project_id, worktree_id)).fetchone()
            if not gen:
                gen = self._con.execute(
                    "SELECT generation FROM sync_generations WHERE project_id=? AND status='ready'"
                    " ORDER BY created_at DESC LIMIT 1",
                    (project_id,)).fetchone()
            if gen:
                return gen[0]
            has_files = self._con.execute(
                "SELECT 1 FROM files WHERE project_id=? LIMIT 1", (project_id,)).fetchone()
        return "local" if has_files else None

    def _resolve_source_root(self, project_id: str, worktree_id: str = "main",
                             rel_path: str | None = None) -> Path | None:
        candidates: list[Path] = []
        mirror = self._mirror_root(project_id, worktree_id)
        if mirror.is_dir():
            candidates.append(mirror.resolve())
        watched = self._watched_root(project_id)
        if watched is not None and watched not in candidates:
            candidates.append(watched)
        proj_mirrors = self.mirrors_dir / (re.sub(r"[^A-Za-z0-9._-]+", "_", project_id or "default").strip("._") or "default")
        if proj_mirrors.is_dir():
            for child in sorted(proj_mirrors.iterdir()):
                if child.is_dir():
                    res = child.resolve()
                    if res not in candidates:
                        candidates.append(res)
        if rel_path:
            for root in candidates:
                fp = root / rel_path
                if fp.is_file() and not fp.is_symlink():
                    return root
        return candidates[0] if candidates else None

    def read_source(self, body: dict) -> tuple:
        body = body or {}
        project_id = str(body.get("project_id") or "").strip()
        worktree_id = str(body.get("worktree_id") or "main").strip() or "main"
        rel = _safe_rel_path(str(body.get("path") or ""))
        if not project_id or not rel:
            return 400, {"error": "ERROR 400: project_id and valid relative path required"}
        gen = self._project_generation(project_id, worktree_id)
        expected_gen = body.get("generation")
        if expected_gen is not None and expected_gen != gen:
            return 409, {"error": "ERROR 409: requested generation is no longer the ready generation"}
        root = self._resolve_source_root(project_id, worktree_id, rel)
        if root is None:
            return 404, {"error": "ERROR 404: source mirror not available for this project yet"}
        fp = (root / rel)
        try:
            norm = Path(os.path.normpath(fp))
            if fp.is_symlink() or not fp.is_file() or fp.resolve() != norm:
                return 404, {"error": "ERROR 404: file not in indexed project"}
            raw = fp.read_bytes()
        except OSError:
            return 404, {"error": "ERROR 404: file unreadable"}
        file_sha256 = hashlib.sha256(raw).hexdigest()
        expected_hash = body.get("file_sha256")
        if expected_hash is not None:
            if not isinstance(expected_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
                return 400, {"error": "ERROR 400: file_sha256 must be a 64-hex sha256"}
            if not hmac.compare_digest(expected_hash, file_sha256):
                return 409, {"error": "ERROR 409: requested file hash does not match current source"}
        lines = raw.decode("utf-8", errors="replace").split("\n")
        try:
            s = max(1, int(body.get("start_line") or 1))
            e = min(len(lines), int(body.get("end_line") or (s + 120)))
        except (TypeError, ValueError):
            return 400, {"error": "ERROR 400: start_line and end_line must be integers"}
        return 200, {"path": rel, "generation": gen, "start_line": s, "end_line": e,
                     "total_lines": len(lines), "file_sha256": file_sha256,
                     "content": "\n".join(lines[s - 1:e])}

    def dependencies(self, body: dict) -> tuple:
        body = body or {}
        project_id = str(body.get("project_id") or "").strip()
        worktree_id = str(body.get("worktree_id") or "main").strip() or "main"
        rel = _safe_rel_path(str(body.get("path") or ""))
        if not project_id or not rel:
            return 400, {"error": "ERROR 400: project_id and valid relative path required"}
        try:
            limit = max(1, min(int(body.get("limit") or 50), 200))
        except (TypeError, ValueError):
            limit = 50
        code, src = self.read_source({"project_id": project_id, "worktree_id": worktree_id,
                                      "path": rel, "start_line": 1, "end_line": 10000})
        if code != 200:
            return code, src
        deps = []
        seen = set()
        for lineno, line in enumerate((src.get("content") or "").splitlines(), start=1):
            m = IMPORT_RE.match(line)
            if not m:
                continue
            target = next((g for g in m.groups() if g), "")
            if not target or target in seen:
                continue
            seen.add(target)
            resolution = "candidate" if target.startswith(".") else "exact"
            deps.append({"source": rel, "target": target, "line": lineno,
                         "edge_kind": "import", "resolution": resolution})
            if len(deps) >= limit:
                break
        return 200, {"project_id": project_id, "worktree_id": worktree_id, "path": rel,
                     "dependencies": deps, "total": len(deps)}

    def references(self, body: dict) -> tuple:
        body = body or {}
        project_id = str(body.get("project_id") or "").strip()
        worktree_id = str(body.get("worktree_id") or "main").strip() or "main"
        target = str(body.get("target") or "").strip()
        edge_filter = str(body.get("edge_kind") or "").strip()
        res_filter = str(body.get("resolution") or "").strip()
        if not project_id or not target:
            return 400, {"error": "ERROR 400: project_id and target required"}
        try:
            limit = max(1, min(int(body.get("limit") or 50), 200))
        except (TypeError, ValueError):
            limit = 50
        pat = re.compile(r"\b" + re.escape(target) + r"\b")
        rows = self._chunk_rows(project_id, worktree_id)
        by_file: dict[str, list[dict]] = {}
        for row in rows:
            by_file.setdefault(row["path"], []).append(row)
        root = self._resolve_source_root(project_id, worktree_id)
        refs = []
        seen = set()
        for path in sorted(by_file):
            file_rows = sorted(by_file[path], key=lambda r: r["start_line"])
            full_lines = None
            if root is not None:
                fp = root / path
                try:
                    if fp.is_file() and not fp.is_symlink():
                        full_lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    full_lines = None
            if full_lines is not None:
                for lineno, line in enumerate(full_lines, start=1):
                    if not pat.search(line):
                        continue
                    if SYMBOL_RE.match(line) and any(r["start_line"] == lineno and r["symbol"] == target for r in file_rows):
                        continue
                    enclosing = next((r["symbol"] for r in reversed(file_rows)
                                      if r["start_line"] <= lineno <= r["end_line"] and r["symbol"]), None)
                    edge_kind = "import" if IMPORT_RE.match(line) else "call"
                    resolution = "candidate"
                    if edge_filter and edge_kind != edge_filter:
                        continue
                    if res_filter and resolution != res_filter:
                        continue
                    refs.append({"path": path, "line": lineno, "symbol": enclosing,
                                 "target": target, "edge_kind": edge_kind, "resolution": resolution,
                                 "snippet": line.strip()[:240]})
                    if len(refs) >= limit:
                        break
            else:
                for row in file_rows:
                    snippet = row.get("snippet") or ""
                    if not pat.search(snippet):
                        continue
                    for offset, line in enumerate(snippet.splitlines()):
                        if not pat.search(line):
                            continue
                        lineno = row["start_line"] + offset
                        key = (path, lineno)
                        if key in seen:
                            continue
                        seen.add(key)
                        edge_kind = "import" if IMPORT_RE.match(line) else "call"
                        resolution = "candidate"
                        if edge_filter and edge_kind != edge_filter:
                            continue
                        if res_filter and resolution != res_filter:
                            continue
                        refs.append({"path": path, "line": lineno, "symbol": row["symbol"] or None,
                                     "target": target, "edge_kind": edge_kind, "resolution": resolution,
                                     "snippet": line.strip()[:240]})
                        if len(refs) >= limit:
                            break
                    if len(refs) >= limit:
                        break
            if len(refs) >= limit:
                break
        return 200, {"project_id": project_id, "worktree_id": worktree_id, "target": target,
                     "references": refs, "total": len(refs)}

    def lsp_status(self, body: dict) -> tuple:
        body = body or {}
        project_id = str(body.get("project_id") or "").strip()
        worktree_id = str(body.get("worktree_id") or "main").strip() or "main"
        if not project_id:
            return 400, {"error": "ERROR 400: project_id required"}
        _lsp_adapter, _lsp_ctx, _Fail = _load_lsp_modules(self.state_dir)
        gen = self._project_generation(project_id, worktree_id)
        pr = SimpleNamespace(project_id=project_id, worktree_id=worktree_id,
                             mirror_dir=str(self.mirrors_dir))
        out = _lsp_adapter.tool_status(pr, {"generation": gen})
        backends = out.get("backends") or {}
        npm_dir = _lsp_adapter.NPM
        ts_ver = _pkg_version(npm_dir / "typescript-language-server" / "package.json",
                              "typescript-language-server")
        py_ver = _pkg_version(npm_dir / "pyright" / "package.json", "pyright")
        if "typescript" in backends:
            backends["typescript"].setdefault("build_context", "source-only")
            if ts_ver and backends["typescript"].get("installed"):
                backends["typescript"].setdefault("version", ts_ver)
        if "python" in backends:
            backends["python"].setdefault("build_context", "source-only")
            if py_ver and backends["python"].get("installed"):
                backends["python"].setdefault("version", py_ver)
        if "swift" in backends and backends["swift"].get("installed"):
            backends["swift"].setdefault("version", "sourcekit-lsp")
        for name, bin_name in (("csharp", "csharp-ls"), ("rust", "rust-analyzer")):
            b = backends.get(name)
            if isinstance(b, dict) and not b.get("installed"):
                found = shutil.which(bin_name)
                if found and Path(found).is_file():
                    b["installed"] = True
                    b.setdefault("version", bin_name)
                    b.pop("reason", None)
        return 200, out

    def _lsp_call(self, tool_name: str, body: dict) -> tuple:
        body = body or {}
        project_id = str(body.get("project_id") or "").strip()
        worktree_id = str(body.get("worktree_id") or "main").strip() or "main"
        rel = _safe_rel_path(str(body.get("path") or ""))
        if not project_id or not rel:
            return 400, {"error": "ERROR 400: project_id and valid relative path required"}
        _lsp_adapter, _lsp_ctx, _Fail = _load_lsp_modules(self.state_dir)
        backend, _ = _lsp_adapter._lang_for(rel)
        if not backend:
            return 400, {"error": "ERROR 400: unsupported LSP extension"}
        root = self._resolve_source_root(project_id, worktree_id, rel)
        if root is None:
            return 409, {"error": "ERROR 409: no local or mirrored source directory available for LSP yet"}
        root = root.resolve()
        with self._db_lock:
            rows = self._con.execute(
                "SELECT path, sha256 FROM files WHERE project_id=? AND worktree_id=?",
                (project_id, worktree_id)).fetchall()
            if not rows:
                rows = self._con.execute(
                    "SELECT path, sha256 FROM files WHERE project_id=?",
                    (project_id,)).fetchall()
        db_map = {r[0]: r[1] for r in rows if _safe_rel_path(r[0])}
        db_map.setdefault(rel, "")
        manifest: dict[str, str] = {}
        for p, db_sha in db_map.items():
            b, _ = _lsp_adapter._lang_for(p)
            fp = root / p
            if b != backend and p != rel:
                if fp.is_file() and not fp.is_symlink():
                    manifest[p] = db_sha
                continue
            try:
                norm = Path(os.path.normpath(fp))
                if fp.is_symlink() or not fp.is_file() or fp.resolve() != norm:
                    continue
                st = fp.stat()
                if st.st_size > _lsp_adapter.MAX_FILE:
                    continue
                manifest[p] = hashlib.sha256(fp.read_bytes()).hexdigest()
            except OSError:
                continue
        if rel not in manifest:
            return 404, {"error": "ERROR 404: source not in indexed project"}
        gen = self._project_generation(project_id, worktree_id) or "local"
        pr = SimpleNamespace(project_id=project_id, worktree_id=worktree_id,
                             mirror_dir=str(root.parent))
        lsp_ready = {"generation": gen, "mirror": str(root), "_lsp_hashes": manifest}
        fn = {"lsp_definition": _lsp_adapter.tool_definition,
              "lsp_references": _lsp_adapter.tool_references,
              "lsp_hover": _lsp_adapter.tool_hover}[tool_name]
        call_args = dict(body)
        if "generation" not in call_args:
            call_args["generation"] = gen
        if "file_sha256" not in call_args:
            call_args["file_sha256"] = manifest[rel]
        try:
            return 200, fn(pr, lsp_ready, call_args)
        except _Fail as exc:
            return exc.code, {"error": f"ERROR {exc.code}: {exc.msg}"}
        except _lsp_adapter.LspError as exc:
            return 503, {"error": f"ERROR 503: LSP request failed: {exc}"}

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
                                                "worktree_id": {"type": "string"},
                                                "query": {"type": "string"},
                                                "mode": {"type": "string"},
                                                "limit": {"type": "integer"}}}},
                {"name": "search_symbols", "description": "Structural symbol search",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"},
                                                "worktree_id": {"type": "string"},
                                                "name": {"type": "string"},
                                                "kind": {"type": "string"},
                                                "fuzzy": {"type": "boolean"},
                                                "limit": {"type": "integer"}}}},
                {"name": "symbol_search", "description": "Structural symbol search (legacy alias)",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"},
                                                "query": {"type": "string"}}}},
                {"name": "references", "description": "Reference/call occurrences for a symbol",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"},
                                                "worktree_id": {"type": "string"},
                                                "target": {"type": "string"},
                                                "edge_kind": {"type": "string"},
                                                "resolution": {"type": "string"},
                                                "limit": {"type": "integer"}}}},
                {"name": "dependencies", "description": "Import edges out of a file",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"},
                                                "worktree_id": {"type": "string"},
                                                "path": {"type": "string"},
                                                "depth": {"type": "integer"},
                                                "limit": {"type": "integer"}}}},
                {"name": "read_source", "description": "Read lines from an indexed source file",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"},
                                                "worktree_id": {"type": "string"},
                                                "path": {"type": "string"},
                                                "start_line": {"type": "integer"},
                                                "end_line": {"type": "integer"},
                                                "generation": {"type": "string"},
                                                "file_sha256": {"type": "string"}}}},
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
                                 "properties": {"project_id": {"type": "string"},
                                                "worktree_id": {"type": "string"}}}},
                {"name": "lsp_status", "description": "Installed LSP language server backends and build contexts",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"},
                                                "worktree_id": {"type": "string"}}}},
                {"name": "lsp_definition", "description": "Go-to-definition via read-only LSP snapshot",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"},
                                                "worktree_id": {"type": "string"},
                                                "path": {"type": "string"},
                                                "line": {"type": "integer"},
                                                "col_utf16": {"type": "integer"}}}},
                {"name": "lsp_references", "description": "Find references via read-only LSP snapshot",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"},
                                                "worktree_id": {"type": "string"},
                                                "path": {"type": "string"},
                                                "line": {"type": "integer"},
                                                "col_utf16": {"type": "integer"}}}},
                {"name": "lsp_hover", "description": "Hover type/doc info via read-only LSP snapshot",
                 "inputSchema": {"type": "object",
                                 "properties": {"project_id": {"type": "string"},
                                                "worktree_id": {"type": "string"},
                                                "path": {"type": "string"},
                                                "line": {"type": "integer"},
                                                "col_utf16": {"type": "integer"}}}},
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
        elif tool in ("symbol_search", "search_symbols"):
            status, res = self.symbol_search(args)
        elif tool == "references":
            status, res = self.references(args)
        elif tool == "dependencies":
            status, res = self.dependencies(args)
        elif tool == "read_source":
            status, res = self.read_source(args)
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
        elif tool == "lsp_status":
            status, res = self.lsp_status(args)
        elif tool in ("lsp_definition", "lsp_references", "lsp_hover"):
            status, res = self._lsp_call(tool, args)
        else:
            return 200, {"jsonrpc": "2.0", "id": req_id,
                         "error": {"code": -32602, "message": f"unknown tool '{tool}'"}}
        if status >= 400:
            err_text = res.get("error") if isinstance(res, dict) and isinstance(res.get("error"), str) \
                and res["error"].startswith("ERROR ") else self._mcp_text(res)
            return 200, {"jsonrpc": "2.0", "id": req_id,
                         "result": {"content": [{"type": "text", "text": err_text}],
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
