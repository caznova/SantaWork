"""Stage D: verified client-side cache for downloaded shared packages.

Client downloads a package by digest, verifies every file hash against the
authenticated manifest, then atomically promotes it into a managed cache dir
under a namespaced install root. Promotion is atomic (tmp dir + rename);
never touches builtin/hub/unrelated files; ledger JSON records exactly what
this installer owns (owner-deletion semantics for later tombstones).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Callable, List, Mapping, Optional, Sequence

from .compatibility import is_unsafe_windows_relative_path
from .shared_ingest import (
    ALLOWED_SKILL_FILES, MAX_FILE_BYTES, IngestError, validate_entry_set,
    validate_rel_path,
)


class CacheError(RuntimeError):
    pass


def package_digest(files: Sequence[Mapping]) -> str:
    """Same digest law as SharedPackage.digest (sorted rel_path + sha256)."""
    h = hashlib.sha256()
    for f in sorted(files, key=lambda x: x["path"]):
        h.update(f["path"].encode()); h.update(b"\0")
        h.update(f["sha256"].encode()); h.update(b"\0")
    return h.hexdigest()


class ClientCache:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.cache_root = self.root / "cache"
        self.installs_root = self.root / "installs"
        self.ledger_path = self.root / "managed-ledger.json"
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.installs_root.mkdir(parents=True, exist_ok=True)

    # -- ledger ----------------------------------------------------------------
    def _load_ledger(self) -> dict:
        try:
            return json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"entries": []}

    def _save_ledger(self, ledger: dict) -> None:
        tmp = self.ledger_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(ledger, indent=2), encoding="utf-8")
        os.replace(tmp, self.ledger_path)

    # -- download/verify/promote -------------------------------------------------
    def fetch_and_promote(self, digest: str, files: Sequence[Mapping],
                          fetch: Callable[[str], bytes]) -> Path:
        """Validate the WHOLE package entry set (paths, layout, case
        collisions, digest binding) before writing anything; download each
        file by sha256 via *fetch*, verify every hash, then atomically promote
        to installs/<digest>/ and record the ledger. Nothing is executed."""
        if not re.fullmatch(r"[0-9a-f]{64}", digest or ""):
            raise CacheError("malformed package digest")
        rels = []
        for f in files:
            rel, sha = f.get("path"), f.get("sha256")
            if not isinstance(rel, str) or not isinstance(sha, str) \
                    or not re.fullmatch(r"[0-9a-f]{64}", sha):
                raise CacheError("malformed package manifest entry")
            rels.append(rel)
        try:
            validate_entry_set(rels)
        except IngestError as exc:
            raise CacheError(f"unsafe package rejected before extraction: {exc}") from None
        if "SKILL.md" not in rels:
            raise CacheError("package has no SKILL.md")
        if package_digest(files) != digest:
            raise CacheError("package digest does not bind the supplied file list")
        tmp = Path(tempfile.mkdtemp(prefix="pkg-", dir=str(self.root)))
        try:
            for f in files:
                rel = f["path"]
                data = fetch(f["sha256"])
                if len(data) > MAX_FILE_BYTES:
                    raise CacheError(f"oversized file {rel}")
                actual = hashlib.sha256(data).hexdigest()
                if actual != f["sha256"]:
                    raise CacheError(f"hash mismatch for {rel}: expected {f['sha256'][:12]}, "
                                     f"got {actual[:12]}")
                dest = tmp / rel
                # defense in depth: the resolved target must stay inside tmp
                if os.path.commonpath([str(tmp.resolve()), str(dest.resolve())]) != str(tmp.resolve()):
                    raise CacheError(f"extraction escape rejected for {rel}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists() or dest.is_symlink():
                    raise CacheError(f"duplicate/colliding extraction target {rel}")
                dest.write_bytes(data)
            install_dir = self.installs_root / digest
            if install_dir.exists():
                shutil.rmtree(install_dir)
            os.rename(tmp, install_dir)  # same-filesystem atomic promote
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
        ledger = self._load_ledger()
        ledger["entries"] = [e for e in ledger["entries"] if e.get("digest") != digest]
        ledger["entries"].append({
            "digest": digest, "installed_at": time.time(),
            "files": [f["path"] for f in files],
            "file_hashes": {f["path"]: f["sha256"] for f in files},
        })
        self._save_ledger(ledger)
        return install_dir

    def promote_into_profile(self, digest: str, install_root: Path) -> List[str]:
        """Copy the verified package into a profile-bound external skill dir
        (canonical destination: install_root / <name>). Returns written relative paths."""
        src = self.installs_root / digest
        if not src.is_dir():
            raise CacheError("package not in verified cache")
        skill_md = src / "SKILL.md"
        meta = {}
        if skill_md.is_file():
            from .source_inventory import parse_skill_md
            meta, _ = parse_skill_md(skill_md.read_text(encoding="utf-8", errors="replace"))
        name = meta.get("name") or src.name
        if not name.replace("-", "").replace("_", "").isalnum():
            raise CacheError("unusable skill name")

        dest_root = Path(install_root).resolve()
        dest = Path(install_root) / name

        ledger = self._load_ledger()
        entry = next((e for e in ledger["entries"] if e.get("digest") == digest), None)

        if entry is not None and entry.get("install_root"):
            if entry.get("install_root") != str(dest_root):
                raise CacheError(f"package {digest[:12]} already bound to install_root {entry.get('install_root')}")

        # Check existing target collision / idempotence
        if dest.is_symlink():
            raise CacheError(f"destination {dest} is a symlink collision")

        # Trusted per-file hashes binding the manifest
        file_hashes = entry.get("file_hashes") if entry else None
        if not file_hashes or not isinstance(file_hashes, dict):
            raise CacheError(f"package {digest[:12]} has no trusted file_hashes in ledger")

        # Verify trusted hashes bind the digest
        manifest_entries = [{"path": p, "sha256": s} for p, s in file_hashes.items()]
        if package_digest(manifest_entries) != digest:
            raise CacheError(f"ledger file_hashes do not bind digest {digest[:12]}")

        actual_source_files = set()
        if src.is_symlink():
            raise CacheError("source cache symlink collision")
        for base, dirs, names in os.walk(src, followlinks=False):
            for item in dirs + names:
                if (Path(base) / item).is_symlink():
                    raise CacheError("source cache symlink collision")
            for item in names:
                actual_source_files.add((Path(base) / item).relative_to(src).as_posix())
        if actual_source_files != set(file_hashes):
            raise CacheError("source cache file set modified (collision)")

        # Validate that all files in src match trusted hashes before promotion
        for p_rel, expected_sha in file_hashes.items():
            src_f = src / p_rel
            if not src_f.is_file() or src_f.is_symlink():
                raise CacheError(f"source cache file missing or symlink (collision): {p_rel}")
            if hashlib.sha256(src_f.read_bytes()).hexdigest() != expected_sha:
                raise CacheError(f"source cache file content modified (collision): {p_rel}")

        if dest.exists():
            if not dest.is_dir():
                raise CacheError(f"destination {dest} already exists (collision) and is not a directory")

            # Must match existing ledger binding
            if entry is None or entry.get("install_root") != str(dest_root):
                raise CacheError(f"destination {dest} already exists (collision) but is not bound to digest {digest[:12]} in ledger")

            expected_paths = entry.get("install_paths")
            if not expected_paths:
                raise CacheError(f"destination {dest} already exists (collision) but ledger has no install_paths")

            # Check that actual on-disk files match expected_paths and source hashes identically, with no symlinks or extras
            actual_files = []
            for root, dirs, files in os.walk(dest, followlinks=False):
                for d in dirs:
                    dp = Path(root) / d
                    if dp.is_symlink():
                        raise CacheError(f"symlink directory found in existing install (collision): {dp}")
                for f in files:
                    fp = Path(root) / f
                    if fp.is_symlink():
                        raise CacheError(f"symlink file found in existing install (collision): {fp}")
                    rel = fp.relative_to(install_root).as_posix()
                    actual_files.append((rel, fp))

            if sorted([rel for rel, _ in actual_files]) != sorted(expected_paths):
                raise CacheError(f"destination {dest} file set differs from ledger install_paths (collision)")

            for rel, fp in actual_files:
                parts = rel.split("/", 1)
                pkg_rel = parts[1]
                expected_sha = file_hashes.get(pkg_rel)
                if not expected_sha:
                    raise CacheError(f"untrusted file in existing install (collision): {rel}")
                if hashlib.sha256(fp.read_bytes()).hexdigest() != expected_sha:
                    raise CacheError(f"file content modified in existing install (collision): {rel}")

            return expected_paths

        # Destination does not exist: copy into a unique temp sibling directory under dest.parent
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix=f".{name}-tmp-", dir=str(dest.parent)))
        try:
            shutil.copytree(src, tmp_dir, dirs_exist_ok=True)
            os.rename(tmp_dir, dest)
        finally:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)

        written = []
        for p in sorted(dest.rglob("*")):
            if p.is_file():
                written.append(p.relative_to(install_root).as_posix())

        # remember the install-root paths this promotion created so a later
        # tombstone deletes exactly these (never unrelated/builtin files)
        if entry is not None:
            entry["install_paths"] = written
            entry["install_root"] = str(dest_root)
            self._save_ledger(ledger)
        return written

    # -- tombstone deletion (owner-deletion semantics) ---------------------------
    def apply_tombstone(self, package_id: str, digest: str, install_root: Path,
                        local_hash_check: Callable[[Path], Optional[str]]) -> dict:
        """Delete only unchanged files recorded in OUR managed ledger; preserve
        local edits as conflicts; never delete unrelated/builtin/hub files."""
        ledger = self._load_ledger()
        entry = next((e for e in ledger["entries"] if e.get("digest") == digest), None)
        if not entry:
            return {"status": "not_installed"}

        canonical_install_root = Path(install_root).resolve()
        if entry.get("install_root") != str(canonical_install_root):
            return {"status": "root_mismatch", "deleted": [], "conflicts": []}

        # Trusted per-file hashes binding the manifest
        file_hashes = entry.get("file_hashes")
        if not file_hashes or not isinstance(file_hashes, dict):
            # Fail closed: missing trusted hash info
            return {"status": "untrusted_ledger", "deleted": [], "conflicts": []}

        # Validate that file_hashes bind the package digest
        manifest_entries = [{"path": p, "sha256": s} for p, s in file_hashes.items()]
        if package_digest(manifest_entries) != digest:
            return {"status": "untrusted_ledger", "deleted": [], "conflicts": []}

        deleted, conflicts = [], []
        # prefer the exact install-root paths recorded at promotion
        rels = entry.get("install_paths") or entry["files"]

        # Validate all ledger paths BEFORE hashing/unlinking:
        # safe relative canonical parts, containment, no symlink at any component incl file.
        valid_targets = []
        for rel in rels:
            if not isinstance(rel, str) or not rel.strip():
                conflicts.append(rel)
                continue
            if is_unsafe_windows_relative_path(rel):
                conflicts.append(rel)
                continue

            rel_p = Path(rel)
            if rel_p.is_absolute() or any(part in ("..", ".", "") for part in rel_p.parts):
                conflicts.append(rel)
                continue

            # Construct full candidate path under install_root
            candidate_p = Path(install_root) / rel_p

            # Check every component from install_root down to target
            curr = Path(install_root)
            has_symlink = False
            for part in rel_p.parts:
                curr = curr / part
                if curr.is_symlink():
                    has_symlink = True
                    break

            if has_symlink:
                conflicts.append(rel)
                continue

            # Check strict containment inside canonical_install_root
            try:
                cand_resolved = candidate_p.resolve()
                if os.path.commonpath([str(canonical_install_root), str(cand_resolved)]) != str(canonical_install_root):
                    conflicts.append(rel)
                    continue
            except (ValueError, OSError):
                conflicts.append(rel)
                continue

            # Extract package relative path (e.g. "skill-name/SKILL.md" -> "SKILL.md")
            parts = rel.split("/", 1)
            pkg_rel = parts[1] if len(parts) == 2 else parts[0]
            expected_sha = file_hashes.get(pkg_rel)
            if not expected_sha:
                conflicts.append(rel)
                continue

            valid_targets.append((rel, candidate_p, expected_sha))

        # Open file descriptor for canonical_install_root if supported
        can_use_dir_fd = (
            hasattr(os, "O_DIRECTORY")
            and hasattr(os, "O_NOFOLLOW")
            and os.unlink in getattr(os, "supports_dir_fd", set())
        )

        def safe_open_parent_dir_fd(rel_path_str: str) -> tuple[Optional[int], list[int]]:
            """Walk components of rel_path's parent from canonical_install_root

            using O_NOFOLLOW | O_DIRECTORY at each step. Returns (parent_fd, open_fds)
            or (None, open_fds) if any symlink, escape, or error occurs. Caller must close open_fds.
            """
            open_fds: list[int] = []
            if not can_use_dir_fd:
                return None, open_fds

            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            parts = Path(rel_path_str).parts
            parent_parts = parts[:-1]
            try:
                # Open canonical_install_root first without following if symlink
                root_fd = os.open(str(canonical_install_root), flags)
                open_fds.append(root_fd)
                current_fd = root_fd
                for part in parent_parts:
                    next_fd = os.open(part, flags, dir_fd=current_fd)
                    open_fds.append(next_fd)
                    current_fd = next_fd
                return current_fd, open_fds
            except (OSError, ValueError):
                return None, open_fds

        for rel, p, expected_sha in valid_targets:
            parent_fd = None
            open_fds = []
            try:
                filename = Path(rel).name
                if can_use_dir_fd:
                    parent_fd, open_fds = safe_open_parent_dir_fd(rel)
                    if parent_fd is None:
                        # Path traversed a symlink or missing ancestor directory
                        conflicts.append(rel)
                        continue

                    # Check that the leaf entry itself in parent_fd is not a symlink
                    try:
                        st = os.lstat(filename, dir_fd=parent_fd)
                        import stat
                        if stat.S_ISLNK(st.st_mode):
                            # It's a symlink at the leaf
                            conflicts.append(rel)
                            continue
                    except OSError:
                        # File might not exist
                        continue
                else:
                    # Platform without safe primitives: fail closed
                    conflicts.append(rel)
                    continue

                if not p.exists():
                    continue
                if p.is_symlink():
                    conflicts.append(rel)
                    continue

                current = local_hash_check(p)
                # compare against recorded trusted sha256
                if current is None or current != expected_sha:
                    conflicts.append(rel)
                    continue

                # Unlink using pinned parent_fd and NOFOLLOW semantics
                # If target was swapped to a symlink, unlinking via dir_fd removes the symlink itself (not the target).
                try:
                    os.unlink(filename, dir_fd=parent_fd)
                    deleted.append(rel)
                except OSError:
                    conflicts.append(rel)
            finally:
                for fd in reversed(open_fds):
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        # prune empty parents (never traverse symlinks or prune outside install_root)
        for rel in deleted:
            rel_p = Path(rel)
            parent_parts = list(rel_p.parts[:-1])
            while parent_parts:
                open_parent_fds = []
                try:
                    if can_use_dir_fd:
                        # Open parent using no-follow component traversal
                        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                        root_fd = os.open(str(canonical_install_root), flags)
                        open_parent_fds.append(root_fd)
                        cur_fd = root_fd
                        for p_part in parent_parts[:-1]:
                            next_fd = os.open(p_part, flags, dir_fd=cur_fd)
                            open_parent_fds.append(next_fd)
                            cur_fd = next_fd
                        # Check if target dir is empty and remove it via dir_fd
                        target_dir_name = parent_parts[-1]
                        dir_fd_to_check = os.open(target_dir_name, flags, dir_fd=cur_fd)
                        try:
                            with os.scandir(dir_fd_to_check) as it:
                                is_empty = (next(it, None) is None)
                        finally:
                            os.close(dir_fd_to_check)

                        if is_empty:
                            os.rmdir(target_dir_name, dir_fd=cur_fd)
                            parent_parts.pop()
                        else:
                            break
                    else:
                        break
                except OSError:
                    break
                finally:
                    for fd in reversed(open_parent_fds):
                        try:
                            os.close(fd)
                        except OSError:
                            pass

        ledger["entries"] = [e for e in ledger["entries"] if e.get("digest") != digest]
        self._save_ledger(ledger)
        shutil.rmtree(self.installs_root / digest, ignore_errors=True)
        return {"status": "withdrawn", "deleted": deleted, "conflicts": conflicts}

    def _original_promoted_sha(self, digest: str, install_rel: str) -> Optional[str]:
        """sha256 of the originally promoted file, or None if it's gone."""
        # install_rel is like shared-<digest12>-<name>/SKILL.md; map back
        parts = install_rel.split("/", 1)
        if len(parts) != 2:
            return None
        p = self.installs_root / digest / parts[1]
        if p.is_file():
            return hashlib.sha256(p.read_bytes()).hexdigest()
        return None

    def _recorded_sha(self, digest: str, rel: str) -> Optional[str]:
        p = self.installs_root / digest / rel
        if p.is_file():
            return hashlib.sha256(p.read_bytes()).hexdigest()
        return None
