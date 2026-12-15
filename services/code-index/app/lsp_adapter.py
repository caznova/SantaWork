"""Read-only LSP prototype: verified disposable source snapshots, one-shot processes.
No original config/build files, no persistent process pool, no OS sandbox claim.

Staging extension: C# (csharp-ls) and Rust (rust-analyzer) routes plus an explicit,
operator-sealed per-project/worktree build context (lsp_context.py) for C#/Rust/Swift.
Contexts are rendered into sanitized generated files inside the snapshot; repository
build files are never copied or executed. Without a context, Python/TS/Swift behave
exactly as before and C#/Rust use source-only generated workspaces.
"""
from __future__ import annotations
import hashlib
import json
import os
import re
import select
import signal
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlparse, unquote
from indexer import Fail
import lsp_context as _ctx

TOOLS = Path(os.environ.get("CODEINDEX_ROOT", "~/.santawork/code-index")).expanduser() / "tools"
NODE = TOOLS / "node-v22.14.0-darwin-arm64/bin/node"
NPM = TOOLS / "ls/node_modules"
LSP_SERVERS = {
    "swift": {"cmd": ["/usr/bin/sourcekit-lsp"]},
    "typescript": {"cmd": [str(NODE), str(NPM / "typescript-language-server/lib/cli.mjs"), "--stdio"]},
    "python": {"cmd": [str(NODE), str(NPM / "pyright/langserver.index.js"), "--stdio"]},
}
LANG = {".swift": ("swift", "swift"), ".py": ("python", "python"),
        ".ts": ("typescript", "typescript"), ".mts": ("typescript", "typescript"),
        ".cts": ("typescript", "typescript"), ".tsx": ("typescript", "typescriptreact"),
        ".js": ("typescript", "javascript"), ".mjs": ("typescript", "javascript"),
        ".cjs": ("typescript", "javascript"), ".jsx": ("typescript", "javascriptreact"),
        ".cs": ("csharp", "csharp"), ".rs": ("rust", "rust")}
MAX_FILE = 8 * 1024 * 1024
MAX_SNAPSHOT = 64 * 1024 * 1024
MAX_FILES = 10000
MAX_RESPONSE = 8 * 1024 * 1024
SLOTS = threading.BoundedSemaphore(2)
# One budget, three slices. WALL_TIMEOUT_S is when the ANSWER must exist:
# backend work (snapshot, spawn, initialize, readiness, the request) stops
# CLEANUP_RESERVE_S earlier so kill/reap (<=3s) + temp-snapshot deletion +
# serialization still land inside the wall, and the client budget
# (WALL + 5s, mods/claude-mod/src/index.ts) always outlasts us. Before this split
# the deadline only governed the LSP connection - pre/post work was uncounted,
# so a cold C# answer could pass the client's 40s and time out blind.
WALL_TIMEOUT_S = 35
CLEANUP_RESERVE_S = 5
READY_WAIT_MAX_S = 25
# Per-language readiness budgets (project load until the readiness signal).
# Measured on remote host (cold one-shot): spawn 0.003s, initialize 0.44s,
# load-to-first-diagnostics 2.7s, request 0.02s - but ~17s readiness has
# been observed under load/cold caches, so csharp/rust get 22s: still inside
# the 30s backend deadline with >5s left for the request itself.
READY_WAIT_MAX_S_BY_BACKEND = {"csharp": 22, "rust": 22, "swift": 15}
# Sent with every {ready: False} answer; the CLI waits this long, retries
# once (the failed attempt already paged in the toolchain), then gives up.
RETRY_AFTER_S = 2
READY_EVENTS = ("experimental/serverStatus", "$/progress", "textDocument/publishDiagnostics")
EXCLUDED_NAMES = ("Package.swift", "setup.py", "conftest.py", "build.rs")
LIMITATION = ("Verified source-only disposable snapshot; no original dependencies, project configs "
              "or build context. Swift navigation may be empty. Empty results do not prove absence. "
              "Processes are not OS-sandboxed; original mirror is not their workspace.")
