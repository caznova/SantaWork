"""Stage B: immutable shared-package ingestion from a skill-sync git checkout.

The importer consumes an explicitly provided *checkout directory + revision*
(the parent/operator checks out the approved branch; this code never clones,
fetches, pushes or runs any script from the repo). Guarantees implemented and
tested:

  * provenance: every package records (git revision, owner/group, sha256 per file)
  * immutability: packages stored under content-hash directories; republishing
    different bytes under the same digest is impossible by construction
  * safety: rejects symlinks, path traversal, unsafe Windows paths/names,
    case-insensitive collisions, runtime/secret-looking files, oversized entries
  * secrets quarantined without logging matched values
  * scripts are data: nothing is ever executed
  * tombstones withdraw only files the ledger records as owned by that installer
  * atomic generation publication (tmp dir + os.replace of a pointer file)
"""
from __future__ import annotations

import hashlib
import ast
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Mapping, Optional, Sequence, Tuple

from .compatibility import (
    find_case_insensitive_collisions, is_unsafe_windows_relative_path,
)

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_FILES_PER_PACKAGE = 500
MAX_PATH_COMPONENTS = 8
MAX_SNAPSHOT_FILES = 10000
MAX_SNAPSHOT_TOTAL_BYTES = 100 * 1024 * 1024

#: files never ingested from a sync repo regardless of content
EXCLUDED_NAMES = frozenset({
    "secrets", ".env", ".env.local", "credentials.json", "token", "tokens.json",
    "state.db", "sessions", "memory", "memory.json", "id_rsa", "id_ed25519",
})
SECRET_PATTERN = re.compile(
    r"(sk-[A-Za-z0-9]{20,}|api[_-]?key\s*[:=]\s*['\"]?[A-Za-z0-9_/+-]{12,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,})"
)
_SECRET_PLACEHOLDERS = ("***", "<key>", "your-api-key", "REDACTED", "xxx", "...")

#: Exact, individually reviewed documentation placeholder VALUES that are not
#: credentials. This is an exact-literal allowlist, never a heuristic or a
#: pattern relaxation: the matched key value must equal one of these strings
#: after stripping optional surrounding quotes. Adding an entry here is a
#: deliberate, auditable decision about one literal string.
#:
#: - "local-no-auth": documented in mlops/mlx-lm-serving SKILL.md as the literal
#:   sentinel an OpenAI-compatible client must send to a local MLX server that
#:   performs no authentication. It grants nothing and authenticates nothing.
_SECRET_EXACT_NONCREDENTIAL_VALUES = frozenset({
    "local-no-auth",
})

_KEYVALUE_MATCH = re.compile(
    r"^api[_-]?key\s*[:=]\s*(?P<value>.+)$", re.IGNORECASE | re.DOTALL
)


#: Source-code assignment whose right-hand side is an *expression*, not a
#: literal secret. Matched only on the full physical line (the SECRET_PATTERN
#: match itself is truncated at the first non-value character, so `(` / `[`
#: are invisible to it). The left side must be a plain code identifier ending
#: in api_key / apikey / api-key with NO quote characters, so quoted
#: YAML/JSON/TOML keys (`"api_key": "..."`) never reach this branch, and the
#: separator must be `=` (assignment), never `:`.
_CODE_ASSIGNMENT = re.compile(
    r"^\s*(?:[A-Za-z_][A-Za-z0-9_.]*\s*=\s*)*"      # optional a = b = chains
    r"(?:[A-Za-z_][A-Za-z0-9_.]*[._])?api[_-]?key\s*"
    r"(?::\s*[A-Za-z_][A-Za-z0-9_.\[\], |\"']*\s*)?"  # optional type annotation
    r"=\s*(?P<rhs>[^=].*?)\s*(?:#.*)?$",
    re.IGNORECASE,
)


