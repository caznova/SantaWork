#!/usr/bin/env python3
"""Daily retrieval janitor for the code-index stack.

One launchd job (io.santaclaude.codeindex.janitor, 04:30 daily) that:

1. Purges stale Qdrant generations for ALL projects through the RUNNING
   service's admin endpoint (POST /api/v1/admin/purge_stale with
   dry_run=false) — reusing the real client code from
   purge_stale_generations.py. This script never talks to Qdrant and
   never deletes anything itself: the service performs the purge under
   its per-project publish lock.

   The service URL comes from the SAME bind config the service reads at
   startup (CODEINDEX_HOST/CODEINDEX_PORT as exported by
   bin/run-server.sh — on a remote host that may be a non-loopback IP);
   --url / $CODEINDEX_URL still override.

   A 200 response must be a well-formed apply result (explicit
   dry_run=false plus a non-empty projects list with per-collection
   status) — anything else fails the run instead of reporting a purge
   that did not happen.

   Per-collection outcomes: ONLY the exact "semantic head unknown (never
   published)" refusal (app.py::_purge_stale_one) is an expected WARNING
   (e.g. no_project__main before its first publish). Every other
   refusal — unreadable semantic head, unreadable state, generation
   enumeration failure, 0-point head — and every per-collection `error`
   (partial delete / failed on-disk PATCH) FAILS the run (ok=false,
   non-zero exit). Refused collections are never retried destructively
   here. A client timeout on the apply call is treated as "possibly
   still running" — the server keeps deleting after our socket gives up
   — so the janitor then only issues read-only dry_run checks until
   EVERY applicable collection (all but expected never-published
   refusals) is readable and reports zero stale points, and NEVER
   re-issues a concurrent purge. Any refused/unreadable applicable
   collection after the polls fails the run.
2. Trims the Ollama logs that still live in the retired LightRAG log
   dir (paths read live from io.santawork.retrieval.ollama's
   StandardOutPath/StandardErrorPath). When a log exceeds --cap-mb, its
   last --tail-mb are gzipped into a dated archive (newest --keep
   archives kept per log) and the live file is truncated IN PLACE:
   launchd holds an O_APPEND fd on it, so it must never be moved or
   deleted. Bytes appended AFTER the size snapshot are caught up with a
   second read just before the truncate and archived too, so concurrent
   output is not lost. Under the cap the trim is a no-op.
3. Writes <state-dir>/status.json (last_run, ok, per-step results,
   warnings, errors) for service-doctor: a file_age probe on the status
   file catches a missed daily run; the launchd_last_exit probe on the
   job catches a failed one.

Steps run independently: a purge/config failure never skips the log
trim; any failure still exits non-zero. The admin token is validated
(non-empty printable ASCII, no whitespace/control characters) before
use, rejection messages are fixed and never quote the token, and every
exception text is scrubbed of the token value before it is recorded or
printed (urllib exception messages can carry the whole Authorization
header).

Single instance via an flock on <state-dir>/janitor.lock; a second
concurrent invocation exits 0 without touching the status file.

Stdlib only: runs under /usr/bin/python3 (3.9) on remote host, like the
other scripts/launchd/ templates. Placed in app/ next to
purge_stale_generations.py because services/code-index/tools is a
tracked symlink to VM-local third-party binaries and cannot hold
committed scripts.
"""
from __future__ import annotations

import argparse
import fcntl
import glob
import gzip
import json
import os
import plistlib
import re
import socket
import sys
import tempfile
import time
import urllib.error
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

APP_DIR = Path(__file__).resolve().parent
SERVICE_DIR = APP_DIR.parent
sys.path.insert(0, str(APP_DIR))
import purge_stale_generations as purge_cli  # noqa: E402  (real client code)

LABEL = "io.santaclaude.codeindex.janitor"
DEFAULT_SERVER_JSON = SERVICE_DIR / "etc" / "server.json"
DEFAULT_STATE_DIR = SERVICE_DIR / "var" / "janitor"
DEFAULT_OLLAMA_PLIST = (Path.home() / "Library" / "LaunchAgents"
                        / "io.santawork.retrieval.ollama.plist")
MB = 1024 * 1024


