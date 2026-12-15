"""Operator-pinned LSP backend commands and build contexts (staging).

Everything here is TRUSTED OPERATOR INPUT, never repository input:
  * backends: fixed absolute executables (+ optional sha256 pins); no free-form args.
  * contexts: per exact "<project_id>/<worktree_id>" key, per backend, sealed by a
    context_sha256 digest over the canonical JSON. A context only describes
    prerequisites (references, defines, SDK/target, crate graph); it is rendered by
    this module into SANITIZED generated files inside the disposable snapshot.
    Repository build files (.csproj/.sln/Directory.Build.*, Cargo.toml/build.rs,
    Package.swift/.sourcekit-lsp) are never copied, parsed or executed.

The config file is optional; without it C#/Rust use source-only generated contexts
and Swift keeps the baseline (no build context) behaviour.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from indexer import Fail

CONFIG_ENV = "CODEINDEX_LSP_CONFIG"
CTX_DIR = "__codeindex_ctx__"
MAX_CONFIG = 1024 * 1024
TOOLS = Path(os.environ.get("CODEINDEX_ROOT", "~/.santawork/code-index")).expanduser() / "tools"

# Defaults are the staged, checksummed artifacts (see language-expansion/lsp/REPORT.md).
DEFAULT_BACKENDS = {
    "csharp": {"dotnet": "/usr/local/share/dotnet/dotnet",
               "server_dll": str(TOOLS / "csharp-ls-0.28.0/tools/net10.0/any/CSharpLanguageServer.dll"),
               "server_dll_sha256": "f941424ca54bc5fbe46db50f6283f3e06cc228696107723a34ec96d33b93c348",
               "version": "csharp-ls 0.28.0", "target_framework": "net10.0"},
    "rust": {"server": str(TOOLS / "rust-analyzer-2026-09-28/rust-analyzer"),
             "server_sha256": "9b5877a14acf82e1d4dc86e5406423a0dd4e7227fa0d9cc6ccf5989946bcccc2",
             "version": "rust-analyzer 0.3.3065-standalone (2026-09-28)"},
    "swift": {"sourcekit_lsp": "/usr/bin/sourcekit-lsp", "swiftc": "/usr/bin/swiftc"},
}
BACKEND_KEYS = {
    "csharp": {"dotnet", "server_dll", "server_dll_sha256", "version", "target_framework"},
    "rust": {"server", "server_sha256", "version"},
    "swift": {"sourcekit_lsp", "swiftc"},
}
HEX64 = re.compile(r"[0-9a-f]{64}")
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]{0,127}")
TFM = re.compile(r"(net[0-9]+\.[0-9]+|netstandard2\.[01]|net4[0-9]{1,2})")
TRIPLE = re.compile(r"[a-z0-9_]+-[a-z0-9_]+-[a-z0-9_.]+")
RUST_CFG = re.compile(r'[A-Za-z_][A-Za-z0-9_]*(="[A-Za-z0-9_.\-]*")?')
EDITIONS = {"2015", "2018", "2021", "2024"}


def _abs(p, what):
    if not isinstance(p, str) or not p.startswith("/") or "\x00" in p or \
            any(x in ("..", ".") for x in p.split("/")):
        raise Fail(409, f"LSP operator config: {what} must be an absolute normalized path")
    return p


def _rel(p, what, allow_empty=False):
    if allow_empty and p == "":
        return p
    if not isinstance(p, str) or not p or p.startswith("/") or "\\" in p or ":" in p or \
            "\x00" in p or any(x in ("", ".", "..") for x in p.split("/")):
        raise Fail(409, f"LSP context: invalid relative {what}")
    return p


def _keys(obj, allowed, required, what):
    if not isinstance(obj, dict):
        raise Fail(409, f"LSP context: {what} must be an object")
    extra = set(obj) - set(allowed)
    missing = set(required) - set(obj)
    if extra or missing:
        raise Fail(409, f"LSP context: {what} keys invalid (extra={sorted(extra)}, "
                        f"missing={sorted(missing)})")


def _strs(v, pat, what):
    if not isinstance(v, list) or len(v) > 256 or \
            not all(isinstance(x, str) and pat.fullmatch(x) for x in v):
        raise Fail(409, f"LSP context: invalid {what}")
    return v


# ------------------------------------------------------------------ config
def load_operator_config(path=None):
    path = path if path is not None else os.environ.get(CONFIG_ENV)
    if not path:
        return {"backends": {}, "contexts": {}}
    _abs(path, CONFIG_ENV)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        raise Fail(409, f"LSP operator config unreadable: {type(e).__name__}") from e
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_CONFIG:
            raise Fail(409, "LSP operator config is not a bounded regular file")
        data = os.read(fd, MAX_CONFIG + 1)
    finally:
        os.close(fd)
    try:
        cfg = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise Fail(409, "LSP operator config is not valid JSON") from e
    validate_config(cfg)
    return cfg


def validate_config(cfg):
    _keys(cfg, {"backends", "contexts"}, {"backends", "contexts"}, "config")
    if not isinstance(cfg["backends"], dict) or not isinstance(cfg["contexts"], dict):
        raise Fail(409, "LSP operator config: backends/contexts must be objects")
    for name, spec in cfg["backends"].items():
        if name not in BACKEND_KEYS:
            raise Fail(409, f"LSP operator config: unknown backend {name!r}")
        _keys(spec, BACKEND_KEYS[name], set(), f"backend {name}")
        for k, v in spec.items():
            if k.endswith("_sha256"):
                if not isinstance(v, str) or not HEX64.fullmatch(v):
                    raise Fail(409, f"LSP operator config: {k} must be 64-hex sha256")
            elif k == "version":
                if not isinstance(v, str) or len(v) > 200:
                    raise Fail(409, "LSP operator config: invalid version label")
            elif k == "target_framework":
                if not isinstance(v, str) or not TFM.fullmatch(v):
                    raise Fail(409, "LSP operator config: invalid target_framework")
            else:
                _abs(v, f"{name}.{k}")
    for key, per in cfg["contexts"].items():
        parts = key.split("/") if isinstance(key, str) else []
        if len(parts) != 2 or not all(NAME.fullmatch(p) for p in parts):
            raise Fail(409, "LSP operator config: context key must be '<project>/<worktree>'")
        if not isinstance(per, dict) or set(per) - {"csharp", "rust", "swift"}:
            raise Fail(409, "LSP operator config: contexts map backend names to contexts")
    return cfg


PIN_FOR = {"server_dll": "server_dll_sha256", "server": "server_sha256"}
MAX_PINNED_BINARY = 512 * 1024 * 1024      # backend executables/DLLs hashed before use
MAX_REFERENCE = 64 * 1024 * 1024           # one operator reference assembly
MAX_REFERENCES_TOTAL = 256 * 1024 * 1024   # all reference copies of one request
REF_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]{0,127}")
REFS_DIR = "references"


def _merged(name, cfg):
    """Defaults overlaid with operator values. A default sha256 pin belongs to the
    default path only: overriding the path without a new pin leaves it unpinned
    (reported as such) instead of attaching an unrelated hash to another binary."""
    spec = dict(DEFAULT_BACKENDS[name])
    over = (cfg or {}).get("backends", {}).get(name, {})
    spec.update(over)
    for path_key, pin_key in PIN_FOR.items():
        if path_key in over and pin_key not in over and \
                over[path_key] != DEFAULT_BACKENDS[name].get(path_key):
            spec.pop(pin_key, None)
    return spec


def _open_abs_pinned(path):
    """Open an absolute operator path without following a symlink in ANY component
    (ancestor swaps cannot redirect it) and without blocking (FIFO/device safe)."""
    _abs(path, "pinned path")
    parts = path.split("/")[1:]
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY,
                       dir_fd=fd)
    finally:
        os.close(fd)


def _identity(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode)


def _check_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise Fail(503, "LSP wall deadline exceeded while verifying pinned files")


def _hash_fd(fd, st, limit, deadline, sink=None):
    """Hash exactly st.st_size bytes of an already-validated regular fd."""
    if st.st_size > limit:
        raise Fail(409, "pinned file exceeds size bound")
    h, n = hashlib.sha256(), 0
    while True:
        _check_deadline(deadline)
        chunk = os.read(fd, min(1 << 20, limit + 1 - n))
        if not chunk:
            break
        n += len(chunk)
        if n > st.st_size or n > limit:
            raise Fail(409, "pinned file changed while being read")
        h.update(chunk)
        if sink is not None:
            sink(chunk)
    if n != st.st_size or _identity(os.fstat(fd)) != _identity(st):
        raise Fail(409, "pinned file changed while being read")
    return h.hexdigest()


def _open_regular(path, limit, what):
    try:
        fd = _open_abs_pinned(path)
    except OSError as e:
        raise Fail(409, f"{what} unavailable (missing, symlinked path or unreadable)") from e
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Fail(409, f"{what} is not a regular file")
        if st.st_size > limit:
            raise Fail(409, f"{what} exceeds size bound")
    except BaseException:
        os.close(fd)
        raise
    return fd, st


_HASH_CACHE = {}


def pinned_file_identity(path, sha256, deadline=None, limit=MAX_PINNED_BINARY):
    """Verify a pinned file by hashing the bytes of a pinned, non-blocking fd. The
    digest is cached only against the full identity (dev/ino/size/mtime/ctime/mode),
    so any replacement or in-place write forces a re-hash. Returns the identity."""
    fd, st = _open_regular(path, limit, "pinned file")
    try:
        key = (path,) + _identity(st)
        digest = _HASH_CACHE.get(key)
        if digest is None:
            digest = _hash_fd(fd, st, limit, deadline)
            if len(_HASH_CACHE) > 64:
                _HASH_CACHE.clear()
            _HASH_CACHE[key] = digest
    finally:
        os.close(fd)
    if digest != sha256:
        raise Fail(409, "sha256 does not match pin")
    return _identity(st)


def _backend_checks(name):
    if name == "csharp":
        return [("dotnet", None), ("server_dll", "server_dll_sha256")]
    if name == "rust":
        return [("server", "server_sha256")]
    return [("sourcekit_lsp", None), ("swiftc", None)]


def verify_backend(name, cfg, deadline=None):
    """Gate for INVOCATION (and status): every pinned file must hash-match. Returns
    {path: identity} for pinned files, used to re-check immediately before exec.
    A known mismatch raises, so the backend is never started."""
    spec = _merged(name, cfg)
    pinned = {}
    for key, pin in _backend_checks(name):
        p = spec[key]
        if pin and spec.get(pin):
            try:
                pinned[p] = pinned_file_identity(p, spec[pin], deadline)
            except Fail as e:
                raise Fail(503, f"LSP backend {name}.{key} failed pin verification: {e.msg}") \
                    from e
        elif not Path(p).is_file():
            raise Fail(503, f"LSP backend {name}.{key} missing")
    return pinned


def recheck_backend(pinned):
    """Cheap identity re-check right before exec (no symlink, same inode/size/times)."""
    for path, ident in pinned.items():
        try:
            fd = _open_abs_pinned(path)
        except OSError as e:
            raise Fail(503, "LSP backend changed after pin verification") from e
        try:
            if _identity(os.fstat(fd)) != ident:
                raise Fail(503, "LSP backend changed after pin verification")
        finally:
            os.close(fd)


def backend_installed(name, cfg):
    """Presence + pinned-hash check (same gate as invocation); never runs the backend."""
    spec = _merged(name, cfg)
    checks = _backend_checks(name)
    out = {"installed": True, "version": spec.get("version"),
           "paths": {k: spec[k] for k, _ in checks},
           "pinned": {k: bool(pin and spec.get(pin)) for k, pin in checks}}
    for key, pin in checks:
        p = spec[key]
        if pin and spec.get(pin):
            try:
                pinned_file_identity(p, spec[pin])
            except Fail as e:
                reason = f"{key} sha256 does not match pin" if "match pin" in e.msg \
                    else f"{key} {e.msg}"
                return dict(out, installed=False, reason=reason)
            except OSError:
                return dict(out, installed=False, reason=f"{key} unreadable")
        elif not Path(p).is_file():
            return dict(out, installed=False, reason=f"{key} missing")
    return out


def backend_spec(name, cfg, home):
    """Fixed command, scrubbed env (no inheritance) and init options."""
    spec = _merged(name, cfg)
    home = Path(home)
    base = {"HOME": str(home), "TMPDIR": str(home), "LANG": "en_US.UTF-8"}
    if name == "csharp":
        dotnet = spec["dotnet"]
        env = dict(base, PATH=str(Path(dotnet).parent) + ":/usr/bin:/bin",
                   DOTNET_ROOT=str(Path(dotnet).parent), DOTNET_CLI_HOME=str(home),
                   NUGET_PACKAGES=str(home / "nuget"), NUGET_HTTP_CACHE_PATH=str(home / "nuget-http"),
                   DOTNET_NOLOGO="1", DOTNET_CLI_TELEMETRY_OPTOUT="1",
                   DOTNET_SKIP_FIRST_TIME_EXPERIENCE="1", DOTNET_ADD_GLOBAL_TOOLS_TO_PATH="0",
                   DOTNET_CLI_UI_LANGUAGE="en", MSBUILDDISABLENODEREUSE="1",
                   ImportDirectoryBuildProps="false", ImportDirectoryBuildTargets="false",
                   ImportDirectoryPackagesProps="false", NuGetAudit="false")
        return {"cmd": [dotnet, spec["server_dll"], "--loglevel", "warning"], "env": env,
                "init_options": {}, "ready": "diagnostics",
                "target_framework": spec.get("target_framework", "net10.0")}
    if name == "rust":
        env = dict(base, PATH="/usr/bin:/bin", CARGO_HOME=str(home / "cargo"),
                   RUSTUP_HOME=str(home / "rustup"), RUSTUP_AUTO_INSTALL="0",
                   RUSTUP_TOOLCHAIN="codeindex-none")
        init = {"cargo": {"buildScripts": {"enable": False}, "autoreload": True,
                          "sysroot": None, "noDeps": True, "allTargets": False},
                "procMacro": {"enable": False, "attributes": {"enable": False}},
                "checkOnSave": False, "check": {"workspace": False},
                "cachePriming": {"enable": False}, "diagnostics": {"enable": False},
                "files": {"watcher": "server"}, "runnables": {"extraEnv": None},
                "rustc": {"source": None}}
        return {"cmd": [spec["server"]], "env": env, "init_options": init, "ready": "quiescent"}
    if name == "swift":
        env = dict(base, PATH="/usr/bin:/bin")
        return {"cmd": [spec["sourcekit_lsp"], "--default-workspace-type", "compilationDatabase"],
                "env": env, "init_options": {}, "ready": "diagnostics", "swiftc": spec["swiftc"]}
    raise Fail(400, "unknown LSP backend")


# ------------------------------------------------------------------ contexts
def context_digest(ctx):
    body = {k: v for k, v in ctx.items() if k != "context_sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def _ref_shape(r):
    _keys(r, {"path", "sha256"}, {"path", "sha256"}, "reference")
    _abs(r["path"], "reference path")
    if not isinstance(r["sha256"], str) or not HEX64.fullmatch(r["sha256"]):
        raise Fail(409, "LSP context: reference sha256 must be 64-hex")
    if not REF_NAME.fullmatch(r["path"].rsplit("/", 1)[-1]):
        raise Fail(409, "LSP context: reference file name must match "
                        "[A-Za-z0-9_][A-Za-z0-9_.-]*")


def _ref(r):
    """Validate a pinned reference: shape, then ONE bounded, non-blocking read of a
    symlink-free regular file whose bytes must hash to the pin. Never reopens."""
    _ref_shape(r)
    fd, st = _open_regular(r["path"], MAX_REFERENCE, "LSP context: pinned reference")
    try:
        actual = _hash_fd(fd, st, MAX_REFERENCE, None)
    except OSError as e:
        raise Fail(409, "LSP context: pinned reference unavailable") from e
    finally:
        os.close(fd)
    if actual != r["sha256"]:
        raise Fail(409, "LSP context: stale reference (sha256 mismatch)")


def reference_copy_path(r):
    """Snapshot-relative path of the private verified copy the compiler consumes."""
    return f"{CTX_DIR}/{REFS_DIR}/{r['sha256']}/{r['path'].rsplit('/', 1)[-1]}"


def reference_copies(ctx):
    if ctx is None or "projects" not in ctx:
        return {}
    return {reference_copy_path(r): r for p in ctx["projects"] for r in p["references"]}


def materialize_references(ctx, root, deadline):
    """Copy each pinned reference into the private snapshot: one pinned, bounded,
    non-blocking read, hashed while copying into an O_EXCL file; mismatch => 409 and
    nothing usable remains. The generated project only names these copies."""
    root = Path(root)
    total = 0
    written = []
    for rel, r in sorted(reference_copies(ctx).items()):
        _check_deadline(deadline)
        fd, st = _open_regular(r["path"], MAX_REFERENCE, "LSP context: pinned reference")
        try:
            total += st.st_size
            if total > MAX_REFERENCES_TOTAL:
                raise Fail(413, "LSP context references exceed total size bound")
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            out = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                def sink(chunk, out=out):
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(out, view):]
                actual = _hash_fd(fd, st, MAX_REFERENCE, deadline, sink)
            finally:
                os.close(out)
            if actual != r["sha256"]:
                dest.unlink()
                raise Fail(409, "LSP context: stale reference (sha256 mismatch)")
            os.chmod(dest, 0o444)
            written.append(rel)
        except OSError as e:
            raise Fail(409, "LSP context: pinned reference unavailable") from e
        finally:
            os.close(fd)
    return written


def _validate_csharp(ctx, manifest, verify_references=True):
    _keys(ctx, {"projects", "generation", "context_sha256", "note"}, {"projects"}, "csharp context")
    projects = ctx["projects"]
    if not isinstance(projects, list) or not 0 < len(projects) <= 64:
        raise Fail(409, "LSP context: csharp projects must be a non-empty list")
    names = [p.get("name") if isinstance(p, dict) else None for p in projects]
    for p in projects:
        _keys(p, {"name", "source_prefixes", "target_framework", "defines", "references",
                  "project_references"},
              {"name", "source_prefixes", "target_framework", "defines", "references",
               "project_references"}, "csharp project")
        if not isinstance(p["name"], str) or not IDENT.fullmatch(p["name"].replace(".", "_")):
            raise Fail(409, "LSP context: invalid csharp project name")
        if not isinstance(p["target_framework"], str) or not TFM.fullmatch(p["target_framework"]):
            raise Fail(409, "LSP context: invalid target_framework")
        _strs(p["defines"], IDENT, "defines")
        if not isinstance(p["source_prefixes"], list) or not p["source_prefixes"]:
            raise Fail(409, "LSP context: source_prefixes required")
        for s in p["source_prefixes"]:
            _rel(s, "source prefix", allow_empty=True)
        if not isinstance(p["references"], list) or len(p["references"]) > 512:
            raise Fail(409, "LSP context: invalid references")
        for r in p["references"]:
            _ref(r) if verify_references else _ref_shape(r)
        if not isinstance(p["project_references"], list) or \
                any(x not in names or x == p["name"] for x in p["project_references"]):
            raise Fail(409, "LSP context: project_references must name other projects")
    if len(set(names)) != len(names):
        raise Fail(409, "LSP context: duplicate csharp project names")


def _validate_rust(ctx, manifest, verify_references=True):
    _keys(ctx, {"crates", "generation", "context_sha256", "note"}, {"crates"}, "rust context")
    crates = ctx["crates"]
    if not isinstance(crates, list) or not 0 < len(crates) <= 256:
        raise Fail(409, "LSP context: rust crates must be a non-empty list")
    names = []
    for c in crates:
        _keys(c, {"name", "root_module", "edition", "deps", "cfg"},
              {"name", "root_module", "edition", "deps", "cfg"}, "rust crate")
        if not isinstance(c["name"], str) or not IDENT.fullmatch(c["name"]):
            raise Fail(409, "LSP context: invalid crate name")
        _rel(c["root_module"], "root_module")
        if not c["root_module"].endswith(".rs") or c["root_module"] not in manifest:
            raise Fail(409, "LSP context: root_module not in accepted manifest (stale context)")
        if c["edition"] not in EDITIONS:
            raise Fail(409, "LSP context: invalid edition")
        _strs(c["cfg"], RUST_CFG, "cfg")
        names.append(c["name"])
    for c in crates:
        if not isinstance(c["deps"], list) or any(d not in names or d == c["name"] for d in c["deps"]):
            raise Fail(409, "LSP context: unknown crate dependency")
    if len(set(names)) != len(names):
        raise Fail(409, "LSP context: duplicate crate names")


def _validate_swift(ctx, manifest, verify_references=True):
    keys = {"module_name", "sdk", "target", "defines", "source_prefixes",
            "framework_search_paths", "parse_as_library", "index"}
    _keys(ctx, keys | {"generation", "context_sha256", "note"}, keys, "swift context")
    if not isinstance(ctx["module_name"], str) or not IDENT.fullmatch(ctx["module_name"]):
        raise Fail(409, "LSP context: invalid module_name")
    _abs(ctx["sdk"], "sdk")
    if not isinstance(ctx["target"], str) or not TRIPLE.fullmatch(ctx["target"]):
        raise Fail(409, "LSP context: invalid target triple")
    _strs(ctx["defines"], IDENT, "defines")
    if not isinstance(ctx["source_prefixes"], list) or not ctx["source_prefixes"]:
        raise Fail(409, "LSP context: source_prefixes required")
    for s in ctx["source_prefixes"]:
        _rel(s, "source prefix", allow_empty=True)
    if not isinstance(ctx["framework_search_paths"], list):
        raise Fail(409, "LSP context: invalid framework_search_paths")
    for p in ctx["framework_search_paths"]:
        _abs(p, "framework search path")
    if type(ctx["parse_as_library"]) is not bool:
        raise Fail(409, "LSP context: parse_as_library must be boolean")
    if ctx["index"] not in ("none", "typecheck"):
        raise Fail(409, "LSP context: index must be 'none' or 'typecheck'")


VALIDATORS = {"csharp": _validate_csharp, "rust": _validate_rust, "swift": _validate_swift}


def select_context(cfg, project_id, worktree_id, backend, manifest, generation,
                   verify_references=True):
    """Return the sealed, validated context for exactly this scope, or None.
    verify_references=False checks reference shape only; the adapter then verifies
    and copies the bytes after slot admission under the wall deadline
    (materialize_references)."""
    ctx = cfg.get("contexts", {}).get(f"{project_id}/{worktree_id}", {}).get(backend)
    if ctx is None:
        return None
    if not isinstance(ctx, dict) or not isinstance(ctx.get("context_sha256"), str) or \
            ctx["context_sha256"] != context_digest(ctx):
        raise Fail(409, "LSP context digest missing or mismatched (not operator-sealed)")
    if "generation" in ctx and ctx["generation"] != generation:
        raise Fail(409, "LSP context is stale: pinned to another source generation")
    VALIDATORS[backend](ctx, manifest, verify_references)
    return ctx


def _under(rel, prefix):
    return prefix == "" or rel == prefix or rel.startswith(prefix + "/")


def require_covered(backend, ctx, rel):
    if ctx is None:
        return
    prefixes = [s for p in ctx["projects"] for s in p["source_prefixes"]] \
        if backend == "csharp" else ctx.get("source_prefixes", [""])
    if backend == "rust":
        return
    if not any(_under(rel, p) for p in prefixes):
        raise Fail(409, "requested file is not covered by the pinned LSP context")


def check_no_collision(manifest_paths, generated_paths):
    files = set(manifest_paths)
    dirs = {"/".join(p.split("/")[:i]) for p in files for i in range(1, p.count("/") + 1)}
    for p in files:
        if p == CTX_DIR or p.startswith(CTX_DIR + "/"):
            raise Fail(409, "source path collides with generated LSP context directory")
    for g in generated_paths:
        gdirs = {"/".join(g.split("/")[:i]) for i in range(1, g.count("/") + 1)}
        if g in files or g in dirs or gdirs & files:
            raise Fail(409, "source path collides with generated LSP context file")


# ------------------------------------------------------------------ renderers
_MSBUILD_SPECIAL = "%$@';?*()"


def msbuild_escape(value):
    """MSBuild-escape (%XX) every character MSBuild would interpret in item specs and
    metadata/property values: % $ @ ' ; ? * ( ). Prevents property/item/metadata
    expansion, list splitting and wildcard globbing. XML escaping is applied after."""
    return "".join("%%%02X" % ord(c) if c in _MSBUILD_SPECIAL else c for c in value)


def _xattr(value):
    return quoteattr(msbuild_escape(value))


def _xtext(value):
    return escape(msbuild_escape(value))


def _csproj(name, tfm, defines, compile_rels, refs, proj_refs):
    up = "../../"
    lines = ['<Project Sdk="Microsoft.NET.Sdk">', "  <PropertyGroup>",
             f"    <TargetFramework>{_xtext(tfm)}</TargetFramework>",
             f"    <AssemblyName>{_xtext(name)}</AssemblyName>",
             "    <OutputType>Library</OutputType>",
             "    <EnableDefaultItems>false</EnableDefaultItems>",
             "    <ImplicitUsings>disable</ImplicitUsings>",
             "    <Nullable>disable</Nullable>",
             "    <RunAnalyzers>false</RunAnalyzers>",
             "    <EnableNETAnalyzers>false</EnableNETAnalyzers>",
             "    <GenerateAssemblyInfo>false</GenerateAssemblyInfo>",
             "    <GenerateTargetFrameworkAttribute>false</GenerateTargetFrameworkAttribute>",
             "    <DisableImplicitNuGetFallbackFolder>true</DisableImplicitNuGetFallbackFolder>",
             "    <NuGetAudit>false</NuGetAudit>",
             "    <AllowUnsafeBlocks>true</AllowUnsafeBlocks>",
             "    <LangVersion>latest</LangVersion>",
             f"    <DefineConstants>{escape(';'.join(msbuild_escape(d) for d in defines))}</DefineConstants>",
             "  </PropertyGroup>", "  <ItemGroup>"]
    lines += [f"    <Compile Include={_xattr(up + r)} />" for r in compile_rels]
    for r in refs:
        # The compiler consumes ONLY the private verified copy (materialize_references),
        # never the mutable operator path.
        stem = Path(r["path"]).stem
        lines += [f"    <Reference Include={_xattr(stem)}>",
                  f"      <HintPath>{_xtext('../' + reference_copy_path(r)[len(CTX_DIR) + 1:])}"
                  "</HintPath>", "      <Private>false</Private>",
                  "    </Reference>"]
    lines += [f"    <ProjectReference Include={_xattr('../' + p + '/' + p + '.csproj')} />"
              for p in proj_refs]
    lines += ["  </ItemGroup>", "</Project>", ""]
    return "\n".join(lines)


NUGET_OFFLINE = ('<?xml version="1.0" encoding="utf-8"?>\n<configuration>\n'
                 '  <packageSources>\n    <clear />\n  </packageSources>\n'
                 '  <disabledPackageSources>\n    <clear />\n  </disabledPackageSources>\n'
                 '</configuration>\n')


def render_csharp(ctx, cs_paths, default_tfm):
    # Generated projects have no PackageReferences; the cleared feed list additionally
    # means any implicit restore can never reach a network package source.
    if ctx is None:
        return {f"{CTX_DIR}/CodeIndexSource/CodeIndexSource.csproj":
                _csproj("CodeIndexSource", default_tfm, [], sorted(cs_paths), [], []),
                f"{CTX_DIR}/NuGet.Config": NUGET_OFFLINE}
    out, claimed = {f"{CTX_DIR}/NuGet.Config": NUGET_OFFLINE}, set()
    for p in ctx["projects"]:
        mine = sorted(r for r in cs_paths if r not in claimed and
                      any(_under(r, s) for s in p["source_prefixes"]))
        claimed.update(mine)
        out[f"{CTX_DIR}/{p['name']}/{p['name']}.csproj"] = _csproj(
            p["name"], p["target_framework"], p["defines"], mine, p["references"],
            p["project_references"])
    return out


def render_rust(ctx, rs_paths):
    if ctx is None:
        roots = sorted(p for p in rs_paths if Path(p).name in ("lib.rs", "main.rs")
                       and Path(p).parent.name == "src")
        crates = [{"root_module": r, "edition": "2021", "deps": [], "cfg": [],
                   "display_name": re.sub(r"[^A-Za-z0-9_]", "_", str(Path(r).parent.parent)
                                          if str(Path(r).parent.parent) != "." else "crate"),
                   "is_workspace_member": True} for r in roots]
    else:
        idx = {c["name"]: i for i, c in enumerate(ctx["crates"])}
        crates = [{"root_module": c["root_module"], "edition": c["edition"],
                   "deps": [{"crate": idx[d], "name": d} for d in c["deps"]],
                   "cfg": list(c["cfg"]), "display_name": c["name"], "is_workspace_member": True}
                  for c in ctx["crates"]]
    return {"rust-project.json": json.dumps({"crates": crates}, indent=1)}


def swift_flags(ctx, root, home, swiftc):
    root = Path(root)
    args = [swiftc, "-module-name", ctx["module_name"], "-sdk", ctx["sdk"],
            "-target", ctx["target"], "-module-cache-path", str(Path(home) / "module-cache")]
    if ctx["parse_as_library"]:
        args.append("-parse-as-library")
    args += ["-D" + d for d in ctx["defines"]]
    for f in ctx["framework_search_paths"]:
        args += ["-F", f]
    return args


def render_swift(ctx, manifest_paths, root, home, swiftc):
    root = Path(root)
    files = [str(root / p) for p in sorted(manifest_paths)
             if p.endswith(".swift") and Path(p).name != "Package.swift"
             and any(_under(p, s) for s in ctx["source_prefixes"])]
    store = str(root / CTX_DIR / "index-store")
    base = swift_flags(ctx, root, home, swiftc) + ["-index-store-path", store]
    cc = [{"directory": str(root), "file": f, "arguments": base + files} for f in files]
    argv = None
    if ctx["index"] == "typecheck":
        argv = [base[0], "-typecheck"] + base[1:] + files
    return {"compile_commands.json": json.dumps(cc, indent=1)}, argv
