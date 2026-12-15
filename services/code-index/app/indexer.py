"""Code index server: authenticated sync ingest + MCP search, VM-side.

Security model (enforced here, not merely documented):
  * Two distinct bearer tokens. query_token -> read-only search/status/read.
    admin_token -> sync ingest/publish. A query token can NEVER ingest.
  * Project/worktree identity is taken from SERVER config keyed by the
    client-supplied id; the client never supplies a filesystem path that
    the server trusts. Unknown id -> 403, fail closed.
  * Every relative path is validated: no absolute paths, no '..' traversal,
    no NUL, no drive letters. Fail closed on anything suspicious.
  * Each project+worktree gets its OWN Qdrant collection. There is no
    search-all-projects mode and no collection deletion tool.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

try:
    import requests
except ImportError:  # pure-function use (path validation, unit tests) needs no HTTP
    requests = None


def _http():
    """Return the HTTP client, or fail CLOSED with a diagnosable error.

    A missing `requests` used to surface as `'NoneType' object has no
    attribute 'get'` deep inside Embedder.verify(). That error was recorded
    on the embedding job and left the project structurally ready with ZERO
    semantic vectors, which is indistinguishable from a healthy index at the
    /health endpoint. A missing runtime dependency is a deployment fault and
    must say so.
    """
    if requests is None:
        raise Fail(500, "server runtime dependency 'requests' is not "
                        "installed in the interpreter running this service")
    return requests


ROOT = Path(__file__).resolve().parent.parent
EMBED_MODEL = "qwen3-embedding:4b-q8_0"
EMBED_DIM = 2560
EMBED_DIGEST = "357d756ba8e5a3f26040d5e61c78f889c9f81f75b1d8b087855daa4432a5d9d3"
# Query-side instruction (documents are NOT instructed) — matches the
# benchmark that selected this model; changing it invalidates the vectors.
QWEN_INSTRUCT = (
    "Instruct: Given a question about a codebase, written in Thai or English, "
    "retrieve the source code that implements or explains it\nQuery: "
)

MAX_FILE_BYTES = 1_500_000
MAX_REQUEST_BYTES = 32 * 1024 * 1024
MAX_FILES_PER_GENERATION = 60_000

QUERY_LOCK_WAIT_S = 20.0
EMBED_MAX_SPLIT_DEPTH = 6


class Busy(Exception):
    """Bounded-wait exhaustion: caller should report busy, not hang."""


class Oversize(Exception):
    """A single text was rejected as too long for the model context.

    Raised only when the batch is already a single item; the caller must
    split the chunk further or record an explicit, visible skip. Never
    silently truncated.
    """


class Fail(Exception):
    """Fail-closed rejection carrying an HTTP status."""

    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status
        self.msg = msg


# --------------------------------------------------------------------------
# path validation — fail closed
# --------------------------------------------------------------------------
_BAD = re.compile(r"(^|/)\.\.(/|$)")


def safe_relpath(p: str) -> str:
    """Validate a client-supplied relative path. Raise Fail on anything odd."""
    if not isinstance(p, str) or not p:
        raise Fail(400, "empty path")
    if "\x00" in p:
        raise Fail(400, "NUL in path")
    q = p.replace("\\", "/")
    if q.startswith("/") or _BAD.search(q) or re.match(r"^[A-Za-z]:", q):
        raise Fail(400, f"unsafe path rejected: {p!r}")
    parts = PurePosixPath(q).parts
    if any(seg in ("..", "") for seg in parts):
        raise Fail(400, f"unsafe path rejected: {p!r}")
    return q


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8", "surrogatepass")).hexdigest()


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------
CONFIG_LOCK = threading.RLock()
LOG = logging.getLogger("codeindex")


def _write_config(path: Path, raw: dict) -> None:
    """Atomically persist a registration change while CONFIG_LOCK is held."""
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


@dataclass
class Project:
    project_id: str
    worktree_id: str
    collection: str
    mirror_dir: Path

    @property
    def key(self) -> str:
        return f"{self.project_id}::{self.worktree_id}"


@dataclass
class Config:
    qdrant_url: str
    qdrant_api_key: str
    ollama_url: str
    query_token: str
    admin_token: str
    embed_num_gpu: int | None = None
    projects: dict[str, Project] = field(default_factory=dict)
    # Optional adaptive-controller settings block (absent => disabled).
    adaptive: dict = field(default_factory=dict)
    _deleting: set[str] = field(default_factory=set, repr=False)

    @staticmethod
    def load(path: Path) -> "Config":
        raw = json.loads(path.read_text(encoding="utf-8"))
        sec = json.loads(Path(raw["secrets_file"]).read_text(encoding="utf-8"))
        raw_num_gpu = raw.get("embed_num_gpu")
        if raw_num_gpu is not None and (
            isinstance(raw_num_gpu, bool) or not isinstance(raw_num_gpu, int) or raw_num_gpu < 0
        ):
            raise ValueError(f"embed_num_gpu must be a non-negative integer, got {raw_num_gpu!r}")
        cfg = Config(
            qdrant_url=raw.get("qdrant_url", "http://127.0.0.1:6333"),
            qdrant_api_key=sec["qdrant_api_key"],
            ollama_url=raw.get("ollama_url", "http://127.0.0.1:11435"),
            query_token=sec["query_token"],
            admin_token=sec["admin_token"],
            embed_num_gpu=raw_num_gpu,
        )
        ad = raw.get("adaptive")
        cfg.adaptive = dict(ad) if isinstance(ad, dict) else {}
        cfg.config_path = path
        for p in raw["projects"]:
            pr = Project(
                project_id=p["project_id"],
                worktree_id=p["worktree_id"],
                collection=p["collection"],
                mirror_dir=Path(p["mirror_dir"]),
            )
            cfg.projects[pr.key] = pr
        return cfg

    def lookup(self, project_id: str, worktree_id: str) -> Project:
        """Read-only lookup: querying an unknown scope must never register it."""
        key = f"{project_id}::{worktree_id}"
        with CONFIG_LOCK:
            if key in self._deleting:
                raise Fail(409, f"project deletion in progress: {key}")
            pr = self.projects.get(key)
        if pr is None:
            raise Fail(404, f"project/worktree not indexed: {project_id}/{worktree_id}")
        return pr

    @contextmanager
    def deleting(self, pr: Project):
        """Block new ingestion of this scope until cleanup commits or fails."""
        with CONFIG_LOCK:
            if self.projects.get(pr.key) is not pr or pr.key in self._deleting:
                raise Fail(409, "project registration changed during deletion")
            self._deleting.add(pr.key)
        try:
            yield
        finally:
            with CONFIG_LOCK:
                self._deleting.discard(pr.key)

    def resolve(self, project_id: str, worktree_id: str) -> Project:
        """Server-side authority: auto-create new projects on ingestion only."""
        key = f"{project_id}::{worktree_id}"
        with CONFIG_LOCK:
            if key in self._deleting:
                raise Fail(409, f"project deletion in progress: {key}")
            pr = self.projects.get(key)
            if pr is not None:
                return pr
            # Throwaway swarm task worktrees must not become durable projects.
            for label, ident in (("project_id", project_id), ("worktree_id", worktree_id)):
                if str(ident).lower().startswith("task_"):
                    raise Fail(400, f"swarm task worktrees are never registered: "
                                    f"{label} {ident!r}")
            clean_proj = re.sub(r"[^a-zA-Z0-9_]", "_", project_id)
            clean_wt = re.sub(r"[^a-zA-Z0-9_]", "_", worktree_id)
            collection = f"{clean_proj}__{clean_wt}"
            mirror_dir = ROOT / "mirror" / f"{clean_proj}-{clean_wt}"
            pr = Project(project_id, worktree_id, collection, mirror_dir)
            try:
                mirror_dir.mkdir(parents=True, exist_ok=True)
                path = getattr(self, "config_path", None)
                if path is not None and Path(path).exists():
                    raw = json.loads(Path(path).read_text(encoding="utf-8"))
                    existing = {f"{p['project_id']}::{p['worktree_id']}"
                                for p in raw.get("projects", [])}
                    if key not in existing:
                        raw.setdefault("projects", []).append({
                            "project_id": project_id, "worktree_id": worktree_id,
                            "collection": collection, "mirror_dir": str(mirror_dir)})
                        _write_config(Path(path), raw)
            except (OSError, ValueError, KeyError, TypeError) as e:
                LOG.warning("project registration failed for %s: %s", key, e)
                raise Fail(500, f"project registration failed for {key}: {e}") from e
            self.projects[key] = pr
            return pr

    def remove(self, pr: Project) -> None:
        """Remove a registered project from memory and server.json atomically."""
        with CONFIG_LOCK:
            if self.projects.get(pr.key) is not pr or pr.key not in self._deleting:
                raise Fail(409, "project registration changed during deletion")
            path = getattr(self, "config_path", None)
            if path is not None:
                try:
                    raw = json.loads(Path(path).read_text(encoding="utf-8"))
                    previous = raw["projects"]
                    raw["projects"] = [p for p in previous if not (
                        p["project_id"] == pr.project_id and
                        p["worktree_id"] == pr.worktree_id)]
                    if len(raw["projects"]) == len(previous):
                        raise Fail(409, "project missing from server.json during deletion")
                    _write_config(Path(path), raw)
                except (OSError, ValueError, KeyError, TypeError) as e:
                    LOG.warning("project deletion persistence failed for %s: %s", pr.key, e)
                    raise Fail(500, f"project deletion persistence failed for {pr.key}: {e}") from e
            del self.projects[pr.key]


# --------------------------------------------------------------------------
# embeddings
# --------------------------------------------------------------------------
class Embedder:
    """Single-concurrency Ollama embedder. truncate=false: oversize input
    raises instead of being silently cut, so the caller splits the chunk."""

    def __init__(self, url: str, num_gpu: int | None = None):
        self.url = url.rstrip("/")
        if num_gpu is not None and (
            isinstance(num_gpu, bool) or not isinstance(num_gpu, int) or num_gpu < 0
        ):
            raise ValueError(f"num_gpu must be a non-negative integer, got {num_gpu!r}")
        self.num_gpu = num_gpu
        self._lock = threading.Lock()
        self.calls = 0
        self.texts_embedded = 0

    def verify(self) -> dict:
        r = _http().get(f"{self.url}/api/tags", timeout=60)
        r.raise_for_status()
        for m in r.json()["models"]:
            if m["name"] == EMBED_MODEL:
                if m["digest"] != EMBED_DIGEST:
                    raise Fail(500, f"model digest mismatch: {m['digest']}")
                return m
        raise Fail(500, f"model not installed: {EMBED_MODEL}")

    # -- oversize handling -------------------------------------------------
    @staticmethod
    def is_oversize(status: int, body: str) -> bool:
        """Ollama rejects too-long input with 400 + a context-length message.

        We keep truncate=false (never silently lose code), so the caller
        must split and retry instead of failing the whole generation.
        """
        return status == 400 and (
            "context length" in body.lower() or "too long" in body.lower()
            or "exceeds" in body.lower())

    def _post(self, payload: list[str], timeout: float):
        body: dict = {"model": EMBED_MODEL, "input": payload, "truncate": False}
        if self.num_gpu is not None:
            body["options"] = {"num_gpu": self.num_gpu}
        return _http().post(
            f"{self.url}/api/embed",
            json=body,
            timeout=timeout,
        )

    def embed(self, texts: list[str], instruct: str = "",
              lock_wait: float | None = None,
              timeout: float = 1800) -> list[list[float]]:
        """Embed a batch. Single concurrency, optional bounded lock wait.

        `lock_wait=None` blocks for the lock (ingest). A finite value makes
        the caller fail `Busy` rather than queue behind a long ingest.
        """
        payload = [instruct + t for t in texts]
        if lock_wait is None:
            self._lock.acquire()
        elif not self._lock.acquire(timeout=lock_wait):
            raise Busy(f"embedding worker busy (waited {lock_wait:.0f}s)")
        try:
            out = self._embed_locked(payload, timeout)
        finally:
            self._lock.release()
        for v in out:
            if len(v) != EMBED_DIM:
                raise Fail(500, f"dim mismatch {len(v)} != {EMBED_DIM}")
        return out

    def _embed_locked(self, payload: list[str],
                      timeout: float) -> list[list[float]]:
        """POST one batch, bisecting oversize batches while still holding
        the embedder lock.

        The previous implementation released the lock around the recursive
        halves and re-acquired it with an UNBOUNDED `acquire()` in a
        `finally`, so another thread could steal the lock mid-bisection and
        a finite-`lock_wait` caller could block forever just unwinding.
        Keeping the lock for the whole bisection removes both windows.

        When the right half raises Oversize, the embeddings already paid
        for by the left half (and by earlier bisection levels) are attached
        to the exception as `embedded_prefix`, covering exactly the items
        before the offending one, so the caller never re-embeds them.
        """
        r = self._post(payload, timeout)
        if r.status_code != 200:
            if self.is_oversize(r.status_code, r.text) and len(payload) > 1:
                # Isolate the offending item(s): bisect, never truncate.
                mid = len(payload) // 2
                left = self._embed_locked(payload[:mid], timeout)
                try:
                    right = self._embed_locked(payload[mid:], timeout)
                except Oversize as e:
                    e.embedded_prefix = left + list(
                        getattr(e, "embedded_prefix", []))
                    raise
                return left + right
            if self.is_oversize(r.status_code, r.text):
                e = Oversize(r.text[:300])
                e.embedded_prefix = []
                raise e
            raise Fail(500, f"embed failed: {r.status_code} {r.text[:300]}")
        out = r.json()["embeddings"]
        self.calls += 1
        self.texts_embedded += len(payload)
        return out


# --------------------------------------------------------------------------
# Qdrant
# --------------------------------------------------------------------------
class Qdrant:
    def __init__(self, url: str, api_key: str):
        self.url = url.rstrip("/")
        self.h = {"api-key": api_key, "Content-Type": "application/json"}

    def _req(self, method: str, path: str, **kw) -> Any:
        r = _http().request(method, self.url + path, headers=self.h, timeout=300, **kw)
        if r.status_code >= 400:
            raise Fail(500, f"qdrant {method} {path}: {r.status_code} {r.text[:300]}")
        return r.json()

    def version(self) -> str:
        r = _http().get(self.url + "/", headers=self.h, timeout=30)
        return r.json().get("version", "?")

    def ensure_collection(self, name: str) -> None:
        r = _http().get(f"{self.url}/collections/{name}", headers=self.h, timeout=60)
        if r.status_code == 200:
            return
        # Vectors AND the HNSW graph must live on disk: with the in-RAM
        # defaults Qdrant faults every matrix.dat / links.bin page into the
        # process RSS (the 28.6 GiB-resident deployment this service grew
        # out of). No quantization here: correctness first, add it only
        # together with a measured recall check.
        self._req("PUT", f"/collections/{name}", json={
            "vectors": {"size": EMBED_DIM, "distance": "Cosine",
                        "on_disk": True},
            "hnsw_config": {"on_disk": True},
            "on_disk_payload": True,
        })
        for fld in ("generation", "path", "chunk_hash", "status"):
            self._req("PUT", f"/collections/{name}/index", json={
                "field_name": fld, "field_schema": "keyword"})

    def count(self, name: str, flt: dict | None = None) -> int:
        body = {"exact": True}
        if flt:
            body["filter"] = flt
        return self._req("POST", f"/collections/{name}/points/count", json=body)["result"]["count"]

    def upsert(self, name: str, points: list[dict]) -> None:
        self._req("PUT", f"/collections/{name}/points?wait=true", json={"points": points})

    def scroll(self, name: str, flt: dict, limit: int = 1000, with_payload=True):
        body = {"filter": flt, "limit": limit, "with_payload": with_payload, "with_vector": False}
        return self._req("POST", f"/collections/{name}/points/scroll", json=body)["result"]

    def vectors_by_hashes(self, name: str, hashes: list[str],
                          batch: int = 128) -> dict[str, list[float]]:
        """Fetch vectors for a BOUNDED set of chunk hashes.

        Replaces the previous full-collection scroll with `with_vector=True`,
        which loaded every vector in the collection into RAM on every sync.
        At most `batch` vectors are resident per round-trip.
        """
        out: dict[str, list[float]] = {}
        for i in range(0, len(hashes), batch):
            part = [h for h in hashes[i:i + batch] if h not in out]
            if not part:
                continue
            res = self._req("POST", f"/collections/{name}/points/scroll", json={
                "filter": {"must": [{"key": "chunk_hash",
                                     "match": {"any": part}}]},
                "limit": len(part), "with_payload": ["chunk_hash"],
                "with_vector": True})["result"]
            for p in res.get("points", []):
                h = (p.get("payload") or {}).get("chunk_hash")
                if h and h not in out:
                    out[h] = p["vector"]
        return out

    def delete_by_filter(self, name: str, flt: dict) -> None:
        self._req("POST", f"/collections/{name}/points/delete?wait=true", json={"filter": flt})

    def facet(self, name: str, key: str, limit: int = 1000,
              exact: bool = True) -> list[dict]:
        """Distinct payload values with point counts (Qdrant >= 1.19).

        Used by the admin purge_stale endpoint to enumerate generations;
        ordinary search/status paths never need it.
        """
        res = self._req("POST", f"/collections/{name}/facet", json={
            "key": key, "limit": limit, "exact": exact})
        return (res.get("result") or {}).get("hits") or []

    def patch_collection(self, name: str, body: dict) -> None:
        """PATCH collection config. For the default UNNAMED vector the
        update map keys vectors by the empty string (Qdrant REST contract)."""
        self._req("PATCH", f"/collections/{name}", json=body)

    def drop_collection(self, name: str) -> None:
        r = _http().request("DELETE", f"{self.url}/collections/{name}",
                            headers=self.h, timeout=300)
        if r.status_code not in (200, 404):
            raise Fail(500, f"qdrant DELETE /collections/{name}: "
                            f"{r.status_code} {r.text[:300]}")

    def search(self, name: str, vector: list[float], limit: int, flt: dict | None = None):
        body = {"vector": vector, "limit": limit, "with_payload": True}
        if flt:
            body["filter"] = flt
        return self._req("POST", f"/collections/{name}/points/search", json=body)["result"]