class ConfigError(Exception):
    """Bad configuration (unreadable server.json / secrets / bind config).
    Never carries the token."""


def iso_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def stamp() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")


def _redact(text: Any, token: Optional[str], limit: int = 300) -> str:
    """Sanitize arbitrary text (exception messages, response bodies)
    before it is recorded in status.json or printed: scrub the admin
    token value and cap the length. urllib exception text can contain
    the whole Authorization header, so raw exception text is never
    recorded — callers pass the exception itself here and record the
    result together with the exception type."""
    s = str(text)
    if token:
        s = s.replace(token, "[redacted]")
    if len(s) > limit:
        s = s[:limit] + "..."
    return s


def validate_token(token: Any) -> str:
    """Strip and validate the admin token: must be non-empty printable
    ASCII with no whitespace or control characters (a token carrying e.g.
    a newline makes urllib raise ValueError with the full Authorization
    header in the message). Rejection messages are FIXED and never
    contain the token value."""
    if not isinstance(token, str):
        raise ConfigError("admin token rejected: not a string")
    token = token.strip()
    if not token:
        raise ConfigError("admin token rejected: empty")
    if any(not (0x21 <= ord(c) <= 0x7E) for c in token):
        raise ConfigError(
            "admin token rejected: must be non-empty printable ASCII "
            "with no whitespace or control characters")
    return token


# ---------------------------------------------------------------- purge step


# Exact refusal reason app.py::_purge_stale_one reports for a project
# whose semantic head does not exist yet (never published). ONLY this
# refusal is an expected warning; every other refusal (unreadable
# semantic head / state / generation enumeration, 0-point head) and every
# per-collection `error` (partial delete, failed on-disk PATCH) fails the
# run.
NEVER_PUBLISHED_REASON = "semantic head unknown (never published)"


def _is_expected_never_published(proj: Dict[str, Any]) -> bool:
    return (proj.get("status") == "refused"
            and str(proj.get("reason") or "").strip()
            == NEVER_PUBLISHED_REASON)


def validate_purge_response(res: Any) -> Optional[str]:
    """Schema check for an apply (dry_run=false) response. Returns None
    when the 200 body is a well-formed apply result, else the reason it
    is not: a wrong endpoint answering 200, a truncated-to-empty body
    (the real client decodes an empty 200 as {}), or missing fields must
    fail the run — never report a purge that did not happen."""
    if not isinstance(res, dict):
        return f"response is {type(res).__name__}, expected a JSON object"
    if "dry_run" not in res:
        return "response carries no dry_run field (expected explicit false)"
    if res.get("dry_run") is not False:
        return f"response dry_run is {res.get('dry_run')!r}, expected false"
    projects = res.get("projects")
    if not isinstance(projects, list) or not projects:
        return "response projects is missing or empty"
    for p in projects:
        if not isinstance(p, dict):
            return "response projects contains a non-object entry"
        if not isinstance(p.get("status"), str) or not p.get("status"):
            return "response project entry has no status"
        if p.get("status") in ("dry_run", "purged") \
                and not isinstance(p.get("stale"), dict):
            return (f"response project {p.get('collection')!r} carries no "
                    f"stale object")
    return None


# ------------------------------------------------------- config resolution