STAGING_LIMITATION = {
    "csharp": ("Staging C# via csharp-ls over a verified source snapshot with a GENERATED, sanitized "
               "SDK project (no repo .csproj/.sln/Directory.Build.*, analyzers, source generators, "
               "package restore or custom targets). Without an operator context there are no "
               "external references or defines; Unity/engine symbols and #if regions may be empty. "
               "Empty results do not prove absence. Not OS-sandboxed."),
    "rust": ("Staging Rust via rust-analyzer over a verified source snapshot with a GENERATED "
             "rust-project.json (no Cargo metadata, build.rs, proc macros, sysroot or check). "
             "Without an operator context each src/lib.rs|main.rs is an isolated crate with no deps or "
             "cfgs; macro-generated items and external crates are unresolved. Empty results do not "
             "prove absence. Not OS-sandboxed."),
    "swift": ("Operator-sealed Swift build context: generated compile_commands.json and an optional "
              "swiftc -typecheck index pass over snapshot sources only (no Package.swift, SwiftPM "
              "plugins, Xcode project or repo scripts). Toolchain-provided macro plugins may load. "
              "Empty results do not prove absence. Not OS-sandboxed."),
}

class LspError(Exception):
    pass


class LspDeadlineError(LspError):
    """The backend wall deadline fired (vs a protocol/process failure).
    Before a successful readiness signal this means 'still loading' and
    _run answers {ready: False}; after readiness it stays a 503."""


class LspCleanupError(LspError):
    """Owned process group could not be proven killed/reaped. Never swallowed."""


def _kill_reap_group(proc, streams=(), reap_timeout=3.0):
    """SIGKILL the whole owned process group, reap the leader (bounded) and close
    `streams` in a finally, on every path. Raises LspCleanupError when the group
    cannot be proven gone; streams are closed regardless.

    macOS killpg() returns EPERM for a group whose only member is an exited but
    unreaped leader (zombie). EPERM is therefore not treated as success: the
    leader is reaped first and the group re-signalled; only ESRCH proves it gone.
    """
    pgid = proc.pid
    problems = []
    try:
        group_unproven = False
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError as e:
            group_unproven = True
            problems.append("killpg(%d) denied: %s" % (pgid, e))
        except OSError as e:
            group_unproven = True
            problems.append("killpg(%d) failed: %s" % (pgid, e))
        if proc.poll() is None:
            try:
                proc.kill()  # leader at least, even when group signalling failed
            except ProcessLookupError:
                pass
            except OSError as e:
                problems.append("kill(%d) failed: %s" % (pgid, e))
        try:
            proc.wait(timeout=reap_timeout)
        except subprocess.TimeoutExpired:
            problems.append("leader %d not reaped within %.1fs" % (pgid, reap_timeout))
            raise LspCleanupError("; ".join(problems)) from None
        if group_unproven:
            # Leader reaped: re-signal remaining members until the group is gone.
            limit = time.monotonic() + 1.0
            last = None
            while True:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    last = None
                    break
                except OSError as e:
                    last = e
                else:
                    last = None
                    break  # live members existed; SIGKILL delivered
                if time.monotonic() >= limit:
                    break
                time.sleep(0.02)
            if last is not None:
                problems.append("process group %d not proven gone after reap: %s" % (pgid, last))
                raise LspCleanupError("; ".join(problems))
            # Initial EPERM resolved by reap (zombie-only group); other errors stay reported.
            problems = [m for m in problems if " denied: " not in m]
        if problems:
            raise LspCleanupError("; ".join(problems))
    finally:
        for s in streams:
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass


def _stop_preserving(conn, primary):
    """Stop `conn`; a cleanup failure never masks the primary exception."""
    try:
        conn.stop()
    except LspCleanupError as e:
        if primary is None:
            raise
        primary.lsp_cleanup_error = e
        if hasattr(primary, "add_note"):
            primary.add_note("LSP cleanup also failed: %s" % e)


def _lang_for(rel):
    return LANG.get(Path(rel).suffix.lower(), (None, None))


def _safe_rel(rel):
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel or ":" in rel:
        raise Fail(400, "invalid relative path")
    if rel.startswith("/") or any(p in ("", ".", "..") for p in rel.split("/")):
        raise Fail(400, "invalid relative path components")
    return rel


