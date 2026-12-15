"""Production candidate: durable auto-sync of canonical skills -> fallback MD catalog
+ LightRAG metadata corpus, with change detection, quarantine and atomic publication.

Scope guarantees (requirement 1 of production-task.md):
  * Scans EXACTLY the roots handed in by the operator config (for the default profile
    that is the single canonical skills root). No other profiles, no memories, no
    credentials are ever touched: the walker only descends ``<root>/<skill-id>/SKILL.md``.
  * Canonical SKILL.md files are ONLY EVER READ. This module never writes, moves or
    deletes a canonical source.
  * Output is (a) a fresh manifest JSON (id/path/sha256/description) and (b) an
    ATOMIC generated fallback MD catalog (tmp file + os.replace on the same
    filesystem) with one ``- name: description`` row per skill — the same
    name+description formatting as the host catalog. Catalog generation depends only
    on the local filesystem, never on embeddings or any backend (freshness is
    independent of embedding availability).

Change detection (add / update / delete / rename):
  * diff is by (skill_id -> sha256). A rename appears as delete+add; it is reported
    as ``renamed`` when the removed id's content hash reappears under a new id in the
    same pass (best-effort hint, not a claim).
  * Malformed SKILL.md (unparseable frontmatter / missing description) and
    secret-looking content are QUARANTINED: listed in the manifest under
    ``quarantine`` and excluded from the generated catalog and corpus, but the
    canonical file is left untouched on disk.

Durable queue (requirement 2):
  * A SQLite database (``state_path``) records pending sync jobs and the last
    successfully published generation. Jobs are idempotent by (kind, skill_id,
    content_hash). ``enqueue_scan`` appends; ``run_once`` drains with coalescing
    (a newer job for the same skill supersedes an older one), publishes
    atomically, and only then marks jobs done — a crash between enqueue and publish
    loses nothing because ``run_once`` always re-derives the full catalog from the
    live tree (initial reconciliation catches editor/Git drift for free: the source
    of truth is the filesystem, not the event stream).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Mapping, Optional, Sequence, Tuple

_SCHEMA = """
CREATE TABLE IF NOT EXISTS queue (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  skill_id TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  enqueued_at REAL NOT NULL,
  done_at REAL
);
CREATE TABLE IF NOT EXISTS state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_queue_pending
  ON queue(kind, skill_id, content_hash) WHERE done_at IS NULL;
