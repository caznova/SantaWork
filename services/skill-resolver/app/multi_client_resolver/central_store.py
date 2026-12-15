"""Central Skill Store implementation.

Full-content, per-client skill snapshots and explicit authorized sharing.
Implemented using SQLite with:
- Transactional compare-and-swap (CAS) generation/version per client
- Uploaded full SKILL.md + relative companion files
- Content-byte hashes
- Deletions via complete inventory snapshot
- Preserved historical revisions per client
- Exact client ownership isolation
- Explicit share grants
- Strict validation: id/path validation, bounded uploads, no absolute/.. paths
- Secret screening using _secret_hit
- Symlink rejection for root and ancestors in scanner helper
- Strict companion allowlist and safe binary asset extension checks
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .compatibility import is_unsafe_windows_name, is_unsafe_windows_relative_path
from .shared_ingest import _secret_hit

logger = logging.getLogger(__name__)

# Limits and constraints
MAX_SKILL_ID_LEN = 64
MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MB per file
MAX_TOTAL_SKILL_BYTES = 50 * 1024 * 1024  # 50 MB per skill snapshot
MAX_INVENTORY_FILES = 5000  # Max total files in one snapshot commit
MAX_INVENTORY_BYTES = 100 * 1024 * 1024  # 100 MB aggregate inventory
ID_REGEX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# Any relative path in the skill folder may be a companion (a skill's helper scripts often sit beside
# SKILL.md). What stays out: hidden/credential files, binaries outside assets/, and SKILL.md itself.

# Sensitive names rejected in companion paths and filesystem scanning
SENSITIVE_FILE_NAMES = frozenset({
    ".env", ".env.local", "secrets", "credentials.json", "token", "tokens.json",
    "state.db", "sessions", "memory", "memory.json", "id_rsa", "id_ed25519",
})

# Safe binary extensions allowed in assets/ (non-text)
SAFE_BINARY_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
    ".bmp", ".tiff", ".pdf", ".mp3", ".wav", ".ogg", ".bin",
})

# Harmless build/OS/editor artefacts. These are silently NOT published and are
# reported as diagnostics; they never quarantine a skill and never leave the
# host. They are distinct from SENSITIVE_FILE_NAMES, which stay fatal.
IGNORED_DIR_NAMES = frozenset({
    "__pycache__", ".git", ".hg", ".svn", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".ipynb_checkpoints", "node_modules", ".venv", "venv",
    ".idea", ".vscode", ".tox", ".eggs",
})
IGNORED_FILE_NAMES = frozenset({
    ".DS_Store", "Thumbs.db", "desktop.ini", ".gitignore", ".gitattributes",
    ".gitkeep", ".keep",
})
IGNORED_SUFFIXES = (".pyc", ".pyo", ".pyd", ".so", ".o", ".class", ".swp", "~", ".orig", ".rej")


def is_skill_md_path(rel: str) -> bool:
    """True for SKILL.md at any depth, in any case: on a case-insensitive filesystem skill.md IS SKILL.md."""
    folded = rel.casefold()
    return folded == "skill.md" or folded.endswith("/skill.md")


def normalize_identifier(val: str) -> str:
    """Normalize string using Unicode NFC and casefolding for collision checks."""
    return unicodedata.normalize("NFC", val).casefold()


class StoreError(Exception):
    """Base error for central store."""


class StoreValidationError(StoreError):
    """Raised when skill, path, or content validation fails."""


class StoreConflictError(StoreError):
    """Raised on CAS generation conflict."""


class StoreAuthError(StoreError):
    """Raised on unauthorized cross-client access or sharing."""


@dataclass(frozen=True)
class CompanionFile:
    rel_path: str
    content: bytes
    sha256: str = field(init=False)

    def __post_init__(self):
        # Validate path
        rel = self.rel_path
        if not rel or rel.startswith("/") or "\\" in rel:
            raise StoreValidationError(f"Invalid companion file path (absolute or backslash): {rel!r}")
        if is_unsafe_windows_relative_path(rel):
            raise StoreValidationError(f"Unsafe relative path: {rel!r}")
        if len(self.content) > MAX_FILE_BYTES:
            raise StoreValidationError(f"Companion file {rel!r} exceeds maximum size limit")

        # Must not be SKILL.md (SKILL.md is top-level only)
        if is_skill_md_path(rel):
            raise StoreValidationError(f"SKILL.md cannot be uploaded as a companion file: {rel!r}")

        # Reject sensitive hidden/env/key files before reading/uploading
        parts = rel.split("/")
        for part in parts:
            if part.startswith(".") or part in SENSITIVE_FILE_NAMES or part.startswith(".env"):
                raise StoreValidationError(f"Sensitive or hidden file rejected: {rel!r}")
            if part.endswith(".pem") or part.endswith(".key"):
                raise StoreValidationError(f"Key/certificate file rejected: {rel!r}")

        # Validate text decodability and binary extension rules
        try:
            text = self.content.decode("utf-8")
            # Secret scan decoded text
            if _secret_hit(text):
                raise StoreValidationError(f"Secret detected in companion file {rel}")
        except UnicodeDecodeError:
            # Binary file: only allowed under assets/ with explicit safe asset extensions
            if not rel.startswith("assets/"):
                raise StoreValidationError(
                    f"Binary file not allowed outside assets/: {rel!r}"
                )
            ext = os.path.splitext(rel)[1].lower()
            if ext not in SAFE_BINARY_EXTENSIONS:
                raise StoreValidationError(
                    f"Unknown or unsafe binary asset extension {ext!r} for {rel!r}"
                )

        # Compute sha256
        object.__setattr__(self, "sha256", hashlib.sha256(self.content).hexdigest())


@dataclass(frozen=True)
class SkillSnapshot:
    skill_id: str
    skill_name: str
    skill_md: str
    companion_files: Sequence[CompanionFile] = field(default_factory=tuple)
    sha256: str = field(init=False)

    def __post_init__(self):
        # Validate skill_id
        if not ID_REGEX.fullmatch(self.skill_id) or is_unsafe_windows_name(self.skill_id):
            raise StoreValidationError(f"Invalid or unsafe skill_id: {self.skill_id!r}")

        md_bytes = self.skill_md.encode("utf-8")
        if len(md_bytes) > MAX_FILE_BYTES:
            raise StoreValidationError(f"SKILL.md exceeds maximum size limit for {self.skill_id}")

        if _secret_hit(self.skill_md):
            raise StoreValidationError(f"Secret detected in SKILL.md for skill {self.skill_id}")

        total_bytes = len(md_bytes) + sum(len(cf.content) for cf in self.companion_files)
        if total_bytes > MAX_TOTAL_SKILL_BYTES:
            raise StoreValidationError(f"Total size exceeds limit for {self.skill_id}")

        # Check for duplicate / casefold / Unicode-normalized companion paths
        seen_norm_paths: Set[str] = set()
        for cf in self.companion_files:
            norm = normalize_identifier(cf.rel_path)
            if norm in seen_norm_paths:
                raise StoreValidationError(
                    f"Duplicate or casefold collision in companion path: {cf.rel_path!r}"
                )
            seen_norm_paths.add(norm)

        # Compute skill_md sha256
        digest = hashlib.sha256(md_bytes).hexdigest()
        object.__setattr__(self, "sha256", digest)



@dataclass(frozen=True)
class CommitResult:
    client_id: str
    previous_generation: int
    new_generation: int
    skills_count: int


class CentralSkillStore:
    """SQLite-backed centralized store for multi-client skill inventories."""

    #: Sentinel client ids whose generation-0 rows are LIVE DATA, not orphans:
    #: client-attested edit times and operator conflict decisions (central_core).
    SENTINEL_CLIENTS = ("_edit_times", "_conflict_resolutions")

    def __init__(self, db_path: Path | str, timeout: float = 30.0, *,
                 retention_generations: int = 3):
        self.db_path = Path(db_path)
        self.timeout = timeout
        self.retention_generations = max(1, int(retention_generations))
        self.prune_status = "not_run"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self.timeout,
            isolation_level=None,  # Autocommit mode; we manage explicit BEGIN IMMEDIATE
        )
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS client_state (
                    client_id TEXT PRIMARY KEY,
                    generation INTEGER NOT NULL DEFAULT 0,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS client_revisions (
                    client_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    committed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (client_id, generation),
                    FOREIGN KEY (client_id) REFERENCES client_state(client_id)
                );

                CREATE TABLE IF NOT EXISTS client_skills (
                    client_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    skill_id TEXT NOT NULL,
                    skill_name TEXT NOT NULL,
                    skill_md TEXT NOT NULL,
                    skill_md_sha256 TEXT NOT NULL,
                    PRIMARY KEY (client_id, generation, skill_id)
                );

                CREATE TABLE IF NOT EXISTS skill_companion_files (
                    client_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    skill_id TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    content BLOB NOT NULL,
                    sha256 TEXT NOT NULL,
                    PRIMARY KEY (client_id, generation, skill_id, rel_path)
                );

                CREATE TABLE IF NOT EXISTS share_grants (
                    owner_client_id TEXT NOT NULL,
                    target_client_id TEXT NOT NULL,
                    skill_id TEXT NOT NULL,
                    granted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (owner_client_id, target_client_id, skill_id)
                );

                CREATE INDEX IF NOT EXISTS idx_client_skills_lookup
                    ON client_skills(client_id, generation);

                -- Folder the skill came from, when it differs from skill_id (frontmatter name):
                -- a puller needs it to repoint ~/.claude/skills/<folder>/... paths in SKILL.md
                CREATE TABLE IF NOT EXISTS skill_source_dirs (
                    client_id TEXT NOT NULL,
                    skill_id TEXT NOT NULL,
                    source_dir TEXT NOT NULL,
                    PRIMARY KEY (client_id, skill_id)
                );

                -- Summary of pruned history: earliest committed_at per (client, skill,
                -- SKILL.md sha), persisted BEFORE history rows are dropped so conflict
                -- resolution (CentralResolverCore._per_skill_edit_times walks history
                -- for origin edit times) keeps its exact semantics after a prune.
                -- run_start_* additionally preserves, per (client, skill, sha), the
                -- generation where the client's CURRENT-hash run began — what holder
                -- and winner selection actually use (review item 7).
                CREATE TABLE IF NOT EXISTS skill_first_seen (
                    client_id TEXT NOT NULL,
                    skill_id TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    first_committed_at TEXT NOT NULL,
                    run_start_generation INTEGER,
                    run_start_committed_at TEXT,
                    PRIMARY KEY (client_id, skill_id, sha256)
                );
                """
            )
            # DBs created by the round-1 snapshot lack the run-start columns.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(skill_first_seen)").fetchall()}
            if "run_start_generation" not in cols:
                conn.execute("ALTER TABLE skill_first_seen ADD COLUMN run_start_generation INTEGER")
            if "run_start_committed_at" not in cols:
                conn.execute("ALTER TABLE skill_first_seen ADD COLUMN run_start_committed_at TEXT")
        finally:
            conn.close()
        # Startup maintenance (audit MF-1/NIT-6): existing DBs carry unbounded
        # full-inventory history and dead generation-0 companion rows; nothing in
        # the code ever pruned them (three var/central_store.db.bak-* copies on the
        # host are the evidence of manual surgery). Prune in-process, transactionally.
        try:
            stats = self.prune_history(keep_generations=self.retention_generations)
            self.prune_status = f"ok: {stats}"
            logger.info("startup prune: %s", stats)
        except Exception as e:
            # Never block startup on maintenance; prune_status flags it for the
            # caller. Broad on purpose: a maintenance failure (locked db, corrupt
            # row, unexpected type) must not keep the serving process down.
            self.prune_status = f"failed: {type(e).__name__}: {e}"
            # A silent maintenance failure hides an unpruned, growing db (review
            # should-fix 6): surface it in the logs too, not only in prune_status.
            logger.error("startup prune FAILED (%s); retention NOT enforced this"
                         " start: %s", self.prune_status, e)

    def get_client_generation(self, client_id: str) -> int:
        conn = self._connect()
        try:
            cur = conn.execute(
                "SELECT generation FROM client_state WHERE client_id = ?",
                (client_id,),
            )
            row = cur.fetchone()
            return row[0] if row else 0
        finally:
            conn.close()

    def commit_client_inventory(
        self,
        client_id: str,
        expected_generation: int,
        snapshots: Sequence[SkillSnapshot],
    ) -> CommitResult:
        """Atomically commit a new full inventory snapshot for a client with CAS generation check."""
        if not ID_REGEX.fullmatch(client_id):
            raise StoreValidationError(f"Invalid client_id: {client_id!r}")

        # Bound aggregate inventory bytes and file counts before SQL insert
        total_files = len(snapshots)  # each snapshot has 1 SKILL.md
        total_bytes = 0
        seen_skill_ids: Set[str] = set()

        for snap in snapshots:
            norm_id = normalize_identifier(snap.skill_id)
            if norm_id in seen_skill_ids:
                raise StoreValidationError(f"Duplicate or casefold collision in skill_id: {snap.skill_id}")
            seen_skill_ids.add(norm_id)

            total_files += len(snap.companion_files)
            total_bytes += len(snap.skill_md.encode("utf-8")) + sum(len(cf.content) for cf in snap.companion_files)

            if total_files > MAX_INVENTORY_FILES:
                raise StoreValidationError(
                    f"Total inventory file count ({total_files}) exceeds limit ({MAX_INVENTORY_FILES})"
                )
            if total_bytes > MAX_INVENTORY_BYTES:
                raise StoreValidationError(
                    f"Total inventory bytes ({total_bytes}) exceeds limit ({MAX_INVENTORY_BYTES})"
                )

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "SELECT generation FROM client_state WHERE client_id = ?",
                (client_id,),
            )
            row = cur.fetchone()
            current_gen = row[0] if row else 0

            if current_gen != expected_generation:
                raise StoreConflictError(
                    f"Generation conflict for client {client_id}: expected {expected_generation}, found {current_gen}"
                )

            new_gen = current_gen + 1
            if row is None:
                conn.execute(
                    "INSERT INTO client_state (client_id, generation, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
                    (client_id, new_gen),
                )
            else:
                conn.execute(
                    "UPDATE client_state SET generation = ?, updated_at = CURRENT_TIMESTAMP WHERE client_id = ?",
                    (new_gen, client_id),
                )

            conn.execute(
                "INSERT INTO client_revisions (client_id, generation) VALUES (?, ?)",
                (client_id, new_gen),
            )

            # Insert new snapshot files (deletions are implicit: only snapshots passed exist in new_gen)
            for snap in snapshots:
                conn.execute(
                    """
                    INSERT INTO client_skills (client_id, generation, skill_id, skill_name, skill_md, skill_md_sha256)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (client_id, new_gen, snap.skill_id, snap.skill_name, snap.skill_md, snap.sha256),
                )
                for cf in snap.companion_files:
                    conn.execute(
                        """
                        INSERT INTO skill_companion_files (client_id, generation, skill_id, rel_path, content, sha256)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (client_id, new_gen, snap.skill_id, cf.rel_path, cf.content, cf.sha256),
                    )

            # Audit MF-1: retention holds per commit, not only per restart — prune
            # the history this commit just superseded, atomically in the SAME
            # transaction (summary rows persist first, so conflict semantics are
            # unchanged).
            self._prune_statements(conn, self.retention_generations)

            conn.execute("COMMIT")
            return CommitResult(
                client_id=client_id,
                previous_generation=current_gen,
                new_generation=new_gen,
                skills_count=len(snapshots),
            )
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def prune_history(self, keep_generations: int = 3, dry_run: bool = False) -> Dict[str, int]:
        """Bound per-client full-inventory history (audit MF-1, NIT-6).

        Every commit_client_inventory stores a COMPLETE snapshot per generation, and
        nothing ever deleted old generations: history grew ~7 MB/generation and a
        forgotten skill's full SKILL.md + companion blobs stayed readable in every
        retained generation. This prunes, per registered client:

          * generations older than the newest ``keep_generations``;
          * within the retained window, skills absent from the client's CURRENT
            generation (a forgotten skill leaves no readable copy behind);
          * generation-0 rows of registered clients (real generations start at 1,
            so those rows are dead from an older code path) and generation-0 rows
            of client ids that are neither registered nor a sentinel.

        Sentinel rows (``_edit_times``, ``_conflict_resolutions`` at generation 0)
        are LIVE DATA and never touched.

        Crash-safe ordering: within ONE transaction it first persists the earliest
        committed_at of every (client, skill, sha) into ``skill_first_seen`` — the
        summary CentralResolverCore consults after rows are gone — then deletes.
        ``dry_run=True`` executes the identical statements and rolls back, reporting
        the same counts without changing a single row.
        """
        if keep_generations < 1:
            raise StoreValidationError("keep_generations must be >= 1")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            stats = self._prune_statements(conn, keep_generations)
            if dry_run:
                conn.execute("ROLLBACK")
            else:
                conn.execute("COMMIT")
            return stats
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def _prune_statements(self, conn: sqlite3.Connection, keep_generations: int) -> Dict[str, int]:
        """The prune, as statements on an OPEN transaction (caller commits/rolls back).

        Runs inside commit_client_inventory's transaction (retention holds per commit,
        not only per restart) and inside prune_history (startup maintenance).
        """
        sentinels = list(self.SENTINEL_CLIENTS)
        stats = {"clients": 0, "skills_rows": 0, "companion_rows": 0,
                 "revision_rows": 0, "orphan_rows": 0}
        # 1. Persist the summary for ALL history (idempotent min() merge), so
        #    every row dropped below leaves its origin edit time behind. Rows with
        #    a NULL committed_at (legacy garbage the schema permits) are excluded:
        #    MIN() over only-NULL groups yields NULL and would violate the NOT NULL
        #    summary column INSIDE this transaction, making every subsequent full
        #    inventory commit fail (review should-fix 6).
        conn.execute(
            """
            INSERT INTO skill_first_seen (client_id, skill_id, sha256, first_committed_at)
            SELECT cs.client_id, cs.skill_id, cs.skill_md_sha256, MIN(cr.committed_at)
            FROM client_skills cs
            JOIN client_revisions cr
              ON cr.client_id = cs.client_id AND cr.generation = cs.generation
            WHERE cr.committed_at IS NOT NULL
            GROUP BY cs.client_id, cs.skill_id, cs.skill_md_sha256
            ON CONFLICT(client_id, skill_id, sha256) DO UPDATE
              SET first_committed_at = MIN(first_committed_at, excluded.first_committed_at)
            """
        )
        # 2. Per-client current-hash RUN STARTS (review item 7), BEFORE the
        #    deletes: origin times alone are not enough — holder/winner selection
        #    uses the generation where the client's CURRENT hash run began, and
        #    once that generation is pruned a fresh walk would restart the run at
        #    the oldest RETAINED generation, silently re-attributing the skill to
        #    another client. Walk the COMPLETE pre-delete history — round-2
        #    review must-fix: on the first prune of a main-written database no
        #    run-start summary exists yet, so skipping the about-to-be-deleted
        #    generations restarted the run at the retention cutoff and flipped
        #    owner/winner attribution on ordinary first deployment. Once those
        #    generations are gone, the seeding rule below carries the persisted
        #    run start forward. Same rule, same order as the core's walk, so
        #    prune + restart is a semantic no-op. Running pre-delete also lets a
        #    seed refresh its time from the live revision row — the summary
        #    never outlives a correction to committed_at.
        for client_id, gen in conn.execute(
                "SELECT client_id, generation FROM client_state").fetchall():
            self._persist_run_starts(conn, client_id, int(gen))
        # 3. Per registered client: drop old generations and forgotten skills.
        for client_id, gen in conn.execute(
                "SELECT client_id, generation FROM client_state").fetchall():
            cutoff = int(gen) - keep_generations
            stats["clients"] += 1
            stats["skills_rows"] += conn.execute(
                """
                DELETE FROM client_skills
                WHERE client_id = ?
                  AND (generation <= ? OR generation = 0
                       OR skill_id NOT IN (SELECT skill_id FROM client_skills
                                           WHERE client_id = ? AND generation = ?))
                """, (client_id, cutoff, client_id, gen)).rowcount
            stats["companion_rows"] += conn.execute(
                """
                DELETE FROM skill_companion_files
                WHERE client_id = ?
                  AND (generation <= ? OR generation = 0
                       OR skill_id NOT IN (SELECT skill_id FROM client_skills
                                           WHERE client_id = ? AND generation = ?))
                """, (client_id, cutoff, client_id, gen)).rowcount
            stats["revision_rows"] += conn.execute(
                "DELETE FROM client_revisions WHERE client_id = ? AND generation <= ?",
                (client_id, cutoff)).rowcount
        # 3. Dead generation-0 rows under client ids that are neither
        #    registered clients nor sentinels.
        del_orphan = (
            "DELETE FROM skill_companion_files WHERE generation = 0 "
            "AND client_id NOT IN (SELECT client_id FROM client_state) "
            "AND client_id NOT IN (%s)" % ",".join("?" * len(sentinels))
        )
        stats["orphan_rows"] += conn.execute(del_orphan, sentinels).rowcount
        return stats

    @staticmethod
    def _persist_run_starts(conn: sqlite3.Connection, client_id: str, gen: int) -> None:
        """Recompute and store run starts for the client's current snapshot.

        Called PRE-delete and walks the COMPLETE history still present —
        including the generations this prune is about to delete — so the first
        prune of a database written by older code (no run-start summaries yet)
        reconstructs each skill's TRUE run start instead of restarting the run
        at the oldest retained generation (round-2 review must-fix). After those
        generations are deleted, the seeding rule below carries the persisted
        run start forward. Seeding rule (identical to
        CentralResolverCore._per_skill_edit_times on a fresh process): a
        persisted run start applies only when its sha equals the snapshot sha
        at the skill's first walked generation — any different-hash transition
        resets the run forward, which keeps return-to-an-old-hash semantics
        exact.
        """
        seeds: Dict[str, Dict[str, Tuple[int, str]]] = {}
        for sid, sha, g0, t0 in conn.execute(
                "SELECT skill_id, sha256, run_start_generation, run_start_committed_at "
                "FROM skill_first_seen WHERE client_id = ? AND run_start_generation "
                "IS NOT NULL", (client_id,)).fetchall():
            try:
                g0i = int(g0)
            except (TypeError, ValueError):
                continue  # corrupt summary row: ignore, the walk restarts it
            seeds.setdefault(str(sid), {})[str(sha)] = (g0i, str(t0 or ""))
        times: Dict[int, str] = {}
        for g, t in conn.execute(
                "SELECT generation, committed_at FROM client_revisions "
                "WHERE client_id = ?", (client_id,)).fetchall():
            if t is not None:
                times[int(g)] = str(t)
        by_gen: Dict[int, Dict[str, str]] = {}
        for g, sid, sha in conn.execute(
                "SELECT generation, skill_id, skill_md_sha256 FROM client_skills "
                "WHERE client_id = ?", (client_id,)).fetchall():
            g, sid, sha = int(g), str(sid), str(sha)
            # generation-0 rows are dead rows, not history (real generations
            # start at 1); the core's fresh walk never reads them either.
            if g == 0:
                continue
            by_gen.setdefault(g, {})[sid] = sha
        track: Dict[str, Tuple[str, int]] = {}
        for g in sorted(by_gen):
            for sid, sha in by_gen[g].items():
                prev = track.get(sid)
                if prev is None:
                    seed = seeds.get(sid, {}).get(sha)
                    track[sid] = (sha, seed[0]) if seed else (sha, g)
                elif prev[0] != sha:
                    track[sid] = (sha, g)
        updates, inserts = [], []
        for sid, sha in by_gen.get(int(gen), {}).items():
            tr = track.get(sid)
            if tr is None or tr[0] != sha:
                continue  # defensive; the walk covers every surviving snapshot
            t0 = times.get(tr[1]) or seeds.get(sid, {}).get(sha, (0, ""))[1] or ""
            updates.append((tr[1], t0, client_id, sid, sha))
            inserts.append((client_id, sid, sha, t0))
        # first_committed_at is already exact from statement 1 for every surviving
        # row; INSERT OR IGNORE only backfills a row statement 1 skipped (a
        # NULL-committed_at generation), so the run start still survives the prune.
        conn.executemany(
            "INSERT OR IGNORE INTO skill_first_seen "
            "(client_id, skill_id, sha256, first_committed_at) VALUES (?, ?, ?, ?)",
            inserts)
        conn.executemany(
            "UPDATE skill_first_seen SET run_start_generation = ?, "
            "run_start_committed_at = ? WHERE client_id = ? AND skill_id = ? "
            "AND sha256 = ?", updates)

    def list_client_skills(self, client_id: str) -> List[Dict[str, str]]:
        """List current skills for a client."""
        gen = self.get_client_generation(client_id)
        if gen == 0:
            return []
        conn = self._connect()
        try:
            cur = conn.execute(
                """
                SELECT skill_id, skill_name, skill_md_sha256
                FROM client_skills
                WHERE client_id = ? AND generation = ?
                ORDER BY skill_id ASC
                """,
                (client_id, gen),
            )
            return [
                {"id": r[0], "name": r[1], "sha256": r[2]}
                for r in cur.fetchall()
            ]
        finally:
            conn.close()

    def get_candidates_for_client(
        self,
        requesting_client_id: str,
        claimed_skill_hashes: Mapping[str, str],
    ) -> List[Dict]:
        """Internal retrieval for ranking: requires client's claimed hashes to match current stored revision."""
        gen = self.get_client_generation(requesting_client_id)
        if gen == 0:
            return []

        results = []
        conn = self._connect()
        try:
            cur = conn.execute(
                """
                SELECT skill_id, skill_name, skill_md, skill_md_sha256
                FROM client_skills
                WHERE client_id = ? AND generation = ?
                """,
                (requesting_client_id, gen),
            )
            rows = cur.fetchall()

            for skill_id, skill_name, skill_md, sha256 in rows:
                if claimed_skill_hashes.get(skill_id) != sha256:
                    continue  # hash mismatch or not claimed by client

                # Fetch companion files
                cf_cur = conn.execute(
                    """
                    SELECT rel_path, content, sha256
                    FROM skill_companion_files
                    WHERE client_id = ? AND generation = ? AND skill_id = ?
                    ORDER BY rel_path ASC
                    """,
                    (requesting_client_id, gen, skill_id),
                )
                cfs = [
                    {"rel_path": r[0], "content": r[1], "sha256": r[2]}
                    for r in cf_cur.fetchall()
                ]

                results.append({
                    "id": skill_id,
                    "name": skill_name,
                    "skill_md": skill_md,
                    "sha256": sha256,
                    "companion_files": cfs,
                })
        finally:
            conn.close()
        return results

    def grant_share(self, owner_client_id: str, target_client_id: str, skill_id: str) -> None:
        """Grant target_client_id access to export skill_id owned by owner_client_id."""
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO share_grants (owner_client_id, target_client_id, skill_id)
                VALUES (?, ?, ?)
                """,
                (owner_client_id, target_client_id, skill_id),
            )
        finally:
            conn.close()

    def revoke_share(self, owner_client_id: str, target_client_id: str, skill_id: str) -> None:
        """Revoke export access."""
        conn = self._connect()
        try:
            conn.execute(
                """
                DELETE FROM share_grants
                WHERE owner_client_id = ? AND target_client_id = ? AND skill_id = ?
                """,
                (owner_client_id, target_client_id, skill_id),
            )
        finally:
            conn.close()

    def share_exists(self, owner_client_id: str, target_client_id: str, skill_id: str) -> bool:
        """Read-only: does a persisted share grant exist for exactly this triple?

        Strictly scoped: the owner is supplied by the caller's authenticated
        identity at the RPC layer; this method never enumerates other owners'
        grants and returns only a boolean.
        """
        if not isinstance(owner_client_id, str) or not ID_REGEX.fullmatch(owner_client_id):
            raise StoreValidationError("Invalid owner_client_id")
        if not isinstance(target_client_id, str) or not ID_REGEX.fullmatch(target_client_id):
            raise StoreValidationError("Invalid target_client_id")
        if not isinstance(skill_id, str) or not ID_REGEX.fullmatch(skill_id):
            raise StoreValidationError("Invalid skill_id")
        conn = self._connect()
        try:
            cur = conn.execute(
                """
                SELECT 1 FROM share_grants
                WHERE owner_client_id = ? AND target_client_id = ? AND skill_id = ?
                """,
                (owner_client_id, target_client_id, skill_id),
            )
            return cur.fetchone() is not None
        finally:
            conn.close()

    def export_skill(
        self,
        requesting_client_id: str,
        owner_client_id: str,
        skill_id: str,
    ) -> Dict:
        """Export full skill content to any registered client (auto-share fleet model)."""
        # Auto-share fleet model (2026-09-30, per operator): every skill is
        # pullable by every registered client — no per-skill grants. Access
        # control stays at token authentication; conflict-resolution logic
        # below is retained only for history/audit.
        gen = self.get_client_generation(owner_client_id)
        if gen == 0:
            raise StoreValidationError(f"Owner client {owner_client_id} has no skills")

        conn = self._connect()
        try:
            cur = conn.execute(
                """
                SELECT skill_id, skill_name, skill_md, skill_md_sha256
                FROM client_skills
                WHERE client_id = ? AND generation = ? AND skill_id = ?
                """,
                (owner_client_id, gen, skill_id),
            )
            row = cur.fetchone()
            if not row:
                raise StoreValidationError(f"Skill {skill_id} not found in client {owner_client_id}")

            cf_cur = conn.execute(
                """
                SELECT rel_path, content, sha256
                FROM skill_companion_files
                WHERE client_id = ? AND generation = ? AND skill_id = ?
                ORDER BY rel_path ASC
                """,
                (owner_client_id, gen, skill_id),
            )
            cfs = [
                {"rel_path": r[0], "content": r[1], "sha256": r[2]}
                for r in cf_cur.fetchall()
            ]

            return {
                "id": row[0],
                "name": row[1],
                "skill_md": row[2],
                "sha256": row[3],
                "companion_files": cfs,
                "source_dir": self._source_dir(conn, owner_client_id, skill_id),
            }
        finally:
            conn.close()

    @staticmethod
    def scan_skill_directory(
        skill_dir: Path | str,
        diagnostics: Optional[List[Dict[str, str]]] = None,
    ) -> SkillSnapshot:
        """Scan a single skill directory, rejecting symlinks and strictly validating structure.

        Unsupported *extra* files (hidden files, nested SKILL.md, editor or OS
        cache junk, compiled bytecode, binaries outside ``assets/``) are
        EXCLUDED from publication with an explicit diagnostic appended to
        ``diagnostics`` — they no longer quarantine an otherwise valid skill.

        Hard rejections that still fail the whole skill (unchanged security
        behaviour): credential/key/token/env material anywhere in the tree,
        secret-like content in SKILL.md or in any published companion, symlinks,
        and an unreadable/missing SKILL.md.
        """
        path_obj = Path(skill_dir)

        # Reject root symlink BEFORE resolving
        if path_obj.is_symlink():
            raise StoreValidationError(f"Root skill directory is a symlink: {skill_dir}")

        if not path_obj.is_dir():
            raise StoreValidationError(f"Not a directory: {skill_dir}")

        # Check path ancestors for symlinks
        # Walk up from path_obj to root or until resolved
        curr = path_obj
        while curr != curr.parent:
            if curr.is_symlink():
                raise StoreValidationError(f"Ancestor path is a symlink: {curr}")
            curr = curr.parent

        dir_path = path_obj.resolve()
        skill_id = dir_path.name

        skill_md_path = dir_path / "SKILL.md"
        if not skill_md_path.exists() or skill_md_path.is_symlink() or not skill_md_path.is_file():
            raise StoreValidationError(f"SKILL.md missing or is symlink in {skill_dir}")

        # Raw read_bytes().decode UTF-8 preserving CRLF without newline translation
        raw_md_bytes = skill_md_path.read_bytes()
        try:
            skill_md_text = raw_md_bytes.decode("utf-8")
        except UnicodeDecodeError as e:
            raise StoreValidationError(f"SKILL.md is not valid UTF-8 in {skill_dir}") from e

        # Parse name from SKILL.md frontmatter or default to skill_id
        skill_name = skill_id
        m = re.search(r"^name:\s*(.+)$", skill_md_text, re.MULTILINE)
        if m:
            skill_name = m.group(1).strip()

        companion_files: List[CompanionFile] = []
        diag = diagnostics if diagnostics is not None else []
        for root, dirs, files in os.walk(dir_path, followlinks=False):
            # Check for symlinked directories and reject them (or prune if ancestor symlink check)
            for d in list(dirs):
                dpath = Path(root) / d
                if dpath.is_symlink():
                    raise StoreValidationError(f"Directory symlink detected in skill: {dpath}")

            # Prune known-ignorable cache/VCS directories: never published, never fatal.
            for d in list(dirs):
                if d in IGNORED_DIR_NAMES:
                    dirs.remove(d)
                    rel_dir = (Path(root) / d).relative_to(dir_path).as_posix()
                    diag.append({
                        "path": rel_dir + "/",
                        "action": "excluded",
                        "reason": "ignored_cache_directory",
                    })

            for f in sorted(files):
                fpath = Path(root) / f
                if fpath.is_symlink():
                    continue
                if fpath == skill_md_path:
                    continue

                rel_path = fpath.relative_to(dir_path).as_posix()
                parts = rel_path.split("/")

                # --- Hard security rejections (whole skill fails) -------------
                # Credential / key / env / token material must never be present.
                for part in parts:
                    lowered = part.lower()
                    if lowered in SENSITIVE_FILE_NAMES or lowered.startswith(".env"):
                        raise StoreValidationError(
                            f"Sensitive credential file rejected: {rel_path}"
                        )
                    if lowered.endswith(".pem") or lowered.endswith(".key"):
                        raise StoreValidationError(
                            f"Key/certificate file rejected: {rel_path}"
                        )

                # --- Non-fatal exclusions (skill still publishes) ------------
                base = parts[-1]
                if base in IGNORED_FILE_NAMES or base.lower().endswith(IGNORED_SUFFIXES):
                    diag.append({
                        "path": rel_path,
                        "action": "excluded",
                        "reason": "ignored_extra_file",
                    })
                    continue

                if any(p.startswith(".") for p in parts):
                    diag.append({
                        "path": rel_path,
                        "action": "excluded",
                        "reason": "hidden_file_not_published",
                    })
                    continue

                if is_skill_md_path(rel_path):
                    diag.append({
                        "path": rel_path,
                        "action": "excluded",
                        "reason": "nested_skill_md",
                    })
                    continue

                data = fpath.read_bytes()
                if len(data) > MAX_FILE_BYTES:
                    diag.append({
                        "path": rel_path,
                        "action": "excluded",
                        "reason": "file_too_large",
                    })
                    continue

                # Binary policy: binaries only under assets/ with a safe extension.
                # A binary elsewhere is EXCLUDED (never published), not fatal.
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    ext = os.path.splitext(rel_path)[1].lower()
                    if not rel_path.startswith("assets/"):
                        reason = "binary_outside_assets"
                    elif ext not in SAFE_BINARY_EXTENSIONS:
                        reason = "unsupported_binary_extension"
                    else:
                        reason = None
                    if reason is not None:
                        diag.append({
                            "path": rel_path,
                            "action": "excluded",
                            "reason": reason,
                        })
                        continue
                else:
                    # Secret-like content in a file we would publish stays fatal.
                    if _secret_hit(text):
                        raise StoreValidationError(
                            f"Secret detected in companion file {rel_path}"
                        )

                companion_files.append(CompanionFile(rel_path=rel_path, content=data))

        return SkillSnapshot(
            skill_id=skill_id,
            skill_name=skill_name,
            skill_md=skill_md_text,
            companion_files=companion_files,
        )

    def get_all_skills_for_ranking(self, client_id="santaclaude", limit=1000):
        # Every skill goes to the ranker: a name/id LIKE prefilter with LIMIT 10 hid the right skill whenever
        # the prompt shared no word with its name, or other names filled the 10 slots first.
        gen = self.get_client_generation(client_id)
        if gen == 0:
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT skill_id, skill_name, skill_md, skill_md_sha256 FROM client_skills "
                "WHERE client_id = ? AND generation = ? ORDER BY skill_id LIMIT ?",
                (client_id, gen, limit),
            ).fetchall()
            return [{"id": r[0], "description": r[1] or "", "sha256": r[3], "skill_md": r[2] or ""} for r in rows]
        finally:
            conn.close()

    def delete_single_skill(self, client_id: str, skill_id: str) -> bool:
        """Explicit forget: remove the skill from the client's CURRENT generation
        and, in the SAME transaction, from every retained generation (review
        item 8 / audit MF-1). History rows of forgotten skills used to stay
        readable until an unrelated inventory commit happened to run a prune —
        the deletion guarantee must not depend on a later, unrelated write.

        * Bodies (SKILL.md) and companion blobs for this client/skill are deleted
          across ALL generations; other skills, other clients and the sentinel
          rows are untouched.
        * The client's generation counter is NOT advanced, so a concurrent
          inventory CAS (commit_client_inventory) still serializes correctly:
          BEGIN IMMEDIATE takes the same write lock.
        * A later inventory_put that re-lists the skill is an INTENTIONAL
          re-learn: it creates a fresh generation row. Run-start/origin summary
          rows are deliberately kept, matching the unpruned-history semantics
          where a transient absence does not reset a hash run.
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT generation FROM client_state WHERE client_id = ?", (client_id,)).fetchone()
            if not row:
                conn.execute("ROLLBACK")
                return False
            gen = row[0]
            present = conn.execute(
                "SELECT 1 FROM client_skills WHERE client_id = ? AND generation = ? AND skill_id = ?",
                (client_id, gen, skill_id)).fetchone() is not None
            conn.execute(
                "DELETE FROM client_skills WHERE client_id = ? AND skill_id = ?",
                (client_id, skill_id))
            # Leftover companions would come back on the next learn_skill of the same id
            conn.execute(
                "DELETE FROM skill_companion_files WHERE client_id = ? AND skill_id = ?",
                (client_id, skill_id))
            conn.execute("DELETE FROM skill_source_dirs WHERE client_id = ? AND skill_id = ?", (client_id, skill_id))
            conn.execute("COMMIT")
            return present
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _source_dir(conn: sqlite3.Connection, client_id: str, skill_id: str) -> Optional[str]:
        row = conn.execute("SELECT source_dir FROM skill_source_dirs WHERE client_id = ? AND skill_id = ?",
                           (client_id, skill_id)).fetchone()
        return row[0] if row else None

    def upsert_single_skill(self, client_id: str, skill_id: str, skill_name: str, skill_md: str,
                            companion_files: Sequence[CompanionFile] = (),
                            source_dir: Optional[str] = None) -> Dict:
        """Replace one skill in the client's current generation: SKILL.md and its whole companion set."""
        sha256 = hashlib.sha256(skill_md.encode("utf-8")).hexdigest()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT generation FROM client_state WHERE client_id = ?", (client_id,)).fetchone()
            gen = row[0] if row and row[0] else 1
            conn.execute("INSERT OR IGNORE INTO client_state (client_id, generation) VALUES (?, ?)", (client_id, gen))
            conn.execute("INSERT OR IGNORE INTO client_revisions (client_id, generation) VALUES (?, ?)", (client_id, gen))
            conn.execute(
                """
                INSERT OR REPLACE INTO client_skills (client_id, generation, skill_id, skill_name, skill_md, skill_md_sha256)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (client_id, gen, skill_id, skill_name, skill_md, sha256),
            )
            # The upload is the whole folder: a file removed locally must not survive here
            conn.execute(
                "DELETE FROM skill_companion_files WHERE client_id = ? AND generation = ? AND skill_id = ?",
                (client_id, gen, skill_id),
            )
            conn.executemany(
                """
                INSERT INTO skill_companion_files (client_id, generation, skill_id, rel_path, content, sha256)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [(client_id, gen, skill_id, cf.rel_path, cf.content, cf.sha256) for cf in companion_files],
            )
            # Replaced with the skill: an upload without source_dir means the folder is now named like the skill
            conn.execute("DELETE FROM skill_source_dirs WHERE client_id = ? AND skill_id = ?", (client_id, skill_id))
            if source_dir and source_dir != skill_id:
                conn.execute("INSERT INTO skill_source_dirs (client_id, skill_id, source_dir) VALUES (?, ?, ?)",
                             (client_id, skill_id, source_dir))
            conn.execute("COMMIT")
            return {"status": "ok", "skill_id": skill_id, "generation": gen, "sha256": sha256,
                    "companion_count": len(companion_files)}
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