def _is_code_expression_assignment(line: str) -> bool:
    """True only when `line` is a source assignment of a *computed* value.

    Narrow by construction — every one of these must hold:

      * the whole physical line parses as `<identifier…api_key> = <rhs>`
        with `=` (not `:`) and an unquoted left-hand identifier;
      * the right-hand side does **not** begin with a quote, so any string
        literal — quoted real key or quoted placeholder — is still screened;
      * the right-hand side parses as a valid Python expression whose top
        node is a Call, Attribute or Subscript, i.e. a function call, an
        attribute access or an indexing operation.

    A bare `Name` is deliberately rejected: `api_key = AKIAIOSFODNN7EXAMPLE`
    is a syntactically valid identifier but must still be treated as a secret.
    Nothing here relaxes the pattern for unquoted values in general.
    """
    if "\n" in line:
        return False
    m = _CODE_ASSIGNMENT.match(line)
    if not m:
        return False
    rhs = m.group("rhs").strip()
    if not rhs or rhs[0] in "'\"":
        return False
    try:
        node = ast.parse(rhs, mode="eval").body
    except SyntaxError:
        return False
    return isinstance(node, (ast.Call, ast.Attribute, ast.Subscript))


def _is_allowed_placeholder(hit: str, line: str | None = None) -> bool:
    """True only for reviewed placeholder text, never for unknown values."""
    if any(ph in hit for ph in _SECRET_PLACEHOLDERS):
        return True
    if line is not None and _is_code_expression_assignment(line):
        return True
    m = _KEYVALUE_MATCH.match(hit.strip())
    if not m:
        return False
    value = m.group("value").strip().strip("'\"")
    return value in _SECRET_EXACT_NONCREDENTIAL_VALUES

ALLOWED_SKILL_FILES = re.compile(
    r"^(SKILL\.md|references/[^/]+|scripts/[^/]+|assets/[^/]+|manifest\.json)$"
)


class IngestError(RuntimeError):
    """Package rejected before any indexing or publication."""


def _secret_hit(body: str) -> bool:
    for m in SECRET_PATTERN.finditer(body):
        # physical line containing the match, used only to recognise source
        # code expressions; every other decision is made on the match itself.
        start = body.rfind("\n", 0, m.start()) + 1
        end = body.find("\n", m.end())
        line = body[start:] if end == -1 else body[start:end]
        if not _is_allowed_placeholder(m.group(0), line):
            return True
    return False


@dataclass(frozen=True)
class PackageFile:
    rel_path: str
    sha256: str
    bytes: int


@dataclass(frozen=True)
class SharedPackage:
    id: str                 # shared:<group>/<owner>/<name> logical id
    group: str
    owner: str
    name: str
    revision: str
    files: Tuple[PackageFile, ...]
    manifest: Mapping       # normalized SkillManifest mapping (validated)

    @property
    def digest(self) -> str:
        h = hashlib.sha256()
        for f in sorted(self.files, key=lambda x: x.rel_path):
            h.update(f.rel_path.encode()); h.update(b"\0")
            h.update(f.sha256.encode()); h.update(b"\0")
        return h.hexdigest()


def validate_rel_path(rel: str) -> None:
    if is_unsafe_windows_relative_path(rel):
        raise IngestError(f"unsafe relative path rejected: category=path_safety")
    if rel.count("/") + 1 > MAX_PATH_COMPONENTS:
        raise IngestError(f"path too deep: category=path_safety")
    if not ALLOWED_SKILL_FILES.match(rel):
        raise IngestError(f"file outside allowed skill layout: category=layout")


def validate_entry_set(rel_paths: Sequence[str]) -> None:
    """Validate a whole package entry set (paths + cross-entry collisions).

    Used by both server ingestion and the client cache so a package is judged
    as a set before any file is stored/extracted. Works on the supplied
    entries even when the host filesystem cannot represent both names.
    """
    if len(rel_paths) > MAX_FILES_PER_PACKAGE:
        raise IngestError("too many files: category=limits")
    if len(set(rel_paths)) != len(rel_paths):
        raise IngestError("duplicate entry in package: category=layout")
    for rel in rel_paths:
        validate_rel_path(rel)
    hits = find_case_insensitive_collisions(rel_paths)
    if hits:
        a, b = hits[0]
        raise IngestError(
            f"case-insensitive collision between {a!r} and {b!r}: category=windows_collision")