def load_server_config(path: Path) -> Dict[str, Any]:
    path = Path(os.path.expanduser(str(path)))
    if not path.exists():
        raise ConfigError(f"server config not found: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"cannot read server config {path}: {e}")


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def parse_bind_exports(path: Path) -> Dict[str, str]:
    """CODEINDEX_HOST / CODEINDEX_PORT exports from the service's own
    launcher (bin/run-server.sh). app.py::main binds exactly these env
    values (`os.environ.get("CODEINDEX_HOST", "0.0.0.0")` /
    `os.environ.get("CODEINDEX_PORT", "9631")`), so the launcher — not
    server.json's client-side `port` field — is what a client of the
    RUNNING service must target. On a remote host the launcher binds
    127.0.0.1:19631 (or configured host)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        raise ConfigError(f"cannot read service launcher {path}: {e}")
    out: Dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"\s*(?:export\s+)?(CODEINDEX_(?:HOST|PORT))"
                     r"\s*=\s*(.*?)\s*$", line)
        if m and m.group(2):
            val = _strip_quotes(m.group(2))
            dflt = re.match(r"^\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}$", val)
            if dflt:
                val = os.environ.get(dflt.group(1)) or _strip_quotes(dflt.group(2))
            out[m.group(1)] = val
    return out


def resolve_service_base(args: argparse.Namespace,
                         server_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve the service base URL from the SAME bind config the service
    itself reads at startup.

    Precedence: explicit --url > $CODEINDEX_URL > the launcher exports in
    bin/run-server.sh (derived from --server-json's checkout, env
    CODEINDEX_HOST/CODEINDEX_PORT filling any missing key) > server.json's
    client `port` on the loopback default. A bind-all host (0.0.0.0/::)
    is dialed as 127.0.0.1 — bind-all always covers loopback — while a
    concrete bind host (remote host: 127.0.0.1) is dialed literally.
    Returns {"url": ..., "source": ...}."""
    if args.url:
        return {"url": args.url, "source": "--url"}
    env_url = os.environ.get("CODEINDEX_URL")
    if env_url:
        return {"url": env_url, "source": "CODEINDEX_URL"}
    launcher = (Path(os.path.expanduser(str(args.server_json)))
                .resolve().parent.parent / "bin" / "run-server.sh")
    exports: Dict[str, str] = {}
    launcher_used = False
    if launcher.is_file():
        exports = parse_bind_exports(launcher)
        launcher_used = True
    host = exports.get("CODEINDEX_HOST") or os.environ.get("CODEINDEX_HOST") or ""
    host_src = "run-server.sh" if exports.get("CODEINDEX_HOST") \
        else ("env" if os.environ.get("CODEINDEX_HOST") else "default")
    port_s = exports.get("CODEINDEX_PORT") or os.environ.get("CODEINDEX_PORT") or ""
    port_src = "run-server.sh" if exports.get("CODEINDEX_PORT") \
        else ("env" if os.environ.get("CODEINDEX_PORT") else "server.json")
    port: Optional[int] = None
    if port_s:
        try:
            port = int(port_s)
        except ValueError:
            raise ConfigError(
                f"{launcher}: CODEINDEX_PORT={port_s!r} is not an integer")
    if port is None:
        try:
            port = int(server_cfg.get("port", 9631))
        except (TypeError, ValueError):
            raise ConfigError("no service port: neither the launcher "
                              "exports nor server.json carry a port")
    if host.strip().lower() in ("", "0.0.0.0", "::", "*"):
        host = "127.0.0.1"
        host_src = "loopback(bind-all)" if host_src != "default" else "default"
    elif host_src == "default":
        host_src = "loopback(no bind host configured)"
    source = "+".join(sorted({host_src, port_src}))
    if launcher_used:
        source += " (launcher: bin/run-server.sh)"
    return {"url": f"http://{host}:{port}", "source": source}


def resolve_token(server_cfg: Dict[str, Any], args: argparse.Namespace) -> str:
    """Admin token from server.json's secrets_file (admin_token key), or a
    --token-file/--secrets-file override — stripped and validated by
    validate_token(). The token itself is never logged."""
    raw_token: Any = ""
    if args.secrets_file:
        raw = _read_json_file(Path(os.path.expanduser(str(args.secrets_file))))
        if not raw.get("admin_token"):
            raise ConfigError(
                f"secrets_file {args.secrets_file} has no admin_token")
        raw_token = raw.get("admin_token")
    elif args.token_file:
        raw_token = purge_cli.read_token(
            Path(os.path.expanduser(str(args.token_file))))
        if not raw_token:
            raise ConfigError(f"admin token file empty: {args.token_file}")
    else:
        secrets_rel = server_cfg.get("secrets_file")
        if secrets_rel:
            raw = _read_json_file(Path(os.path.expanduser(str(secrets_rel))))
            if not raw.get("admin_token"):
                raise ConfigError(
                    f"secrets_file {secrets_rel} has no admin_token")
            raw_token = raw.get("admin_token")
        else:
            # Fall back to the location every other admin client uses.
            raw_token = purge_cli.read_token(Path.home() / purge_cli.TOKEN_REL)
            if not raw_token:
                raise ConfigError(
                    "no admin token: server.json has no secrets_file and "
                    f"~/{purge_cli.TOKEN_REL} is missing")
    return validate_token(raw_token)


def _read_json_file(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"cannot read {path}: {e}")


def _is_timeout(exc: BaseException) -> bool:
    """True for a client-side timeout (socket read/connect timed out), which
    means the server may still be deleting."""
    if isinstance(exc, socket.timeout):        # alias of TimeoutError on 3.10+
        return True
    return isinstance(getattr(exc, "reason", None), socket.timeout)


def _collection_record(proj: Dict[str, Any]) -> Dict[str, Any]:
    stale = proj.get("stale") or {}
    stale_before = sum(stale.values())
    status = proj.get("status")
    return {
        "collection": proj.get("collection"),
        "project_id": proj.get("project_id"),
        "worktree_id": proj.get("worktree_id"),
        "status": status,
        "kept_generation": proj.get("serving"),
        "deleted_generations": sorted(stale),
        "stale_points_before": stale_before,
        "deleted_points": proj.get("deleted_points"),
        "stale_points_after": 0 if status == "purged" else stale_before,
        "patched_on_disk": proj.get("patched"),
    }


def run_purge_step(args: argparse.Namespace, server_cfg: Dict[str, Any],
                   token: str) -> Dict[str, Any]:
    """One apply POST (dry_run=false) for all projects; on client timeout,
    read-only dry_run verification instead of a re-issued purge. The 200
    body must be a well-formed apply result and every collection must be
    either purged/dry-run-clean, an expected never-published refusal, or
    the run fails."""
    step: Dict[str, Any] = {
        "ok": False, "status": "error", "endpoint": purge_cli.ENDPOINT,
        "collections": [], "refused": [], "collection_errors": [],
    }
    bind = resolve_service_base(args, server_cfg)
    base = bind["url"]
    step["service_url"] = base
    step["bind_source"] = bind["source"]
    try:
        res = purge_cli.post_json(base + purge_cli.ENDPOINT,
                                  {"dry_run": False}, token,
                                  timeout=args.purge_timeout)
    except (socket.timeout, urllib.error.HTTPError,
            urllib.error.URLError, OSError, ValueError) as e:
        if _is_timeout(e):
            # The server keeps deleting after we gave up waiting. Do NOT
            # re-issue the purge (that could run two concurrent purges);
            # verify with read-only dry_run checks instead.
            step["status"] = "timeout_possibly_still_running"
            step["apply_timeout_s"] = args.purge_timeout
            verified, note = _verify_stale_gone(args, base, token)
            step["verified_after_timeout"] = verified
            step["verify_note"] = note
            step["ok"] = verified
            if verified:
                print(f"{stamp()} purge: apply POST timed out after "
                      f"{args.purge_timeout:g}s but dry_run confirms all "
                      f"applicable collections clean")
            else:
                step["status"] = "timeout_unverified"
                print(f"{stamp()} purge: apply POST timed out after "
                      f"{args.purge_timeout:g}s and stale points or "
                      f"unreadable collections remain ({note}); NOT "
                      f"re-issuing a concurrent purge")
            return step
        if isinstance(e, urllib.error.HTTPError):
            detail = ""
            try:
                detail = e.read()[:300].decode("utf-8", "replace")
            except Exception:
                pass
            step["status"] = "http_error"
            step["http_code"] = e.code
            step["error"] = f"HTTP {e.code}: {_redact(detail, token)}"
            print(f"{stamp()} purge: service refused: HTTP {e.code}: "
                  f"{step['error']}")
            return step
        # Record the exception TYPE plus a sanitized message — never raw
        # exception text, which can carry the Authorization header.
        step["status"] = "unreachable"
        step["error"] = f"{type(e).__name__}: {_redact(e, token)}"
        print(f"{stamp()} purge: service unreachable: {step['error']}")
        return step

    problem = validate_purge_response(res)
    if problem:
        step["status"] = "invalid_response"
        step["error"] = problem
        print(f"{stamp()} purge: invalid success response: {problem}")
        return step

    failures: List[str] = []
    for proj in res["projects"]:
        status = proj.get("status")
        tag = (f"{proj.get('collection')} "
               f"({proj.get('project_id')}/{proj.get('worktree_id')})")
        entry = {"collection": proj.get("collection"),
                 "project_id": proj.get("project_id"),
                 "worktree_id": proj.get("worktree_id"),
                 "status": status, "reason": proj.get("reason")}
        if status == "refused" and _is_expected_never_published(proj):
            step["refused"].append(entry)
            step.setdefault("warnings", []).append(
                f"{proj.get('collection')}: refused: {proj.get('reason')}")
            print(f"{stamp()} purge: WARNING {tag}: refused: "
                  f"{proj.get('reason')}")
            continue
        if status in ("refused", "error"):
            # Unreadable head/state/generation enumeration, 0-point head,
            # or a partial delete / failed on-disk PATCH: an operational
            # failure, not a warning.
            reason = _redact(proj.get("reason"), token)
            step["collection_errors"].append(entry)
            failures.append(f"{proj.get('collection')}: {status}: {reason}")
            print(f"{stamp()} purge: ERROR {tag}: {status}: {reason}")
            continue
        rec = _collection_record(proj)
        step["collections"].append(rec)
        stale = proj.get("stale") or {}
        print(f"{stamp()} purge: {tag}: serving {proj.get('serving')}, "
              f"{sum(stale.values())} stale point(s) in {len(stale)} "
              f"generation(s)"
              + (f" -> deleted {proj.get('deleted_points')}"
                 if status == "purged" else f" [{status}]"))
    if failures:
        step["ok"] = False
        step["status"] = "collection_failures"
        step["error"] = (f"{len(failures)} collection(s) failed: "
                         + "; ".join(failures))
        return step
    step["ok"] = True
    step["status"] = "purged"
    return step


def _verify_stale_gone(args: argparse.Namespace, base: str,
                       token: str) -> tuple:
    """Read-only dry_run polling after an apply timeout. Returns
    (verified, note); never sends dry_run=false.

    Fail-closed: verified ONLY when a poll shows EVERY collection that is
    not an expected never-published refusal readable (status dry_run or
    purged) with zero stale points. Any refused/unreadable/error entry
    among the applicable collections keeps the polls running until the
    budget is exhausted and then fails the run — a clean-but-unrelated
    collection must not certify a failed one."""
    note = "no polls completed"
    for i in range(max(args.verify_polls, 1)):
        time.sleep(max(args.poll_interval, 0.0))  # let the purge advance
        try:
            probe = purge_cli.post_json(base + purge_cli.ENDPOINT,
                                        {"dry_run": True}, token,
                                        timeout=args.poll_timeout)
        except (socket.timeout, urllib.error.HTTPError,
                urllib.error.URLError, OSError, ValueError) as e:
            note = (f"poll {i + 1}: {type(e).__name__}: "
                    f"{_redact(e, token)}")
            print(f"{stamp()} purge: verify poll {i + 1}/{args.verify_polls} "
                  f"failed: {note}")
            continue
        entries = probe.get("projects")
        if not isinstance(entries, list) or not entries:
            note = f"poll {i + 1}: response carries no projects list"
            continue
        malformed = [p for p in entries
                     if not (isinstance(p, dict)
                             and isinstance(p.get("status"), str)
                             and p.get("status"))]
        if malformed:
            note = (f"poll {i + 1}: {len(malformed)} project entry(ies) "
                    f"without a status")
            continue
        # Expected never-published refusals (e.g. no_project__main before
        # its first publish) cannot be purged, so verification covers every
        # OTHER collection: it must be readable AND stale-free.
        applicable = [p for p in entries
                      if not _is_expected_never_published(p)]
        unreadable = [
            f"{p.get('collection')}: {p.get('status')}: "
            f"{_redact(p.get('reason'), token)}"
            for p in applicable
            if p.get("status") not in ("dry_run", "purged")]
        if unreadable:
            note = (f"poll {i + 1}: applicable collections unreadable: "
                    + "; ".join(unreadable))
            print(f"{stamp()} purge: verify poll {i + 1}/{args.verify_polls}: "
                  f"{note}")
            continue
        stale_total = sum(sum((p.get("stale") or {}).values())
                          for p in applicable)
        if stale_total == 0:
            return True, f"confirmed after poll {i + 1}/{args.verify_polls}"
        note = (f"poll {i + 1}: {stale_total} stale point(s) still reported "
                f"across {len(applicable)} applicable collection(s)")
        print(f"{stamp()} purge: verify poll {i + 1}/{args.verify_polls}: "
              f"{note}")
    return False, note


# ---------------------------------------------------------------- log trim


def read_ollama_log_paths(plist_path: Path) -> List[Path]:
    """Live log paths from the Ollama launchd job's plist."""
    plist_path = Path(os.path.expanduser(str(plist_path)))
    if not plist_path.exists():
        raise ConfigError(f"ollama plist not found: {plist_path}")
    try:
        with plist_path.open("rb") as f:
            cfg = plistlib.load(f)
    except (OSError, ValueError) as e:
        raise ConfigError(f"cannot read ollama plist {plist_path}: {e}")
    paths = []
    for key in ("StandardOutPath", "StandardErrorPath"):
        p = cfg.get(key)
        if p:
            paths.append(Path(os.path.expanduser(p)))
    return paths


def trim_one_log(path: Path, cap_bytes: int, tail_bytes: int,
                 archive_dir: Path, keep: int,
                 before_catchup: Optional[Callable[[], None]] = None
                 ) -> Dict[str, Any]:
    """Archive the last `tail_bytes` of an oversized log, rotate archives
    to the newest `keep`, then truncate the live file in place (an
    O_APPEND holder keeps its fd valid; writes continue at the new EOF).

    Lossless against concurrent appends: bytes written after the size
    snapshot S are caught up with a second read from S to EOF just
    BEFORE the truncate and archived together with the tail.
    `before_catchup` (test hook) runs between the snapshot and that
    catch-up read, i.e. strictly inside the trim, before anything is
    truncated.

    ACCEPTED residual window: bytes appended between the catch-up read
    and the final ftruncate(0) are a few syscalls from being lost (same
    accepted loss window as logrotate's copytruncate). Everything the
    trim can possibly see is archived; the remaining race is documented
    here and in the README and accepted by design."""
    out: Dict[str, Any] = {"path": str(path), "ok": True}
    if not path.exists():
        out["action"] = "missing"
        return out                       # nothing to trim: not a failure
    size = path.stat().st_size           # snapshot S
    out["size_bytes"] = size
    if size <= cap_bytes:
        out["action"] = "noop"
        return out
    tail_len = min(size, max(tail_bytes, 1))
    with path.open("rb") as f:
        f.seek(size - tail_len)
        data = f.read(tail_len)          # tail up to S
    if before_catchup is not None:
        before_catchup()
    with path.open("rb") as f:
        f.seek(size)
        late = f.read()                  # appends past S during the trim
    if late:
        data += late
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_name = f"{path.name}.{datetime.now().astimezone().strftime('%Y%m%dT%H%M%S')}.gz"
    archive = archive_dir / archive_name
    tmp = archive_dir / (archive_name + ".tmp")
    with gzip.open(tmp, "wb", compresslevel=6) as g:
        g.write(data)
    os.replace(tmp, archive)
    archives = sorted(archive_dir.glob(f"{glob.escape(path.name)}.*.gz"))
    removed: List[str] = []
    if keep > 0 and len(archives) > keep:
        for old in archives[:-keep]:
            try:
                old.unlink()
                removed.append(old.name)
            except OSError as e:
                out.setdefault("warnings", []).append(
                    f"cannot remove old archive {old.name}: {e}")
    # Truncate the live file in place; never move or delete it. The
    # residual window between the catch-up read above and this truncate
    # is a few syscalls wide and accepted (see docstring).
    with path.open("r+b") as f:
        f.truncate(0)
        f.flush()
        os.fsync(f.fileno())
    out.update({"action": "trimmed", "archive": str(archive),
                "archived_bytes": len(data), "late_bytes_saved": len(late),
                "truncated": True,
                "rotated_removed": removed,
                "archives_kept": len(archives) - len(removed)})
    return out


def run_log_trim_step(args: argparse.Namespace) -> Dict[str, Any]:
    step: Dict[str, Any] = {"ok": False, "status": "error", "files": [],
                            "cap_bytes": int(args.cap_mb * MB),
                            "tail_bytes": int(args.tail_mb * MB)}
    try:
        paths = read_ollama_log_paths(args.ollama_plist)
    except ConfigError as e:
        step["error"] = str(e)
        print(f"{stamp()} log_trim: {e}")
        return step
    if not paths:
        step["ok"] = True
        step["status"] = "no_log_paths"
        step.setdefault("warnings", []).append(
            "ollama plist declares no StandardOutPath/StandardErrorPath")
        return step
    archive_dir = (args.archive_dir if args.archive_dir
                   else args.state_dir / "ollama-archives")
    step["archive_dir"] = str(archive_dir)
    failed = False
    for p in paths:
        try:
            rec = trim_one_log(p, step["cap_bytes"], step["tail_bytes"],
                               archive_dir, args.keep)
        except Exception as e:   # one bad file must not skip the others
            rec = {"path": str(p), "ok": False,
                   "error": f"{type(e).__name__}: {_redact(e, None)}"}
            failed = True
        step["files"].append(rec)
        print(f"{stamp()} log_trim: {p}: {rec.get('action', 'error')}"
              + (f" ({rec.get('size_bytes', 0)} bytes, archived "
                 f"{rec.get('archived_bytes', 0)}"
                 + (f", caught up {rec.get('late_bytes_saved', 0)} late"
                    if rec.get("late_bytes_saved") else "") + ")"
                 if rec.get("action") == "trimmed" else ""))
    step["ok"] = not failed
    step["status"] = "trimmed" if not failed else "error"
    return step


# ---------------------------------------------------------------- status


def write_status(path: Path, payload: Dict[str, Any]) -> None:
    """Atomic status write; a torn status.json must never alert the doctor."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = tempfile.NamedTemporaryFile(
        "w", dir=str(path.parent), prefix="status.", suffix=".tmp",
        delete=False, encoding="utf-8")
    try:
        with fd:
            json.dump(payload, fd, indent=1, sort_keys=True)
            fd.write("\n")
            fd.flush()
            os.fsync(fd.fileno())
        os.replace(fd.name, path)
    except BaseException:
        try:
            os.unlink(fd.name)
        except OSError:
            pass
        raise


def acquire_lock(lock_path: Path) -> Optional[int]:
    """fd while held, None when another instance is running."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


# ---------------------------------------------------------------- main


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Daily retrieval janitor: purge stale generations via "
                    "the running code-index service and trim the retired "
                    "LightRAG-dir Ollama logs. Writes status.json for "
                    "service-doctor.")
    ap.add_argument("--server-json", type=Path, default=DEFAULT_SERVER_JSON)
    ap.add_argument("--url", default=None,
                    help="service base URL override (default order: "
                         "$CODEINDEX_URL, then the bind config the service "
                         "itself reads — bin/run-server.sh "
                         "CODEINDEX_HOST/CODEINDEX_PORT — else "
                         "127.0.0.1:<port from server.json>)")
    ap.add_argument("--secrets-file", type=Path, default=None,
                    help="override server.json's secrets_file (admin_token "
                         "key); the token is never printed")
    ap.add_argument("--token-file", type=Path, default=None,
                    help="plain admin token file (takes precedence over the "
                         "secrets_file)")
    ap.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR,
                    help="status.json, janitor.lock and default archives "
                         "(default: services/code-index/var/janitor)")
    ap.add_argument("--ollama-plist", type=Path, default=DEFAULT_OLLAMA_PLIST)
    ap.add_argument("--archive-dir", type=Path, default=None,
                    help="log archive dir (default: <state-dir>/ollama-archives)")
    ap.add_argument("--cap-mb", type=float, default=50.0,
                    help="trim a log only above this size (default 50)")
    ap.add_argument("--tail-mb", type=float, default=20.0,
                    help="archive this many MB of the log tail (default 20)")
    ap.add_argument("--keep", type=int, default=7,
                    help="archives kept per log (default 7)")
    ap.add_argument("--purge-timeout", type=float, default=300.0,
                    help="client timeout for the apply POST (default 300s)")
    ap.add_argument("--verify-polls", type=int, default=4,
                    help="dry_run verification polls after a timeout")
    ap.add_argument("--poll-interval", type=float, default=90.0,
                    help="seconds between verification polls (default 90)")
    ap.add_argument("--poll-timeout", type=float, default=300.0,
                    help="client timeout per verification poll (default 300s)")
    return ap.parse_args(argv)


