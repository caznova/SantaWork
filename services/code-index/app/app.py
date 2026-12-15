"""Sync ingest + MCP server (VM-side). Stdlib HTTP, no framework surprises.

Endpoints
  GET  /health                      — unauthenticated liveness only (no data)
  POST /sync/begin                  — admin: open a generation
  POST /sync/files                  — admin: upload a batch of files
  POST /sync/commit                 — admin: validate manifest, index, publish
  POST /sync/inventory              — admin: server-side hashes for delta calc
  POST /sync/cleanup                — admin: drop a stuck pending generation
  POST /api/v1/admin/delete_project — admin: remove a registered project index
  POST /api/v1/admin/purge_stale    — admin: delete stale generations +
                                      PATCH collection to on-disk storage
                                      (in-service, under the publish lock;
                                      dry_run defaults to true)
  POST /mcp                         — MCP JSON-RPC over HTTP (query token),
                                      reached by agents through the bundled
                                      stdio proxy. This is NOT the MCP
                                      Streamable-HTTP transport: no SSE
                                      stream, no Mcp-Session-Id negotiation.

Atomic publication: a generation is only marked `ready` after the full
manifest validates AND indexing completes. Until then the previous ready
generation keeps serving and status reports `indexing`, never a stale
generation mislabelled as current.

Delta transport: /sync/begin returns the server-side inventory of the
current ready generation. The sender uploads only new/changed files; at
commit time unchanged files are hard-linked/copied into the new staging
tree from THIS project's own previous mirror (never another project or
worktree) and re-verified by sha256 before publication.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import stat as _stat
import sys
import threading
import time
import traceback
import uuid
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from chunker import MAX_CHARS, chunk_file  # noqa: E402
from indexer import (  # noqa: E402
    EMBED_DIM, EMBED_MODEL, MAX_FILE_BYTES, MAX_FILES_PER_GENERATION,
    MAX_REQUEST_BYTES, QUERY_LOCK_WAIT_S, QWEN_INSTRUCT,
    Busy, Config, Embedder, Fail, Oversize, Project, Qdrant, safe_relpath,
    sha256_text,
)
from veccache import VectorCache  # noqa: E402
from structural import (StructuralIndex, Superseded, ScopeConflict,  # noqa: E402
                        next_seq)
from adaptive import (AdaptiveController, ControllerPolicyError,  # noqa: E402
                      Tunables)
from lsp_adapter import (LspError as _LspError,  # noqa: E402
                         tool_definition as _lsp_def,
                         tool_hover as _lsp_hover,
                         tool_references as _lsp_refs,
                         tool_status as _lsp_status)

LOG = logging.getLogger("codeindex")
PROTOCOL_VERSION = "2024-11-05"
# Search modes exposed by search_code. `structural` is a hard guarantee: it
# performs ZERO embedding and ZERO model network calls, including fallback.
SEARCH_MODES = ("auto", "structural", "semantic", "hybrid")
# Honest transport label, surfaced in serverInfo and the runbook.
TRANSPORT = "json-rpc-over-http (stdio proxy client; not Streamable HTTP)"
# On-disk migration PATCH body for EXISTING collections (Qdrant 1.19 REST:
# an unnamed default vector is keyed by the empty string; hnsw_config is
# collection-level). Verified against the v1.19.1 OpenAPI.
ON_DISK_PATCH = {"vectors": {"": {"on_disk": True}},
                 "hnsw_config": {"on_disk": True}}


def occurrence_point_id(scope_key: str, gen: str, rel: str, ch: dict,
                        ordinal: int) -> str:
    """Deterministic vector point ID for ONE chunk OCCURRENCE.

    Occurrence identity is the COMPLETE coordinate (start_line, start_col,
    end_line, end_col) plus the per-file ordinal, plus the content hash.
    The legacy key (start_line + chunk_hash) collided for repeated content
    on one long line (research/continuous-index probe 6): Qdrant then
    overwrote the same ID and lost occurrence provenance.  Vector REUSE is
    keyed separately by chunk_hash (see VectorCache); the occurrence ID
    never is.
    """
    return uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"{scope_key}|{gen}|{rel}|{ch['start_line']}|{ch.get('start_col', 0)}|"
        f"{ch['end_line']}|{ch.get('end_col')}|{ordinal}|{ch['chunk_hash']}").hex


class SemanticCancelled(Exception):
    """An embedding job stopped BETWEEN batches because it was superseded.

    Raised only from ``App._index`` at a batch boundary when the caller's
    ``cancelled()`` callback returns True.  Carries how much real work had
    been done so the status record is honest.
    """

    def __init__(self, reason: str, batches_done: int, embedded: int):
        super().__init__(reason)
        self.batches_done = batches_done
        self.embedded = embedded


def _inside(child: Path, base: Path) -> bool:
    """Containment that is not fooled by sibling prefixes (gen-a / gen-a-evil)."""
    try:
        return child.resolve().is_relative_to(base.resolve())
    except AttributeError:  # pragma: no cover - py<3.9
        return str(child.resolve()).startswith(str(base.resolve()) + os.sep)
    except OSError:
        return False


class State:
    """Per-project generation state, persisted so a restart resumes."""

    def __init__(self, cfg: Config, qd: Qdrant, emb: Embedder, state_dir: Path):
        self.cfg, self.qd, self.emb = cfg, qd, emb
        self.dir = state_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        # One reentrant lock PER PROJECT: every begin/files/commit read-
        # modify-write of the per-project JSON happens under it, so
        # concurrent /sync/files batches cannot clobber each other.
        self.lock = threading.RLock()          # kept for global operations
        self._locks: dict[str, threading.RLock] = defaultdict(threading.RLock)
        self._locks_guard = threading.Lock()
        self.counters = {"chunks_embedded": 0, "chunks_reused": 0,
                         "files_indexed": 0, "chunks_deleted": 0,
                         "chunks_carried_forward": 0, "chunks_skipped_oversize": 0}

    def plock(self, pr) -> threading.RLock:
        with self._locks_guard:
            return self._locks[pr.key]

    def path(self, pr) -> Path:
        return self.dir / f"{pr.project_id}__{pr.worktree_id}.json"

    def read(self, pr) -> dict:
        p = self.path(pr)
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
        return {"ready_generation": None, "pending": None, "history": []}

    def write(self, pr, st: dict) -> None:
        p = self.path(pr)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=2), encoding="utf-8")
        tmp.replace(p)  # atomic


class App:
    def __init__(self, cfg: Config, root: Path, test_emb=None, test_qd=None):
        self.cfg = cfg
        self.root = root
        self.qd = test_qd if test_qd is not None else Qdrant(
            cfg.qdrant_url, cfg.qdrant_api_key)
        self.emb = test_emb if test_emb is not None else Embedder(
            cfg.ollama_url, num_gpu=cfg.embed_num_gpu)
        self.state = State(cfg, self.qd, self.emb, root / "state")
        self.staging = root / "staging"
        self.staging.mkdir(parents=True, exist_ok=True)
        # Bounded on-disk reuse of paid embeddings. Survives failed
        # generations and restarts, so a retry does not re-embed.
        self.cache = VectorCache(root / "state" / "vectors.sqlite3")
        # Structural (AST) index: published independently of embeddings.
        self.structural = StructuralIndex(root / "state" / "structural.sqlite3")
        # Background embedding workers, one per project key, so a slow
        # generation never blocks a later structural publication.
        self._embed_threads: dict[str, threading.Thread] = {}
        self._embed_guard = threading.Lock()
        # At most one blocked/running worker and one latest replacement per
        # project.  A Thread is never created merely to wait for a slot.
        self._embed_pending: dict[str, tuple[object, dict, dict]] = {}
        # The job the live thread is currently executing, per project key.
        # Used for the monotonic seq guard in _start_embed_worker.
        self._embed_active: dict[str, dict] = {}
        # Durable async-embedding jobs that survive a restart. Keyed exactly
        # like _embed_threads ("{project|worktree}|{generation}"); a job is
        # recorded at queue time and picked up by the worker, so a crash
        # between the two leaves it here for the next start to recover.
        self._durable_jobs: dict[str, dict] = {}
        # Adaptive scheduling controller. Constructed ALWAYS (so status can
        # report honestly) but strictly pass-through while disabled.
        self._adaptive = AdaptiveController.from_config(cfg, root / "state")
        self._inflight_mirrors: dict[str, dict[object, str]] = defaultdict(dict)
        # One non-recursive pass per registered root, capped at 1024 deletion
        # attempts. State protects recovery snapshots before workers start.
        for pr in list(self.cfg.projects.values()):
            self._gc_mirrors(pr, limit=1024)
        self._recover_async_embeddings()

    def _gc_mirrors(self, pr, st: dict | None = None, *,
                    limit: int | None = None) -> dict:
        """Reclaim only unreferenced direct generation directories.

        All reference changes and check/delete run under plock. Startup is
        capped per project; subsequent publications drain any remainder.
        Errors are observable but must never fail a successful publication.
        """
        result = {"deleted": 0, "deferred": 0, "errors": []}
        with self.state.plock(pr):
            try:
                st = self.state.read(pr) if st is None else st
                base = pr.mirror_dir.resolve()
                mirror_root = self.root / "mirror"
                if (pr.mirror_dir.is_symlink() or not _inside(base, mirror_root)
                        or base == mirror_root.resolve()):
                    raise ValueError("unsafe project mirror root")
                refs: set[Path] = set()

                def collect(value, field=None):
                    # Walk every state record, including future served heads
                    # and nested job.stage paths, rather than a field allowlist.
                    if isinstance(value, dict):
                        for name, child in value.items():
                            collect(child, name)
                    elif isinstance(value, (list, tuple)):
                        for child in value:
                            collect(child, field)
                    elif isinstance(value, str) and value and (
                            field in ("mirror", "stage") or Path(value).is_absolute()):
                        path = Path(value).resolve()
                        if path.is_relative_to(base) and path != base:
                            refs.add(base / path.relative_to(base).parts[0])

                collect(st)
                collect(getattr(self, "_inflight_mirrors", {}).get(pr.key, {}))
                with self._embed_guard:
                    key = self._structural_key(pr)
                    for job_key, job in self._durable_jobs.items():
                        if job_key.startswith(key + "|"):
                            collect(job)
                attempted = 0
                if base.exists():
                    for candidate in base.iterdir():
                        try:
                            if not candidate.name.startswith("gen-") or candidate.is_symlink():
                                continue
                            path = candidate.resolve()
                            if path.parent != base or not _inside(path, base) or not path.is_dir():
                                continue
                            if path in refs:
                                continue
                            if limit is not None and attempted >= limit:
                                result["deferred"] += 1
                                continue
                            attempted += 1
                            shutil.rmtree(path)
                            result["deleted"] += 1
                        except Exception as e:
                            LOG.warning("mirror GC failed for %s (%s): %s", pr.key, candidate, e)
                            result["errors"].append(f"{candidate}: {e}")
            except Exception as e:
                LOG.warning("mirror GC skipped for %s: %s", pr.key, e)
                result["errors"].append(str(e))
        LOG.info("mirror GC %s: deleted=%d deferred=%d errors=%d", pr.key,
                 result["deleted"], result["deferred"], len(result["errors"]))
        return result

    @property
    def adaptive(self) -> AdaptiveController:
        """The controller, built lazily if this App was constructed through a
        non-__init__ path. It is never None, so every call site can rely on
        it, and a lazily built one is DISABLED unless the config says
        otherwise (fail closed: no path silently gains adaptive behaviour)."""
        ctl = getattr(self, "_adaptive", None)
        if ctl is None:
            ctl = AdaptiveController.from_config(self.cfg,
                                                 Path(self.root) / "state")
            self._adaptive = ctl
        return ctl

    @adaptive.setter
    def adaptive(self, value) -> None:
        self._adaptive = value

    # ---------------- adaptive helpers ----------------
    def _adaptive_key(self, pr, source_instance):
        """Scope identity for the controller; None if it cannot be trusted.

        Failing to resolve an identity NEVER grants a wider budget: the
        caller falls back to the fixed conservative path.
        """
        try:
            return self.adaptive.scope_key(pr.project_id, pr.worktree_id,
                                           source_instance)
        except ControllerPolicyError as e:
            LOG.warning("adaptive scope refused (failing closed): %s", e)
            return None

    def _adaptive_settings(self, key):
        if key is None:
            return Tunables.conservative()
        return self.adaptive.settings(key)

    # ---------------- auth ----------------
    def auth(self, headers, need_admin: bool):
        h = headers.get("Authorization", "")
        if not h.startswith("Bearer "):
            raise Fail(401, "missing bearer token")
        tok = h[7:].strip()
        is_admin = hmac.compare_digest(tok, self.cfg.admin_token)
        is_query = hmac.compare_digest(tok, self.cfg.query_token)
        if not (is_admin or is_query):
            raise Fail(401, "invalid token")
        if need_admin and not is_admin:
            # A query token must never be able to ingest or mutate.
            raise Fail(403, "query token cannot perform ingestion/admin operations")
        return "admin" if is_admin else "query"

    # ---------------- project removal ----------------
    def delete_project(self, body: dict) -> dict:
        """Admin-only removal, intentionally absent from the query-token MCP tools."""
        self._require(body, "project_id", "worktree_id")
        project_id, worktree_id = body["project_id"], body["worktree_id"]
        if not isinstance(project_id, str) or not isinstance(worktree_id, str):
            raise Fail(400, "project_id and worktree_id must be strings")
        pr = self.cfg.lookup(project_id, worktree_id)
        with self.state.plock(pr), self.cfg.deleting(pr):
            st = self.state.read(pr)
            pend = st.get("pending") or {}
            if pend.get("status") == "indexing":
                raise Fail(409, "pending generation is indexing; cannot delete project")
            if (st.get("embedding") or {}).get("status") in (
                    "queued", "embedding", "indexing"):
                raise Fail(409, "embedding job is pending; cannot delete project")
            with self._embed_guard:
                skey = self._structural_key(pr)
                worker = self._embed_threads.get(skey)
                if worker is not None and worker.is_alive():
                    raise Fail(409, "embedding worker is active; cannot delete project")
                if skey in self._embed_pending or skey in self._embed_active or any(
                        key.startswith(skey + "|") for key in self._durable_jobs):
                    raise Fail(409, "embedding job is pending; cannot delete project")

            dropped: list[str] = []
            failed: list[dict] = []
            # Qdrant stores chunk occurrences in the configured collection.
            # Structural rows and shared vector-cache hashes live in SQLite;
            # neither is a separate Qdrant collection. Never infer names from
            # a project prefix (another project can legitimately use it).
            shared = any(other.key != pr.key and
                         other.collection == pr.collection
                         for other in self.cfg.projects.values())
            if shared:
                failed.append({"collection": pr.collection,
                               "error": "collection shared with another project; not dropped"})
            else:
                try:
                    self.qd.drop_collection(pr.collection)
                    dropped.append(pr.collection)
                except Exception as e:
                    LOG.warning("collection drop failed for %s: %s", pr.key, e)
                    failed.append({"collection": pr.collection, "error": str(e)})

            errors: list[str] = [f"collection {item['collection']}: {item['error']}"
                                 for item in failed if not shared]
            structural_removed = False
            try:
                self.structural.delete_scope(self._structural_key(pr), pr.worktree_id)
                structural_removed = True
            except Exception as e:
                LOG.warning("structural scope deletion failed for %s: %s", pr.key, e)
                errors.append(f"structural scope: {e}")

            staging_removed = False
            stage_prefix = f"{pr.project_id}__{pr.worktree_id}__"
            stage_paths = [p for p in self.staging.iterdir()
                           if p.name.startswith(stage_prefix)]
            if pend.get("stage"):
                stage_paths.append(Path(pend["stage"]))
            for stage in set(stage_paths):
                if (not stage.is_symlink() and (
                        stage.resolve() == self.staging.resolve() or
                        not _inside(stage, self.staging))) or (
                        stage.is_symlink() and stage.parent != self.staging):
                    LOG.warning("unsafe staging path refused for %s: %s", pr.key, stage)
                    errors.append(f"unsafe staging path: {stage}")
                    continue
                try:
                    if stage.is_symlink():
                        stage.unlink()
                        staging_removed = True
                    elif stage.is_dir():
                        shutil.rmtree(stage)
                        staging_removed = True
                    elif stage.exists():
                        stage.unlink()
                        staging_removed = True
                except OSError as e:
                    LOG.warning("staging deletion failed for %s: %s", pr.key, e)
                    errors.append(f"staging: {e}")

            state_removed = False
            state_path = self.state.path(pr)
            state_files = (state_path, state_path.with_suffix(".tmp"))
            for path in state_files:
                if path.parent.resolve() != self.state.dir.resolve():
                    LOG.warning("unsafe state path refused for %s: %s", pr.key, path)
                    errors.append(f"unsafe state path: {path}")
                    continue
                try:
                    if path.exists() or path.is_symlink():
                        path.unlink()
                        state_removed = True
                except OSError as e:
                    LOG.warning("state deletion failed for %s: %s", pr.key, e)
                    errors.append(f"state: {e}")

            mirror_removed = False
            mirror_root = self.root / "mirror"
            if pr.mirror_dir.resolve() != mirror_root.resolve() and \
                    not pr.mirror_dir.is_symlink() and \
                    _inside(pr.mirror_dir, mirror_root):
                try:
                    if pr.mirror_dir.exists():
                        shutil.rmtree(pr.mirror_dir)
                        mirror_removed = True
                except OSError as e:
                    LOG.warning("mirror deletion failed for %s: %s", pr.key, e)
                    errors.append(f"mirror: {e}")
            elif pr.mirror_dir.exists():
                LOG.warning("unsafe mirror path left untouched for %s: %s",
                            pr.key, pr.mirror_dir)

            if errors:
                # Keep the registration so the operator can retry unresolved
                # cleanup; already-removed resources are harmless on retry.
                raise Fail(500, f"project cleanup incomplete: {'; '.join(errors)}; "
                                f"collections_dropped={dropped}; collections_failed={failed}; "
                                f"structural_removed={structural_removed}; "
                                f"staging_removed={staging_removed}; state_removed={state_removed}; "
                                f"mirror_removed={mirror_removed}; registration_removed=False")
            self.cfg.remove(pr)
            return {"deleted": True, "project_id": project_id,
                    "worktree_id": worktree_id, "collections_dropped": dropped,
                    "collections_failed": failed, "mirror_removed": mirror_removed,
                    "state_removed": state_removed,
                    "staging_removed": staging_removed}

    # ---------------- sync ----------------
    def sync_begin(self, body: dict) -> dict:
        pr = self.cfg.resolve(body["project_id"], body["worktree_id"])
        gen = body.get("generation") or uuid.uuid4().hex[:16]
        with self.state.plock(pr):
            if self.cfg.lookup(pr.project_id, pr.worktree_id) is not pr:
                raise Fail(409, "project registration changed during sync")
            st = self.state.read(pr)
            old = st.get("pending")
            if old and old.get("status") == "indexing":
                # Never race a live indexer; the caller retries or cleans up.
                raise Fail(409, f"generation {old['generation']} is indexing; "
                                f"refuse to open a second pending generation")
            if old and old.get("generation") != gen:
                # Replacing an abandoned pending generation: reclaim its
                # vectors and staging tree instead of orphaning them.
                self._discard_pending(pr, old, reason="superseded by new begin")
            stage = self.staging / f"{pr.project_id}__{pr.worktree_id}__{gen}"
            stage.mkdir(parents=True, exist_ok=True)
            st["pending"] = {
                "generation": gen, "status": "receiving", "started": time.time(),
                "branch": body.get("branch"), "base_commit": body.get("base_commit"),
                "source_instance": body.get("source_instance"),
                "received": {}, "stage": str(stage),
            }
            self.state.write(pr, st)
            ready = st.get("ready_generation") or {}
        LOG.info("begin generation %s for %s", gen, pr.key)
        # Delta base: tell the sender what the server already holds so it can
        # upload changed/new files only. Scoped strictly to THIS project key.
        return {"generation": gen, "status": "receiving",
                "base_generation": ready.get("generation"),
                "base_files": self._mirror_hashes(pr, ready),
                "delta_supported": True}

    # ---- delta / mirror helpers (never cross project or worktree) ----
    def _mirror_hashes(self, pr, ready: dict | None) -> dict[str, str]:
        if not ready:
            return {}
        mirror = Path(ready.get("mirror", ""))
        if not mirror.exists() or not _inside(mirror, pr.mirror_dir):
            return {}
        out: dict[str, str] = {}
        for f in mirror.rglob("*"):
            if f.is_file() and not f.is_symlink():
                out[f.relative_to(mirror).as_posix()] = \
                    hashlib.sha256(f.read_bytes()).hexdigest()
        return out

    def _carry_forward(self, pr, ready: dict | None, stage: Path,
                       wanted: dict[str, str]) -> int:
        """Copy unchanged files from this project's own previous mirror.

        Every carried file is re-hashed and must match the manifest, so a
        corrupted or mismatched mirror can never be published silently.
        There is no cross-project or cross-worktree source: `ready` comes
        from this project's state file and is containment-checked.
        """
        if not ready:
            return 0
        mirror = Path(ready.get("mirror", ""))
        if not mirror.exists() or not _inside(mirror, pr.mirror_dir):
            return 0
        n = 0
        for rel, sha in wanted.items():
            src = (mirror / rel)
            if not _inside(src, mirror) or not src.is_file() or src.is_symlink():
                continue
            raw = src.read_bytes()
            if hashlib.sha256(raw).hexdigest() != sha:
                continue  # changed after all; sender must supply it
            dest = stage / rel
            if not _inside(dest.parent if dest.parent.exists() else stage, stage):
                raise Fail(400, "carry-forward path escapes staging root")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
            n += 1
        return n

    def _discard_pending(self, pr, pend: dict, reason: str) -> dict:
        """Reclaim a dead/abandoned generation: purge its points, drop staging.

        Vectors belonging to the *ready* generation are untouched; only
        points tagged with the dead generation id are removed, and the
        embeddings themselves survive in the on-disk vector cache so a
        retry does not re-pay for them.
        """
        gen = pend.get("generation")
        purged = 0
        if gen:
            try:
                self.qd.delete_by_filter(pr.collection, {"must": [
                    {"key": "generation", "match": {"value": gen}}]})
                purged = 1
            except Exception as e:      # collection may not exist yet
                LOG.warning("purge of %s failed: %s", gen, e)
        stage = Path(pend.get("stage", ""))
        if stage and stage.exists() and _inside(stage, self.staging):
            shutil.rmtree(stage, ignore_errors=True)
        LOG.info("discarded pending %s for %s (%s)", gen, pr.key, reason)
        return {"generation": gen, "purged": bool(purged), "reason": reason}

    def _purge_dead_generation(self, pr, gen: str) -> dict:
        """Delete a dead job's OWN points (superseded/cancelled/errored).

        Never touches a generation that currently owns the semantic head:
        a crash between publish_semantic and the status update can leave a
        job queued for a generation that is already serving, and replaying
        it must not wipe the serving vectors. If the serving generation
        cannot be determined, refuse to delete (fail closed). A failed
        delete is logged loudly; the next successful publication's
        all-but-serving purge still reclaims the leftovers.
        """
        try:
            head = self.structural.head(self._structural_key(pr),
                                        pr.worktree_id, "semantic")
        except Exception as e:
            LOG.error("refusing to purge %s for %s: serving generation "
                      "unknown (%s)", gen, pr.key, e)
            return {"purged": False, "reason": "serving generation unknown"}
        if head and head.get("generation") == gen:
            return {"purged": False, "reason": "generation is serving"}
        try:
            self.qd.delete_by_filter(pr.collection, {"must": [
                {"key": "generation", "match": {"value": gen}}]})
        except Exception as e:
            LOG.error("purge of dead generation %s failed for %s: %s",
                      gen, pr.key, e)
            return {"purged": False, "reason": str(e)[:200]}
        return {"purged": True}

    def _protected_generations(self, pr, st: dict, head: dict) -> set[str]:
        """Generations a purge must never delete. Caller MUST hold plock.

        The set is derived from the REAL semantic head (the same freshness
        source _search_code answers from) plus every generation NEWER than
        that head which may still be writing points: a pending/indexing
        commit, a queued/embedding job, a structurally-ready generation
        waiting for its semantic publication, and the live worker
        registries. Caller arguments are never part of the contract.
        """
        protected = {str(head["generation"])}
        head_seq = int(head.get("seq") or 0)
        for key in ("pending", "embedding", "ready_generation"):
            rec = st.get(key) or {}
            gen = rec.get("generation")
            if gen and int(rec.get("seq") or 0) > head_seq:
                protected.add(str(gen))
        with self._embed_guard:
            skey = self._structural_key(pr)
            recs = [self._embed_active.get(skey) or {}]
            nxt = self._embed_pending.get(skey)
            if nxt is not None:
                recs.append(nxt[1] or {})
            for rec in recs:
                gen = (rec or {}).get("generation")
                if gen and int((rec or {}).get("seq") or 0) > head_seq:
                    protected.add(str(gen))
        return protected

    def _purge_superseded_generations(self, pr) -> dict:
        """After THIS caller actually published itself as the semantic
        head, delete every point whose generation can never be served
        again.

        The protected set is read from the REAL current semantic head
        under the per-project lock — never from the caller's generation
        arguments — plus every generation newer than that head (see
        _protected_generations). A caller that did NOT publish must not
        call this at all; a superseded/not-published completion may only
        purge its OWN generation via _purge_dead_generation.

        The delete runs under the same lock every commit takes BEFORE its
        first upsert, so no generation can begin writing points between
        the protected-set snapshot and the delete (TOCTOU closed by
        construction; Qdrant calls under plock are this codebase's
        established publish-path pattern). If the semantic head cannot be
        read, this refuses and deletes nothing (fail closed).
        """
        with self.state.plock(pr):
            try:
                head = self.structural.head(self._structural_key(pr),
                                            pr.worktree_id, "semantic")
            except Exception as e:
                LOG.error("refusing stale-generation purge for %s: "
                          "semantic head unreadable (%s)", pr.key, e)
                return {"purged": False,
                        "reason": "semantic head unreadable"}
            if not head or not head.get("generation"):
                return {"purged": False, "reason": "no semantic head"}
            st = self.state.read(pr)
            protected = self._protected_generations(pr, st, head)
            self.qd.delete_by_filter(pr.collection, {"must_not": [
                {"key": "generation", "match": {"value": g}}
                for g in sorted(protected)]})
            return {"serving": str(head["generation"]),
                    "protected": sorted(protected)}

    def sync_cleanup(self, body: dict) -> dict:
        """ADMIN-ONLY leftover/failed generation recovery.

        Deliberately not an MCP tool: a query token must never be able to
        mutate index state. The previous ready generation is never touched.
        """
        pr = self.cfg.resolve(body["project_id"], body["worktree_id"])
        with self.state.plock(pr):
            if self.cfg.lookup(pr.project_id, pr.worktree_id) is not pr:
                raise Fail(409, "project registration changed during sync")
            st = self.state.read(pr)
            pend = st.get("pending")
            if not pend:
                return {"cleaned": False, "reason": "no pending generation"}
            if pend.get("status") == "indexing" and not body.get("force"):
                raise Fail(409, "pending generation is indexing; pass force=true "
                                "only when the writer is known dead")
            if body.get("generation") and body["generation"] != pend["generation"]:
                raise Fail(409, "generation mismatch")
            info = self._discard_pending(pr, pend, reason="admin cleanup")
            st["pending"] = None
            self.state.write(pr, st)
            return {"cleaned": True, "ready_generation":
                    (st.get("ready_generation") or {}).get("generation"), **info}

    # ---------------- admin: stale-generation purge ----------------
    def _purge_stale_projects(self, body: dict) -> list:
        """Resolve the `project` selector to registered projects only.

        Read-only lookup: an unknown scope 404s and is NEVER auto-
        registered (a purge must not create the project it is asked to
        clean). No selector means every registered project.
        """
        proj = body.get("project")
        pid = body.get("project_id")
        wt = body.get("worktree_id")
        if proj is not None:
            if isinstance(proj, dict):
                pid, wt = proj.get("project_id"), proj.get("worktree_id")
            elif isinstance(proj, str):
                if "::" in proj:
                    pid, wt = proj.split("::", 1)
                elif "|" in proj:
                    pid, wt = proj.split("|", 1)
                else:
                    pid, wt = proj, wt
            else:
                raise Fail(400, "project must be a string (pid::wt) or "
                                "{project_id, worktree_id}")
        if pid and wt:
            return [self.cfg.lookup(str(pid), str(wt))]
        if pid or wt:
            raise Fail(400, "project_id and worktree_id must be given "
                            "together (or use project='pid::wt')")
        return sorted(self.cfg.projects.values(),
                      key=lambda p: (p.project_id, p.worktree_id))

    def _generation_counts(self, pr, st: dict,
                           extra: set[str] | None = None) -> dict[str, int]:
        """Points per generation: facet first (Qdrant >= 1.19), exact
        per-generation counts as the bounded fallback. Any failure
        propagates — the caller refuses the collection rather than
        guessing from partial data."""
        try:
            counts: dict[str, int] = {}
            for hit in self.qd.facet(pr.collection, "generation"):
                value = hit.get("value")
                if value is not None:
                    counts[str(value)] = int(hit.get("count") or 0)
            return counts
        except Fail as e:
            LOG.info("facet unavailable for %s (%s); exact-count fallback",
                     pr.collection, e.msg)
        known: set[str] = set(extra or ())
        for key in ("history", "failures"):
            for rec in st.get(key) or []:
                # history holds generation id strings; failures hold
                # {"generation": ...} dicts.
                if isinstance(rec, str):
                    known.add(rec)
                elif isinstance(rec, dict) and rec.get("generation"):
                    known.add(str(rec["generation"]))
        for key in ("ready_generation", "pending", "embedding"):
            rec = st.get(key)
            if isinstance(rec, dict) and rec.get("generation"):
                known.add(str(rec["generation"]))
        counts = {}
        for gen in sorted(known):
            counts[gen] = self.qd.count(pr.collection, {"must": [
                {"key": "generation", "match": {"value": gen}}]})
        return counts

    def _is_confirmed_empty_head(self, st: dict, serving: str) -> bool:
        def empty_stats(record: dict) -> bool:
            stats = record.get("stats")
            return (isinstance(stats, dict) and stats.get("files_indexed") == 0
                    and stats.get("points_total") == 0)

        ready = st.get("ready_generation")
        ready_matches = isinstance(ready, dict) and ready.get("generation") == serving
        if ready_matches and ready.get("file_count") != 0:
            return False

        emb = st.get("embedding")
        if isinstance(emb, dict) and emb.get("generation") == serving:
            manifest = emb.get("manifest")
            return (emb.get("status") == "ready" and empty_stats(emb)
                    and isinstance(manifest, dict) and manifest.get("files") == {})
        return ready_matches and empty_stats(ready)

    def _purge_stale_one(self, pr, *, dry_run: bool) -> dict:
        """Reclaim stale generations for ONE collection.

        Runs entirely under the per-project lock the publish path uses
        (state.plock), so a live commit/publication cannot interleave
        between the head/state snapshot and the deletes: a generation
        that becomes newer or serving concurrently is simply unable to
        be born inside that window. Fail-closed: ANY read/parse error on
        the semantic head or the state file, an unknown head, or a
        0-point head without state confirming an empty publication
        refuses the collection, with nothing deleted and no PATCH.
        """
        out: dict = {"project_id": pr.project_id,
                     "worktree_id": pr.worktree_id,
                     "collection": pr.collection}
        with self.state.plock(pr):
            try:
                head = self.structural.head(self._structural_key(pr),
                                            pr.worktree_id, "semantic")
            except Exception as e:
                out.update(status="refused",
                           reason=f"cannot read semantic head: "
                                  f"{type(e).__name__}: {e}")
                return out
            if not head or not head.get("generation"):
                out.update(status="refused",
                           reason="semantic head unknown (never published)")
                return out
            try:
                st = self.state.read(pr)
            except Exception as e:
                out.update(status="refused",
                           reason=f"cannot read state: "
                                  f"{type(e).__name__}: {e}")
                return out
            serving = str(head["generation"])
            try:
                counts = self._generation_counts(pr, st, extra={serving})
            except Exception as e:
                out.update(status="refused",
                           reason=f"cannot enumerate generations: "
                                  f"{type(e).__name__}: {e}")
                return out
            if counts.get(serving, 0) <= 0 and not self._is_confirmed_empty_head(st, serving):
                out.update(status="refused",
                           reason=f"semantic head {serving} has 0 points "
                                  f"in Qdrant; state and Qdrant disagree, "
                                  f"refusing to guess")
                return out
            protected = self._protected_generations(pr, st, head)
            stale = {g: c for g, c in counts.items() if g not in protected}
            out.update(serving=serving, protected=sorted(protected),
                       stale=stale, points_total=sum(counts.values()))
            if dry_run:
                out.update(status="dry_run",
                           would_delete_points=sum(stale.values()),
                           would_patch=True)
                return out
            deleted = 0
            try:
                # One bounded delete-by-filter per stale generation
                # (facet enumeration is capped), same call the publish
                # path already makes under this lock.
                for gen in sorted(stale):
                    self.qd.delete_by_filter(pr.collection, {"must": [
                        {"key": "generation", "match": {"value": gen}}]})
                    deleted += stale[gen]
                self.qd.patch_collection(pr.collection, ON_DISK_PATCH)
            except Exception as e:
                out.update(status="error", deleted_points=deleted,
                           patched=False,
                           reason=f"{type(e).__name__}: {e}"[:300])
                return out
            out.update(status="purged", deleted_points=deleted, patched=True)
            return out

    def purge_stale(self, body: dict) -> dict:
        """ADMIN-ONLY: delete stale generations + PATCH on-disk storage.

        Deliberately not an MCP tool (see sync_cleanup). The destructive
        work happens HERE, in-service, serialized with publication
        through the per-project lock — the offline CLI is a thin client
        of this endpoint and never deletes anything itself.

        Body: {project?: "pid::wt" | {project_id, worktree_id},
               project_id?/worktree_id?, dry_run?: bool = true}.
        Without an explicit dry_run=false nothing is deleted.
        """
        dry = body.get("dry_run", True)
        if not isinstance(dry, bool):
            raise Fail(400, "dry_run must be a boolean")
        prs = self._purge_stale_projects(body)
        results = [self._purge_stale_one(pr, dry_run=dry) for pr in prs]
        return {"dry_run": dry, "projects": results,
                "refused": sum(1 for r in results
                               if r.get("status") in ("refused", "error"))}

    def sync_files(self, body: dict) -> dict:
        pr = self.cfg.resolve(body["project_id"], body["worktree_id"])
        # Whole read-modify-write under the per-project lock: two concurrent
        # batches can no longer each read `received` and drop the other's
        # entries (which surfaced later as a bogus 409 incomplete generation).
        with self.state.plock(pr):
            if self.cfg.lookup(pr.project_id, pr.worktree_id) is not pr:
                raise Fail(409, "project registration changed during sync")
            st = self.state.read(pr)
            pend = st.get("pending")
            if not pend or pend["generation"] != body["generation"]:
                raise Fail(409, "no matching pending generation (call /sync/begin)")
            if pend.get("status") != "receiving":
                raise Fail(409, f"generation is {pend.get('status')}, not receiving")
            stage = Path(pend["stage"])
            written = 0
            for f in body.get("files", []):
                rel = safe_relpath(f["path"])
                raw = base64.b64decode(f["content_b64"])
                if len(raw) > MAX_FILE_BYTES:
                    raise Fail(413, f"file too large: {rel}")
                digest = f["sha256"]
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise Fail(400, f"content hash mismatch for {rel}")
                dest = stage / rel
                if not _inside(dest.parent if dest.parent.exists() else stage, stage):
                    raise Fail(400, "path escapes staging root")  # fail closed
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not _inside(dest.parent, stage):
                    raise Fail(400, "path escapes staging root")
                dest.write_bytes(raw)
                pend["received"][rel] = digest
                written += 1
            if len(pend["received"]) > MAX_FILES_PER_GENERATION:
                raise Fail(413, "too many files in generation")
            self.state.write(pr, st)
            return {"generation": pend["generation"],
                    "received_total": len(pend["received"]), "written": written}

    def sync_commit(self, body: dict) -> dict:
        pr = self.cfg.resolve(body["project_id"], body["worktree_id"])
        with self.state.plock(pr):
            if self.cfg.lookup(pr.project_id, pr.worktree_id) is not pr:
                raise Fail(409, "project registration changed during sync")
            st = self.state.read(pr)
            pend = st.get("pending")
            if not pend or pend["generation"] != body["generation"]:
                raise Fail(409, "no matching pending generation")
            manifest = body["manifest"]
            if not isinstance(manifest, dict) or not isinstance(
                    manifest.get("files"), dict):
                raise Fail(400, "manifest.files must be an object")
            ready = st.get("ready_generation")
            stage = Path(pend["stage"])
            # Delta transport: files the sender did NOT upload because they
            # are unchanged are carried forward from THIS project's previous
            # mirror and re-verified below like any other file.
            wanted = {}
            for rel, sha in manifest["files"].items():
                rel = safe_relpath(rel)
                if pend["received"].get(rel) != sha:
                    wanted[rel] = sha
            carried = self._carry_forward(pr, ready, stage, wanted)
            for rel in list(wanted):
                fp = stage / rel
                if fp.is_file() and hashlib.sha256(
                        fp.read_bytes()).hexdigest() == wanted[rel]:
                    pend["received"][rel] = wanted[rel]
            # Validate the FULL manifest before anything is published.
            declared = {safe_relpath(r): s for r, s in manifest["files"].items()}
            missing = [r for r, s in declared.items()
                       if pend["received"].get(r) != s]
            if missing:
                raise Fail(409, f"incomplete generation: {len(missing)} files "
                                f"missing/mismatched, e.g. {missing[:3]}")
            # ... and nothing outside the manifest may reach the mirror.
            extra = [r for r in pend["received"] if r not in declared]
            if extra:
                raise Fail(409, f"generation contains {len(extra)} files not in "
                                f"the manifest, e.g. {extra[:3]}")
            for f in stage.rglob("*"):
                if f.is_symlink():
                    raise Fail(400, f"symlink in staged generation: "
                                    f"{f.relative_to(stage).as_posix()}")
                if f.is_file() and f.relative_to(stage).as_posix() not in declared:
                    raise Fail(409, "staged file not present in manifest: "
                                    f"{f.relative_to(stage).as_posix()}")
            pend["status"] = "indexing"
            pend["carried_forward"] = carried
            # ADAPTIVE: identity + hard queue admission for this generation.
            # A refused reservation is an OVERFLOW RECONCILE signal, never a
            # dropped update: the commit proceeds, the controller records the
            # overflow and tightens the following slices.
            akey = self._adaptive_key(pr, pend.get("source_instance"))
            stage_bytes = 0
            for _rel in declared:
                try:
                    stage_bytes += (Path(pend["stage"]) / _rel).stat().st_size
                except OSError:
                    pass
            areserved = False
            if akey is not None:
                adec = self.adaptive.reserve_ingest(akey, len(declared),
                                                    int(stage_bytes))
                if not adec.allowed:
                    # HARD queue cap: the generation is REFUSED, not run
                    # uncharged and not silently queued past the bound.  The
                    # pending record stays for the sender's retry of the SAME
                    # generation (no accepted update is lost); the controller
                    # has already reconciled the oldest queued budget for
                    # this scope so retries converge.
                    LOG.warning("adaptive queue overflow for %s: %s "
                                "(refusing commit; sender retries)",
                                self._structural_key(pr), adec.reason)
                    raise Fail(
                        503, f"queue overflow for scope "
                             f"{self._structural_key(pr)}: {adec.reason}; "
                             f"retry the same generation")
                areserved = True
            # SCOPE AUTHORITY, enforced at the ingress BEFORE any mutation:
            # once the structural scope is bound to a source_instance, a
            # publication from a different (or missing/empty) identity is
            # refused HERE rather than deep inside publish() - otherwise the
            # failed generation would already have flipped the pending state
            # to "indexing", allocated a seq and left side effects behind
            # (which blocked every later commit with a bogus 409).  The owner
            # identity comes from the authenticated /sync/begin body only;
            # nothing is ever invented from untrusted metadata.
            claimed = (pend.get("source_instance") or "").strip() or None
            owner = self.structural.source_instance(
                self._structural_key(pr), pr.worktree_id)
            if owner and claimed != owner:
                who = repr(claimed) if claimed else "an unidentified source"
                # Drop the refused generation entirely: no seq, no staging,
                # no lingering pending record - a rejected identity must
                # leave the ingress exactly as it found it.
                self._discard_pending(pr, pend,
                                      reason="scope owner mismatch")
                st["pending"] = None
                self.state.write(pr, st)
                if areserved:
                    # Refused ingest must not leak queue budget or lag.
                    self.adaptive.resources.release_queue(
                        "ast", akey, len(declared), int(stage_bytes))
                    self.adaptive.finish_ingest(akey)
                raise Fail(
                    409, f"scope {self._structural_key(pr)}/{pr.worktree_id} "
                         f"is owned by source_instance {owner!r}; refusing "
                         f"generation from {who}")
            # Publication sequence is allocated at commit time, in commit
            # order, and travels with both the structural and the (possibly
            # much later) semantic publication of this generation.
            # `next_seq()` is PROCESS-monotonic: it resets on restart. The
            # durable tie-breakers are the seq stored in the ready record
            # AND the persisted structural head, so a fresh process can
            # never allocate a seq that regresses below what is already
            # serving (which would make every publish Superseded and leave
            # the heads stale while ready_generation advances — the exact
            # live mismatch seen on remote host after a restart).
            prior = st.get("ready_generation") or {}
            prior_seq = int(prior.get("seq") or 0)
            try:
                head = self.structural.head(self._structural_key(pr),
                                            pr.worktree_id) or {}
                prior_seq = max(prior_seq, int(head.get("seq") or 0))
            except Exception:
                pass
            pend["seq"] = pend.get("seq") or max(next_seq(), prior_seq + 1)
            self.state.write(pr, st)

        # ---- STRUCTURAL PUBLICATION: immediate, before any embedding ----
        # Parsed from the validated staging tree. This is what makes a
        # change searchable within milliseconds even when the embedding
        # backend is slow, blocked or down.
        try:
            structural_stats = self._publish_structural(
                pr, pend, manifest, akey=akey,
                files=len(declared), stage_bytes=int(stage_bytes))
        except Fail as e:
            if e.status == 503:
                # Denied publication: restore the pending generation to a
                # RETRYABLE state so the sender's retry of the SAME (or a
                # newer) generation is never blocked by a stale "indexing"
                # flag. The staged files are untouched; nothing was executed.
                with self.state.plock(pr):
                    st = self.state.read(pr)
                    cur = st.get("pending")
                    if cur and cur.get("generation") == pend["generation"] \
                            and cur.get("status") == "indexing":
                        cur["status"] = "receiving"
                        cur["adaptive_denied_at"] = time.time()
                        self.state.write(pr, st)
            raise
        finally:
            if areserved:
                # The queued-generation budget is held only while the
                # publication is in flight; release it on every exit path
                # (published, Superseded-noop, 409/500/503) so the hard
                # queued caps can never leak upward.
                self.adaptive.resources.release_queue(
                    "ast", akey, len(declared), int(stage_bytes))
                self.adaptive.finish_ingest(akey)

        if body.get("async_embed"):
            # Structural result is already queryable; embeddings continue in
            # the background and can never hold back a later generation.
            pend["adaptive_scope"] = list(akey) if akey else None
            return self._finish_structural_first(pr, pend, manifest,
                                                 carried, structural_stats)

        # Synchronous embed path holds the SAME semantic admission contract:
        # permit acquired before the batch, released exactly once after it.
        _sem_gate = {"admitted": True, "reason": "adaptive disabled"}
        if akey is not None:
            _sem_gate = self.adaptive.semantic_gate(akey)
        # Measure the ACTUAL executed embed stage. Reporting 0.0 here made
        # the semantic stage clock dishonest (runs>0 with total_s 0.0), so
        # the tuner observed "instant" embeds on the synchronous path.
        _t_embed = time.time()
        try:
            stats = self._index(pr, pend, manifest)
        except Exception as e:
            if akey is not None:
                self.adaptive.semantic_done(akey, _sem_gate["admitted"],
                                            time.time() - _t_embed,
                                            failed=True)
            with self.state.plock(pr):
                st = self.state.read(pr)
                cur = st.get("pending")
                if cur and cur.get("generation") == pend["generation"]:
                    # Recover: purge this dead generation's points and staging
                    # so nothing orphaned accumulates; the previous ready
                    # generation and the on-disk vector cache are untouched,
                    # so a retry reuses every embedding already paid for.
                    cur["status"] = "error"
                    cur["error"] = str(e)[:500]
                    cur["failed_at"] = time.time()
                    self._discard_pending(pr, cur, reason=f"index failed: {e}"[:120])
                    st["pending"] = None
                    st.setdefault("failures", []).append(
                        {"generation": cur["generation"], "error": str(e)[:300],
                         "at": time.time()})
                    st["failures"] = st["failures"][-20:]
                    self.state.write(pr, st)
            raise

        if akey is not None:
            self.adaptive.semantic_done(akey, _sem_gate["admitted"],
                                        time.time() - _t_embed)

        with self.state.plock(pr):
            if self.cfg.lookup(pr.project_id, pr.worktree_id) is not pr:
                raise Fail(409, "project registration changed during sync")
            st = self.state.read(pr)
            stage = Path(pend["stage"])
            mirror = pr.mirror_dir / f"gen-{pend['generation']}"
            mirror.parent.mkdir(parents=True, exist_ok=True)
            if mirror.exists() and _inside(mirror, pr.mirror_dir):
                shutil.rmtree(mirror)
            shutil.move(str(stage), str(mirror))
            prev = st.get("ready_generation")
            st["ready_generation"] = {
                "generation": pend["generation"], "branch": pend.get("branch"),
                "base_commit": pend.get("base_commit"),
                "source_instance": pend.get("source_instance"),
                "file_count": len(manifest["files"]),
                "manifest_hash": manifest.get("manifest_hash"),
                "mirror": str(mirror), "published": time.time(),
                "seq": pend["seq"], "stats": stats,
            }
            st["pending"] = None
            st.setdefault("history", []).append(pend["generation"])
            st["history"] = st["history"][-50:]
            self.state.write(pr, st)
            self._gc_mirrors(pr, st)
        # Synchronous path: embeddings for this generation are complete, so
        # the semantic head may advance to it (unless already superseded).
        # Fast path: if the vector CACHE already covered every chunk of this
        # generation (chunks_embedded == 0 and no oversize splits), the
        # just-run _index() call performed zero model work and its only
        # purpose was upserting cached vectors — skipping that entire pass on
        # a no-change resync is safe and avoids ~25s of pointless chunking
        # per reconcile. Everything else in this method still runs.
        published = False
        try:
            if stats.get("chunks_embedded", 0) == 0 and \
                    not stats.get("chunks_oversize_split_parts"):
                self.structural.publish_semantic(
                    pr.project_id + "|" + pr.worktree_id, pr.worktree_id,
                    pend["generation"], pend["seq"])
            else:
                self._publish_semantic_after_full_index(pr, pend)
            published = True
        except Superseded as e:
            LOG.info("semantic head not advanced: %s", e)
        # The whole-collection purge runs ONLY after an actual semantic
        # publication: a failed/Superseded publish must never leave the
        # old head serving points this call already deleted. The protected
        # set is the REAL semantic head under plock (never our arguments).
        # The empty-manifest 'delete-all' publication is covered here too —
        # _index itself purges nothing before publication any more.
        if published and (not manifest["files"] or
                          (prev and prev["generation"] != pend["generation"])):
            try:
                self._purge_superseded_generations(pr)
            except Exception as e:
                LOG.error("stale generation purge failed for %s/%s: %s",
                          pr.key, pend["generation"], e)
        return {"generation": pend["generation"], "status": "ready",
                "carried_forward_files": carried,
                "structural": structural_stats, **stats}

    # ---------------- structural publication ----------------
    def _structural_key(self, pr) -> str:
        return f"{pr.project_id}|{pr.worktree_id}"

    def _publish_semantic_after_full_index(self, pr, pend) -> None:
        """Embedding round-trip for the synchronous slow path.

        Ensures the embedding backend is really up (emb.verify()) and that
        the indexed vectors of THIS generation are actually queryable before
        the semantic head advances. Used when the commit embedded anything;
        the cached-coverage fast path publishes directly instead.
        """
        self.emb.verify()
        try:
            n = self.qd.count(pr.collection, {"must": [
                {"key": "generation", "match": {"value": pend["generation"]}}]})
        except Exception:
            n = None
        if n is not None and n <= 0 and \
                self.qd.count(pr.collection, {}) > 0:
            raise Fail(502, "semantic publish refused: generation has no "
                            "queryable points in the collection")
        self.structural.publish_semantic(
            pr.project_id + "|" + pr.worktree_id, pr.worktree_id,
            pend["generation"], pend["seq"])

    def _read_stage_files(self, stage: Path, manifest: dict) -> dict[str, str]:
        files: dict[str, str] = {}
        for rel in sorted(manifest["files"]):
            rel = safe_relpath(rel)
            fp = stage / rel
            if not fp.is_file():
                continue
            try:
                files[rel] = fp.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue  # binary: mirrored, never parsed
        return files

    def _publish_structural(self, pr, pend: dict, manifest: dict,
                            akey=None, files: int = 0,
                            stage_bytes: int = 0) -> dict:
        """Publish the structural snapshot under HARD adaptive admission.

        Adaptive ON: the publication runs through
        ``StructuralIndex.publish_sliced`` — the changed files parse in
        bounded file/byte chunks, and every chunk acquires a REAL global
        admission from the controller (released between chunks, so the
        scope holds no capacity while it is not parsing).  A chunk-level
        admission denial is a REAL denial: the publication does NOT run and
        a 503 is raised so the sender retries the same generation (nothing
        executes uncharged, nothing is dropped).  The write itself is still
        ONE atomic transaction over the complete current generation with
        stale-base revalidation — no row/head mixed state is observable.

        Adaptive OFF: the original single-shot ``publish`` path (unchanged
        behaviour for every existing non-adaptive deployment).
        """
        t0 = time.time()
        stage_files = self._read_stage_files(Path(pend["stage"]), manifest)
        meta = {"branch": pend.get("branch"),
                "base_commit": pend.get("base_commit"),
                "source_instance": pend.get("source_instance")}
        if akey is None or not self.adaptive.enabled:
            return self._publish_structural_plain(
                pr, pend, stage_files, meta, t0)
        tun = self.adaptive.settings(akey)
        admit = self.adaptive.ast_admission_factory(akey)
        t_ast = time.time()
        denied = None
        try:
            res = self.structural.publish_sliced(
                self._structural_key(pr), pr.worktree_id,
                pend["generation"], stage_files, seq=pend["seq"], meta=meta,
                slice_files=max(1, int(tun.parse_files_per_slice)),
                slice_bytes=max(1, int(tun.parse_bytes_budget)),
                admit=admit)
        except Superseded as e:
            LOG.info("structural publish skipped: %s", e)
            self.adaptive.record_stage(akey, "ast", time.time() - t_ast)
            return {"published": False, "reason": str(e), "adaptive": None}
        except ScopeConflict as e:
            LOG.error("structural publish refused: %s", e)
            self.adaptive.record_stage(akey, "ast", time.time() - t_ast,
                                       failed=True)
            raise Fail(409, str(e))
        except RuntimeError as e:
            if akey is not None:
                self.adaptive.note_publish_retry_exhausted(akey)
            LOG.error("structural publish retries exhausted: %s", e)
            raise
        if res is None:
            # publish_sliced stops at a chunk admission denial.  The
            # generation was NOT published; capacity is fully released
            # (each chunk slot exits before returning); the sender retries
            # the SAME generation.  No uncharged execution happened.
            denied = self.adaptive.record_denied_publish(
                akey, "ast admission denied under global hard capacity",
                {"generation": pend["generation"], "seq": pend["seq"],
                 "files": files, "bytes": stage_bytes})
            raise Fail(
                503, f"structural publish deferred by hard capacity for "
                     f"{self._structural_key(pr)}; retry the same "
                     f"generation (hint kept for reconcile)")
        self.adaptive.record_stage(akey, "ast", time.time() - t_ast)
        res["published"] = True
        res["publish_ms"] = round((time.time() - t0) * 1000, 2)
        res["adaptive"] = {
            "sliced": True,
            "slice_files": max(1, int(tun.parse_files_per_slice)),
            "slice_bytes": max(1, int(tun.parse_bytes_budget)),
            # Honest oversized accounting: whole-file exclusive parses and
            # max-file-size refusals.  There is NO intra-file slicing.
            "oversized": res.get("oversized", {})}
        return res

    def _publish_structural_plain(self, pr, pend, stage_files, meta, t0):
        """Original atomic publish path (adaptive disabled / untrusted)."""
        skipped = None
        try:
            res = self.structural.publish(
                self._structural_key(pr), pr.worktree_id,
                pend["generation"], stage_files, seq=pend["seq"], meta=meta)
        except Superseded as e:
            LOG.info("structural publish skipped: %s", e)
            skipped = str(e)
            res = {}
        except ScopeConflict as e:
            LOG.error("structural publish refused: %s", e)
            raise Fail(409, str(e))
        except RuntimeError as e:
            LOG.error("structural publish retries exhausted: %s", e)
            raise
        if skipped is not None:
            return {"published": False, "reason": skipped, "adaptive": None}
        res["published"] = True
        res["publish_ms"] = round((time.time() - t0) * 1000, 2)
        return res

    def _slot_info(self, slot) -> dict | None:
        # While adaptive is OFF nothing was scheduled, so no admission record
        # is attached: the response must not imply a decision was made.
        if slot is None or not self.adaptive.enabled:
            return None
        return {"admitted": slot.admitted, "reason": slot.reason,
                "cost": slot.cost, "stage_s": round(slot.duration, 4)}

    def _finish_structural_first(self, pr, pend, manifest, carried,
                                 structural_stats) -> dict:
        """Make the generation serve structurally now; embed in background."""
        with self.state.plock(pr):
            if self.cfg.lookup(pr.project_id, pr.worktree_id) is not pr:
                raise Fail(409, "project registration changed during sync")
            st = self.state.read(pr)
            stage = Path(pend["stage"])
            mirror = pr.mirror_dir / f"gen-{pend['generation']}"
            mirror.parent.mkdir(parents=True, exist_ok=True)
            if mirror.exists() and _inside(mirror, pr.mirror_dir):
                shutil.rmtree(mirror)
            shutil.move(str(stage), str(mirror))
            st["ready_generation"] = {
                "generation": pend["generation"], "branch": pend.get("branch"),
                "base_commit": pend.get("base_commit"),
                "source_instance": pend.get("source_instance"),
                "file_count": len(manifest["files"]),
                "manifest_hash": manifest.get("manifest_hash"),
                "mirror": str(mirror), "published": time.time(),
                "seq": pend["seq"], "stats": {"structural": structural_stats},
            }
            st["pending"] = None
            st["embedding"] = {"generation": pend["generation"],
                               "seq": pend["seq"], "status": "queued",
                               "mirror": str(mirror),
                               # These are the accepted hashes, not a
                               # convenient re-hash of whatever happens to
                               # be on disk after a crash.
                               "manifest": {"files": dict(manifest["files"]),
                                            "manifest_hash": manifest.get("manifest_hash")},
                               "started": time.time()}
            st.setdefault("history", []).append(pend["generation"])
            st["history"] = st["history"][-50:]
            self.state.write(pr, st)
            job = dict(pend)
            job["stage"] = str(mirror)
            self._start_embed_worker(pr, job, manifest)
            self._gc_mirrors(pr, st)
        return {"generation": pend["generation"], "status": "structural_ready",
                "semantic_status": "embedding",
                "carried_forward_files": carried,
                "structural": structural_stats}

    def _run_embed_job(self, pr, job: dict, manifest: dict) -> None:
        """Pin the snapshot until every exit (including cancellation/error)."""
        token = object()
        with self.state.plock(pr):
            self._inflight_mirrors[pr.key][token] = job["stage"]
        try:
            self._execute_embed_job(pr, job, manifest)
        finally:
            with self.state.plock(pr):
                self._inflight_mirrors[pr.key].pop(token, None)
                self._gc_mirrors(pr)

    def _execute_embed_job(self, pr, job: dict, manifest: dict) -> None:
        """Execute exactly one embedding job. Never touches the scheduler."""
        key = self._structural_key(pr)
        akey = self._adaptive_key(pr, job.get("source_instance"))
        gate = {"admitted": True, "reason": "adaptive disabled",
                "waited_s": 0.0, "superseded": False, "forced": False}
        if akey is not None:
            def _superseded() -> bool:
                """Cooperative supersession BETWEEN batches: a newer
                structural head (or a newer retained pending job for this
                project) makes this embedding pointless; yield instead of
                holding capacity. The pending update is not lost - the newer
                generation owns it."""
                try:
                    cur = (self.structural.status(key, pr.worktree_id)
                           or {}).get("structural")
                    if cur and int(cur.get("seq", -1)) > int(job["seq"]):
                        return True
                except Exception:
                    return False
                with self._embed_guard:
                    nxt = self._embed_pending.get(key)
                return bool(nxt and int(nxt[1]["seq"]) > int(job["seq"]))
            gate = self.adaptive.semantic_gate(akey, superseded=_superseded)
            if gate["superseded"]:
                LOG.info("semantic batch yielded cooperatively for %s: %s",
                         job["generation"], gate["reason"])
                with self.state.plock(pr):
                    st = self.state.read(pr)
                    emb = st.get("embedding") or {}
                    if emb.get("generation") == job["generation"]:
                        emb.update({"status": "superseded",
                                    "finished": time.time(),
                                    "adaptive_reason": gate["reason"]})
                        st["embedding"] = emb
                        self.state.write(pr, st)
                    # A recovery replay can surface partial points a crashed
                    # incarnation already upserted; a job that never runs its
                    # batches must still not leave them behind.
                    self._purge_dead_generation(pr, job["generation"])
                return
        t_embed = time.time()
        # HOLD a real semantic admission for the WHOLE batch execution: the
        # permit is acquired before any embedding work and released (exactly
        # once, on success or failure) after the batch completes, so
        # concurrent scopes can never exceed the global semantic capacity.
        # semantic_gate never bypasses hard capacity; with adaptive off the
        # pass-through gate makes this a no-op.
        try:
            # BATCH-LEVEL cooperative cancellation on the REAL embed path:
            # between two embedding batches the job re-checks supersession
            # (newer structural head or a newer retained pending job) and
            # stops embedding instead of finishing an obsolete generation.
            # Vectors already embedded stay in the content cache (keyed by
            # chunk_hash) so the successor reuses them; the obsolete
            # generation's partial points are purged by _discard_pending /
            # generation purge, never served as current.
            stats = self._index(pr, job, manifest,
                                cancelled=_superseded if akey is not None
                                else None)
        except SemanticCancelled as e:
            if akey is not None:
                self.adaptive.semantic_done(akey, gate["admitted"],
                                            time.time() - t_embed)
                self.adaptive.note_semantic_cancelled(akey)
            LOG.info("semantic batch cancelled mid-job for %s: %s",
                     job["generation"], e)
            with self.state.plock(pr):
                st = self.state.read(pr)
                emb = st.get("embedding") or {}
                if emb.get("generation") == job["generation"]:
                    emb.update({"status": "superseded",
                                "finished": time.time(),
                                "adaptive_reason": f"cancelled between "
                                                   f"batches: {e}",
                                "batches_done": e.batches_done,
                                "chunks_embedded": e.embedded})
                    # The vectors of every completed batch survive in the
                    # on-disk cache; the partial POINTS of the cancelled
                    # generation must not linger unserved in Qdrant.
                    emb["dead_generation_purge"] = self._purge_dead_generation(
                        pr, job["generation"])
                    st["embedding"] = emb
                    self.state.write(pr, st)
                else:
                    # Record already replaced by a newer job; still purge
                    # this job's own dead points.
                    self._purge_dead_generation(pr, job["generation"])
            return
        except Exception as e:          # embedding failure must NOT remove
            if akey is not None:
                self.adaptive.semantic_done(akey, gate["admitted"],
                                            time.time() - t_embed, failed=True)
            LOG.error("async embed failed for %s: %s", job["generation"], e)
            with self.state.plock(pr):
                st = self.state.read(pr)
                emb = st.get("embedding") or {}
                if emb.get("generation") == job["generation"]:
                    emb.update({"status": "error", "error": str(e)[:300],
                                "finished": time.time()})
                    # A failed job's partial points are dead weight: the
                    # next generation re-embeds from the on-disk cache,
                    # never from Qdrant points of a dead generation.
                    emb["dead_generation_purge"] = self._purge_dead_generation(
                        pr, job["generation"])
                    st["embedding"] = emb
                    self.state.write(pr, st)
                else:
                    self._purge_dead_generation(pr, job["generation"])
            return                      # structural results stay queryable
        if akey is not None:
            self.adaptive.semantic_done(akey, gate["admitted"],
                                        time.time() - t_embed)
        superseded = False
        try:
            # A newer structural commit already owns source provenance.
            # Do not briefly publish this old semantic generation while
            # its one retained replacement is waiting to run.
            current = self.structural.status(key, pr.worktree_id).get("structural")
            if current and int(current.get("seq", -1)) > int(job["seq"]):
                superseded = True
            else:
                self.structural.publish_semantic(key, pr.worktree_id,
                                                 job["generation"], job["seq"])
        except Superseded as e:
            # A newer generation already owns the semantic head: this
            # stale completion is dropped, never written over the newer one.
            superseded = True
            LOG.info("dropping stale embed completion: %s", e)
        if superseded:
            LOG.info("dropping async embed completion superseded by newer "
                     "structural head: %s", job["generation"])
        with self.state.plock(pr):
            st = self.state.read(pr)
            # THE ASYNC PURGE: ONLY a completion that actually published
            # itself as the semantic head may purge the collection, and
            # even then the protected set comes from the REAL current
            # semantic head under this lock — never from job arguments
            # (a newer head may have advanced between our publish and
            # this lock acquisition). A superseded/not-published
            # completion deletes nothing here; at most it reclaims its
            # OWN generation's points below, and only when that
            # generation is not the head (_purge_dead_generation).
            purge_info: dict = {}
            if not superseded:
                try:
                    purge_info = self._purge_superseded_generations(pr)
                except Exception as e:
                    LOG.error("stale generation purge failed for %s/%s: %s",
                              pr.key, job["generation"], e)
                    purge_info = {"error": str(e)[:200]}
            emb = st.get("embedding") or {}
            if emb.get("generation") == job["generation"]:
                emb.update({"status": "superseded" if superseded else "ready",
                            "finished": time.time(), "stats": stats})
                if superseded:
                    emb["dead_generation_purge"] = self._purge_dead_generation(
                        pr, job["generation"])
                else:
                    emb["stale_generation_purge"] = purge_info
                st["embedding"] = emb
                self.state.write(pr, st)
            elif superseded:
                self._purge_dead_generation(pr, job["generation"])

    def _start_embed_worker(self, pr, job: dict, manifest: dict) -> None:
        with self.state.plock(pr):
            self._queue_embed_worker(pr, job, manifest)
            self._gc_mirrors(pr)

    def _queue_embed_worker(self, pr, job: dict, manifest: dict) -> None:
        """Bounded, monotonic per-project embedding scheduler.

        Invariants (see tests/test_hybrid_e2e.py scenario_embed_scheduler_*):
          * At most ONE live embed thread per project key, plus at most one
            retained pending job (the highest seq seen).
          * The running thread keeps ownership of `_embed_threads[key]` for
            its whole lifetime, INCLUDING while it picks up its successor.
            There is therefore no window in which a concurrent commit sees
            "no active worker" and starts a second thread (the previous
            pop-then-recurse implementation had exactly that gap).
          * Monotonic seq guards: a job whose seq is not strictly greater
            than the running job and the retained pending job is dropped, so
            an older extracted job can never overwrite a newer pending one
            and an older job can never start after a newer one.
        """
        key = self._structural_key(pr)
        jkey = f"{key}|{job['generation']}"

        def drain(first_pr, first_job, first_manifest):
            cur_pr, cur_job, cur_manifest = first_pr, first_job, first_manifest
            while True:
                try:
                    self._run_embed_job(cur_pr, cur_job, cur_manifest)
                finally:
                    # Even an unexpected worker exception must release its
                    # registry pin, not keep an obsolete snapshot forever.
                    with self.state.plock(cur_pr):
                        with self._embed_guard:
                            self._durable_jobs.pop(
                                f"{key}|{cur_job['generation']}", None)
                        self._gc_mirrors(cur_pr)
                with self.state.plock(cur_pr):
                    with self._embed_guard:
                        nxt = self._embed_pending.pop(key, None)
                        if nxt is not None and int(nxt[1]["seq"]) <= int(cur_job["seq"]):
                            LOG.info("dropping stale pending embed %s",
                                     nxt[1]["generation"])
                            self._durable_jobs.pop(
                                f"{key}|{nxt[1]['generation']}", None)
                            nxt = None
                        if nxt is None:
                            self._embed_threads.pop(key, None)
                            self._embed_active.pop(key, None)
                        else:
                            self._embed_active[key] = dict(nxt[1])
                    self._gc_mirrors(cur_pr)
                if nxt is None:
                    return
                cur_pr, cur_job, cur_manifest = nxt

        # DURABLE REGISTRATION happens under the same lock that _recover_
        # async_embeddings uses, BEFORE the state marking that makes the job
        # visible to recovery. Crash windows:
        #  * before this point: no async job was acknowledged to the sender,
        #    structural_ready was never returned - plain retry.
        #  * after this point: the job is in _durable_jobs, so the next
        #    process start replays it from the validated mirror snapshot.
        with self._embed_guard:
            if not hasattr(self, "_embed_pending"):
                self._embed_pending = {}
            if not hasattr(self, "_embed_active"):
                self._embed_active = {}
            if jkey in self._durable_jobs:
                # Same generation re-committed (e.g. a rapid duplicate sync):
                # never spawn a second embedder for the same work.
                LOG.info("async embed already queued for %s; not duplicating",
                         jkey)
                return
            active_thread = self._embed_threads.get(key)
            if active_thread is not None and active_thread.is_alive():
                running = self._embed_active.get(key) or {}
                if running and int(job["seq"]) <= int(running.get("seq", -1)):
                    LOG.info("dropping embed %s: not newer than the running "
                             "generation %s", jkey, running.get("generation"))
                    return
                old = self._embed_pending.get(key)
                if old is not None and int(old[1]["seq"]) >= int(job["seq"]):
                    LOG.info("dropping embed %s: a newer replacement (%s) is "
                             "already pending", jkey, old[1]["generation"])
                    return
                if old is not None:
                    self._durable_jobs.pop(
                        f"{key}|{old[1]['generation']}", None)
                self._embed_pending[key] = (pr, dict(job), dict(manifest))
                self._durable_jobs[jkey] = dict(job, manifest=dict(manifest))
                LOG.info("async embed replacement queued for %s", jkey)
                return
            self._durable_jobs[jkey] = dict(job, manifest=dict(manifest))
            self._embed_active[key] = dict(job)
            t = threading.Thread(target=drain,
                                 args=(pr, dict(job), dict(manifest)),
                                 name=f"embed-{job['generation']}",
                                 daemon=True)
            self._embed_threads[key] = t
            t.start()


    # ---------------- descriptor-pinned snapshot validation ----------------
    _O_DIR = getattr(os, "O_DIRECTORY", 0)
    _O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

    @classmethod
    def _openat_dir(cls, name: str, dir_fd: int) -> int:
        """Open a subdirectory relative to an already-pinned descriptor.

        O_NOFOLLOW|O_DIRECTORY means a symlink component raises (ELOOP) and
        can never be silently resolved into an attacker-chosen target.
        """
        return os.open(name, os.O_RDONLY | cls._O_DIR | cls._O_NOFOLLOW,
                       dir_fd=dir_fd)

    @classmethod
    def _read_fd_tree(cls, dir_fd: int, prefix: str,
                      out: dict[str, bytes]) -> str | None:
        """Recursively read a directory tree through descriptors only.

        Returns an error string, or None on success. Every entry is lstat'ed
        through the parent descriptor and every descent uses openat with
        O_NOFOLLOW, so there is no check-then-reopen-by-path window: the
        bytes placed in `out` are the bytes of the inodes that were verified.
        """
        try:
            names = sorted(os.listdir(dir_fd))
        except OSError as e:
            return f"snapshot directory is not readable ({e.errno})"
        for name in names:
            rel = f"{prefix}{name}"
            try:
                stt = os.lstat(name, dir_fd=dir_fd)
            except OSError as e:
                return f"snapshot entry {rel} is not statable ({e.errno})"
            if _stat.S_ISLNK(stt.st_mode):
                return f"snapshot contains a symlink ({rel}); re-sync required"
            if _stat.S_ISDIR(stt.st_mode):
                try:
                    sub = cls._openat_dir(name, dir_fd)
                except OSError as e:
                    return (f"snapshot directory {rel} is not a plain "
                            f"directory ({e.errno}); re-sync required")
                try:
                    err = cls._read_fd_tree(sub, rel + "/", out)
                finally:
                    os.close(sub)
                if err:
                    return err
                continue
            if not _stat.S_ISREG(stt.st_mode):
                return f"snapshot contains a non-regular file ({rel}); re-sync required"
            try:
                fd = os.open(name, os.O_RDONLY | cls._O_NOFOLLOW, dir_fd=dir_fd)
            except OSError as e:
                return f"snapshot file {rel} is not readable ({e.errno})"
            try:
                buf = bytearray()
                while True:
                    part = os.read(fd, 1 << 20)
                    if not part:
                        break
                    buf.extend(part)
            except OSError as e:
                os.close(fd)
                return f"snapshot file {rel} read failed ({e.errno})"
            os.close(fd)
            out[rel] = bytes(buf)
        return None

    @classmethod
    def _validated_recovery_manifest(cls, mirror: Path, root: Path,
                                     accepted: dict) -> tuple[dict | None, str | None]:
        """Validate an accepted immutable snapshot before crash recovery.

        The accepted file-hash map is the authority.  Reject additions,
        omissions, changed bytes, symlinks and symlinked path components —
        including symlinked ANCESTORS between the configured (trusted) mirror
        root and the snapshot directory.  Recovery must never turn changed
        disk data into a new trusted map, and must never follow an
        attacker-planted alias to a tree outside the trusted root.

        Anchoring rule: the CONFIGURED root is the only trust anchor. Its
        canonical form (os.path.realpath, which on macOS maps /var ->
        /private/var so temp fixtures keep working) is used solely to accept
        an equivalent spelling of the same trusted root; the snapshot path is
        never resolved to discover a new root. Every component from the
        anchor down to the snapshot, and every entry inside it, is traversed
        with descriptors (openat + O_NOFOLLOW), so a symlink anywhere on the
        path fails closed instead of being resolved.

        The verified bytes are returned in `verified_sources` and are what
        the indexer consumes, so the content that was hashed is the content
        that gets embedded (no re-open-by-path race).
        """
        files = accepted.get("files") if isinstance(accepted, dict) else None
        if not isinstance(files, dict):
            return None, "legacy queued job has no accepted manifest; re-sync required"
        if not cls._O_DIR or not cls._O_NOFOLLOW or \
                os.open not in os.supports_dir_fd:
            return None, ("platform lacks O_NOFOLLOW/O_DIRECTORY/openat; "
                          "refusing unverifiable recovery")
        expected = {}
        try:
            for rel, digest in files.items():
                rel = safe_relpath(rel)
                if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                    return None, "accepted manifest has an invalid file hash; re-sync required"
                expected[rel] = digest
        except Fail:
            return None, "accepted manifest has an unsafe path; re-sync required"

        # ---- 1. anchor the snapshot to the CONFIGURED root, lexically ----
        root_s = os.path.normpath(str(root))
        anchor_s = os.path.normpath(os.path.realpath(str(root)))
        mirror_s = os.path.normpath(str(mirror))
        rel_parts: list[str] | None = None
        for base in (root_s, anchor_s):
            if mirror_s == base:
                rel_parts = []
                break
            if mirror_s.startswith(base.rstrip(os.sep) + os.sep):
                rel_parts = [p for p in mirror_s[len(base.rstrip(os.sep)) + 1:]
                             .split(os.sep) if p]
                break
        if rel_parts is None:
            return None, "snapshot is outside the configured mirror root; re-sync required"

        # ---- 2. descend from the trusted root by descriptor only ----
        # Trust anchor = the CANONICAL PARENT of the configured root. Only
        # the path above the root is canonicalised (this is what makes macOS
        # /var -> /private/var temp fixtures work); the root's OWN final
        # component and everything below it are then opened with O_NOFOLLOW,
        # so a configured root that is itself a symlink, or any symlinked
        # ancestor between root and snapshot, fails closed instead of
        # silently resolving to an attacker-chosen tree.
        parent_s, root_name = os.path.split(root_s.rstrip(os.sep))
        open_fds: list[int] = []
        try:
            if not root_name:               # root is "/" - nothing above it
                descend = list(rel_parts)
                start = root_s
            else:
                descend = [root_name] + list(rel_parts)
                start = os.path.realpath(parent_s)
            try:
                open_fds.append(os.open(start, os.O_RDONLY | cls._O_DIR))
            except OSError as e:
                return None, ("configured mirror root parent is not a "
                              f"directory ({e.errno}); re-sync required")
            for part in descend:
                try:
                    open_fds.append(cls._openat_dir(part, open_fds[-1]))
                except OSError as e:
                    return None, ("snapshot path component is a symlink or not a "
                                  f"directory ({part}, errno {e.errno}); "
                                  "re-sync required")
            mfd = open_fds[-1]
            contents: dict[str, bytes] = {}
            err = cls._read_fd_tree(mfd, "", contents)
            if err:
                return None, err
        finally:
            for f in open_fds:
                try:
                    os.close(f)
                except OSError:
                    pass

        actual = {rel: hashlib.sha256(data).hexdigest()
                  for rel, data in contents.items()}
        if set(actual) != set(expected):
            return None, "mirror file set differs from accepted manifest; re-sync required"
        for rel, digest in expected.items():
            if not hmac.compare_digest(actual[rel], digest):
                return None, f"mirror content differs for {rel}; re-sync required"
        return {"files": expected,
                "manifest_hash": accepted.get("manifest_hash"),
                # Immutable verified bytes: the indexer consumes these rather
                # than re-opening by path, so validation and use see the same
                # content even if the tree is mutated afterwards.
                "verified_sources": contents}, None

    # ---------------- durable async-embed recovery ----------------
    def _recover_async_embeddings(self) -> None:
        """Replay async embedding jobs that a crash/restart interrupted.

        Scope: ONLY jobs recorded in the durable registry whose generation is
        still validated on disk (the committed, manifest-verified mirror of
        an authorized project). No sender edit or re-upload is required.

        Latest-pending-wins: per project key the newest seq is replayed;
        older generations are marked superseded (they can never regress the
        semantic head, which is additionally guarded by publish_semantic's
        monotonic seq check). Threads are bounded: at most one worker per
        (project, generation) and only for still-live generations.
        """
        for pr in list(getattr(self.cfg, "projects", {}).values()):
            try:
                st = self.state.read(pr)
            except Exception as e:
                LOG.warning("recovery: cannot read state for %s: %s", pr.key, e)
                continue
            emb = st.get("embedding") or {}
            if not emb or emb.get("status") != "queued":
                continue
            gen = emb.get("generation")
            seq = emb.get("seq")
            ready = st.get("ready_generation") or {}
            mirror = Path(emb.get("mirror") or (ready.get("mirror") or ""))
            # The durable source MUST be this project's validated committed
            # snapshot: the mirror path recorded with the job, still inside
            # this project's mirror root, and still the committed tree.
            if not gen or seq is None:
                continue
            if gen != ready.get("generation"):
                # A newer generation already committed; the queued job is
                # obsolete by definition. Record it as superseded, never run,
                # and reclaim any partial points a crashed incarnation left.
                LOG.info("recovery: queued embed %s is not the current "
                         "generation; marking superseded", gen)
                with self.state.plock(pr):
                    st = self.state.read(pr)
                    e2 = st.get("embedding") or {}
                    if e2.get("generation") == gen and \
                            e2.get("status") == "queued":
                        e2.update({"status": "superseded",
                                   "detail": "recovered: superseded by a "
                                             "newer committed generation"})
                        e2["dead_generation_purge"] = \
                            self._purge_dead_generation(pr, gen)
                        st["embedding"] = e2
                        self.state.write(pr, st)
                continue
            if not mirror.exists() or not _inside(mirror, pr.mirror_dir):
                LOG.warning("recovery: mirror for %s vanished; leaving job "
                            "queued for the next sync", gen)
                continue
            manifest, invalid = self._validated_recovery_manifest(
                mirror, pr.mirror_dir, emb.get("manifest") or {})
            if invalid:
                LOG.warning("recovery: refusing %s: %s", gen, invalid)
                with self.state.plock(pr):
                    st = self.state.read(pr)
                    e2 = st.get("embedding") or {}
                    if e2.get("generation") == gen and e2.get("status") == "queued":
                        e2.update({"status": "repair_required", "detail": invalid,
                                   "finished": time.time()})
                        # The job will never complete for this snapshot;
                        # partial points from a crashed incarnation would
                        # only linger unserved.
                        e2["dead_generation_purge"] = \
                            self._purge_dead_generation(pr, gen)
                        st["embedding"] = e2
                        self.state.write(pr, st)
                continue
            job = {
                "generation": gen, "seq": int(seq), "stage": str(mirror),
                "branch": ready.get("branch"),
                "base_commit": ready.get("base_commit"),
                "source_instance": ready.get("source_instance"),
            }
            LOG.info("recovery: replaying async embedding of %s for %s "
                     "(%d files)", gen, pr.key, len(manifest["files"]))
            # _start_embed_worker dedupes via _durable_jobs, so a restart
            # race cannot double-embed the same generation.
            self._start_embed_worker(pr, job, manifest)

    # Minimum text length we will try to embed. A chunk this small that the
    # model still refuses means something is wrong with the model/context
    # configuration, not with the source — fail loudly.
    MIN_SPLIT_CHARS = 128

    @staticmethod
    def _advance(start_line: int, start_col: int, prefix: str) -> tuple[int, int]:
        """Line/col after consuming `prefix` starting at (start_line,start_col)."""
        nl = prefix.count("\n")
        if nl == 0:
            return start_line, start_col + len(prefix)
        return start_line + nl, len(prefix) - (prefix.rfind("\n") + 1)

    def _embed_oversize(self, pr, gen, pid, pl, text, depth=0):
        """Split an over-context text and embed EVERY part.

        Returns [(point_id, payload, vector)] covering `text` exactly once.
        Provenance (path/start_line/start_col/end_line/end_col) is recomputed
        for each part so every vector still points at a real source location.
        Never truncates, never drops content: an unsplittable, still-refused
        text raises Fail so the generation aborts visibly.
        """
        if depth > 12 or len(text) <= self.MIN_SPLIT_CHARS:
            raise Fail(500, "embedding model refuses a minimal chunk "
                            f"({len(text)} chars) at {pl['path']}:"
                            f"{pl['start_line']} — source coverage cannot be "
                            "preserved; refusing to publish a partial index")
        cut = len(text) // 2
        nl = text.rfind("\n", self.MIN_SPLIT_CHARS, cut + 1)
        if nl > self.MIN_SPLIT_CHARS:
            cut = nl + 1
        halves = [text[:cut], text[cut:]]
        out = []
        sl, sc = pl["start_line"], pl.get("start_col", 0)
        for part in halves:
            if not part:
                continue
            el, ec = self._advance(sl, sc, part)
            sub = dict(pl)
            sub.update({
                "start_line": sl, "start_col": sc, "end_line": el, "end_col": ec,
                "kind": str(pl.get("kind", "")) + "_oversize_part",
                "chunk_hash": sha256_text(part),
                "text": part[:20000],
                "oversize_split": True,
            })
            sub_pid = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"{pr.key}|{gen}|{sub['path']}|{sl}|{sc}|{el}|{ec}|"
                f"{sub['chunk_hash']}").hex
            cached = self.cache.get_many([sub["chunk_hash"]])
            if sub["chunk_hash"] in cached:
                out.append((sub_pid, sub, cached[sub["chunk_hash"]]))
            else:
                try:
                    v = self.emb.embed([part])[0]
                    # Persist the paid embedding BEFORE attempting the next
                    # part, so a later split failure never re-bills this one
                    # on retry (the occurrence points stay per-generation).
                    self.cache.put_many({sub["chunk_hash"]: v})
                    out.append((sub_pid, sub, v))
                except Oversize:
                    out.extend(self._embed_oversize(pr, gen, sub_pid, sub,
                                                    part, depth + 1))
            sl, sc = el, ec
        return out

    def _index(self, pr, pend, manifest, cancelled=None) -> dict:
        """Embed one generation.  ``cancelled`` (optional callable) is
        polled at EVERY embedding-batch boundary; when it returns True the
        job raises SemanticCancelled instead of embedding the next batch
        (batch-level cooperative cancellation on the real model path)."""
        self.emb.verify()
        self.qd.ensure_collection(pr.collection)
        gen = pend["generation"]
        stage = Path(pend["stage"])
        # Empty manifest = a 'delete-all' semantic publication. It purges
        # NOTHING here: the whole-collection purge runs only AFTER the
        # semantic head actually advances (sync_commit on the synchronous
        # path, the completion handler on the async path), so a failed
        # publication can never leave the old head with deleted points.
        if not manifest["files"]:
            return {"files_indexed": 0, "chunks_embedded": 0,
                    "chunks_reused": 0, "chunks_skipped_oversize": 0,
                    "chunks_oversize_split_parts": 0, "oversize_sample": [],
                    "vector_cache": self.cache.stats(), "points_total": 0}

        # Pass 1: chunk everything (text only). No vectors are held here.
        pending_chunks: list[tuple[str, dict, str]] = []   # (pid, payload, text)
        files = 0
        for rel in sorted(manifest["files"]):
            rel = safe_relpath(rel)
            fp = stage / rel
            if not fp.exists() and rel not in (manifest.get("verified_sources") or {}):
                raise Fail(409, f"staged file vanished: {rel}")
            verified = (manifest.get("verified_sources") or {}).get(rel)
            try:
                if verified is not None:
                    # Recovery path: use the bytes that were hash-verified
                    # through pinned descriptors, not a fresh read of a path
                    # that may have been swapped since validation.
                    text = verified.decode("utf-8")
                else:
                    text = fp.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue  # binary: skipped from index, still mirrored
            files += 1
            for ordinal, ch in enumerate(chunk_file(rel, text)):
                pid = occurrence_point_id(pr.key, gen, rel, ch, ordinal)
                payload = {
                    "generation": gen, "path": rel, "start_line": ch["start_line"],
                    "start_col": ch.get("start_col", 0),
                    "end_line": ch["end_line"], "end_col": ch.get("end_col"),
                    "ordinal": ordinal,
                    "kind": ch["kind"], "name": ch["name"],
                    "strategy": ch["strategy"], "chunk_hash": ch["chunk_hash"],
                    "file_sha256": manifest["files"][rel],
                    "branch": pend.get("branch"), "base_commit": pend.get("base_commit"),
                    "project_id": pr.project_id, "worktree_id": pr.worktree_id,
                    "text": ch["text"][:20000],
                }
                pending_chunks.append((pid, payload, ch["text"]))

        # Pass 2: resolve vectors in BOUNDED slices. Memory is O(slice), not
        # O(collection): we never scroll the whole collection with vectors.
        SLICE = 256
        # Embedding batch size comes from the EFFECTIVE adaptive policy of
        # this scope (conservative default 8 when adaptive is off / the
        # identity is untrusted). It is applied to the REAL Embedder calls
        # below, so the executed batches are what the policy says.
        _akey = self._adaptive_key(pr, pend.get("source_instance"))
        BATCH = max(1, int(self._adaptive_settings(_akey).embed_batch_items))
        embedded = reused = skipped_oversize = split_parts = 0
        oversize: list[dict] = []
        buf: list[dict] = []
        batches_done = 0

        def _check_cancel():
            if cancelled is not None and cancelled():
                # No flush: the vectors of every completed batch are already
                # persisted in the on-disk VectorCache, and the cancelling
                # job's partial points are purged by its caller — upserting
                # them here only fed the orphaned-generation leak.
                raise SemanticCancelled(
                    "superseded by a newer generation", batches_done,
                    embedded)

        def flush(force=False):
            nonlocal buf
            if buf and (force or len(buf) >= 200):
                for j in range(0, len(buf), 200):
                    self.qd.upsert(pr.collection, buf[j:j + 200])
                buf = []

        for i in range(0, len(pending_chunks), SLICE):
            sl = pending_chunks[i:i + SLICE]
            hashes = [p["chunk_hash"] for _, p, _ in sl]
            have = self.cache.get_many(hashes)
            missing = [h for h in hashes if h not in have]
            if missing:
                # Second-chance reuse from the live collection, filtered to
                # exactly the hashes we need (bounded), then cached on disk.
                try:
                    found = self.qd.vectors_by_hashes(pr.collection, missing)
                except Fail as e:
                    LOG.warning("filtered vector fetch failed: %s", e.msg)
                    found = {}
                if found:
                    self.cache.put_many(found)
                    have.update(found)
            todo = [(pid, pl, tx) for pid, pl, tx in sl
                    if pl["chunk_hash"] not in have]
            for pid, pl, _ in sl:
                v = have.get(pl["chunk_hash"])
                if v is not None:
                    buf.append({"id": pid, "vector": v, "payload": pl})
                    reused += 1
            flush()
            for k in range(0, len(todo), BATCH):
                _check_cancel()
                batch = todo[k:k + BATCH]
                try:
                    vecs = self.emb.embed([b[2] for b in batch])  # docs: NO instruct
                except Oversize as e:
                    # A single text the model still refuses even after batch
                    # bisection. NEVER skip it: split the text itself into
                    # provenance-carrying parts and embed every part, so the
                    # source stays fully covered. If a part cannot be split
                    # any further and is still refused, the generation FAILS
                    # explicitly rather than publishing partial coverage.
                    # The Embedder attaches every embedding it already paid
                    # for during bisection (`embedded_prefix` covers exactly
                    # the items before the offending one) — cache and buffer
                    # them instead of recomputing or force-splitting them.
                    pre = getattr(e, "embedded_prefix", [])
                    for (pid, pl, _), v in zip(batch[:len(pre)], pre):
                        self.cache.put_many({pl["chunk_hash"]: v})
                        buf.append({"id": pid, "vector": v, "payload": pl})
                        embedded += 1
                    for pid, pl, tx in batch[len(pre):]:
                        parts = self._embed_oversize(pr, gen, pid, pl, tx)
                        for p_pid, p_pl, p_vec in parts:
                            self.cache.put_many({p_pl["chunk_hash"]: p_vec})
                            buf.append({"id": p_pid, "vector": p_vec,
                                        "payload": p_pl})
                            embedded += 1
                        split_parts += len(parts)
                        oversize.append({"path": pl["path"],
                                         "start_line": pl["start_line"],
                                         "chars": len(tx),
                                         "split_into": len(parts)})
                    flush()
                    batches_done += 1
                    continue
                new = {}
                for (pid, pl, _), v in zip(batch, vecs):
                    buf.append({"id": pid, "vector": v, "payload": pl})
                    new[pl["chunk_hash"]] = v
                self.cache.put_many(new)
                embedded += len(batch)
                batches_done += 1
                flush()
        flush(force=True)

        self.state.counters["chunks_embedded"] += embedded
        self.state.counters["chunks_reused"] += reused
        self.state.counters["files_indexed"] += files
        self.state.counters["chunks_skipped_oversize"] += skipped_oversize
        self.state.counters["chunks_oversize_split_parts"] = (
            self.state.counters.get("chunks_oversize_split_parts", 0) + split_parts)
        self.state.counters["chunks_carried_forward"] += pend.get("carried_forward", 0)
        return {"files_indexed": files, "chunks_embedded": embedded,
                "chunks_reused": reused,
                "chunks_skipped_oversize": skipped_oversize,
                "chunks_oversize_split_parts": split_parts,
                "oversize_sample": oversize[:10],
                "vector_cache": self.cache.stats(),
                "points_total": self.qd.count(pr.collection, {"must": [
                    {"key": "generation", "match": {"value": gen}}]})}

    def sync_inventory(self, body: dict) -> dict:
        try:
            pr = self.cfg.lookup(body["project_id"], body["worktree_id"])
        except Fail as e:
            if e.status != 404:
                raise
            # The watcher probes inventory before /sync/begin; only begin may
            # register a new project. An active deletion still returns 409.
            return {"generation": None, "files": {}, "file_count": 0}
        st = self.state.read(pr)
        ready = st.get("ready_generation") or {}
        files = {}
        mirror = Path(ready.get("mirror", "")) if ready else None
        if mirror and mirror.exists():
            import hashlib
            for f in mirror.rglob("*"):
                if f.is_file():
                    rel = f.relative_to(mirror).as_posix()
                    files[rel] = hashlib.sha256(f.read_bytes()).hexdigest()
        return {"generation": ready.get("generation"), "files": files,
                "file_count": len(files)}

    # ---------------- MCP ----------------
    def mcp(self, msg: dict) -> dict | None:
        method = msg.get("method")
        mid = msg.get("id")
        if method == "initialize":
            return self._ok(mid, {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "santawork-code-index", "version": "1.1.0",
                               "transport": TRANSPORT},
            })
        if method in ("notifications/initialized", "notifications/cancelled"):
            return None
        if method == "ping":
            return self._ok(mid, {})
        if method == "tools/list":
            return self._ok(mid, {"tools": TOOLS})
        if method == "tools/call":
            name = msg["params"]["name"]
            args = msg["params"].get("arguments") or {}
            try:
                res = self._tool(name, args)
            except Fail as e:
                return self._ok(mid, {"content": [{"type": "text", "text": f"ERROR {e.status}: {e.msg}"}],
                                      "isError": True})
            except Busy as e:
                # Bounded busy, never an open-ended hang behind a long
                # ingest. The agent can retry.
                return self._ok(mid, {"content": [{"type": "text", "text": json.dumps(
                    {"status": "busy", "retry": True, "detail": str(e)})}],
                    "isError": True})
            return self._ok(mid, {"content": [{"type": "text",
                                               "text": json.dumps(res, ensure_ascii=False, indent=2)}]})
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32601, "message": f"method not found: {method}"}}

    @staticmethod
    def _ok(mid, result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    @staticmethod
    def _require(args: dict, *names: str) -> None:
        """Validate required tool arguments as a 400, never a 500 traceback."""
        missing = [n for n in names
                   if args.get(n) is None or args.get(n) == ""]
        if missing:
            raise Fail(400, f"missing required argument(s): {', '.join(missing)}")

    def _tool(self, name: str, args: dict):
        if name == "list_projects":
            out = []
            for pr in list(self.cfg.projects.values()):
                st = self.state.read(pr)
                r = st.get("ready_generation")
                out.append({"project_id": pr.project_id, "worktree_id": pr.worktree_id,
                            "ready_generation": (r or {}).get("generation"),
                            "branch": (r or {}).get("branch"),
                            "base_commit": (r or {}).get("base_commit")})
            return out
        self._require(args, "project_id", "worktree_id")
        pr = self.cfg.lookup(args["project_id"], args["worktree_id"])
        st = self.state.read(pr)
        ready = st.get("ready_generation")
        pend = st.get("pending")
        skey = self._structural_key(pr)
        sstatus = self.structural.status(skey, pr.worktree_id)
        if name == "index_status":
            # Compact the embedding job: the durable record carries the FULL
            # accepted manifest (every file hash) for crash-safe recovery,
            # but status is a read-only probe — dumping it serves no client
            # and bloats every poll. Recovery reads st["embedding"] raw.
            emb_job = st.get("embedding")
            if emb_job is not None:
                emb_files = (emb_job.get("manifest") or {}).get("files")
                emb_job = {k: v for k, v in emb_job.items()
                           if k != "manifest"}
                emb_job["manifest_file_count"] = (
                    len(emb_files) if isinstance(emb_files, dict) else None)
                emb_job["is_current_generation"] = bool(
                    ready and emb_job.get("generation")
                    == (ready or {}).get("generation"))
            last_err = (st.get("failures") or [{}])[-1] or None
            if last_err and ready and \
                    last_err.get("generation") != (ready or {}).get("generation"):
                # The failure belongs to an OLDER generation than what is
                # serving now: label it historical so a stale error is never
                # mistaken for the state of the current snapshot.
                last_err = {**last_err, "historical": True}
            return {"project_id": pr.project_id, "worktree_id": pr.worktree_id,
                    "collection": pr.collection,
                    "ready_generation": (ready or {}).get("generation"),
                    "ready": ready,
                    # A ready generation is serving even while a new one is
                    # being received; report that honestly instead of
                    # showing "receiving" for a healthy index.
                    "state": ("ready" if ready else
                              (pend or {}).get("status") or "empty"),
                    "pending_status": (pend or {}).get("status"),
                    "last_error": last_err,
                    "pending_generation": (pend or {}).get("generation"),
                    # TWO INDEPENDENT FRESHNESS HEADS. structural can be
                    # newer than semantic; that is reported, never hidden.
                    "structural_head": sstatus["structural"],
                    "semantic_head": sstatus["semantic"],
                    "semantic_matches_structural":
                        sstatus["semantic_matches_structural"],
                    "structural_counts": sstatus["counts"],
                    "structural_capabilities": sstatus["capabilities"],
                    # Delta publication observability: how much work the last
                    # publications actually did, which schema the structural
                    # store runs, and who owns this scope.
                    "structural_delta": sstatus.get("delta"),
                    "structural_schema_version": sstatus.get("schema_version"),
                    "structural_extraction_version":
                        sstatus.get("extraction_version"),
                    "structural_extraction_migration":
                        sstatus.get("extraction_migration"),
                    "structural_migration": sstatus.get("migration"),
                    "structural_source_instance": sstatus.get("source_instance"),
                    "embedding_job": emb_job,
                    "supported_modes": list(SEARCH_MODES),
                    # ADAPTIVE CONTROLLER INSPECTION: effective policy, the
                    # reason it holds, queue/active occupancy and counters
                    # that reflect actually EXECUTED work.
                    "adaptive": self.adaptive.status(
                        self._adaptive_key(
                            pr, (ready or {}).get("source_instance")
                            or (pend or {}).get("source_instance"))),
                    "points": self.qd.count(pr.collection, {"must": [
                        {"key": "generation",
                         "match": {"value": ready["generation"]}}]}) if ready else 0,
                    "transport": TRANSPORT,
                    "qdrant_version": self.qd.version(),
                    "embedding_model": EMBED_MODEL, "dims": EMBED_DIM,
                    "counters": self.state.counters}
        # ---- structural-only tools: served from the structural head ----
        if name in ("search_symbols", "dependencies", "references"):
            return self._structural_tool(pr, skey, name, args, sstatus)
        if name == "search_code":
            return self._search_code(pr, skey, args, st, ready, pend, sstatus)
        if not ready:
            raise Fail(409, "no ready generation for this project/worktree yet")
        gen = ready["generation"]
        if name == "read_source":
            rel = safe_relpath(args["path"])
            expected_generation = args.get("generation")
            if expected_generation is not None and expected_generation != gen:
                raise Fail(409, "requested generation is no longer the ready mirrored generation")
            base = Path(ready["mirror"]).resolve()
            fp = (base / rel).resolve()
            if not _inside(fp, base) or fp.is_symlink() or not fp.is_file():
                raise Fail(404, "file not in mirrored generation")
            file_sha256 = hashlib.sha256(fp.read_bytes()).hexdigest()
            expected_hash = args.get("file_sha256")
            if expected_hash is not None:
                # The guard is the FULL 64-hex sha256 exactly as search_code /
                # search_symbols report it; a truncated prefix can neither be
                # verified nor silently accepted.
                if not isinstance(expected_hash, str) or \
                        not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
                    raise Fail(400, "file_sha256 must be the full 64-hex sha256 "
                                    "reported by a search result")
                if not hmac.compare_digest(expected_hash, file_sha256):
                    raise Fail(409, "requested file hash does not match the ready mirrored source")
            lines = fp.read_text(encoding="utf-8", errors="replace").split("\n")
            s = max(1, int(args.get("start_line", 1)))
            e = min(len(lines), int(args.get("end_line", s + 120)))
            return {"path": rel, "generation": gen, "start_line": s, "end_line": e,
                    "total_lines": len(lines), "file_sha256": file_sha256,
                    "content": "\n".join(lines[s - 1:e])}
        # ---- LSP tools: read-only, scoped to the accepted mirror ----
        if name == "lsp_status":
            return _lsp_status(pr, ready)
        if name in ("lsp_definition", "lsp_references", "lsp_hover"):
            fn = {"lsp_definition": _lsp_def,
                  "lsp_references": _lsp_refs,
                  "lsp_hover": _lsp_hover}[name]
            hashes, why = self._ready_manifest_hashes(pr, ready)
            if hashes is None:
                raise Fail(409, f"LSP source manifest unavailable: {why}")
            lsp_ready = dict(ready, _lsp_hashes=hashes)
            try:
                return fn(pr, lsp_ready, args)
            except _LspError as e:
                # Backend process failure: bounded, honest, no fallback.
                raise Fail(503, f"LSP request failed: {e}")
        raise Fail(400, f"unknown tool: {name}")

    # ---------------- structural query helpers ----------------
    NL_HINT = re.compile(r"\s")
    IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    PATHISH = re.compile(r"^[\w./\\-]+\.[A-Za-z]{1,6}$")

    @classmethod
    def route_mode(cls, query: str) -> str:
        """Deterministic auto-routing. Pure function of the query string."""
        q = (query or "").strip()
        if not q:
            return "semantic"
        if cls.IDENT.match(q) or cls.PATHISH.match(q):
            return "structural"
        if "." in q and not cls.NL_HINT.search(q):
            return "structural"          # dotted symbol / module path
        if not cls.NL_HINT.search(q):
            return "structural"
        return "semantic"

    def _structural_tool(self, pr, skey, name, args, sstatus):
        if sstatus["structural"] is None:
            raise Fail(409, "no structural snapshot for this project/worktree yet")
        limit = args.get("limit", 50)
        if name == "search_symbols":
            self._require(args, "name")
            rows = self.structural.search_symbols(
                skey, pr.worktree_id, args["name"], limit=limit,
                kind=args.get("kind"),
                exact_only=not bool(args.get("fuzzy")))
        elif name == "dependencies":
            self._require(args, "path")
            rows = self.structural.dependencies(
                skey, pr.worktree_id, safe_relpath(args["path"]),
                limit=limit, depth=args.get("depth", 1))
        else:
            self._require(args, "target")
            rows = self.structural.references(
                skey, pr.worktree_id, args["target"], limit=limit,
                edge_kind=args.get("edge_kind"),
                resolution=args.get("resolution"))
        return {"tool": name, "mode": "structural", "model_calls": 0,
                "generation": sstatus["structural"]["generation"],
                "structural_seq": sstatus["structural"]["seq"],
                "capabilities": sstatus["capabilities"],
                "count": len(rows), "results": rows}

    def _structural_results(self, pr, skey, query, limit, sstatus):
        path_query = self.structural.is_path_query(query)
        rows = self.structural.search_symbols(skey, pr.worktree_id, query,
                                              limit=limit)
        # Exact paths and qualified symbols are strict requests.  They must
        # not fall through to an unscoped/fuzzy symbol search on a miss.
        qualified_symbol = "." in (query or "").strip() and not path_query
        if not rows and not path_query and not qualified_symbol:
            rows = self.structural.search_symbols(skey, pr.worktree_id, query,
                                                  limit=limit, exact_only=False)
        out = []
        for r in rows:
            out.append({
                "source": "structural", "match": "symbol",
                "path": r["path"], "name": r["name"], "kind": r["kind"],
                "scope": r["scope"], "language": r["language"],
                "start_line": r["line"], "start_col": r["col"],
                "end_line": r["end_line"], "end_col": r["end_col"],
                "identity": r["identity"],
                "file_sha256": r["source_hash"],
                "generation": r["generation"],
            })
        if path_query and not out:
            file_row = self.structural.file_in_path(skey, pr.worktree_id, query)
            if file_row is not None:
                out.append({
                    "source": "structural", "match": "file",
                    "path": file_row["path"], "language": file_row["language"],
                    "file_sha256": file_row["sha256"],
                    "generation": file_row["generation"],
                })
        return out

    def _current_file_hashes(self, pr, skey, ready, structural_head):
        """Current per-file source hashes used to mask stale semantic hits.

        Returns (hashes, freshness_source).

        * With a structural head the CURRENT structural snapshot's file set
          is the authority (published before embedding; deleted/renamed
          paths are absent, changed paths carry a new hash).
        * LEGACY / NO-AST scope: a scope whose ready generation predates the
          structural index, or that otherwise has no published structural
          snapshot (e.g. the runtime's AST grammars for its languages were
          unavailable, so no structural head was ever published), has NO
          structural head. An empty map here would mask EVERY valid
          semantic hit of a generation that is fully ready — the live project
          regression. The authority for such a scope is the ACCEPTED ready
          manifest: the sender's manifest_hash (sha256 of the sorted
          {path: sha256} map) was stored at commit time, so the mirrored
          generation's per-file hashes are re-derived through descriptor-
          pinned reads and accepted ONLY if their manifest hash equals the
          accepted one. Nothing is trusted from disk otherwise: a mismatch
          fails closed (empty map, every hit masked) and says why. No AST is
          manufactured and no freshness check is disabled globally.
        """
        if structural_head is not None:
            return (self.structural.file_hashes(skey, pr.worktree_id),
                    "structural_head")
        hashes, why = self._ready_manifest_hashes(pr, ready)
        if hashes is None:
            return {}, f"unavailable: {why}"
        return hashes, "ready_manifest"

    def _ready_manifest_hashes(self, pr, ready) -> tuple[dict | None, str | None]:
        """Per-file hashes of the ready mirror, validated against the
        ACCEPTED manifest_hash recorded at commit time. Cached per
        (generation, manifest_hash); never re-hashes on every query."""
        gen = (ready or {}).get("generation")
        accepted = (ready or {}).get("manifest_hash")
        if not gen or not isinstance(accepted, str) or \
                not re.fullmatch(r"[0-9a-f]{64}", accepted):
            return None, "ready generation has no accepted manifest_hash"
        cache = getattr(self, "_manifest_hash_cache", None)
        if cache is None:
            cache = self._manifest_hash_cache = {}
        ck = (pr.key, gen, accepted)
        hit = cache.get(ck)
        if hit is not None:
            return hit
        mirror = Path((ready or {}).get("mirror", ""))
        if not mirror.exists() or not _inside(mirror, pr.mirror_dir):
            return None, "ready mirror missing or outside the mirror root"
        if not self._O_DIR or not self._O_NOFOLLOW or \
                os.open not in os.supports_dir_fd:
            return None, "platform lacks O_NOFOLLOW/O_DIRECTORY/openat"
        contents: dict[str, bytes] = {}
        try:
            fd = os.open(str(mirror), os.O_RDONLY | self._O_DIR | self._O_NOFOLLOW)
        except OSError as e:
            return None, f"ready mirror not openable ({e.errno})"
        try:
            err = self._read_fd_tree(fd, "", contents)
        finally:
            os.close(fd)
        if err:
            return None, err
        files = {rel: hashlib.sha256(data).hexdigest()
                 for rel, data in contents.items()}
        computed = hashlib.sha256(
            json.dumps(files, sort_keys=True).encode()).hexdigest()
        if not hmac.compare_digest(computed, accepted):
            res = (None, "ready mirror does not match the accepted "
                         "manifest_hash; re-sync required")
        else:
            res = (files, None)
        if len(cache) > 32:
            cache.clear()
        cache[ck] = res
        return res

    def _semantic_results(self, pr, gen, ready, query, limit, current_hashes):
        try:
            vec = self.emb.embed([query], instruct=QWEN_INSTRUCT,
                                 lock_wait=QUERY_LOCK_WAIT_S,
                                 timeout=120)[0]
        except (Fail, Busy):
            raise
        except Exception as e:
            # An embedding backend fault is a reportable 502, never an
            # opaque 500 traceback and never silently empty results.
            raise Fail(502, f"embedding backend unavailable: "
                            f"{type(e).__name__}: {e}"[:300])
        flt = {"must": [{"key": "generation", "match": {"value": gen}}]}
        hits = self.qd.search(pr.collection, vec, limit, flt)
        out, filtered = [], 0
        for h in hits:
            p = h["payload"]
            # STALE FILTERING: a semantic hit whose file hash no longer
            # matches the current structural snapshot is dropped rather
            # than returned with line numbers that no longer exist.
            cur = current_hashes.get(p["path"])
            # DELETED-PATH MASKING: current_hashes is the file set of the
            # CURRENT structural head, which is published before embedding.
            # A semantic hit whose path is absent from it belongs to a file
            # that has since been deleted (or renamed away) — `cur is None`
            # must mask exactly like a hash mismatch, otherwise stale chunks
            # of deleted files are served as current between generations.
            if cur is None or cur != p.get("file_sha256"):
                filtered += 1
                continue
            out.append({
                "source": "semantic", "match": "chunk",
                "score": round(h["score"], 4), "path": p["path"],
                "start_line": p["start_line"], "end_line": p["end_line"],
                "kind": p["kind"], "name": p["name"],
                "start_col": p.get("start_col", 0), "end_col": p.get("end_col"),
                "chunk_hash": p["chunk_hash"][:16],
                "file_sha256": p["file_sha256"],
                "snippet": p["text"][:1200],
                "generation": p.get("generation", gen),
            })
        return out, filtered

    @staticmethod
    def _fuse(structural, semantic, limit):
        """Deterministic reciprocal-rank fusion; structural wins ties."""
        scored: dict[tuple, list] = {}
        for rank, r in enumerate(structural):
            key = (r["path"], r["start_line"])
            scored.setdefault(key, [0.0, r])
            scored[key][0] += 1.0 / (10 + rank)
        for rank, r in enumerate(semantic):
            key = (r["path"], r["start_line"])
            if key in scored:
                scored[key][0] += 1.0 / (10 + rank)
                scored[key][1] = dict(scored[key][1], also="semantic",
                                      score=r.get("score"))
            else:
                scored[key] = [1.0 / (10 + rank), r]
        ordered = sorted(scored.items(),
                         key=lambda kv: (-kv[1][0], kv[0][0], kv[0][1]))
        return [dict(v[1], fused_score=round(v[0], 6)) for _k, v in ordered][:limit]

    def _search_code(self, pr, skey, args, st, ready, pend, sstatus):
        self._require(args, "query")
        query = args["query"]
        limit = min(int(args.get("limit", 8)), 30)
        mode = (args.get("mode") or "auto").lower()
        if mode not in SEARCH_MODES:
            raise Fail(400, f"unsupported mode {mode!r}; supported: "
                            f"{', '.join(SEARCH_MODES)}")
        routed = self.route_mode(query) if mode == "auto" else mode
        structural_head = sstatus["structural"]
        semantic_head = sstatus["semantic"]
        # REAL foreground/query activity: recorded from an actual arriving
        # query, before any work is done. `semantic_lagging` is the honest
        # current-freshness guard - while it is true the controller must not
        # delay semantic work behind background classes.
        _akey = self._adaptive_key(pr, (ready or {}).get("source_instance"))
        if _akey is not None:
            self.adaptive.note_query(
                _akey,
                semantic_lagging=not bool(
                    sstatus.get("semantic_matches_structural")))
        base = {"mode_requested": mode, "mode_used": routed,
                "structural_head": structural_head,
                "semantic_head": semantic_head,
                "semantic_matches_structural":
                    sstatus["semantic_matches_structural"],
                "branch": (ready or {}).get("branch"),
                "base_commit": (ready or {}).get("base_commit")}

        if routed == "structural":
            if structural_head is None:
                raise Fail(409, "no structural snapshot for this project/worktree yet")
            rows = self._structural_results(pr, skey, query, limit, sstatus)
            # HARD GUARANTEE: this branch never touched the embedder.
            return {**base, "model_calls": 0, "generation":
                    structural_head["generation"], "results": rows,
                    "capabilities": sstatus["capabilities"]}

        if not ready:
            raise Fail(409, "no ready generation for this project/worktree yet")
        gen = ready["generation"]
        current, freshness = self._current_file_hashes(pr, skey, ready,
                                                       structural_head)
        base["freshness_source"] = freshness
        # Semantic vectors belong to the generation that was actually
        # EMBEDDED, which may lag the ready/structural generation while a
        # background embed is in flight. Querying the ready generation in
        # that window would silently return nothing at all; we query the
        # real semantic head instead and rely on per-file hash filtering to
        # drop anything that no longer matches the current source.
        sem_gen = (semantic_head or {}).get("generation") or gen
        if routed == "semantic":
            rows, filtered = self._semantic_results(pr, sem_gen, ready, query,
                                                    limit, current)
            return {**base, "generation": gen,
                    "semantic_generation": sem_gen, "model_calls": 1,
                    "stale_hits_filtered": filtered,
                    "status": "ready" if not pend else
                              f"ready (background: {pend['status']})",
                    "results": rows}
        # hybrid
        if structural_head is None:
            # No AST snapshot for this scope (legacy generation, or no
            # structural head was published, e.g. grammars unavailable in this
            # runtime): say so explicitly rather than reporting a silent
            # structural_count of 0.
            srows, structural_note = [], ("structural unavailable: no "
                                          "structural snapshot for this scope")
        else:
            srows, structural_note = self._structural_results(
                pr, skey, query, limit, sstatus), None
        try:
            sem, filtered = self._semantic_results(pr, sem_gen, ready, query,
                                                   limit, current)
            model_calls, sem_error = 1, None
        except (Fail, Busy) as e:
            # Hybrid degrades to structural rather than failing the query,
            # and says so explicitly.
            sem, filtered, model_calls, sem_error = [], 0, 1, str(e)
        return {**base, "generation": gen, "model_calls": model_calls,
                "semantic_generation": sem_gen,
                "stale_hits_filtered": filtered,
                "semantic_error": sem_error,
                "structural_error": structural_note,
                "capabilities": sstatus["capabilities"],
                "structural_count": len(srows), "semantic_count": len(sem),
                "results": self._fuse(srows, sem, limit)}


_PW = {"project_id": {"type": "string"}, "worktree_id": {"type": "string"}}
TOOLS = [
    {"name": "list_projects",
     "description": "List approved project/worktree indexes and their ready generation.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "index_status",
     "description": "Index health: ready generation, branch/base commit, point count, counters.",
     "inputSchema": {"type": "object", "properties": dict(_PW),
                     "required": ["project_id", "worktree_id"]}},
    {"name": "search_code",
     "description": "Code search over the mirrored working tree. mode=structural uses the "
                    "AST index ONLY and performs zero embedding/model calls (exact symbol "
                    "and path precision, no natural-language understanding). mode=semantic "
                    "uses embeddings (Thai or English natural language; requires the "
                    "embedding backend). mode=hybrid fuses both deterministically and "
                    "degrades to structural if the model is unavailable. mode=auto (default) "
                    "routes identifier/path-like queries to structural and natural-language "
                    "queries to semantic. Structural results may be FRESHER than semantic "
                    "ones: both freshness heads are reported on every response, and semantic "
                    "hits whose file hash no longer matches the current snapshot are dropped.",
     "inputSchema": {"type": "object", "properties": {
         **_PW, "query": {"type": "string"},
         "mode": {"type": "string", "enum": list(SEARCH_MODES), "default": "auto"},
         "limit": {"type": "integer", "default": 8}},
         "required": ["project_id", "worktree_id", "query"]}},
    {"name": "search_symbols",
     "description": "Exact AST symbol lookup (functions, classes, methods, interfaces, "
                    "types, arrow functions) in the current structural snapshot. Zero model "
                    "calls. Python via the stdlib ast parser; TypeScript/TSX/JavaScript via "
                    "tree-sitter; C#, Swift and Rust via tree-sitter grammars (syntax only, "
                    "no type/macro/preprocessor evaluation) ONLY when the runtime has them: "
                    "otherwise structural capabilities report the language `unavailable` "
                    "and no symbols are produced for it. Results carry scope, line/column "
                    "and the source file hash of the generation they came from.",
     "inputSchema": {"type": "object", "properties": {
         **_PW, "name": {"type": "string"},
         "kind": {"type": "string",
                  "description": "function|class|method|interface|type|enum"},
         "fuzzy": {"type": "boolean", "default": False,
                   "description": "Also match substrings; exact matches still rank first."},
         "limit": {"type": "integer", "default": 50}},
         "required": ["project_id", "worktree_id", "name"]}},
    {"name": "dependencies",
     "description": "Import edges out of a file in the current structural snapshot, up to "
                    "depth 3. Zero model calls. Absolute imports are labelled `exact`; "
                    "relative imports are `candidate` because the package root is not "
                    "resolved by the parser. Never guesses a target it cannot prove.",
     "inputSchema": {"type": "object", "properties": {
         **_PW, "path": {"type": "string"},
         "depth": {"type": "integer", "default": 1, "maximum": 3},
         "limit": {"type": "integer", "default": 50}},
         "required": ["project_id", "worktree_id", "path"]}},
    {"name": "references",
     "description": "Reference/call edges pointing at a target symbol in the current "
                    "structural snapshot. Zero model calls. Each edge reports an honest "
                    "resolution: `exact` (statically provable binding), `candidate` "
                    "(plausible but unproven: member access, dotted attribute on an "
                    "imported module, relative import) or `unresolved` (dynamic or "
                    "shadowed). This is NOT a whole-program type-aware call graph.",
     "inputSchema": {"type": "object", "properties": {
         **_PW, "target": {"type": "string"},
         "edge_kind": {"type": "string", "description": "call|import"},
         "resolution": {"type": "string", "description": "exact|candidate|unresolved"},
         "limit": {"type": "integer", "default": 50}},
         "required": ["project_id", "worktree_id", "target"]}},
    {"name": "read_source",
     "description": "Read a line range from the current mirrored (read-only) indexed file. "
                    "Pass generation and/or file_sha256 returned by a search result to fail "
                    "explicitly rather than reading a newer source after an update.",
     "inputSchema": {"type": "object", "properties": {
         **_PW, "path": {"type": "string"},
         "start_line": {"type": "integer"}, "end_line": {"type": "integer"},
         "generation": {"type": "string"}, "file_sha256": {"type": "string"}},
         "required": ["project_id", "worktree_id", "path"]}},
    {"name": "lsp_status",
     "description": "Which LSP language backends (SourceKit-LSP for Swift, "
                    "typescript-language-server, pyright, and staging "
                    "csharp-ls for C# / rust-analyzer for Rust) are "
                    "installed, with bounds, per-scope build_context "
                    "(source-only or operator-context) and known "
                    "limitations. `installed` is a file-presence check "
                    "(plus pinned sha256 match for C#/Rust) only; it is NOT "
                    "proof the backend is ready or working, and no backend "
                    "is started by this call. Read-only.",
     "inputSchema": {"type": "object", "properties": dict(_PW),
                     "required": ["project_id", "worktree_id"]}},
    {"name": "lsp_definition",
     "description": "Go-to-definition for a position in a file of the current "
                    "accepted (immutable, read-only) mirror generation, via "
                    "the on-demand language server for that file. Positions: "
                    "line is 1-based, col_utf16 is a 0-based UTF-16 code-unit "
                    "offset. Results are filtered to the mirror scope.",
     "inputSchema": {"type": "object", "properties": {
         **_PW, "path": {"type": "string"},
         "line": {"type": "integer"},
         "col_utf16": {"type": "integer"}},
         "required": ["project_id", "worktree_id", "path", "line",
                      "col_utf16"]}},
    {"name": "lsp_references",
     "description": "Find references for the symbol at a position in a file "
                    "of the current accepted mirror generation. Same scoping, "
                    "position and freshness rules as lsp_definition. Swift, "
                    "C# and Rust without an operator build context report "
                    "their limitation explicitly; an empty result never "
                    "proves there are no references.",
     "inputSchema": {"type": "object", "properties": {
         **_PW, "path": {"type": "string"},
         "line": {"type": "integer"},
         "col_utf16": {"type": "integer"}},
         "required": ["project_id", "worktree_id", "path", "line",
                      "col_utf16"]}},
    {"name": "lsp_hover",
     "description": "Type/signature hover for a position in a file of the "
                    "current accepted mirror generation. Same scoping, "
                    "position and freshness rules as lsp_definition.",
     "inputSchema": {"type": "object", "properties": {
         **_PW, "path": {"type": "string"},
         "line": {"type": "integer"},
         "col_utf16": {"type": "integer"}},
         "required": ["project_id", "worktree_id", "path", "line",
                      "col_utf16"]}},
]

APP: App | None = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        LOG.info("%s %s", self.address_string(), fmt % a)

    def _send(self, code: int, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"ok": True, "service": "code-index",
                             "transport": TRANSPORT, "time": time.time()})
        elif self.path.split("?")[0] == "/mcp":
            # Honest: this endpoint is POST-only JSON-RPC, it does not offer
            # an SSE stream. 405 (not 404) so a client sees the real reason.
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n > MAX_REQUEST_BYTES:
                raise Fail(413, "request too large")
            body = json.loads(self.rfile.read(n) or b"{}")
            route = self.path.split("?")[0]
            if route == "/mcp":
                APP.auth(self.headers, need_admin=False)
                resp = APP.mcp(body)
                if resp is None:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self._send(200, resp)
            if route == "/api/v1/search":
                APP.auth(self.headers, need_admin=False)
                proj = body.get("project_id", "santaclaude")
                wt = body.get("worktree_id", "main")
                query = body.get("query", "")
                limit = int(body.get("limit", 10))
                pr = APP.cfg.lookup(proj, wt)
                st = APP.state.read(pr)
                ready = st.get("ready_generation")
                pend = st.get("pending")
                skey = APP._structural_key(pr)
                sstatus = APP.structural.status(skey, pr.worktree_id)
                try:
                    res = APP._search_code(pr, skey, {"query": query, "limit": limit}, time.time(), ready, pend, sstatus)
                    return self._send(200, {"results": res, "query": query, "project_id": proj})
                except Exception as e:
                    return self._send(200, {"results": [], "query": query, "project_id": proj, "status": "empty", "note": str(e)})
            APP.auth(self.headers, need_admin=True)
            fn = {"/sync/begin": APP.sync_begin, "/sync/files": APP.sync_files,
                  "/sync/commit": APP.sync_commit,
                  "/sync/cleanup": APP.sync_cleanup,
                  "/sync/inventory": APP.sync_inventory,
                  "/api/v1/admin/delete_project": APP.delete_project,
                  "/api/v1/admin/purge_stale": APP.purge_stale}.get(route)
            if not fn:
                raise Fail(404, "not found")
            return self._send(200, fn(body))
        except Fail as e:
            LOG.warning("reject %s %s", e.status, e.msg)
            self._send(e.status, {"error": e.msg})
        except Busy as e:
            self._send(503, {"error": str(e), "status": "busy", "retry": True})
        except Exception as e:
            LOG.error("500 %s\n%s", e, traceback.format_exc())
            self._send(500, {"error": f"{type(e).__name__}: {e}"})


class _FixtureQdrant:
    """TEST-ONLY in-memory vector store double (no real Qdrant involved)."""

    def __init__(self):
        self.points = {}
        self.collections = set()

    def version(self):
        return "fixture-1.0.0"

    def ensure_collection(self, name):
        self.collections.add(name)

    def count(self, name, flt=None):
        n = 0
        for p in self.points.values():
            okp = True
            for cond in (flt or {}).get("must", []):
                if p["payload"].get(cond["key"]) != \
                        cond["match"].get("value"):
                    okp = False
            for cond in (flt or {}).get("must_not", []):
                if p["payload"].get(cond["key"]) == \
                        cond["match"].get("value"):
                    okp = False
            n += okp
        return n

    def upsert(self, name, points):
        for p in points:
            self.points[p["id"]] = p

    def vectors_by_hashes(self, name, hashes, batch=128):
        out = {}
        for p in self.points.values():
            h = p["payload"].get("chunk_hash")
            if h in hashes and h not in out:
                out[h] = p["vector"]
        return out

    def delete_by_filter(self, name, flt):
        for pid in [p["id"] for p in self.points.values() if all(
                p["payload"].get(c["key"]) == c["match"].get("value")
                for c in flt.get("must", []))]:
            self.points.pop(pid, None)

    def search(self, name, vector, limit, flt=None):
        return [{"score": 1.0, "payload": p["payload"]}
                for p in list(self.points.values())[:limit]]


def _test_overrides(cfg: Config) -> Config:
    """TEST-ONLY fixture wiring, env-gated and inert in production.

    HYBRID_TEST_CONFIG replaces the whole config with an inline JSON object
    (used only by local fixture tests; never set on a production host).
    """
    raw = os.environ.get("HYBRID_TEST_CONFIG")
    if not raw:
        return cfg
    data = json.loads(raw)
    cfg = Config(qdrant_url=data.get("qdrant_url", "http://127.0.0.1:1"),
                 qdrant_api_key=data.get("qdrant_api_key", "k"),
                 ollama_url=data.get("ollama_url", "http://127.0.0.1:1"),
                 query_token=data["query_token"],
                 admin_token=data["admin_token"])
    ad = data.get("adaptive")
    cfg.adaptive = dict(ad) if isinstance(ad, dict) else {}
    for p in data["projects"]:
        pr = Project(p["project_id"], p["worktree_id"], p["collection"],
                     Path(p["mirror_dir"]))
        cfg.projects[pr.key] = pr
    return cfg


class _FixtureEmbedder:
    """TEST-ONLY deterministic embedder gated on a file's existence.

    Explicitly NOT a model: vectors are a pure function of the text. When
    the gate file exists every ingest embed blocks (and touches the wait
    file once), which is how crash-recovery tests hold an async job open
    across a SIGKILL. Query embeddings are never gated.
    """

    def __init__(self):
        self.gate = Path(os.environ["HYBRID_TEST_EMBED_GATE"])
        self.wait = Path(os.environ["HYBRID_TEST_EMBED_WAIT"])
        self._touched = False

    def verify(self):
        return {"model": "fixture-stub", "dimensions": EMBED_DIM}

    def embed(self, texts, instruct="", **kw):
        import threading as _t
        if not instruct and self.gate.exists():
            if not self._touched:
                try:
                    self.wait.parent.mkdir(parents=True, exist_ok=True)
                    self.wait.write_text("waiting\n")
                    self._touched = True
                except OSError:
                    pass
            for _ in range(600):        # bounded: 60s max block
                if not self.gate.exists():
                    break
                time.sleep(0.1)
            else:
                raise Fail(503, "fixture embedder still gated")
        return [[float(len(t) % 7)] + [1.0] * (EMBED_DIM - 1) for t in texts]


RUNTIME_DEPS = ("requests", "tree_sitter")


def preflight_runtime(strict: bool = True) -> dict:
    """Fail service startup on a missing runtime dependency.

    Rationale (regression): with `requests` absent, ingest still published a
    STRUCTURAL generation and only the background embed job failed, leaving
    the ready pointer aimed at a generation with zero vectors while /health
    kept returning ok. Health 200 is not semantic readiness — so the process
    must refuse to start rather than serve a silently vector-less index.
    """
    import importlib
    report = {}
    for mod in RUNTIME_DEPS:
        try:
            m = importlib.import_module(mod)
            report[mod] = getattr(m, "__version__", "present")
        except Exception as e:
            report[mod] = f"MISSING: {type(e).__name__}: {e}"
    missing = [k for k, v in report.items() if str(v).startswith("MISSING")]
    if missing and strict:
        raise SystemExit(
            "FATAL: runtime dependencies missing from the interpreter running "
            f"this service: {', '.join(missing)}; detail={report}")
    return report


def main():
    root = Path(os.environ.get("CODEINDEX_ROOT", r"C:\Users\admin\services\code-index"))
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(root / "logs" / "server.log", encoding="utf-8"),
                  logging.StreamHandler(sys.stdout)])
    cfg = _test_overrides(Config.load(root / "etc" / "server.json"))
    global APP
    if os.environ.get("HYBRID_TEST_EMBED_GATE"):
        # TEST-ONLY: deterministic in-process fixtures (no model, no real
        # Qdrant), injected at construction so startup recovery also uses
        # them.
        APP = App(cfg, root, test_emb=_FixtureEmbedder(),
                  test_qd=_FixtureQdrant())
    else:
        # Production path only: fixtures do not need the HTTP/parser stack.
        LOG.info("runtime preflight: %s", preflight_runtime(strict=True))
        APP = App(cfg, root)
    host = os.environ.get("CODEINDEX_HOST", "0.0.0.0")
    port = int(os.environ.get("CODEINDEX_PORT", "9631"))
    LOG.info("code-index server listening on %s:%s projects=%s",
             host, port, list(cfg.projects))
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