def _open_root(path):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise Fail(409, "invalid mirror root")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_pinned(rootfd, rel):
    _safe_rel(rel)
    fd = os.dup(rootfd)
    try:
        parts = rel.split("/")
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        filefd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            st = os.fstat(filefd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE:
                raise Fail(413, "LSP source is not a bounded regular file")
            buf = bytearray()
            while len(buf) <= MAX_FILE:
                chunk = os.read(filefd, min(65536, MAX_FILE + 1 - len(buf)))
                if not chunk:
                    return bytes(buf)
                buf.extend(chunk)
            raise Fail(413, "LSP file too large")
        finally:
            os.close(filefd)
    finally:
        os.close(fd)


def _position(text, args):
    line, col = args.get("line"), args.get("col_utf16")
    if type(line) is not int or type(col) is not int or line < 1 or col < 0:
        raise Fail(400, "line must be positive integer; col_utf16 nonnegative integer")
    lines = text.split("\n")
    if line > len(lines):
        raise Fail(400, "line out of range")
    allowed, n = {0}, 0
    for ch in lines[line - 1].rstrip("\r"):
        n += 2 if ord(ch) > 0xffff else 1
        allowed.add(n)
    if col not in allowed:
        raise Fail(400, "col_utf16 out of range or inside surrogate pair")
    return {"line": line - 1, "character": col}


class _LspConn:
    def __init__(self, cmd, root, env=None, init_options=None, config_reply=None,
                 extra_capabilities=False):
        self.cmd, self.root = cmd, Path(root)
        self.extra_capabilities = extra_capabilities
        self.env, self.init_options = env, init_options
        self.config_reply = config_reply
        self.proc = None
        self.seq = 0
        self.buffer = bytearray()
        self.deadline = time.monotonic() + WALL_TIMEOUT_S
        self.events = []

    def _remaining(self):
        t = self.deadline - time.monotonic()
        if t <= 0:
            raise LspDeadlineError("LSP wall deadline exceeded")
        return t

    def _send(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        data = memoryview(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        fd = self.proc.stdin.fileno()
        while data:
            if not select.select([], [fd], [], self._remaining())[1]:
                raise LspDeadlineError("LSP write timeout")
            try:
                n = os.write(fd, data[:65536])
                data = data[n:]
            except BlockingIOError:
                continue

    def _receive(self):
        fd = self.proc.stdout.fileno()
        while True:
            self._remaining()
            pos = self.buffer.find(b"\r\n\r\n")
            if pos >= 0:
                if pos > 4096:
                    raise LspError("oversize LSP header")
                match = re.search(br"(?im)^Content-Length:\s*(\d+)\s*$", bytes(self.buffer[:pos]))
                if not match:
                    raise LspError("missing Content-Length")
                n = int(match[1])
                if n > MAX_RESPONSE:
                    raise LspError("oversize LSP response")
                end = pos + 4 + n
                if len(self.buffer) >= end:
                    msg = json.loads(self.buffer[pos + 4:end])
                    del self.buffer[:end]
                    if not isinstance(msg, dict):
                        raise LspError("invalid LSP message")
                    return msg
            elif len(self.buffer) > 4096:
                raise LspError("oversize LSP header")
            if not select.select([fd], [], [], self._remaining())[0]:
                raise LspDeadlineError("LSP read timeout")
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                raise LspError("language server closed stdout")
            self.buffer.extend(chunk)

    def notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method, params):
        self.seq += 1
        rid = self.seq
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            m = self._receive()
            if m.get("id") == rid and ("result" in m or "error" in m):
                if "error" in m:
                    raise LspError("backend RPC error")
                return m.get("result")
            self._handle(m)

    def _handle(self, m):
        if "method" in m and "id" in m:
            if m["method"] == "workspace/configuration":
                items = (m.get("params") or {}).get("items", [])
                result = [self.config_reply if self.config_reply is not None else {}
                          for _ in items]
                self._send({"jsonrpc": "2.0", "id": m["id"], "result": result})
            elif m["method"] in ("client/registerCapability", "window/workDoneProgress/create"):
                self._send({"jsonrpc": "2.0", "id": m["id"], "result": None})
            else:
                self._send({"jsonrpc": "2.0", "id": m["id"], "error": {
                    "code": -32601, "message": "client method disabled"}})
        elif m.get("method") in READY_EVENTS and len(self.events) < 256:
            p = m.get("params") if isinstance(m.get("params"), dict) else {}
            v = p.get("value") if isinstance(p.get("value"), dict) else {}
            self.events.append({"method": m["method"], "uri": p.get("uri"),
                                "quiescent": p.get("quiescent"), "kind": v.get("kind")})

    def wait_ready(self, mode, uri, max_s=None):
        """Bounded readiness wait driven by real server notifications."""
        if mode is None:
            return {"mode": "none", "ready": None}
        cap = READY_WAIT_MAX_S if max_s is None else max_s
        limit = min(self.deadline - 3, time.monotonic() + cap)
        t0, seen_end = time.monotonic(), False
        while time.monotonic() < limit:
            for e in self.events:
                if mode == "quiescent" and e["method"] == "experimental/serverStatus" \
                        and e["quiescent"]:
                    return {"mode": mode, "ready": True, "waited_s": round(time.monotonic() - t0, 3)}
                if e["method"] == "$/progress" and e["kind"] == "end":
                    seen_end = True
                if mode == "diagnostics" and e["method"] == "textDocument/publishDiagnostics" \
                        and e["uri"] == uri:
                    return {"mode": mode, "ready": True, "waited_s": round(time.monotonic() - t0, 3)}
            self.events.clear()
            saved = self.deadline
            self.deadline = limit
            try:
                self._handle(self._receive())
            except LspError:
                if time.monotonic() >= limit:
                    break
                raise
            finally:
                self.deadline = saved
        return {"mode": mode, "ready": False, "progress_end_seen": seen_end,
                "waited_s": round(time.monotonic() - t0, 3)}

    def start(self):
        home = self.root / ".lsp-home"
        home.mkdir(exist_ok=True)
        env = self.env if self.env is not None else {
            "PATH": str(NODE.parent) + ":/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(home)}
        self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0, cwd=str(self.root), start_new_session=True,
            env=env)
        os.set_blocking(self.proc.stdin.fileno(), False)
        os.set_blocking(self.proc.stdout.fileno(), False)
        caps = {"general": {"positionEncodings": ["utf-16"]},
                "workspace": {"configuration": True},
                "textDocument": {"hover": {"contentFormat": ["plaintext"]}}}
        if self.extra_capabilities:
            caps["window"] = {"workDoneProgress": True}
            caps["experimental"] = {"serverStatusNotification": True}
        self.request("initialize", {"processId": os.getpid(), "rootUri": self.root.as_uri(),
            "workspaceFolders": [{"uri": self.root.as_uri(), "name": "verified-source"}],
            "capabilities": caps,
            "initializationOptions": self.init_options if self.init_options is not None
            else {"disableAutomaticTypingAcquisition": True}})
        self.notify("initialized", {})

    def stop(self):
        """Idempotent: kill whole group, bounded reap, close pipes on every path."""
        if self.proc is None:
            return
        _kill_reap_group(self.proc, (self.proc.stdin, self.proc.stdout))


def tool_status(pr, ready):
    backends = {k: {"installed": all(Path(p).is_file() for p in v["cmd"] if not p.startswith("--")),
                    "limitation": LIMITATION} for k, v in LSP_SERVERS.items()}
    out = {"project_id": pr.project_id, "worktree_id": pr.worktree_id,
        "generation": (ready or {}).get("generation"), "lifecycle": "one-shot, max 2 concurrent",
        "backends": backends,
        "note": "Binary presence only, not proof of backend readiness",
        "bounds": {"wall_timeout_s": WALL_TIMEOUT_S, "admission_timeout_s": 1,
                   "backend_deadline_s": WALL_TIMEOUT_S - CLEANUP_RESERVE_S,
                   "cleanup_reserve_s": CLEANUP_RESERVE_S,
                   "max_file_bytes": MAX_FILE, "max_snapshot_bytes": MAX_SNAPSHOT,
                   "ready_wait_max_s": READY_WAIT_MAX_S,
                   "ready_wait_max_s_by_backend": READY_WAIT_MAX_S_BY_BACKEND,
                   "retry_after_s": RETRY_AFTER_S}}
    try:
        cfg = _ctx.load_operator_config()
    except Fail as e:
        out["operator_config_error"] = e.msg
        cfg = None
    scope = ((cfg or {}).get("contexts") or {}).get(f"{pr.project_id}/{pr.worktree_id}", {})
    for name in ("csharp", "rust"):
        st = _ctx.backend_installed(name, cfg) if cfg is not None else {
            "installed": False, "reason": "operator config invalid"}
        st.update(stage="staging", working="not probed by lsp_status",
                  build_context="operator-context" if name in scope else "source-only",
                  limitation=STAGING_LIMITATION[name])
        backends[name] = st
    backends["swift"]["build_context"] = "operator-context" if "swift" in scope else "source-only"
    if "swift" in scope:
        backends["swift"]["context_limitation"] = STAGING_LIMITATION["swift"]
    return out


def _uri_rel(path, root, manifest):
    rel = Path(path).relative_to(root).as_posix()
    _safe_rel(rel)
    if rel not in manifest:
        raise ValueError()
    return rel


def _locations(result, root, manifest, raw_uri_fallback=False):
    """raw_uri_fallback (staged backends only): some servers (csharp-ls) emit file
    URIs without percent-encoding a literal '%'. Accept the raw reading only when it
    is the single manifest match; ambiguous or unknown readings are dropped/counted."""
    out, dropped = [], 0
    items = [result] if isinstance(result, dict) else (result or [])
    for item in items:
        if not isinstance(item, dict):
            continue
        u = urlparse(item.get("targetUri") or item.get("uri", ""))
        try:
            if u.scheme != "file" or u.netloc not in ("", "localhost"):
                raise ValueError()
            readings = [unquote(u.path)]
            if raw_uri_fallback and "%" in u.path:
                readings.append(u.path)
            found = set()
            for reading in readings:
                try:
                    found.add(_uri_rel(reading, root, manifest))
                except (ValueError, Fail):
                    pass
            if len(found) != 1:
                raise ValueError()
            rel = found.pop()
        except (ValueError, Fail):
            dropped += 1
            continue
        rng = item.get("targetSelectionRange") or item.get("range") or item.get("targetRange") or {}
        s, e = rng.get("start", {}), rng.get("end", {})
        out.append({"path": rel, "start_line": s.get("line", 0) + 1,
                    "start_col_utf16": s.get("character", 0), "end_line": e.get("line", 0) + 1,
                    "end_col_utf16": e.get("character", 0), "file_sha256": manifest[rel]})
        if len(out) >= 100:
            break
    return out, dropped


STAGED = ("csharp", "rust", "swift")


_IDENT_CATS = {"Lu", "Ll", "Lt", "Lm", "Lo", "Nl", "Nd", "Mn", "Mc", "Pc", "Cf"}


def _is_ident_char(ch):
    """Unicode identifier character (letters, digits, marks, connectors, format chars
    as in C#/Swift/Rust identifier grammars). Emoji/punctuation/space are not."""
    return ch == "_" or unicodedata.category(ch) in _IDENT_CATS


def _ident_at(text, pos):
    """Identifier (UTF-16 addressed) covering the request position, or None."""
    line = text.split("\n")[pos["line"]].rstrip("\r")
    idx = _u16_to_index(line, pos["character"])
    if idx is None:
        return None
    if (idx >= len(line) or not _is_ident_char(line[idx])) and idx > 0 \
            and _is_ident_char(line[idx - 1]):
        idx -= 1
    if idx >= len(line) or not _is_ident_char(line[idx]):
        return None
    a = b = idx
    while a > 0 and _is_ident_char(line[a - 1]):
        a -= 1
    while b < len(line) and _is_ident_char(line[b]):
        b += 1
    return line[a:b]


def _u16_to_index(line, col):
    units = 0
    for i, ch in enumerate(line):
        if units == col:
            return i
        units += 2 if ord(ch) > 0xffff else 1
    return len(line) if units == col else None


def _u16_len(s):
    return len(s.encode("utf-16-le")) // 2


def _token_at(line, i, name):
    """`name` occurs at code-point index i as a WHOLE identifier token (not a prefix
    or suffix of a longer identifier)."""
    if i is None or not name or not line.startswith(name, i):
        return False
    if i > 0 and _is_ident_char(line[i - 1]):
        return False
    j = i + len(name)
    return not (j < len(line) and _is_ident_char(line[j]))


def _utf8_col_to_index(line, b):
    raw = line.encode("utf-8")
    if not isinstance(b, int) or not 0 <= b <= len(raw):
        return None
    try:
        return len(raw[:b].decode("utf-8"))
    except UnicodeDecodeError:
        return None


def _check_positions(locs, root, name, allow_utf8_fix):
    """Verify that each location points at the whole identifier `name` in the snapshot
    text. SourceKit's index reports UTF-8 byte columns for some results; when the
    UTF-16 reading does not match but the UTF-8 reading of BOTH ends decodes on
    character boundaries and the start is the whole identifier, convert and label it.
    Anything else is labelled unverified and left untouched. Nothing is dropped."""
    cache = {}
    for loc in locs:
        if not name:
            loc["position_check"] = "unverified"
            continue
        if loc["path"] not in cache:
            cache[loc["path"]] = (root / loc["path"]).read_text("utf-8").split("\n")
        lines = cache[loc["path"]]
        sl, el = loc["start_line"], loc["end_line"]
        if not (0 < sl <= len(lines) and 0 < el <= len(lines)) or el < sl:
            loc["position_check"] = "unverified"
            continue
        line = lines[sl - 1].rstrip("\r")
        if _token_at(line, _u16_to_index(line, loc["start_col_utf16"]), name):
            loc["position_check"] = "verified"
            continue
        if allow_utf8_fix:
            i = _utf8_col_to_index(line, loc["start_col_utf16"])
            end_line = lines[el - 1].rstrip("\r")
            j = _utf8_col_to_index(end_line, loc["end_col_utf16"])
            if _token_at(line, i, name) and j is not None and (el > sl or j >= i):
                loc["start_col_utf16"] = _u16_len(line[:i])
                loc["end_col_utf16"] = _u16_len(end_line[:j])
                loc["position_check"] = "corrected_utf8_to_utf16"
                continue
        loc["position_check"] = "unverified"


def _bounded_run(argv, cwd, env, budget):
    """Run a fixed operator-configured command in its own process group with a hard
    wall budget; kill/reap the whole group on any exit path."""
    t0 = time.monotonic()
    proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    primary = None
    try:
        rc = proc.wait(timeout=max(0.1, budget))
        status = "ok" if rc == 0 else "failed"
    except subprocess.TimeoutExpired:
        rc, status = None, "timeout"
    except BaseException as e:
        primary = e
        raise
    finally:
        try:
            _kill_reap_group(proc)
        except LspCleanupError as e:
            if primary is None:
                raise
            primary.lsp_cleanup_error = e
    return {"status": status, "rc": rc, "elapsed_s": round(time.monotonic() - t0, 3)}


TS_SETTLE_MAX_S = 8.0
TS_SETTLE_MIN_SPAN_S = 1.2
TS_SETTLE_INTERVAL_S = 0.35


def _settled_request(conn, operation, params):
    """typescript-language-server answers from a still-loading project right after
    didOpen: measured on a real snapshot, definition on an imported symbol returned
    the import site ~0.3s in and the real declaration only after ~1s, so a single
    early request silently resolves through the import. Repeat the request until
    two consecutive results agree after a minimum span (bounded by the connection's
    wall deadline); the last result wins either way, with what happened reported."""
    t0 = time.monotonic()
    result = conn.request("textDocument/" + operation, params)
    polls, fingerprint = 1, json.dumps(result, sort_keys=True)
    stable = False
    while True:
        budget = min(TS_SETTLE_MAX_S, conn.deadline - time.monotonic() - 3.0)
        if time.monotonic() - t0 >= budget:
            break
        time.sleep(TS_SETTLE_INTERVAL_S)
        nxt = conn.request("textDocument/" + operation, params)
        polls += 1
        fp = json.dumps(nxt, sort_keys=True)
        if fp == fingerprint and time.monotonic() - t0 >= TS_SETTLE_MIN_SPAN_S:
            result, stable = nxt, True
            break
        result, fingerprint = nxt, fp
    return result, {"polls": polls, "stable": stable,
                    "span_s": round(time.monotonic() - t0, 3)}


def _not_ready(operation, rel, backend, ready, manifest, args, phase,
               readiness, started, limitation):
    """Clean 'backend still loading' answer, returned as a normal tool
    result well inside the wall budget so the client can retry with its
    eyes open instead of timing out blind."""
    return {"tool": "lsp_" + operation, "path": rel, "language_server": backend,
            "generation": ready["generation"], "file_sha256": manifest[rel],
            "line": args["line"], "col_utf16": args["col_utf16"],
            "ready": False, "retry_after_s": RETRY_AFTER_S, "phase": phase,
            "readiness": readiness, "limitation": limitation,
            "elapsed_s": round(time.monotonic() - started, 3),
            "note": (f"LSP backend ({backend}) is still loading; no result yet. "
                     f"Retry after ~{RETRY_AFTER_S}s.")}


def _run(pr, ready, args, operation):
    rel = _safe_rel(args.get("path"))
    backend, language = _lang_for(rel)
    if not backend:
        raise Fail(400, "unsupported LSP extension")
    manifest = ready.get("_lsp_hashes")
    if not isinstance(manifest, dict) or rel not in manifest:
        raise Fail(404, "source not in accepted manifest")
    if args.get("generation", ready["generation"]) != ready["generation"]:
        raise Fail(409, "stale source generation")
    if args.get("file_sha256", manifest[rel]) != manifest[rel]:
        raise Fail(409, "stale source hash")
    mirror = Path(ready["mirror"])
    if not mirror.is_relative_to(Path(pr.mirror_dir)):
        raise Fail(409, "mirror outside project scope")
    cfg = ctx = None
    if backend in STAGED:
        cfg = _ctx.load_operator_config()
        # Shape/digest/generation only here: reference BYTES are verified and copied
        # after slot admission, under the wall deadline (materialize_references).
        ctx = _ctx.select_context(cfg, pr.project_id, pr.worktree_id, backend, manifest,
                                  ready["generation"], verify_references=False)
        _ctx.require_covered(backend, ctx, rel)
    staged = backend in ("csharp", "rust") or ctx is not None
    if not SLOTS.acquire(timeout=1):
        raise Fail(503, "LSP busy")
    try:
        with tempfile.TemporaryDirectory(prefix="code-index-lsp-") as temp:
            root = Path(temp).resolve()
            started = time.monotonic()
            # Backend work stops here; the reserve up to WALL_TIMEOUT_S is
            # for kill/reap + this TemporaryDirectory's deletion + the reply.
            deadline = started + WALL_TIMEOUT_S - CLEANUP_RESERVE_S
            pinned = {}
            if staged:
                # Pins guard INVOCATION, not only status: a known mismatch is never run.
                pinned = _ctx.verify_backend(backend, cfg, deadline)
            rootfd = _open_root(mirror)
            hashes, total = {}, 0
            try:
                data = _read_pinned(rootfd, rel)
                if hashlib.sha256(data).hexdigest() != manifest[rel]:
                    raise Fail(409, "source hash mismatch")
                text = data.decode("utf-8", "strict")
                pos = _position(text, args)
                for path, sha in manifest.items():
                    if time.monotonic() >= deadline:
                        raise LspDeadlineError("snapshot exceeded LSP wall budget")
                    b, _ = _lang_for(path)
                    if b != backend or Path(path).name in EXCLUDED_NAMES:
                        continue
                    content = data if path == rel else _read_pinned(rootfd, path)
                    if hashlib.sha256(content).hexdigest() != sha:
                        raise Fail(409, "snapshot hash mismatch")
                    total += len(content)
                    if total > MAX_SNAPSHOT or len(hashes) >= MAX_FILES:
                        raise Fail(413, "LSP snapshot exceeds prototype capacity")
                    target = root / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                    hashes[path] = sha
            finally:
                os.close(rootfd)
            if rel not in hashes:
                raise Fail(400, "build script navigation disabled")
            if backend == "typescript":
                (root / "tsconfig.json").write_text(json.dumps({"compilerOptions": {
                    "allowJs": True, "noEmit": True, "plugins": []}, "typeAcquisition": {"enable": False}}))
            conn_kw, ready_mode, index_pass, generated, ref_copies = {}, None, None, {}, {}
            if staged:
                home = root / ".lsp-home"
                home.mkdir()
                spec = _ctx.backend_spec(backend, cfg, home)
                if backend == "csharp":
                    generated = _ctx.render_csharp(ctx, list(hashes), spec["target_framework"])
                elif backend == "rust":
                    generated = _ctx.render_rust(ctx, list(hashes))
                else:
                    generated, argv = _ctx.render_swift(ctx, list(hashes), root, home, spec["swiftc"])
                ref_copies = _ctx.reference_copies(ctx) if backend == "csharp" else {}
                _ctx.check_no_collision(list(hashes) + [".lsp-home/x"],
                                        list(generated) + list(ref_copies))
                if ref_copies:
                    # Pinned, bounded, non-blocking single read -> private verified copy.
                    _ctx.materialize_references(ctx, root, deadline)
                for gpath, body in generated.items():
                    target = root / gpath
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(body, encoding="utf-8")
                if backend == "swift" and argv:
                    budget = min(15.0, deadline - time.monotonic() - 8)
                    index_pass = _bounded_run(argv, root, spec["env"], budget)
                conn_kw = {"env": spec["env"], "init_options": spec["init_options"],
                           "extra_capabilities": True,
                           "config_reply": spec["init_options"] if backend == "rust" else None}
                ready_mode = spec["ready"]
            conn = _LspConn(LSP_SERVERS[backend]["cmd"] if not staged else spec["cmd"], root,
                            **conn_kw)
            # Every backend shares the one backend deadline (non-staged
            # connections used to restart a fresh 35s at construction).
            conn.deadline = deadline
            primary = None
            phase, readiness = "initialize", None
            try:
                if pinned:
                    _ctx.recheck_backend(pinned)
                conn.start()
                phase = "readiness"
                uri = (root / rel).as_uri()
                conn.notify("textDocument/didOpen", {"textDocument": {
                    "uri": uri, "languageId": language, "version": 1, "text": text}})
                if staged:
                    readiness = conn.wait_ready(
                        ready_mode, uri,
                        READY_WAIT_MAX_S_BY_BACKEND.get(backend))
                    if readiness.get("ready") is False:
                        # Do NOT issue the request into a still-loading
                        # backend: it would block to the wall deadline and
                        # surface as a late 503 the client never sees.
                        return _not_ready(
                            operation, rel, backend, ready, manifest, args,
                            phase, readiness, started,
                            STAGING_LIMITATION[backend])
                phase = "request"
                params = {"textDocument": {"uri": uri}, "position": pos}
                if operation == "references":
                    params["context"] = {"includeDeclaration": False}
                if backend == "typescript":
                    result, settle = _settled_request(conn, operation, params)
                else:
                    settle = None
                    result = conn.request("textDocument/" + operation, params)
                meta = {"tool": "lsp_" + operation, "path": rel, "language_server": backend,
                    "ready": True,
                    "generation": ready["generation"], "file_sha256": manifest[rel],
                    "generation_source": "accepted manifest, verified disposable source snapshot",
                    "limitation": STAGING_LIMITATION[backend] if staged else LIMITATION,
                    "line": args["line"], "col_utf16": args["col_utf16"]}
                if settle is not None:
                    meta["settle"] = settle
                if backend in STAGED:
                    meta["build_context"] = {
                        "mode": "operator-context" if ctx is not None else "source-only",
                        "context_sha256": (ctx or {}).get("context_sha256"),
                        "generated_files": sorted(generated), "readiness": readiness,
                        "verified_reference_copies": sorted(ref_copies),
                        "index_pass": index_pass}
                if operation == "hover":
                    contents = result.get("contents") if isinstance(result, dict) else None
                    meta.update(hover=contents, hover_available=contents is not None)
                else:
                    locs, dropped = _locations(result, root, hashes, staged)
                    if staged:
                        _check_positions(locs, root, _ident_at(text, pos), backend == "swift")
                    meta.update({"definitions" if operation == "definition" else "references": locs,
                                 "count": len(locs), "dropped_out_of_scope_count": dropped})
                return meta
            except LspDeadlineError as e:
                if phase == "request":
                    primary = e
                    raise  # backend was ready; a slow request stays a 503
                # Deadline fired while still loading: clean not-ready
                # answer (the finally below still kills/reaps the backend
                # inside the cleanup reserve).
                return _not_ready(
                    operation, rel, backend, ready, manifest, args, phase,
                    readiness, started,
                    STAGING_LIMITATION[backend] if staged else LIMITATION)
            except BaseException as e:
                primary = e
                raise
            finally:
                _stop_preserving(conn, primary)
    except Fail:
        raise
    except (OSError, ValueError, LspError) as e:
        raise Fail(503, "LSP unavailable: " + type(e).__name__) from e
    finally:
        SLOTS.release()


def tool_definition(pr, ready, args):
    return _run(pr, ready, args, "definition")


def tool_references(pr, ready, args):
    return _run(pr, ready, args, "references")


def tool_hover(pr, ready, args):
    return _run(pr, ready, args, "hover")