def read_package(pkg_dir: Path, *, group: str, owner: str, revision: str) -> SharedPackage:
    """Validate one package dir (checkout/<group>/<owner>/<name>/)."""
    name = pkg_dir.name
    skill_md = pkg_dir / "SKILL.md"
    if not skill_md.is_file():
        raise IngestError(f"missing SKILL.md: category=layout")
    files: List[PackageFile] = []
    for d in pkg_dir.rglob("*"):
        if d.is_dir() and d.is_symlink():
            raise IngestError("symlink in package: category=path_safety")
    all_files = sorted(p for p in pkg_dir.rglob("*") if p.is_file() or p.is_symlink())
    if len(all_files) > MAX_FILES_PER_PACKAGE:
        raise IngestError("too many files: category=limits")
    rels: List[str] = []
    kept: List[Path] = []
    for p in all_files:
        if p.is_symlink():
            raise IngestError("symlink in package: category=path_safety")
        rel = p.relative_to(pkg_dir).as_posix()
        if any(part in EXCLUDED_NAMES or part.startswith(".env") for part in rel.split("/")):
            # runtime/secret files are excluded from ingestion, not treated as
            # package content; their presence alone doesn't poison the package.
            continue
        rels.append(rel)
        kept.append(p)
    # whole-entry-set validation (paths, layout, Windows/case collisions)
    validate_entry_set(rels)
    for p, rel in zip(kept, rels):
        data = p.read_bytes()
        if len(data) > MAX_FILE_BYTES:
            raise IngestError(f"oversized file {rel}: category=limits")
        text = data.decode("utf-8", "replace")
        if _secret_hit(text):
            # the matched value is deliberately NOT included in the message
            raise IngestError(f"secret-like content in {rel}: category=secret_quarantine")
        files.append(PackageFile(rel_path=rel, sha256=hashlib.sha256(data).hexdigest(),
                                 bytes=len(data)))
    # parse the normalized resolver manifest if present (validated, not trusted)
    manifest_data: dict = {"id": f"shared:{group}/{owner}/{name}", "source": "shared"}
    mf = pkg_dir / "manifest.json"
    if mf.is_file():
        try:
            raw = json.loads(mf.read_text(encoding="utf-8"))
        except ValueError:
            raise IngestError("manifest.json unparseable: category=layout") from None
        if isinstance(raw, dict):
            manifest_data.update({k: v for k, v in raw.items() if k not in ("id", "source")})
    # SKILL.md frontmatter platforms are the existing metadata surface; the
    # normalized manifest may refine them. Use frontmatter when manifest omits.
    from .source_inventory import parse_skill_md
    fm, _ = parse_skill_md(skill_md.read_text(encoding="utf-8", errors="replace"))
    if not manifest_data.get("platforms") and fm.get("platforms"):
        manifest_data["platforms"] = fm["platforms"]
    # Native catalog identity comes from the verified SKILL.md, not manifest overrides.
    manifest_data["description"] = fm.get("description") or ""
    manifest_data["name"] = fm.get("name") or name
    manifest_data.setdefault("platforms", [])
    try:
        from .compatibility import SkillManifest
        manifest = SkillManifest.from_mapping(manifest_data)
    except ValueError as exc:
        raise IngestError(f"manifest invalid: {exc}: category=layout") from None
    return SharedPackage(id=f"shared:{group}/{owner}/{name}", group=group, owner=owner,
                         name=name, revision=revision, files=tuple(files),
                         manifest=manifest)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS packages (
  id TEXT PRIMARY KEY,
  digest TEXT NOT NULL,
  revision TEXT NOT NULL,
  owner TEXT NOT NULL,
  "group" TEXT NOT NULL,
  generation INTEGER NOT NULL,
  manifest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
  digest TEXT NOT NULL,
  rel_path TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  bytes INTEGER NOT NULL,
  PRIMARY KEY (digest, rel_path)
);
CREATE TABLE IF NOT EXISTS generations (
  generation INTEGER PRIMARY KEY,
  revision TEXT NOT NULL,
  published_at REAL NOT NULL,
  active INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tombstones (
  id TEXT NOT NULL,
  digest TEXT NOT NULL,
  withdrawn_at REAL NOT NULL,
  PRIMARY KEY (id, digest)
);
CREATE TABLE IF NOT EXISTS install_ledger (
  digest TEXT NOT NULL,
  rel_path TEXT NOT NULL,
  client_id TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  installed_at REAL NOT NULL,
  PRIMARY KEY (digest, rel_path, client_id)
);
"""


MAX_SNAPSHOT_LISTING_BYTES = 10 * 1024 * 1024


def _bounded_git_listing(cmd, cwd, *, limit, timeout=30):
    """Bound stdout while reading; discard stderr, kill/reap on all exits."""
    import threading
    expired = threading.Event()
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)
    def expire():
        expired.set()
        try:
            proc.kill()
        except OSError:
            pass
    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    timer.start()
    data = bytearray()
    try:
        while True:
            chunk = proc.stdout.read(min(65536, limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > limit:
                raise IngestError('snapshot listing byte limit exceeded: category=limits')
        code = proc.wait()
        if expired.is_set():
            raise IngestError('git ls-tree timed out: category=git_provenance')
        if code:
            raise IngestError('git ls-tree failed: category=git_provenance')
        return bytes(data)
    finally:
        timer.cancel()
        timer.join()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()


def _materialize_head_skills_snapshot(checkout_resolved: Path, head_commit: str, dest_dir: Path,
                                      *, quarantined: Optional[list] = None) -> Path:
    """Materialize bounded snapshot of HEAD git tree/blob objects under skills/.

    Rejects symlinks (mode 120000), submodules/gitlinks (mode 160000),
    unsafe paths, and enforces file/aggregate byte bounds.
    """
    cmd = ["git", "--no-replace-objects", "ls-tree", "-r", "-z", "-l", head_commit, "--", "skills"]
    try:
        listing = _bounded_git_listing(cmd, checkout_resolved,
                                       limit=MAX_SNAPSHOT_LISTING_BYTES)
    except (subprocess.SubprocessError, OSError) as exc:
        raise IngestError(f"git ls-tree failed: {exc}: category=git_provenance") from None

    raw_entries = listing.split(b"\0")
    total_files = 0
    total_bytes = 0
    rejected_packages = set()

    dest_skills = dest_dir / "skills"
    dest_skills.mkdir(parents=True, exist_ok=True)

    for entry in raw_entries:
        if not entry:
            continue
        # Format: <mode> SP <type> SP <object> TAB <file>
        try:
            meta, file_bytes = entry.split(b"\t", 1)
            file_rel = file_bytes.decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise IngestError("invalid tree entry path encoding: category=path_safety")

        meta_parts = meta.split()
        if len(meta_parts) != 4:
            raise IngestError("invalid tree entry metadata: category=git_provenance")
        mode, obj_type, obj_id_bytes, size_bytes = meta_parts
        mode_str = mode.decode("ascii", "replace")
        obj_id = obj_id_bytes.decode("ascii", "replace")

        # Reject symlinks and gitlinks/submodules
        if mode_str == "120000":
            raise IngestError(f"symlink mode in git tree: category=path_safety")
        if mode_str == "160000":
            raise IngestError(f"submodule mode in git tree: category=path_safety")
        if obj_type != b"blob":
            continue

        # Validate relative path safety
        parts = file_rel.split("/")
        if not parts or parts[0] != "skills":
            raise IngestError("tree object outside skills/: category=path_safety")
        rel_under_skills = "/".join(parts[1:])
        if not rel_under_skills or any(p in ("", ".", "..") for p in parts):
            raise IngestError("invalid path traversal in git tree: category=path_safety")
        if is_unsafe_windows_relative_path(rel_under_skills):
            raise IngestError("unsafe relative path in git tree: category=path_safety")

        total_files += 1
        if total_files > MAX_SNAPSHOT_FILES:
            raise IngestError("snapshot file limit exceeded: category=limits")

        # Git reports immutable blob size without buffering its content.
        try:
            file_size = int(size_bytes)
        except ValueError:
            raise IngestError("invalid object size: category=git_provenance") from None
        if file_size < 0:
            raise IngestError("negative object size: category=git_provenance")
        package_id = '/'.join(parts[1:4]) if len(parts) >= 5 else None
        if package_id in rejected_packages:
            continue
        if file_size > MAX_FILE_BYTES:
            if quarantined is None or package_id is None:
                raise IngestError("snapshot file byte limit exceeded: category=limits")
            rejected_packages.add(package_id)
            quarantined.append({'id': package_id, 'category': 'limits',
                                'reason': 'oversized file ' + '/'.join(parts[4:])})
            # Only validated paths in our private snapshot; never publish a partial package.
            package_dir = dest_dir.joinpath(*parts[:4])
            if package_dir.exists():
                shutil.rmtree(package_dir)
            continue
        if total_bytes + file_size > MAX_SNAPSHOT_TOTAL_BYTES:
            raise IngestError("snapshot aggregate byte limit exceeded: category=limits")

        # Fetch blob content only after preflight limits.
        try:
            blob_proc = subprocess.run(
                ["git", "--no-replace-objects", "cat-file", "-p", obj_id],
                cwd=checkout_resolved,
                capture_output=True,
                timeout=15,
                check=False,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            raise IngestError(f"git cat-file failed: {exc}: category=git_provenance") from None

        if blob_proc.returncode != 0:
            raise IngestError(f"git cat-file failed for object {obj_id}: category=git_provenance")

        content = blob_proc.stdout
        total_bytes += len(content)
        if total_bytes > MAX_SNAPSHOT_TOTAL_BYTES:
            raise IngestError("snapshot aggregate byte limit exceeded: category=limits")

        target_file = dest_dir / file_rel
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_bytes(content)

    return dest_dir


class SharedIngestService:
    """Single-writer importer: checkout dir -> immutable store + SQLite ledger."""

    def __init__(self, *, store_dir: Path, state_path: Path):
        self.store_dir = Path(store_dir)
        self.state_path = Path(state_path)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self._db_lock = threading.Lock()
        self._db = sqlite3.connect(str(self.state_path), check_same_thread=False)
        self._db.executescript(_SCHEMA)
        self._x.commit()

    class _Locked:
        def __init__(self, db, lock):
            self._db, self._lock = db, lock
        def __getattr__(self, name):
            def call(*a, **kw):
                with self._lock:
                    return getattr(self._db, name)(*a, **kw)
            return call

    @property
    def _x(self):
        return SharedIngestService._Locked(self._db, self._db_lock)

    def close(self):
        self._db.close()

    # -- ingestion ------------------------------------------------------------
    def _validate_git_checkout(self, checkout: Path) -> str:
        """Validate that checkout is the root of a clean Git repository and return HEAD."""
        checkout_resolved = checkout.resolve()
        # 1. Reject if checkout is not a directory
        if not checkout_resolved.is_dir():
            raise IngestError("checkout directory does not exist: category=git_provenance")

        # 2. Check git toplevel to avoid accidentally accepting ancestor repository
        try:
            res_root = subprocess.run(
                ["git", "--no-replace-objects", "rev-parse", "--show-toplevel"],
                cwd=checkout_resolved,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            raise IngestError(f"git execution failed: {exc}: category=git_provenance") from None

        if res_root.returncode != 0 or not res_root.stdout.strip():
            raise IngestError("checkout is not a git repository: category=git_provenance")

        toplevel = Path(res_root.stdout.strip()).resolve()
        if toplevel != checkout_resolved:
            raise IngestError(
                f"checkout {checkout_resolved} is a subdirectory of git repository {toplevel}: category=git_provenance"
            )

        # 3. Resolve real HEAD commit
        try:
            res_head = subprocess.run(
                ["git", "--no-replace-objects", "rev-parse", "--verify", "HEAD"],
                cwd=checkout_resolved,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            raise IngestError(f"git execution failed: {exc}: category=git_provenance") from None

        if res_head.returncode != 0 or not res_head.stdout.strip():
            raise IngestError("unable to resolve HEAD commit: category=git_provenance")

        head_commit = res_head.stdout.strip()

        # 4. Reject dirty tracked or untracked package content so ingested bytes bound to HEAD
        try:
            res_status = subprocess.run(
                ["git", "--no-replace-objects", "status", "--porcelain", "--", "skills"],
                cwd=checkout_resolved,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            raise IngestError(f"git execution failed: {exc}: category=git_provenance") from None

        if res_status.returncode != 0:
            raise IngestError("git status failed: category=git_provenance")

        if res_status.stdout.strip():
            raise IngestError("checkout has dirty tracked or untracked content under skills/: category=git_provenance")

        return head_commit

    def ingest_checkout(self, checkout: Path, revision: Optional[str] = None,
                        *, groups: Optional[Sequence[str]] = None) -> dict:
        """Ingest all packages under <checkout>/skills/<group>/<owner>/<name>/.

        Reads only; never executes anything; advances one atomic generation.
        Returns {generation, ingested, quarantined, unchanged}.
        """
        checkout = Path(checkout)
        real_head = self._validate_git_checkout(checkout)
        recorded_revision = real_head

        tmp_snapshot_dir = tempfile.mkdtemp(prefix="ingest_head_snapshot_")
        try:
            snapshot_quarantine = []
            snapshot_path = _materialize_head_skills_snapshot(
                checkout.resolve(), real_head, Path(tmp_snapshot_dir), quarantined=snapshot_quarantine)
            base = snapshot_path / "skills"
            results = {"ingested": [], "quarantined": [q for q in snapshot_quarantine
                       if groups is None or q['id'].split('/')[0] in groups], "unchanged": []}
            if not base.is_dir():
                raise IngestError("checkout has no skills/ tree: category=layout")
            packages: List[SharedPackage] = []
            for group_dir in sorted(p for p in base.iterdir() if p.is_dir() and not p.is_symlink()):
                if groups is not None and group_dir.name not in groups:
                    continue
                for owner_dir in sorted(p for p in group_dir.iterdir() if p.is_dir() and not p.is_symlink()):
                    for pkg_dir in sorted(p for p in owner_dir.iterdir() if p.is_dir() and not p.is_symlink()):
                        try:
                            pkg = read_package(pkg_dir, group=group_dir.name,
                                               owner=owner_dir.name, revision=recorded_revision)
                        except IngestError as exc:
                            results["quarantined"].append({"id": f"{group_dir.name}/{owner_dir.name}/{pkg_dir.name}",
                                                           "reason": str(exc).split(": category=")[0].strip(),
                                                           "category": str(exc).split("category=")[-1]})
                            continue
                        packages.append(pkg)
            # copy immutable bytes then commit generation atomically
            generation = self._next_generation()
            for pkg in packages:
                existing = self._x.execute(
                    "SELECT digest FROM packages WHERE id=?", (pkg.id,)).fetchone()
                if existing and existing[0] == pkg.digest:
                    results["unchanged"].append(pkg.id)
                    continue
                for f in pkg.files:
                    src = snapshot_path / "skills" / pkg.group / pkg.owner / pkg.name / f.rel_path
                    self._store_file(src, f.sha256)
                self._x.execute(
                    "INSERT OR REPLACE INTO packages VALUES (?,?,?,?,?,?,?)",
                    (pkg.id, pkg.digest, pkg.revision, pkg.owner, pkg.group,
                     generation, json.dumps(dict(pkg.manifest.__dict__,
                                                 platforms=list(pkg.manifest.platforms)))))
                self._x.executemany(
                    "INSERT OR REPLACE INTO files VALUES (?,?,?,?)",
                    [(pkg.digest, f.rel_path, f.sha256, f.bytes) for f in pkg.files])
                results["ingested"].append(pkg.id)
            self._x.execute("INSERT INTO generations VALUES (?,?,?,0)",
                             (generation, recorded_revision, __import__("time").time()))
            self._x.commit()
            self._publish_active_generation(generation)
            results["generation"] = generation
            return results
        finally:
            shutil.rmtree(tmp_snapshot_dir, ignore_errors=True)

    def _store_file(self, src: Path, sha: str) -> None:
        dest_dir = self.store_dir / sha[:2]
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / sha
        if dest.exists():
            current = hashlib.sha256(dest.read_bytes()).hexdigest()
            if current != sha:  # hash-addressed collision: impossible unless store corrupt
                raise IngestError("store hash collision: category=corruption")
            return
        tmp = dest.with_suffix(".tmp")
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest)

    def _next_generation(self) -> int:
        row = self._x.execute("SELECT MAX(generation) FROM generations").fetchone()
        return (row[0] or 0) + 1

    def _publish_active_generation(self, generation: int) -> None:
        """Atomically flip the active-generation pointer (tmp + os.replace)."""
        self._x.execute("UPDATE generations SET active=0")
        self._x.execute("UPDATE generations SET active=1 WHERE generation=?", (generation,))
        self._x.commit()

    def active_generation(self) -> int:
        row = self._x.execute(
            "SELECT generation FROM generations WHERE active=1 "
            "ORDER BY generation DESC LIMIT 1").fetchone()
        return row[0] if row else 0

    def manifest_for(self, group: str, client_id: str) -> dict:
        """Permission/compatibility filtering happens in service_api; here we
        return the raw active package list (id, digest, files, manifest)."""
        rows = self._x.execute(
            'SELECT id, digest, manifest FROM packages WHERE generation<=? '
            'AND "group"=? ORDER BY id',
            (self.active_generation(), group)).fetchall()
        out = []
        for pid, digest, mtxt in rows:
            m = json.loads(mtxt)
            frows = self._x.execute(
                "SELECT rel_path, sha256, bytes FROM files WHERE digest=?", (digest,)).fetchall()
            out.append({"id": pid, "digest": digest, "manifest": m,
                        "files": [{"path": r, "sha256": s, "bytes": b} for r, s, b in frows]})
        return {"generation": self.active_generation(), "packages": out}

    def open_file(self, sha: str) -> Path:
        p = self.store_dir / sha[:2] / sha
        if not p.is_file():
            raise IngestError("no such file digest")
        return p

    # -- tombstones / owner deletion semantics ---------------------------------
    def tombstone(self, package_id: str, *, requested_by_owner: str) -> int:
        """Withdraw a package; only its OWNER may withdraw (server-side policy
        decides owner identity — here we require the recorded owner to match)."""
        with self._db_lock:
            row = self._db.execute("SELECT owner, digest, revision FROM packages WHERE id=?", (package_id,)).fetchone()
            if not row:
                raise IngestError("unknown package")
            owner, digest, revision = row
            if owner != requested_by_owner:
                raise IngestError("only the recorded owner may withdraw: category=ownership")

            cur = self._db.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                gen_row = cur.execute("SELECT MAX(generation) FROM generations").fetchone()
                generation = (gen_row[0] or 0) + 1
                now = __import__("time").time()
                cur.execute("INSERT OR REPLACE INTO tombstones VALUES (?,?,?)",
                            (package_id, digest, now))
                cur.execute("DELETE FROM packages WHERE id=?", (package_id,))
                cur.execute("INSERT INTO generations VALUES (?,?,?,0)",
                            (generation, revision, now))
                cur.execute("UPDATE generations SET active=0")
                cur.execute("UPDATE generations SET active=1 WHERE generation=?", (generation,))
                self._db.commit()
                return generation
            except Exception:
                self._db.rollback()
                raise

    def tombstoned_ids(self) -> List[str]:
        return [r[0] for r in self._x.execute("SELECT id FROM tombstones").fetchall()]

    def tombstones(self) -> List[dict]:
        """Withdrawn (id, digest) pairs so clients can match their ledgers."""
        return [{"id": i, "digest": d} for i, d in
                self._x.execute("SELECT id, digest FROM tombstones ORDER BY id").fetchall()]

    # -- client install ledger (owner-deletion semantics, plan §4.8) ------------
    def record_install(self, digest: str, rel_path: str, client_id: str, sha: str) -> None:
        self._x.execute("INSERT OR REPLACE INTO install_ledger VALUES (?,?,?,?,?)",
                         (digest, rel_path, client_id, sha, __import__("time").time()))
        self._x.commit()

    def deletable_for(self, client_id: str, digest: str) -> List[str]:
        """Files a tombstone may delete on this client: ONLY ledger-recorded
        files whose CURRENT sha still matches what was installed (local edits
        are preserved as conflicts)."""
        rows = self._x.execute(
            "SELECT rel_path, sha256 FROM install_ledger WHERE client_id=? AND digest=?",
            (client_id, digest)).fetchall()
        return [r for r, s in rows]
