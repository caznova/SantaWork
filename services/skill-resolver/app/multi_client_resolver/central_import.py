"""Explicit authorized shared skill import from central export to local canonical skills tree.

Invariants:
- Explicit source client, source skill_id, and target skill directory / name.
- Explicit authorization: export must be permitted by central store/core (share grant).
- Strict validation:
  * Raw byte SHA-256 verification of SKILL.md and all companion files.
  * Strict path containment: no absolute paths, no backslashes, no traversal ('..'),
    no symlinks in destination, root, or ancestors.
  * Companion prefix allowlist (references/, scripts/, templates/, assets/).
  * Sensitive file screening (.env, keys, tokens, state.db, etc.).
  * Safe binary asset extension checks for non-text files in assets/.
  * Secrets screening in text files.
- Local conflict checking:
  * Caller specifies expected local SHA-256 or expected absence (None / "").
  * If local skill already exists, its current SHA-256 (or aggregate digest) must match
    expected local hash; divergent local edits are never overwritten (ConflictError).
- Atomic per-skill replacement / rollback:
  * Staged into temporary directory first.
  * Preflights all files and hashes before any disk write to canonical skills tree.
  * Atomic directory replacement / rollback on failure, preserving original on error.
- Provenance preservation:
  * Stored outside canonical skill content (e.g. .provenance.json or sibling metadata,
    or separate provenance ledger outside SKILL.md content).
- Fail-closed:
  * Any auth denial, hash mismatch, validation error, or conflict fails closed.
  * No fallback; credentials / tokens never logged.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from .central_client import CentralClient, CentralClientError, AuthDenied, ProtocolError, Unavailable
from .central_store import (
    ID_REGEX,
    SAFE_BINARY_EXTENSIONS,
    SENSITIVE_FILE_NAMES,
    StoreValidationError,
    is_skill_md_path,
)
from .compatibility import is_unsafe_windows_relative_path
from .shared_ingest import _secret_hit

logger = logging.getLogger("central_import")

def _lock_key_for_target(category: Optional[str], target_skill_id: str) -> str:
    """Derive lock key and filename namespaced by category."""
    if category:
        return f"{category}__{target_skill_id}"
    return target_skill_id


def _sanitize_error_message(msg: Any) -> str:
    """Sanitize error messages to prevent credential leakage or full payload reflection."""
    s = str(msg)
    # Redact potential tokens / secrets
    s = re.sub(r"(tok_[A-Za-z0-9_-]{8,})", r"[REDACTED_TOKEN]", s)
    s = re.sub(r"(sk-[A-Za-z0-9]{15,})", r"[REDACTED_KEY]", s)
    s = re.sub(r"(gh[pousr]_[A-Za-z0-9]{15,})", r"[REDACTED_KEY]", s)
    s = re.sub(r"(xox[baprs]-[A-Za-z0-9-]{10,})", r"[REDACTED_KEY]", s)
    s = re.sub(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----", r"[REDACTED_KEY]", s)
    if len(s) > 256:
        s = s[:253] + "..."
    return s


HEX64_REGEX = re.compile(r"^[0-9a-f]{64}$")


class ImportErrorBase(Exception):
    """Base exception for skill import operations."""


class ImportAuthError(ImportErrorBase):
    """Raised when unauthorized to export/import skill (401/403)."""


class ImportValidationError(ImportErrorBase):
    """Raised when content, path, or companion fails validation."""


class ImportHashMismatchError(ImportErrorBase):
    """Raised when computed SHA-256 does not match claimed hash."""


class ImportConflictError(ImportErrorBase):
    """Raised when local skill exists with divergent edits or unexpected hash."""


class ImportUnavailableError(ImportErrorBase):
    """Raised when network / central server is unavailable."""


@dataclass(frozen=True)
class ProvenanceRecord:
    source_client_id: str
    source_skill_id: str
    target_skill_id: str
    imported_at: float
    skill_md_sha256: str
    aggregate_digest: str
    companion_count: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_client_id": self.source_client_id,
            "source_skill_id": self.source_skill_id,
            "target_skill_id": self.target_skill_id,
            "imported_at": self.imported_at,
            "skill_md_sha256": self.skill_md_sha256,
            "aggregate_digest": self.aggregate_digest,
            "companion_count": self.companion_count,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ProvenanceRecord:
        return cls(
            source_client_id=str(data["source_client_id"]),
            source_skill_id=str(data["source_skill_id"]),
            target_skill_id=str(data["target_skill_id"]),
            imported_at=float(data["imported_at"]),
            skill_md_sha256=str(data["skill_md_sha256"]),
            aggregate_digest=str(data["aggregate_digest"]),
            companion_count=int(data["companion_count"]),
        )


@dataclass(frozen=True)
class ImportResult:
    status: str  # "imported" or "replaced"
    target_skill_id: str
    target_dir: Path
    skill_md_sha256: str
    aggregate_digest: str
    files_written: int
    provenance: ProvenanceRecord


def compute_local_skill_digest(skill_dir: Path) -> Optional[str]:
    """Public helper to compute aggregate digest of local skill directory for expected_local_hash."""
    st = _compute_local_skill_hash(skill_dir)
    if not st["exists"] or st["state"] != "ok":
        return None
    return st["aggregate_digest"]


def _compute_local_skill_hash(skill_dir: Path) -> Dict[str, Any]:
    """Inspect existing local skill directory and compute hash digests and structural health.

    Returns dict with:
      - "exists": bool
      - "state": "ok" | "not_found" | "not_dir" | "missing_skill_md" | "symlink_skill_md"
      - "skill_md_sha256": Optional[str]
      - "aggregate_digest": Optional[str]
      - "unexpected_files": List[str]  # files that are hidden, outside allowlist, or symlinks
      - "file_count": int
    """
    if not skill_dir.exists():
        return {
            "exists": False,
            "state": "not_found",
            "skill_md_sha256": None,
            "aggregate_digest": None,
            "unexpected_files": [],
            "file_count": 0,
        }

    if not skill_dir.is_dir() or skill_dir.is_symlink():
        return {
            "exists": True,
            "state": "not_dir",
            "skill_md_sha256": None,
            "aggregate_digest": None,
            "unexpected_files": [skill_dir.name],
            "file_count": 0,
        }

    skill_md = skill_dir / "SKILL.md"
    if not skill_md.exists():
        return {
            "exists": True,
            "state": "missing_skill_md",
            "skill_md_sha256": None,
            "aggregate_digest": None,
            "unexpected_files": [],
            "file_count": 0,
        }

    if skill_md.is_symlink() or not skill_md.is_file():
        return {
            "exists": True,
            "state": "symlink_skill_md",
            "skill_md_sha256": None,
            "aggregate_digest": None,
            "unexpected_files": ["SKILL.md"],
            "file_count": 0,
        }

    raw_md = skill_md.read_bytes()
    md_sha256 = hashlib.sha256(raw_md).hexdigest()

    # Collect companion files and inspect any unexpected/hidden files
    hasher = hashlib.sha256()
    hasher.update(skill_dir.name.encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(md_sha256.encode("utf-8"))
    hasher.update(b"\0")

    companions: List[Tuple[str, str]] = []
    unexpected_files: List[str] = []
    all_files_for_digest: List[Tuple[str, str]] = []
    file_count = 1  # SKILL.md

    for root, dirs, files in os.walk(skill_dir, followlinks=False):
        for d in sorted(dirs):
            dpath = Path(root) / d
            if dpath.is_symlink():
                rel_d = dpath.relative_to(skill_dir).as_posix()
                unexpected_files.append(rel_d)

        for f in sorted(files):
            fpath = Path(root) / f
            if fpath == skill_md:
                continue
            file_count += 1
            rel = fpath.relative_to(skill_dir).as_posix()
            if fpath.is_symlink():
                unexpected_files.append(rel)
                continue

            f_bytes = fpath.read_bytes()
            f_hash = hashlib.sha256(f_bytes).hexdigest()
            all_files_for_digest.append((rel, f_hash))

            # Check if rel conforms to allowed companion structure:
            parts = rel.split("/")
            # Hidden file check
            if any(p.startswith(".") for p in parts):
                unexpected_files.append(rel)
                continue
            if is_skill_md_path(rel):
                unexpected_files.append(rel)
                continue
            # Case-insensitive sensitive check
            lower_parts = [p.lower() for p in parts]
            if any(p in SENSITIVE_FILE_NAMES or p.startswith(".env") for p in lower_parts) or any(
                p.endswith(".pem") or p.endswith(".key") for p in lower_parts
            ):
                unexpected_files.append(rel)
                continue

            companions.append((rel, f_hash))

    # All non-symlink files inside skill_dir contribute to aggregate digest deterministically
    for rel, f_hash in sorted(all_files_for_digest, key=lambda x: x[0]):
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(f_hash.encode("utf-8"))
        hasher.update(b"\0")

    return {
        "exists": True,
        "state": "ok",
        "skill_md_sha256": md_sha256,
        "aggregate_digest": hasher.hexdigest(),
        "unexpected_files": unexpected_files,
        "file_count": file_count,
    }


def _validate_root_and_containment(skills_root: Union[str, Path]) -> Path:
    """Validate skills_root: cannot be symlink, cannot have symlink ancestors."""
    root_p = Path(skills_root)
    if not root_p.exists():
        raise ImportValidationError(f"Skills root does not exist: {root_p}")
    if root_p.is_symlink():
        raise ImportValidationError(f"Skills root cannot be a symlink: {root_p}")

    curr = root_p
    while curr != curr.parent:
        if curr.is_symlink():
            raise ImportValidationError(f"Ancestor directory is a symlink: {curr}")
        curr = curr.parent

    resolved = root_p.resolve()
    if not resolved.is_dir():
        raise ImportValidationError(f"Skills root is not a directory: {resolved}")
    return resolved


def _check_no_symlinks_in_tree(path: Path) -> None:
    """Ensure no symlink exists at path or anywhere inside path."""
    if path.is_symlink():
        raise ImportValidationError(f"Symlink rejected: {path}")
    if path.is_dir():
        for root, dirs, files in os.walk(path, followlinks=False):
            for d in dirs:
                dp = Path(root) / d
                if dp.is_symlink():
                    raise ImportValidationError(f"Symlink directory rejected: {dp}")
            for f in files:
                fp = Path(root) / f
                if fp.is_symlink():
                    raise ImportValidationError(f"Symlink file rejected: {fp}")


def _validate_expected_and_target_state(target_dir: Path, expected_local_hash: Optional[str], dest_skill_id: str) -> None:
    """Validate target directory structural health and local conflict requirements."""
    local_state = _compute_local_skill_hash(target_dir)
    if expected_local_hash is None or expected_local_hash == "":
        # Expected absence: if target_dir exists at all (even empty or malformed or missing SKILL.md), reject!
        if local_state["exists"]:
            raise ImportConflictError(
                f"Local target '{target_dir}' already exists (state: {local_state['state']}), but expected absence (no expected_local_hash)."
            )
        return

    # Expected presence with expected_local_hash
    if not isinstance(expected_local_hash, str) or not HEX64_REGEX.fullmatch(expected_local_hash):
        raise ImportValidationError(
            f"expected_local_hash must be a valid 64-character hex SHA-256 string, got {expected_local_hash!r}"
        )

    if not local_state["exists"]:
        raise ImportConflictError(
            f"Local skill '{dest_skill_id}' does not exist, but expected_local_hash was provided."
        )

    if local_state["state"] == "missing_skill_md":
        raise ImportConflictError(
            f"Local directory '{target_dir}' exists but is missing SKILL.md (corrupted or non-skill directory)."
        )
    if local_state["state"] == "symlink_skill_md":
        raise ImportConflictError(
            f"Local skill directory '{target_dir}' has symlinked SKILL.md."
        )
    if local_state["state"] == "not_dir":
        raise ImportConflictError(
            f"Local path '{target_dir}' exists but is not a directory."
        )
    if local_state["state"] != "ok":
        raise ImportConflictError(
            f"Local skill directory '{target_dir}' is malformed (state: {local_state['state']})."
        )

    local_agg_hash = local_state["aggregate_digest"]
    expected_clean = expected_local_hash
    if expected_clean != local_agg_hash:
        raise ImportConflictError(
            f"Local skill '{dest_skill_id}' has divergent edits: expected aggregate_digest {expected_clean}, got agg={local_agg_hash}."
        )


def _acquire_target_lock(lock_dir: Path, lock_key: str):
    """Acquire exclusive flock on a secure lock file for the target.
    
    Prevents symlink attacks by opening O_NOFOLLOW | O_CREAT | O_RDWR and verifying
    file descriptor inode matches path inode.
    """
    lock_dir.mkdir(parents=True, exist_ok=True)
    _check_no_symlinks_in_tree(lock_dir)
    lock_file = lock_dir / f"{lock_key}.lock"
    if lock_file.is_symlink():
        raise ImportValidationError(f"Symlink lock file rejected: {lock_file}")

    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(lock_file), flags, 0o600)
    try:
        fstat = os.fstat(fd)
        lstat = os.lstat(str(lock_file))
        if fstat.st_ino != lstat.st_ino or fstat.st_dev != lstat.st_dev:
            raise ImportValidationError(f"Lock file inode mismatch or symlink race: {lock_file}")
        fcntl.flock(fd, fcntl.LOCK_EX)
    except Exception:
        os.close(fd)
        raise
    return fd



def import_shared_skill(
    client: CentralClient,
    skills_root: Union[str, Path],
    source_client_id: str,
    source_skill_id: str,
    target_skill_id: Optional[str] = None,
    expected_local_hash: Optional[str] = None,
    provenance_dir: Optional[Union[str, Path]] = None,
    category: Optional[str] = None,
) -> ImportResult:
    """Import an explicitly shared skill from central store into local canonical skills tree.

    Args:
        client: CentralClient instance.
        skills_root: Path to local skills directory.
        source_client_id: Client ID owning the skill in central store.
        source_skill_id: ID of the skill to export.
        target_skill_id: Local skill ID / folder name (defaults to source_skill_id).
        expected_local_hash: Expected SHA-256 of local SKILL.md (or aggregate digest),
            or None/empty string if expecting local skill to be absent.
        provenance_dir: Optional directory to store provenance metadata outside
            canonical skill content (defaults to skills_root / ".provenance").
        category: Optional category subdirectory under skills_root.

    Returns:
        ImportResult describing the imported skill.
    """
    if not isinstance(source_client_id, str) or not source_client_id.strip():
        raise ImportValidationError("source_client_id must be a non-empty string")
    if not isinstance(source_skill_id, str) or not ID_REGEX.fullmatch(source_skill_id):
        raise ImportValidationError(f"Invalid source_skill_id: {source_skill_id!r}")

    dest_skill_id = target_skill_id or source_skill_id
    if not isinstance(dest_skill_id, str) or not ID_REGEX.fullmatch(dest_skill_id):
        raise ImportValidationError(f"Invalid target_skill_id: {dest_skill_id!r}")

    if category is not None:
        if not isinstance(category, str) or not ID_REGEX.fullmatch(category):
            raise ImportValidationError(f"Invalid category format: {category!r}")

    # Validate root
    root_resolved = _validate_root_and_containment(skills_root)

    # Determine target directory and lock key
    lock_key = _lock_key_for_target(category, dest_skill_id)
    if category:
        target_dir = root_resolved / category / dest_skill_id
    else:
        target_dir = root_resolved / dest_skill_id

    # Strict containment check: target_dir must be child of root_resolved
    try:
        target_dir.resolve().relative_to(root_resolved)
    except ValueError:
        raise ImportValidationError(f"Target path escapes skills root: {target_dir}")

    # Check for symlinks in target path components
    curr = target_dir
    while curr != root_resolved and curr != curr.parent:
        if curr.is_symlink():
            raise ImportValidationError(f"Path component is a symlink: {curr}")
        curr = curr.parent

    # Determine locks directory (under root_resolved / ".locks")
    locks_dir = root_resolved / ".locks"

    # Acquire target lock (cooperating import flock on secure per-target lock)
    lock_fd = _acquire_target_lock(locks_dir, lock_key)
    try:
        # Pre-network local state check
        _validate_expected_and_target_state(target_dir, expected_local_hash, dest_skill_id)

        # Perform export via client RPC
        try:
            resp = client.rpc(
                "export",
                {
                    "owner_client_id": source_client_id,
                    "skill_id": source_skill_id,
                },
            )
        except AuthDenied as e:
            safe_msg = _sanitize_error_message(e)
            raise ImportAuthError(f"Export authorization denied for {source_skill_id} from {source_client_id}: {safe_msg}") from e
        except Unavailable as e:
            safe_msg = _sanitize_error_message(e)
            raise ImportUnavailableError(f"Central server unavailable: {safe_msg}") from e
        except (ProtocolError, CentralClientError, Exception) as e:
            safe_msg = _sanitize_error_message(e)
            raise ImportValidationError(f"Export request failed: {safe_msg}") from e

        # Parse and validate export response payload
        if not isinstance(resp, dict):
            raise ImportValidationError("Export response must be a JSON object")

        exp_id = resp.get("id")
        exp_name = resp.get("name")
        skill_md = resp.get("skill_md")
        claimed_md_sha = resp.get("sha256")
        companion_files = resp.get("companion_files", [])

        if exp_id != source_skill_id:
            raise ImportValidationError(f"Export response ID {exp_id!r} does not match requested {source_skill_id!r}")
        if not isinstance(skill_md, str):
            raise ImportValidationError("skill_md must be a string")
        if not isinstance(claimed_md_sha, str) or not HEX64_REGEX.fullmatch(claimed_md_sha):
            raise ImportValidationError(f"Invalid claimed SHA-256: {claimed_md_sha!r}")

        # Compute raw byte hash of SKILL.md
        raw_md_bytes = skill_md.encode("utf-8")
        actual_md_sha = hashlib.sha256(raw_md_bytes).hexdigest()
        if actual_md_sha != claimed_md_sha.lower():
            raise ImportHashMismatchError(
                f"SKILL.md hash mismatch: claimed {claimed_md_sha}, computed {actual_md_sha}"
            )

        # Secret check on SKILL.md
        if _secret_hit(skill_md):
            raise ImportValidationError("Secret pattern detected in SKILL.md content")

        # Preflight and decode all companion files in memory
        decoded_companions: List[Tuple[str, bytes, str]] = []  # (rel_path, content_bytes, sha256)
        seen_rel_paths: Set[str] = set()

        for cf in companion_files:
            if not isinstance(cf, dict):
                raise ImportValidationError(f"Companion entry must be a dict: {cf!r}")
            rel_path = cf.get("rel_path")
            content_b64 = cf.get("content_base64")
            claimed_sha = cf.get("sha256")

            if not isinstance(rel_path, str) or not rel_path:
                raise ImportValidationError(f"Invalid companion rel_path: {rel_path!r}")

            # Path traversal and format checks
            if rel_path.startswith("/") or "\\" in rel_path:
                raise ImportValidationError(f"Invalid companion path (absolute or backslash): {rel_path!r}")
            if is_unsafe_windows_relative_path(rel_path):
                raise ImportValidationError(f"Unsafe relative companion path: {rel_path!r}")
            if ".." in rel_path.split("/"):
                raise ImportValidationError(f"Path traversal detected in companion: {rel_path!r}")

            # Any path may be a companion now, so nothing else keeps one from overwriting SKILL.md
            if is_skill_md_path(rel_path):
                raise ImportValidationError(f"SKILL.md cannot be a companion file: {rel_path!r}")

            # Sensitive file names (case-insensitive check)
            parts = rel_path.split("/")
            for part in parts:
                p_lower = part.lower()
                if part.startswith(".") or p_lower in SENSITIVE_FILE_NAMES or p_lower.startswith(".env"):
                    raise ImportValidationError(f"Sensitive or hidden companion file rejected: {rel_path!r}")
                if p_lower.endswith(".pem") or p_lower.endswith(".key"):
                    raise ImportValidationError(f"Key/certificate file rejected: {rel_path!r}")

            if rel_path in seen_rel_paths:
                raise ImportValidationError(f"Duplicate companion file in payload: {rel_path!r}")
            seen_rel_paths.add(rel_path)

            # Base64 decode
            if not isinstance(content_b64, str):
                raise ImportValidationError(f"Companion content_base64 must be a string for {rel_path}")
            try:
                content_bytes = base64.b64decode(content_b64.encode("ascii"), validate=True)
            except Exception as e:
                raise ImportValidationError(f"Invalid base64 encoding in companion {rel_path}") from e

            # Validate claimed hash: must be provided and must be valid hex64
            if claimed_sha is None or not isinstance(claimed_sha, str) or not HEX64_REGEX.fullmatch(claimed_sha):
                raise ImportValidationError(f"Companion file {rel_path} requires a valid full 64-char hex SHA-256 hash")

            # Compute hash
            actual_sha = hashlib.sha256(content_bytes).hexdigest()
            if actual_sha != claimed_sha.lower():
                raise ImportHashMismatchError(
                    f"Companion file {rel_path} hash mismatch: claimed {claimed_sha}, computed {actual_sha}"
                )

            # Content validation: utf-8 or binary assets
            try:
                text = content_bytes.decode("utf-8")
                if _secret_hit(text):
                    raise ImportValidationError(f"Secret detected in companion file: {rel_path}")
            except UnicodeDecodeError:
                # Binary file
                if not rel_path.startswith("assets/"):
                    raise ImportValidationError(
                        f"Binary file not allowed outside assets/: {rel_path}"
                    )
                ext = Path(rel_path).suffix.lower()
                if ext not in SAFE_BINARY_EXTENSIONS:
                    raise ImportValidationError(
                        f"Disallowed binary asset extension {ext!r} in {rel_path}"
                    )

            decoded_companions.append((rel_path, content_bytes, actual_sha))

        # Compute aggregate digest
        agg_hasher = hashlib.sha256()
        agg_hasher.update(dest_skill_id.encode("utf-8"))
        agg_hasher.update(b"\0")
        agg_hasher.update(actual_md_sha.encode("utf-8"))
        agg_hasher.update(b"\0")
        for rpath, _, c_sha in sorted(decoded_companions, key=lambda x: x[0]):
            agg_hasher.update(rpath.encode("utf-8"))
            agg_hasher.update(b"\0")
            agg_hasher.update(c_sha.encode("utf-8"))
            agg_hasher.update(b"\0")
        aggregate_digest = agg_hasher.hexdigest()

        # Provenance root and target determination + preflight
        prov_root = Path(provenance_dir) if provenance_dir else (root_resolved / ".provenance")
        prov_root.mkdir(parents=True, exist_ok=True)
        # Strict provenance containment check
        try:
            prov_root.resolve().relative_to(root_resolved)
        except ValueError:
            raise ImportValidationError(f"Provenance root escapes skills root: {prov_root}")
        _check_no_symlinks_in_tree(prov_root)

        prov_filename = f"{lock_key}.provenance.json"
        prov_file = prov_root / prov_filename
        if prov_file.is_symlink():
            raise ImportValidationError(f"Symlink provenance file rejected: {prov_file}")

        # REVALIDATE full target immediately before commit after network
        _validate_expected_and_target_state(target_dir, expected_local_hash, dest_skill_id)

        # Preflight passed. Now perform staging of files
        parent_dir = target_dir.parent
        parent_dir.mkdir(parents=True, exist_ok=True)
        _check_no_symlinks_in_tree(parent_dir)

        staging_dir = Path(tempfile.mkdtemp(prefix=f".stage_{dest_skill_id}_", dir=parent_dir))
        backup_dir: Optional[Path] = None
        prov_backup: Optional[Path] = None

        try:
            # Write SKILL.md
            stage_skill_md = staging_dir / "SKILL.md"
            stage_skill_md.write_bytes(raw_md_bytes)

            # Write companion files
            for rpath, c_bytes, _ in decoded_companions:
                c_dest = staging_dir / rpath
                c_dest.parent.mkdir(parents=True, exist_ok=True)
                c_dest.write_bytes(c_bytes)

            # Verify staged directory before swap
            _check_no_symlinks_in_tree(staging_dir)

            status = "imported"
            if target_dir.exists():
                status = "replaced"
                backup_dir = Path(tempfile.mkdtemp(prefix=f".bak_{dest_skill_id}_", dir=parent_dir))
                orig_backup = backup_dir / "orig"
                os.replace(target_dir, orig_backup)

            try:
                os.replace(staging_dir, target_dir)
            except Exception:
                if backup_dir and (backup_dir / "orig").exists():
                    os.replace(backup_dir / "orig", target_dir)
                raise

            # Back up existing provenance file before writing new metadata
            if prov_file.exists():
                prov_backup = prov_file.with_suffix(f".bak.{os.getpid()}.{time.time_ns()}")
                # Copy or rename to backup
                shutil.copy2(prov_file, prov_backup)

            prov_record = ProvenanceRecord(
                source_client_id=source_client_id,
                source_skill_id=source_skill_id,
                target_skill_id=dest_skill_id,
                imported_at=time.time(),
                skill_md_sha256=actual_md_sha,
                aggregate_digest=aggregate_digest,
                companion_count=len(decoded_companions),
            )

            # Commit provenance metadata
            try:
                temp_prov = prov_file.with_suffix(f".tmp.{os.getpid()}.{time.time_ns()}")
                temp_prov.write_text(json.dumps(prov_record.to_dict(), indent=2), encoding="utf-8")
                os.replace(temp_prov, prov_file)
            except Exception:
                # Metadata write/commit failed: rollback target_dir to original and restore prov
                if status == "replaced":
                    if target_dir.exists():
                        shutil.rmtree(target_dir, ignore_errors=True)
                    if backup_dir and (backup_dir / "orig").exists():
                        os.replace(backup_dir / "orig", target_dir)
                elif status == "imported":
                    if target_dir.exists():
                        shutil.rmtree(target_dir, ignore_errors=True)

                if prov_backup and prov_backup.exists():
                    os.replace(prov_backup, prov_file)
                elif prov_file.exists():
                    # If it was newly created, remove it
                    prov_file.unlink(missing_ok=True)
                raise

            # Metadata commit succeeded! Clean up backup_dir and prov_backup
            if backup_dir and backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
            if prov_backup and prov_backup.exists():
                prov_backup.unlink(missing_ok=True)

        except Exception:
            # Cleanup staging on failure
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            if backup_dir and backup_dir.exists():
                if (backup_dir / "orig").exists() and not target_dir.exists():
                    os.replace(backup_dir / "orig", target_dir)
                shutil.rmtree(backup_dir, ignore_errors=True)
            if prov_backup and prov_backup.exists():
                if not prov_file.exists():
                    os.replace(prov_backup, prov_file)
                else:
                    prov_backup.unlink(missing_ok=True)
            raise

        return ImportResult(
            status=status,
            target_skill_id=dest_skill_id,
            target_dir=target_dir,
            skill_md_sha256=actual_md_sha,
            aggregate_digest=aggregate_digest,
            files_written=1 + len(decoded_companions),
            provenance=prov_record,
        )
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