def _run_locked(args: argparse.Namespace, state_dir: Path) -> int:
    """The whole run while holding the janitor lock (caller releases it)."""
    started = time.time()
    status: Dict[str, Any] = {
        "service": LABEL, "host": socket.gethostname(),
        "last_run": iso_now(), "ok": False,
        "warnings": [], "errors": [],
    }
    # Config first; a config failure fails only the purge — the log trim
    # below always runs (untrimmed logs keep growing while nobody looks).
    server_cfg: Optional[Dict[str, Any]] = None
    token: Optional[str] = None
    config_error = ""
    try:
        server_cfg = load_server_config(args.server_json)
        token = resolve_token(server_cfg, args)
    except ConfigError as e:
        server_cfg = None            # the purge must not run unauthenticated
        config_error = f"config: {e}"
        print(f"{stamp()} {LABEL}: {e}")
    except Exception as e:  # fail closed, sanitized (may contain headers)
        server_cfg = None
        config_error = f"config: {type(e).__name__}: {_redact(e, None)}"
        print(f"{stamp()} {LABEL}: {config_error}")

    # The log trim runs ALWAYS, isolated from the purge step.
    try:
        trim_step = run_log_trim_step(args)
    except Exception as e:  # never let a trim crash skip the status write
        trim_step = {"ok": False, "status": "unexpected_error",
                     "files": [],
                     "error": f"{type(e).__name__}: {_redact(e, None)}"}
        print(f"{stamp()} log_trim: unexpected failure: {trim_step['error']}")
    if server_cfg is None:
        purge_step: Dict[str, Any] = {"ok": False, "status": "config_error",
                                      "error": config_error}
    else:
        try:
            purge_step = run_purge_step(args, server_cfg, token or "")
        except Exception as e:  # fail closed; details sanitized
            purge_step = {"ok": False, "status": "unexpected_error",
                          "error": (f"{type(e).__name__}: "
                                    f"{_redact(e, token)}")}
            print(f"{stamp()} purge: unexpected failure: "
                  f"{purge_step['error']}")
    status["steps"] = {"purge": purge_step, "log_trim": trim_step}
    for name, step in (("purge", purge_step), ("log_trim", trim_step)):
        status["warnings"].extend(
            f"{name}: {w}" for w in step.get("warnings", []))
        if not step.get("ok") and step.get("error"):
            status["errors"].append(f"{name}: {step['error']}")
        elif not step.get("ok") and name == "purge":
            status["errors"].append(
                f"purge: {step.get('status')}: {step.get('verify_note', '')}")
    ok = bool(purge_step.get("ok")) and bool(trim_step.get("ok"))

    status["ok"] = ok
    status["duration_s"] = round(time.time() - started, 3)
    try:
        write_status(state_dir / "status.json", status)
    except OSError as e:
        print(f"{stamp()} {LABEL}: FATAL cannot write status.json: {e}")
        return 1
    print(f"{stamp()} {LABEL}: {'ok' if ok else 'FAILED'} "
          f"({status['duration_s']}s), status at {state_dir / 'status.json'}")
    return 0 if ok else 1


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    state_dir = Path(os.path.expanduser(str(args.state_dir)))
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_fd = acquire_lock(state_dir / "janitor.lock")
    if lock_fd is None:
        # Another instance is mid-run and owns the status file: do not
        # touch it, and report success so launchd doesn't flag a failure.
        print(f"{stamp()} {LABEL}: another instance holds "
              f"{state_dir / 'janitor.lock'}; exiting")
        return 0
    try:
        return _run_locked(args, state_dir)
    finally:
        os.close(lock_fd)   # release the flock explicitly, not via GC


if __name__ == "__main__":
    sys.exit(main())