"""

#: Done rows are audit trail only; keep a window, then prune (audit SF-4).
DEFAULT_DONE_RETENTION_SECONDS = 30 * 86400

_SECRET_LIKE = re.compile(
    r"(sk-[A-Za-z0-9]{20,}|api[_-]?key\s*[:=]\s*['\"]?[A-Za-z0-9_/+-]{12,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,})",
)
# placeholders operators write in docs/examples are not secrets
_SECRET_PLACEHOLDERS = ("***", "<port>", "<key>", "your-api-key", "REDACTED", "xxx", "...")


def _is_secret_like(body: str) -> bool:
    m = _SECRET_LIKE.search(body)
    if not m:
        return False
    hit = m.group(0)
    return not any(ph in hit for ph in _SECRET_PLACEHOLDERS)


LOG = logging.getLogger("skill_resolver.production_sync")

#: durable corpus-retry state key (SQLite ``state`` table, survives restarts)
_PENDING_KEY = "pending_corpus"
_PUBLISHED_GEN_KEY = "published_corpus_generation"

#: bounded exponential backoff defaults (seconds)
_BACKOFF_BASE = 2.0
_BACKOFF_MAX = 300.0


def generation_key(entries: Sequence[dict], embedding_model: Optional[str] = None,
                   embedding_digest: Optional[str] = None) -> str:
    """Stable desired-generation id: hash over sorted (id, sha256) pairs + identity.

    Deliberately duplicated from ``shortlist_service.corpus_key`` so this module
    never imports a backend; the two must agree (including the optional embedding
    identity, audit MF-2) and a regression test asserts it.
    """
    h = hashlib.sha256()
    if embedding_model is not None or embedding_digest is not None:
        h.update(b"embedding\0")
        h.update((embedding_model or "").encode()); h.update(b"\0")
        h.update((embedding_digest or "").encode()); h.update(b"\0")
    for e in sorted(entries, key=lambda x: x["id"]):
        h.update(e["id"].encode()); h.update(b"\0")
        h.update(e["sha256"].encode()); h.update(b"\0")
    return h.hexdigest()


class SyncError(RuntimeError):
    """Fatal sync error (bad config, unreadable state)."""


@dataclass(frozen=True)
class ScanResult:
    entries: Tuple[dict, ...]          # id, path, sha256, description
    quarantined: Tuple[dict, ...]      # id, path, reason
    renamed: Tuple[Tuple[str, str], ...]  # (old_id, new_id) best-effort hints

    @property
    def index(self) -> dict:
        return {e["id"]: e for e in self.entries}


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=path.name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)  # atomic on the same filesystem
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _parse_frontmatter_description(body: str) -> Optional[str]:
    """Minimal YAML frontmatter description extraction (single-line values only)."""
    if not body.startswith("---"):
        return None
    end = body.find("\n---", 3)
    if end < 0:
        return None
    for line in body[4:end].splitlines():
        m = re.match(r'^description:\s*(.+)$', line.strip())
        if m:
            val = m.group(1).strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            return val
    return None


#: same pruning the host applies (agent/skill_utils.py): hidden/support dirs are
#: never canonical skill sources. Mirrors the EXCLUDED_SKILL_DIRS contract without
#: importing host code (staging must not depend on the live install at runtime).
_EXCLUDED_DIRS = {"__pycache__", ".git", "node_modules", "templates", "references",
                  "scripts", "assets", ".DS_Store"}


def scan_canonical_roots(roots: Sequence) -> ScanResult:
    """Read-only scan of explicit canonical roots. Never writes anywhere.

    Matches the real default-profile layout ``<root>/<category>/<skill>/SKILL.md``
    AND flat ``<root>/<skill>/SKILL.md`` (both exist live). Canonical SKILL.md
    files ONLY; quarantine-side support files never match.
    """
    if not roots:
        raise SyncError("At least one canonical root is required")
    entries, quarantined = [], []
    seen = set()

    def visit(skill: Path, sid: str, root: Path) -> None:
        if sid in seen:
            raise SyncError(f"Duplicate skill id across roots: {sid}")
        seen.add(sid)
        try:
            # Read RAW BYTES and hash them. Reading with read_text() applies Python's
            # universal-newline translation (CRLF -> LF), so a CRLF SKILL.md — every
            # file that ever round-tripped through the Windows member host — was
            # recorded under the hash of its LF-normalised form. The authoritative
            # consumer (the client's skills catalog override, _sha256_file) hashes
            # the real file bytes, per shortlist-provider-contract.md ("sha256 of the
            # skill's SKILL.md bytes"), so those entries could NEVER validate and every
            # shortlist containing one fell back to an empty/full catalog.
            # Decoding for parsing still normalises newlines; only the hash is bytes.
            raw = skill.read_bytes()
            body = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            quarantined.append({"id": sid, "path": str(skill), "reason": f"unreadable:{type(exc).__name__}"})
            return
        if _is_secret_like(body):
            quarantined.append({"id": sid, "path": str(skill), "reason": "secret-like-content"})
            return
        desc = _parse_frontmatter_description(body)
        if not desc:
            quarantined.append({"id": sid, "path": str(skill), "reason": "missing-description"})
            return
        # name-independent content hash: identical body under a different skill id
        # (a rename) keeps the same content_sha256. This one stays newline-normalised
        # on purpose: it is a RENAME HINT, never an authorization/verification hash,
        # and a pure CRLF<->LF change should not read as a content change.
        body_noname = re.sub(r"^name:.*$", "", body.replace("\r\n", "\n"),
                             count=1, flags=re.MULTILINE)
        entries.append({
            "id": sid, "path": str(skill),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "content_sha256": hashlib.sha256(body_noname.encode("utf-8")).hexdigest(),
            "description": desc,
        })

    for raw in roots:
        root = Path(raw).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise SyncError(f"Canonical root is not a directory: {root}")
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in _EXCLUDED_DIRS
                                 and not d.startswith("."))
            if "SKILL.md" not in filenames:
                continue
            skill = Path(dirpath) / "SKILL.md"
            if skill.is_symlink() or not skill.is_file():
                continue
            try:
                resolved = skill.resolve(strict=True)
                resolved.relative_to(root)  # containment: never index outside root
            except (OSError, ValueError):
                continue
            rel = skill.parent.relative_to(root)
            sid = rel.name  # skill id = its own directory name (category is not part of the id)
            visit(skill, sid, root)
    # rename hints derived by the differ against the previous manifest.
    return ScanResult(tuple(entries), tuple(quarantined), ())


def diff_generations(prev: Mapping[str, str], cur: Mapping[str, str],
                     *, prev_content: Optional[Mapping[str, str]] = None,
                     cur_content: Optional[Mapping[str, str]] = None) -> dict:
    """prev/cur: id -> sha256. Returns adds/updates/deletes and rename hints.

    Rename detection uses the NAME-INDEPENDENT content hash (``content_sha256``)
    when supplied: a deleted id whose body content reappears under a new id is a
    rename, not a delete+add.
    """
    adds = sorted(set(cur) - set(prev))
    deletes = sorted(set(prev) - set(cur))
    updates = sorted(k for k in set(cur) & set(prev) if cur[k] != prev[k])
    renamed = []
    if prev_content and cur_content:
        del_by_hash = {prev_content[d]: d for d in deletes if d in prev_content}
        for a in adds:
            if a in cur_content and cur_content[a] in del_by_hash:
                renamed.append((del_by_hash[cur_content[a]], a))
    else:
        del_by_hash = {prev[d]: d for d in deletes}
        for a in adds:
            if cur[a] in del_by_hash:
                renamed.append((del_by_hash[cur[a]], a))
    for old, new in renamed:  # a rename is not also counted as delete+add drift
        if old in deletes:
            deletes.remove(old)
        if new in adds:
            adds.remove(new)
    return {"adds": adds, "updates": updates, "deletes": deletes,
            "renamed": [list(p) for p in renamed]}


def render_catalog_markdown(scan: ScanResult, *, generated_by: str,
                            prev_manifest: Optional[dict] = None) -> str:
    """One ``- name: description`` row per skill, sorted; atomic-written by caller."""
    lines = [
        "<!-- GENERATED FALLBACK SKILL CATALOG — do not edit by hand. -->",
        f"<!-- generated_by: {generated_by} -->",
        f"<!-- generated_at: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} -->",
        f"<!-- skill_count: {len(scan.entries)} -->",
        "",
    ]
    for e in sorted(scan.entries, key=lambda x: x["id"]):
        desc = " ".join(e["description"].split())  # collapse whitespace/newlines
        lines.append(f"- {e['id']}: {desc}")
    lines.append("")
    return "\n".join(lines)


class ProductionSyncService:
    """Durable, idempotent scanner + catalog/corpus publisher for ONE profile."""

    def __init__(self, *, canonical_roots: Sequence, catalog_md_path, manifest_path,
                 state_path, generated_by: str = "skill-resolver-sync/1.0",
                 backoff_base: float = _BACKOFF_BASE,
                 backoff_cap: float = _BACKOFF_MAX,
                 corpus_identity: Optional[Mapping[str, str]] = None,
                 done_retention_seconds: float = DEFAULT_DONE_RETENTION_SECONDS):
        self.roots = [Path(r).expanduser() for r in canonical_roots]
        self.catalog_md = Path(catalog_md_path)
        self.manifest_path = Path(manifest_path)
        self.state_path = Path(state_path)
        self.generated_by = generated_by
        self.backoff_base = float(backoff_base)
        self.backoff_cap = float(backoff_cap)
        # Embedding identity (audit MF-2): the DESIRED corpus generation must change
        # when the embedding model/digest changes, or a tag re-pull never triggers a
        # rebuild. Mirrors shortlist_service.corpus_key; parity is regression-tested.
        unknown = set(corpus_identity or {}) - {"embedding_model", "embedding_digest"}
        if unknown:
            raise ValueError(f"corpus_identity keys must be embedding_model/embedding_digest, got {sorted(unknown)}")
        self.corpus_identity = dict(corpus_identity or {})
        self.done_retention_seconds = float(done_retention_seconds)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(self.state_path))
        self._migrate_queue_schema()
        self._db.executescript(_SCHEMA)
        self._db.commit()

    def _migrate_queue_schema(self) -> None:
        """Drop the legacy table-level UNIQUE(kind, skill_id, content_hash, done_at).

        SQLite treats NULL != NULL, so that constraint NEVER deduplicated two pending
        enqueues of the same event — and once run_once stamped them done with one
        shared timestamp the rows became identical and the UNIQUE constraint raised
        sqlite3.IntegrityError out of the drain (audit SF-4). Rebuild the table with
        a partial unique index on PENDING rows only, deduplicating on the way.
        """
        legacy = [row for row in self._db.execute("PRAGMA index_list(queue)").fetchall()
                  if len(row) > 3 and row[3] == "u"]  # origin 'u' = UNIQUE table constraint
        if not legacy:
            return
        # Explicit transaction (review should-fix 1): python sqlite3 does NOT begin
        # one implicitly for ALTER/CREATE DDL, so `with self._db:` committed the
        # rename immediately — an interruption after RENAME left pending events in
        # queue_legacy while the next open created a fresh empty queue (probe:
        # pending=0 stranded_legacy=1). One transaction makes the migration atomic:
        # an interrupted run rolls back to the legacy table and retries on restart.
        self._db.execute("BEGIN IMMEDIATE")
        try:
            self._db.execute("ALTER TABLE queue RENAME TO queue_legacy")
            self._db.execute(
                """CREATE TABLE IF NOT EXISTS queue (
                     id INTEGER PRIMARY KEY AUTOINCREMENT,
                     kind TEXT NOT NULL,
                     skill_id TEXT NOT NULL,
                     content_hash TEXT NOT NULL,
                     enqueued_at REAL NOT NULL,
                     done_at REAL
                   )""")
            # The partial index must exist BEFORE the copy: INSERT OR IGNORE
            # deduplicates against it, keeping the FIRST pending copy (ORDER BY id).
            self._db.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_queue_pending "
                             "ON queue(kind, skill_id, content_hash) WHERE done_at IS NULL")
            self._db.execute(
                "INSERT OR IGNORE INTO queue(kind, skill_id, content_hash, enqueued_at, done_at) "
                "SELECT kind, skill_id, content_hash, enqueued_at, done_at FROM queue_legacy ORDER BY id")
            self._db.execute("DROP TABLE queue_legacy")
            self._db.execute("COMMIT")
        except Exception:
            try:
                self._db.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    # -- queue ------------------------------------------------------------
    def enqueue(self, kind: str, skill_id: str, content_hash: str) -> None:
        """Record a change event (e.g. from a skill_manage success hook). Idempotent."""
        with self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO queue(kind, skill_id, content_hash, enqueued_at)"
                " VALUES(?,?,?,?)", (kind, skill_id, content_hash, time.time()))

    def pending_count(self) -> int:
        row = self._db.execute(
            "SELECT COUNT(*) FROM queue WHERE done_at IS NULL").fetchone()
        return int(row[0])

    def last_published(self) -> Optional[dict]:
        return self._get_state("last_published")

    # -- durable corpus retry state ---------------------------------------
    def _get_state(self, key: str) -> Optional[dict]:
        row = self._db.execute(
            "SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def _put_state(self, key: str, value: Optional[dict]) -> None:
        with self._db:
            if value is None:
                self._db.execute("DELETE FROM state WHERE key=?", (key,))
            else:
                self._db.execute(
                    "INSERT OR REPLACE INTO state(key, value) VALUES(?,?)",
                    (key, json.dumps(value, sort_keys=True)))

    def pending_corpus(self) -> Optional[dict]:
        """Durable pending corpus generation, or None when the backend is current.

        Survives process restarts: a corpus build that failed stays pending in
        SQLite and is retried on the next pass even if NO new filesystem event
        ever arrives.
        """
        return self._get_state(_PENDING_KEY)

    def published_corpus_generation(self) -> Optional[str]:
        st = self._get_state(_PUBLISHED_GEN_KEY)
        return st.get("generation") if st else None

    @staticmethod
    def _backoff(attempts: int, *, base: float = _BACKOFF_BASE,
                 cap: float = _BACKOFF_MAX) -> float:
        """Bounded exponential backoff; deterministic (no jitter) for testability."""
        return min(cap, base * (2 ** max(0, attempts - 1)))

    # -- publication -------------------------------------------------------
    def run_once(self, *, debounce_seconds: float = 0.0,
                 corpus_publisher=None,
                 force_corpus_attempt: bool = False,
                 corpus_identity: Optional[Mapping[str, str]] = None) -> dict:
        """Full reconciliation pass (queue events are advisory only).

        Always re-derives the catalog from the live canonical tree, so restart
        recovery, editor/Git drift and missed events all converge to the same
        result. Coalescing: whatever happened since the last pass collapses into
        ONE atomic publication. ``corpus_publisher`` (optional) is called with the
        fresh manifest; if it raises, the MD catalog is still published (freshness
        independent of embeddings) and the error is returned, never raised into
        the caller — a failed backend sync must not leave a stale MD catalog.

        Durable corpus retry:
          * The DESIRED corpus generation is ``generation_key(scan.entries)``.
          * If it differs from the last successfully published generation, a
            pending row is written to SQLite (``pending_corpus``). It survives
            restarts, so the retry happens on the next pass even with NO new
            filesystem event.
          * Coalescing: a newer desired generation REPLACES an older pending one
            and resets the attempt counter; the superseded id is recorded.
          * Bounded exponential backoff (``backoff_base``/``backoff_cap``) gates
            attempts; ``force_corpus_attempt=True`` ignores the wait (tests/ops).
          * Atomicity: after a successful build the tree is re-scanned. If the
            sources moved during the build, the result is DISCARDED, the newer
            generation becomes pending, and the obsolete build is never marked
            current — the manifest keeps the last VALID corpus, never a stale or
            partial one.
        """
        time.sleep(max(0.0, debounce_seconds))
        scan = scan_canonical_roots(self.roots)
        prev = self.last_published()
        prev_hashes = {e["id"]: e["sha256"] for e in prev["entries"]} if prev else {}
        cur_hashes = {e["id"]: e["sha256"] for e in scan.entries}
        prev_content = {e["id"]: e["content_sha256"] for e in prev["entries"]} \
            if prev and all("content_sha256" in e for e in prev["entries"]) else None
        cur_content = {e["id"]: e["content_sha256"] for e in scan.entries} \
            if all("content_sha256" in e for e in scan.entries) else None
        drift = diff_generations(prev_hashes, cur_hashes,
                                 prev_content=prev_content, cur_content=cur_content)

        manifest = {
            "schema_version": 1,
            "generated_by": self.generated_by,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "canonical_roots": [str(r) for r in self.roots],
            "entries": [dict(e) for e in scan.entries],
            "quarantine": [dict(q) for q in scan.quarantined],
            "drift_since_last_publish": drift,
            "corpus": None,
        }

        corpus_error = None
        corpus_status = "disabled" if corpus_publisher is None else "current"
        pending = self.pending_corpus()
        prev_corpus = (prev or {}).get("corpus")
        identity = dict(self.corpus_identity)
        if corpus_identity:
            bad = set(corpus_identity) - {"embedding_model", "embedding_digest"}
            if bad:
                raise ValueError(f"corpus_identity keys must be embedding_model/embedding_digest, got {sorted(bad)}")
            identity.update(corpus_identity)
        desired = generation_key(scan.entries, **identity)
        now = time.time()
        retry_in = None

        if corpus_publisher is not None:
            published_gen = self.published_corpus_generation()
            # Coalesce: a newer desired generation supersedes any older pending
            # one (attempts reset; we never keep retrying a superseded build).
            if published_gen != desired:
                if pending is None or pending.get("generation") != desired:
                    pending = {"generation": desired, "attempts": 0,
                               "first_seen_at": now, "next_attempt_at": 0.0,
                               "last_error": None,
                               "superseded": None if pending is None
                               else pending.get("generation")}
                    LOG.info("corpus generation pending: %s", desired[:12])
            elif pending is not None and pending.get("generation") == desired:
                # published already matches; stale pending row is resolved
                pending = None

            if pending is not None:
                if force_corpus_attempt or now >= float(pending.get("next_attempt_at", 0.0)):
                    try:
                        result = corpus_publisher(scan, prev)
                    except Exception as exc:  # bounded; backend outage must not block MD
                        corpus_error = f"{type(exc).__name__}"
                        pending["attempts"] = int(pending.get("attempts", 0)) + 1
                        delay = self._backoff(pending["attempts"],
                                              base=self.backoff_base,
                                              cap=self.backoff_cap)
                        pending["next_attempt_at"] = now + delay
                        pending["last_error"] = corpus_error
                        pending["last_attempt_at"] = now
                        retry_in = delay
                        corpus_status = "pending_retry"
                        LOG.warning(
                            "corpus build failed (generation=%s attempt=%d error=%s);"
                            " retry in %.1fs; MD catalog published independently",
                            desired[:12], pending["attempts"], corpus_error, delay)
                    else:
                        # ATOMICITY: the sources may have changed WHILE the build
                        # ran. Re-derive the generation from the live tree; an
                        # obsolete build is never marked current.
                        try:
                            post = scan_canonical_roots(self.roots)
                            post_gen = generation_key(post.entries, **identity)
                        except SyncError:
                            post_gen = desired
                        if post_gen != desired:
                            corpus_status = "obsolete_build_discarded"
                            corpus_error = "source-changed-during-build"
                            pending = {"generation": post_gen, "attempts": 0,
                                       "first_seen_at": now,
                                       "next_attempt_at": 0.0,
                                       "last_error": corpus_error,
                                       "superseded": desired}
                            LOG.warning(
                                "source changed during corpus build (%s -> %s);"
                                " build discarded, not published",
                                desired[:12], post_gen[:12])
                        else:
                            prev_corpus = result
                            pending = None
                            corpus_status = "published"
                            self._put_state(_PUBLISHED_GEN_KEY,
                                            {"generation": desired,
                                             "published_at": now})
                            LOG.info("corpus generation published: %s", desired[:12])
                else:
                    corpus_status = "backoff_wait"
                    retry_in = float(pending["next_attempt_at"]) - now

            # Whatever happened, only a VALID (never partial, never obsolete)
            # corpus generation is advertised in the manifest.
            manifest["corpus"] = prev_corpus
            self._put_state(_PENDING_KEY, pending)
        else:
            manifest["corpus"] = prev_corpus

        _atomic_write(self.catalog_md, render_catalog_markdown(scan, generated_by=self.generated_by))
        _atomic_write(self.manifest_path, json.dumps(manifest, indent=1, sort_keys=True))
        now_done = time.time()
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO state(key, value) VALUES('last_published', ?)",
                (json.dumps({"entries": manifest["entries"],
                             "corpus": manifest["corpus"]}, sort_keys=True),))
            self._db.execute("UPDATE queue SET done_at=? WHERE done_at IS NULL",
                             (now_done,))
            # Audit SF-4: done rows are audit trail, not a log — prune past retention
            # so the queue cannot grow unboundedly across passes.
            self._db.execute("DELETE FROM queue WHERE done_at IS NOT NULL AND done_at < ?",
                             (now_done - self.done_retention_seconds,))
        return {"drift": drift, "quarantined": len(scan.quarantined),
                "skills": len(scan.entries), "corpus": manifest["corpus"],
                "corpus_error": corpus_error,
                "corpus_status": corpus_status,
                "corpus_generation": desired,
                "pending_corpus": None if pending is None else pending.get("generation"),
                "corpus_attempts": 0 if pending is None else int(pending.get("attempts", 0)),
                "retry_in_seconds": retry_in}

    def serve(self, *, interval_seconds: float, max_passes: Optional[int] = None,
              corpus_publisher=None, hook_hint_path=None) -> None:
        """Bounded periodic reconciliation loop (watcher alternative).

        Each pass calls ``run_once``; a pass only writes when drift exists or the
        queue is non-empty (run_once is naturally idempotent). Writes a
        skill_manage hook hint file on success (see deploy notes).
        """
        passes = 0
        while max_passes is None or passes < max_passes:
            result = self.run_once(corpus_publisher=corpus_publisher)
            if result["drift"]["adds"] or result["drift"]["updates"] \
                    or result["drift"]["deletes"] or self.pending_count():
                if hook_hint_path:
                    _atomic_write(Path(hook_hint_path), json.dumps({
                        "hint": "skill_manage succeeded; reconciliation pass done",
                        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))
            passes += 1
            if max_passes is None or passes < max_passes:
                # A pending corpus generation keeps the loop alive on its own:
                # no new filesystem event is required for the retry to happen.
                sleep_for = max(0.0, interval_seconds)
                if result.get("retry_in_seconds") is not None:
                    sleep_for = min(sleep_for, max(0.0, result["retry_in_seconds"])) \
                        if sleep_for else sleep_for
                time.sleep(sleep_for)
