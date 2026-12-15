#!/usr/bin/env python3
"""🎅 SantaWork dashboard v2 — static shell + reverse proxy in front of the v1 dashboard API.

Serves the v2 shell (dashboard/v2/static) on its own loopback port and forwards every
/api/* request to the old dashboard (default http://127.0.0.1:19898), so the v2 frontend
talks to exactly the same backend the old UI uses. The old dashboard keeps running
untouched on 19898; v2 is strictly additive and imports nothing from dashboard/server.py
(that module starts background threads and opens the events DB at import time).

Run:  python3 dashboard/v2/serve_v2.py
Env:  SANTA_V2_PORT      listen port (default 19890)
      SANTA_V2_UPSTREAM  dashboard API base URL (default http://127.0.0.1:19898)

stdlib only — must run on /usr/bin/python3.
"""
from __future__ import annotations

import http.client
import http.server
import json
import math
import mimetypes
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Iterator

STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_PORT = 19890
DEFAULT_UPSTREAM = "http://127.0.0.1:19898"
UPSTREAM_TIMEOUT_S = 120  # chat sends and /api/sync_skills (30 s subprocess) need headroom
STREAM_CHUNK = 64 * 1024
MAX_PROXY_BODY = 64 * 1024 * 1024
TUNNEL_HOSTS: set = set()
# Response headers copied from upstream verbatim; everything else is dropped, so the
# proxy cannot leak upstream Set-Cookie / Server fingerprints and never invents caching.
PASSTHROUGH_HEADERS = ("Content-Type", "Content-Disposition", "X-Content-Type-Options",
                       "Cache-Control")
MIME_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
              ".css": "text/css; charset=utf-8", ".json": "application/json",
              ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}

CODEX_SESSIONS_DIR = None  # Default relative to the requested home.
ZCODE_ROLLOUT_DIR = None
MAKI_SESSIONS_DIR = None
BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
TRANSCRIPT_ID = re.compile(r"[A-Za-z0-9._-]+\Z")
ISO_FRACTION = re.compile(r"(?<=:\d\d)[.,](\d+)(?=Z|[+-]|$)")
WORKTREE_PATH = re.compile(r"(?:/Users|/home)/[^/]+/projects/[^/]+/\.worktrees/[^/]+\Z")
AGENT_LOG_LIMIT = 300
AGENT_LOG_MAX_LIMIT = 2000
AGENT_LOG_MAX_TEXT = 20000
AGENT_LOG_CHUNK = 64 * 1024
AGENT_LOG_CACHE_SIZE = 32
# Cache only a bounded response-sized tail, never whole transcripts or an unbounded history.
_agent_log_cache: OrderedDict[tuple[Path, int, int, int, float | None], tuple] = OrderedDict()
_agent_log_lock = threading.Lock()


def _inside_transcript_root(path: Path, root: Path) -> bool:
    try:
        return root in path.resolve().parents
    except (OSError, RuntimeError):  # Python 3.9 raises RuntimeError on a symlink loop.
        return False


def _find_agent_transcript(session_id: str, agent_id: str | None,
                           worktree: str | None, home: Path, pipeline_id: str | None = None,
                           task_id: str | None = None) -> Path | None:
    root = (home / ".claude" / "projects").resolve()
    runs = (Path(os.environ.get("SANTAWORK_HOME") or (home / ".santawork")) / "runs").resolve()

    def task_log(pid, tid):
        if not all(isinstance(s, str) and TRANSCRIPT_ID.fullmatch(s) and s not in (".", "..") for s in (pid, tid)):
            return None
        path = runs / pid / f"{tid}.log"
        return path if _inside_transcript_root(path, runs) and path.is_file() else None

    if worktree is not None or pipeline_id is not None:
        candidates = []
        if worktree:
            project = root / re.sub(r"[^A-Za-z0-9]", "-", worktree)
            if _inside_transcript_root(project, root):
                candidates.extend(p for p in project.glob("*.jsonl") if _inside_transcript_root(p, root) and p.is_file())
        if pipeline_id:
            log = task_log(pipeline_id, task_id)
            if log:
                candidates.append(log)
        if candidates or pipeline_id:
            return max(candidates, key=lambda p: p.stat().st_mtime_ns, default=None)
        pipelines = (Path(os.environ.get("SANTAWORK_HOME") or (home / ".santawork")) / "pipelines").resolve()
        files = (p for p in pipelines.glob("*.json") if _inside_transcript_root(p, pipelines) and p.is_file())
        for path in sorted(files, key=lambda p: p.stat().st_mtime_ns, reverse=True):
            try:
                data = json.loads(path.read_bytes())
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
                continue
            for task in data["tasks"]:
                if isinstance(task, dict) and task.get("worktree") == worktree:
                    log = task_log(data.get("pipelineId") or path.stem, task.get("id"))
                    if log:
                        return log
        return None
    # Mirror v1's glob lookup, but resolve every candidate before opening it.
    for project in root.glob("*"):
        if not project.is_dir() or not _inside_transcript_root(project, root):
            continue
        candidate = (project / session_id / "subagents" / f"agent-{agent_id}.jsonl"
                     if agent_id is not None else project / f"{session_id}.jsonl")
        if _inside_transcript_root(candidate, root) and candidate.is_file():
            return candidate
    if agent_id is None:
        brain = (home / ".gemini/antigravity/brain").resolve()
        candidate = brain / session_id / ".system_generated/logs/transcript.jsonl"
        if _inside_transcript_root(candidate, brain) and candidate.is_file():
            return candidate
        rollout = find_rollout(session_id, CODEX_SESSIONS_DIR or home / '.codex/sessions',
                               ZCODE_ROLLOUT_DIR or home / '.zcode/cli/rollout')
        if rollout:
            return rollout
        pi = (home / ".pi/agent/sessions").resolve()
        found = next((p for p in pi.glob(f"*/*_{session_id}.jsonl") if _inside_transcript_root(p, pi) and p.is_file()), None)
        if found:
            return found
        xdg = os.environ.get('XDG_STATE_HOME')
        roots = (MAKI_SESSIONS_DIR,) if MAKI_SESSIONS_DIR else tuple(
            r for r in (Path(os.environ.get('SANTAWORK_HOME') or (home / '.santawork')) / 'chat/maki-state/maki/sessions',
                        Path(xdg) / 'maki/sessions' if xdg else None, home / '.local/state/maki/sessions') if r)
        return find_maki_transcript(session_id, roots)
    return None


def find_rollout(sid, codex, zcode):
    if not TRANSCRIPT_ID.fullmatch(sid) or sid in ('.', '..'):
        return None
    for root, pattern in ((zcode, f'model-io-{sid}.jsonl'), (codex, f'*/*/*/rollout-*-{sid}.jsonl'),
                          (codex, f'*/*/*/rollout-{sid}.jsonl')):
        for p in root.glob(pattern):
            if _inside_transcript_root(p, root.resolve()) and p.is_file():
                return p
    return None

def _uuid_to_base58(session_id: str) -> str | None:
    """Maki names session files by the Bitcoin-base58 encoding of the uuid bytes (same as svc_chat)."""
    try:
        payload = bytes.fromhex(session_id.replace('-', ''))
    except ValueError:
        return None
    if not payload:
        return None
    num, digits = int.from_bytes(payload, 'big'), ''
    while num > 0:
        num, rem = divmod(num, 58)
        digits = BASE58_ALPHABET[rem] + digits
    return '1' * (len(payload) - len(payload.lstrip(b'\x00'))) + digits


def find_maki_transcript(sid, roots):
    if not TRANSCRIPT_ID.fullmatch(sid) or sid in ('.', '..'):
        return None
    names = [f'{sid}.jsonl'] + [f'{b}.jsonl' for b in (_uuid_to_base58(sid),) if b and b != sid]
    for root in roots:
        resolved = root.resolve()
        for name in names:
            candidate = root / name
            if _inside_transcript_root(candidate, resolved) and candidate.is_file():
                return candidate
    return None


def _obj(value):
    return value if isinstance(value, dict) else {}

def transcript_model(item):
    kind = item.get('type')
    model = _obj(item.get('message')).get('model')
    if kind == 'model_io':
        model = _obj(item.get('response')).get('modelId') or item.get('model')
        if isinstance(model, dict):
            model = model.get('modelId')
    elif kind == 'turn_context':
        model = _obj(item.get('payload')).get('model')
    elif kind == 'PLANNER_RESPONSE':
        model = item.get('model')
    elif kind == 'model_change':
        model = item.get('modelId')
    elif item.get('t') == 'header':
        model = item.get('model')
        if isinstance(model, str) and model.startswith('9router/'):
            model = model[len('9router/'):]
    return model if isinstance(model, str) and model and model != '<synthetic>' else None

def _content_text(content):
    if isinstance(content, list):
        parts = [p.get('text') if isinstance(p, dict) else p for p in content]
        return '\n'.join(p for p in parts if isinstance(p, str) and p)
    return content if isinstance(content, str) else ''

def rollout_prompts(item):
    msgs = (_obj(item.get('request')).get('messages') if item.get('type') == 'model_io'
            else [item.get('payload')] if item.get('type') == 'response_item' else [])
    for msg in msgs or []:
        if _obj(msg).get('role') == 'user':
            text = _content_text(msg.get('content')).strip()
            if text and not text.startswith(('<environment_context>', '# AGENTS.md', '<INSTRUCTIONS>', '<system-reminder>')):
                yield text

def rollout_output(item):
    """Yield (kind, content, tool name) in wire order, excluding echoed history."""
    p = _obj(item.get('payload'))
    typ = p.get('type')
    if item.get('type') == 'model_io':
        resp = _obj(item.get('response'))
        yield 'thinking', resp.get('reasoningText'), None
        for call in resp.get('toolCalls') or []:
            fn = _obj(_obj(call).get('function') or call)
            yield 'tool', fn.get('arguments', fn.get('input', fn.get('args', {}))), fn.get('name') or fn.get('toolName')
        yield 'assistant', resp.get('text'), None
    elif item.get('type') == 'response_item':
        if typ == 'message' and p.get('role') == 'assistant':
            yield 'assistant', _content_text(p.get('content')), None
        elif typ == 'reasoning':
            yield 'thinking', _content_text(p.get('summary')), None
        elif typ in ('function_call', 'custom_tool_call'):
            yield 'tool', p.get('arguments', p.get('input', {})), p.get('name')

def _agent_log_lines(stream) -> Iterator[bytes]:
    """Yield newest-to-oldest JSONL records by seeking backwards in bounded chunks."""
    stream.seek(0, os.SEEK_END)
    pos = stream.tell()
    leftover = b""
    while pos > 0:
        size = min(AGENT_LOG_CHUNK, pos)
        pos -= size
        stream.seek(pos)
        pieces = (stream.read(size) + leftover).split(b"\n")
        leftover = pieces.pop(0)
        for line in reversed(pieces):
            if not line:
                continue
            yield line
    if leftover:
        yield leftover


def _agent_log_timestamp(value) -> float | None:
    if type(value) in (int, float):
        try:
            seconds = value / 1000.0 if value > 1e11 else float(value)
            return seconds if math.isfinite(seconds) else None
        except OverflowError:
            return None
    if not isinstance(value, str):
        return None
    try:
        # Python 3.9 accepts only three or six fractional digits; AGY can emit nanoseconds.
        value = ISO_FRACTION.sub(lambda m: "." + m[1][:6].ljust(6, "0"), value, count=1)
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _agent_log_entries(path: Path, limit: int, since: float | None) -> tuple:
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        key = (path, stat.st_mtime_ns, stat.st_size, limit, since)
        with _agent_log_lock:
            cached = _agent_log_cache.get(key)
            if cached is not None:
                _agent_log_cache.move_to_end(key)
                return cached
        lines = _agent_log_lines(stream)
        meta = {}
        newest_first = _parse_agent_log_lines(lines, limit, since, stat.st_mtime, meta)
        if not meta.get('model') and path.name.startswith('rollout-'):
            for line in lines:
                if b'"turn_context"' in line:
                    try:
                        meta['model'] = transcript_model(_obj(json.loads(line)))
                    except ValueError:
                        continue
                    if meta['model']:
                        break
        if not meta.get('model'):
            # Maki keeps its model only in the line-0 header, which a short reverse scan never reaches.
            stream.seek(0)
            first = stream.readline()
            if b'"header"' in first:
                try:
                    meta['model'] = transcript_model(_obj(json.loads(first)))
                except (ValueError, UnicodeDecodeError):
                    pass
    entries = list(reversed(newest_first)), meta.get('model')
    with _agent_log_lock:
        _agent_log_cache[key] = entries
        _agent_log_cache.move_to_end(key)
        if len(_agent_log_cache) > AGENT_LOG_CACHE_SIZE:
            _agent_log_cache.popitem(last=False)
    return entries


def assistant_blocks(item: dict) -> list[dict]:
    """Normalize assistant output without truncating inputs needed by the detailed task view."""
    kind = item.get("type")
    msg = item.get("message")
    if kind == "PLANNER_RESPONSE":
        blocks = [{"type": "thinking", "thinking": item.get("thinking")}, {"type": "text", "text": item.get("content")}]
        calls = item.get("tool_calls")
        for call in calls if isinstance(calls, list) else []:
            if isinstance(call, dict):
                fn = call.get("function") if isinstance(call.get("function"), dict) else call
                blocks.append({"type": "tool_use", "name": fn.get("name"), "input": fn.get("arguments", fn.get("input", {}))})
        return blocks
    if kind == "message_update":
        update = item.get("assistantMessageEvent")
        if isinstance(update, dict) and update.get("type") == "thinking_end":
            return [{"type": "thinking", "thinking": update.get("content")}]
    if isinstance(msg, dict) and (kind == "assistant" or (kind in ("message", "message_end") and msg.get("role") == "assistant")):
        blocks = msg.get("content")
        return [b for b in blocks if isinstance(b, dict)] if isinstance(blocks, list) else []
    d = _obj(item.get("d"))
    if item.get("t") == "msg" and d.get("role") == "assistant":
        content = d.get("content")
        if isinstance(content, list):
            return [b for b in content if isinstance(b, dict)]
        return [{"type": "text", "text": content}] if isinstance(content, str) and content else []
    return []


def record_timestamp(item: dict) -> float | None:
    msg = item.get("message")
    for value in (item.get("timestamp"), item.get("completedAt"), item.get("startedAt"), item.get("created_at"), msg.get("timestamp") if isinstance(msg, dict) else None,
                  _obj(item.get("d")).get("created_at")):
        ts = _agent_log_timestamp(value)
        if ts is not None:
            return ts
    return None


def _parse_agent_log_lines(lines: Iterator[bytes], limit: int, since: float | None, mtime: float | None = None, meta=None) -> list[dict]:
    newest_first = []
    pending = []
    pending_ts = None

    def append_prompts(prompts, ts):
        for text in reversed(prompts):
            if len(newest_first) < limit:
                newest_first.append({'kind': 'user', 'text': text[:AGENT_LOG_MAX_TEXT], 'ts': ts})
    final_thinking = set()
    for line in lines:
        try:
            item = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(item, dict):
            continue
        ts = record_timestamp(item)
        if ts is None:
            ts = mtime
        record_type = item.get("type")
        if meta is not None and not meta.get('model'):
            meta['model'] = transcript_model(item)
        if record_type in ('model_io', 'response_item'):
            prompts = list(rollout_prompts(item))
            if record_type == 'model_io':
                # Reverse scan: compare the newer request with this older history
                # before placing the newer turn's prompts ahead of its output.
                shared = 0
                for a, b in zip(prompts, pending):
                    if a != b:
                        break
                    shared += 1
                append_prompts(pending[shared:], pending_ts)
                pending = []
            if ts is not None and (since is None or ts > since):
                for kind, text, tool in reversed(list(rollout_output(item))):
                    if len(newest_first) >= limit:
                        break
                    extra = {}
                    out_kind = 'text' if kind == 'assistant' else 'tool_use' if kind == 'tool' else kind
                    if kind == 'tool' and tool:
                        value = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
                        extra = {'tool': tool, 'value': value[:AGENT_LOG_MAX_TEXT]}
                        text = f'{tool} {value}'
                    if isinstance(text, str) and text:
                        newest_first.append({'kind': out_kind, 'text': text[:AGENT_LOG_MAX_TEXT], 'ts': ts, **extra})
                if record_type == 'model_io':
                    pending, pending_ts = prompts, ts
                else:
                    append_prompts(prompts, ts)
            if len(newest_first) >= limit:
                break
            continue
        blocks = assistant_blocks(item)
        if ts is not None and (since is None or ts > since):
            msg = _obj(item.get('message'))
            if msg.get('role') == 'user' and record_type in ('user', 'message'):
                text = _content_text(msg.get('content'))
            elif record_type == 'USER_INPUT':
                text = _content_text(item.get('content'))
            elif item.get('t') == 'msg' and _obj(item.get('d')).get('role') == 'user':
                text = _content_text(item['d'].get('content'))  # tool_result blocks carry no 'text'
            else:
                text = ''
            if text:
                append_prompts([text], ts)
                if len(newest_first) >= limit:
                    break
        if record_type in ("message_end", "message"):
            final_thinking = {b["thinking"] for b in blocks if b.get("type") == "thinking" and isinstance(b.get("thinking"), str)}
        elif record_type == "message_start":
            final_thinking.clear()
        # An untimestamped update must not reappear after its final record falls behind `since`.
        if record_type == "message_update" and blocks and isinstance(blocks[0].get("thinking"), str):
            if blocks[0]["thinking"] in final_thinking:
                continue
        if ts is None or (since is not None and ts <= since):
            continue
        for block in reversed(blocks):
            kind = block.get("type")
            if kind in ("thinking", "text"):
                text = block.get("thinking" if kind == "thinking" else "text")
                if not isinstance(text, str) or not text:
                    continue
                entry = {"ts": ts, "kind": kind, "text": text[:AGENT_LOG_MAX_TEXT]}
            elif kind in ("tool_use", "toolCall"):
                tool = block.get("name")
                if not isinstance(tool, str):
                    continue
                value = json.dumps(block.get("input", block.get("arguments", {})), ensure_ascii=False, default=str)
                text = f"{tool} {value[:200]}".replace("\n", " ")
                entry = {"ts": ts, "kind": "tool_use", "text": text[:AGENT_LOG_MAX_TEXT], "tool": tool}
                if kind == "toolCall" or item.get("type") == "PLANNER_RESPONSE":
                    entry["value"] = value[:AGENT_LOG_MAX_TEXT]
            else:
                continue
            if len(text) > AGENT_LOG_MAX_TEXT:
                entry["truncated"] = True
            newest_first.append(entry)
            if len(newest_first) >= limit:
                break
        if len(newest_first) >= limit:
            break
    append_prompts(pending, pending_ts)
    return newest_first


def agent_log_response(params: dict[str, list[str]], home: Path) -> tuple[int, dict]:
    """Read a bounded local agent transcript tail for both dashboard servers."""
    allowed = {"session_id", "agent_id", "worktree", "pipeline_id", "task_id", "since", "limit"}
    if any(key not in allowed or len(values) != 1 for key, values in params.items()):
        return 400, {"status": "error", "message": "invalid agent_log parameters"}
    session_id = params.get("session_id", [""])[0]
    agent_id = params.get("agent_id", [None])[0]
    worktree = params.get("worktree", [None])[0]
    pipeline_id = params.get("pipeline_id", [None])[0]
    task_id = params.get("task_id", [None])[0]
    if ((pipeline_id is None) != (task_id is None)
            or any(not TRANSCRIPT_ID.fullmatch(s) or s in (".", "..") for s in (pipeline_id, task_id) if s is not None)
            or not TRANSCRIPT_ID.fullmatch(session_id) or session_id in (".", "..")
            or (agent_id is not None and (not TRANSCRIPT_ID.fullmatch(agent_id) or agent_id in (".", "..")))
            or (worktree is not None and (not WORKTREE_PATH.fullmatch(worktree)
                                          or any(part in (".", "..") for part in Path(worktree).parts)))
            or (agent_id is not None and worktree is not None)):
        return 400, {"status": "error", "message": "invalid session_id, agent_id, worktree, pipeline_id or task_id"}
    try:
        limit = int(params.get("limit", [str(AGENT_LOG_LIMIT)])[0])
        since = float(params["since"][0]) if "since" in params else None
        if not 1 <= limit <= AGENT_LOG_MAX_LIMIT or (since is not None and not math.isfinite(since)):
            raise ValueError
    except ValueError:
        return 400, {"status": "error", "message": "invalid since or limit"}
    try:
        transcript = _find_agent_transcript(session_id, agent_id, worktree, home, pipeline_id, task_id)
        if transcript is None:
            return 200, {"available": False, "reason": "Agent transcript not found"}
        entries, model = _agent_log_entries(transcript, limit, since)
    except (OSError, RuntimeError):
        return 200, {"available": False, "reason": "Agent transcript unavailable"}
    return 200, {"available": True, "source": transcript.name,
                 "model": model, "entries": entries, "next_since": max((entry["ts"] for entry in entries), default=since)}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A proxy relays 3xx answers verbatim; following them itself would hide them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def is_same_origin(origin: str | None, host: str | None) -> bool:
    """Mirror the dashboard write boundary before rewriting Origin for upstream."""
    if not origin:
        return True
    try:
        p = urllib.parse.urlparse(origin)
    except ValueError:
        return False
    if p.scheme == "https" and p.hostname in TUNNEL_HOSTS:
        return bool(host) and p.netloc == host
    return p.hostname in ("127.0.0.1", "localhost") and bool(host) and p.netloc == host

class V2Handler(http.server.BaseHTTPRequestHandler):
    server_version = "SantaV2/2.0"
    protocol_version = "HTTP/1.1"
    # `self.server.v2_upstream` / `.v2_static_dir` are set by make_server().

    @property
    def upstream(self) -> str:
        return self.server.v2_upstream

    @property
    def static_dir(self) -> Path:
        return self.server.v2_static_dir

    def log_message(self, format, *args):  # noqa: A002 - quiet per-request logging
        return

    # ── small helpers ────────────────────────────────────────────────────────────

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _is_api(self) -> bool:
        return urllib.parse.urlparse(self.path).path.startswith("/api/")

    # ── methods ──────────────────────────────────────────────────────────────────

    def do_GET(self):
        if urllib.parse.urlparse(self.path).path == "/v2api/agent_log":
            self._agent_log()
        elif self._is_api():
            self._proxy("GET")
        else:
            self._static()

    def _agent_log(self) -> None:
        """GET /v2api/agent_log: read local Claude JSONL thinking, text and tool calls.

        Parameters: session_id (required), agent_id or worktree (optional), since
        (epoch seconds, exclusive), limit (1–2000, default 300). The newest
        entries are selected and returned oldest-to-newest, with next_since set
        to the newest entry's timestamp (or the requested since when empty).
        A worker worktree selects its newest CLI transcript; sessions without
        transcripts return 200 with available=false. This route never forwards
        transcript content to v1.
        """
        params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query, keep_blank_values=True)
        self._json(*agent_log_response(params, Path.home()))

    def do_POST(self):
        self._proxy_or_404("POST")

    def do_PUT(self):
        self._proxy_or_404("PUT")

    def do_PATCH(self):
        self._proxy_or_404("PATCH")

    def do_DELETE(self):
        self._proxy_or_404("DELETE")

    def _proxy_or_404(self, method: str) -> None:
        if self._is_api():
            self._proxy(method)
        else:
            self._json(404, {"status": "error", "message": f"only /api/* is proxied, not {method} /static paths"})

    # ── static shell ─────────────────────────────────────────────────────────────

    def _static(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        try:
            path = urllib.parse.unquote(path)
        except ValueError:
            self._json(400, {"status": "error", "message": "malformed URL encoding"})
            return
        if "\x00" in path:
            self._json(403, {"status": "error", "message": "path traversal rejected"})
            return
        parts = [p for p in path.split("/") if p not in ("", ".")]
        if ".." in parts:
            self._json(403, {"status": "error", "message": "path traversal rejected"})
            return
        if not parts:
            parts = ["index.html"]
        candidate = self.static_dir.joinpath(*parts).resolve()
        root = self.static_dir.resolve()
        # Belt and braces under the ".." check: %-encoding tricks or symlinked names
        # must still never resolve outside the static root.
        if candidate != root and root not in candidate.parents:
            self._json(403, {"status": "error", "message": "path traversal rejected"})
            return
        if not candidate.is_file():
            self._json(404, {"status": "error", "message": f"no such file: /{'/'.join(parts)}"})
            return
        body = candidate.read_bytes()
        ctype = MIME_TYPES.get(candidate.suffix.lower()) \
            or (mimetypes.guess_type(candidate.name)[0] or "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # Always revalidate: a deploy must never pair new HTML with a cached old JS.
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    # ── reverse proxy ────────────────────────────────────────────────────────────

    def _reject_before_body(self, code: int, message: str) -> None:
        # Don't interpret an unread request body as another HTTP/1.1 request.
        self.close_connection = True
        self._json(code, {"status": "error", "message": message})

    def _proxy(self, method: str) -> None:
        if method not in ("GET", "HEAD") and not is_same_origin(self.headers.get("Origin"), self.headers.get("Host")):
            return self._reject_before_body(403, "cross-origin request blocked")
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            return self._reject_before_body(411, "chunked request bodies are not proxied; send Content-Length")
        raw_len = self.headers.get("Content-Length")
        try:
            n = int(raw_len) if raw_len is not None else 0
        except ValueError:
            return self._reject_before_body(400, "invalid Content-Length")
        if n < 0:
            return self._reject_before_body(400, "invalid Content-Length")
        if n > MAX_PROXY_BODY:
            return self._reject_before_body(413, "request body too large")
        body = self.rfile.read(n) if raw_len is not None else None

        headers = {}
        for h in ("Content-Type", "Accept", "Authorization"):
            v = self.headers.get(h)
            if v:
                headers[h] = v
        if body is not None:
            headers["Content-Length"] = str(len(body))
        if self.headers.get("Origin"):
            # The v1 dashboard rejects cross-site POSTs by comparing Origin's host:port
            # with its own Host (is_same_origin in dashboard/server.py). A browser tab on
            # the v2 port would trip that check, so the proxy presents the upstream origin.
            p = urllib.parse.urlparse(self.upstream)
            headers["Origin"] = f"{p.scheme}://{p.netloc}"

        req = urllib.request.Request(self.upstream + self.path, data=body, headers=headers, method=method)
        try:
            resp = _OPENER.open(req, timeout=UPSTREAM_TIMEOUT_S)
        except urllib.error.HTTPError as e:
            resp = e  # upstream's own 4xx/5xx is the answer — relay it, never mask it as 502
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
            self._json(502, {"status": "error", "message": f"upstream dashboard unreachable at {self.upstream}"})
            return

        try:
            self._relay(resp)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            # Client hung up (or the stream stalled) mid-body: nothing left to send.
            self.close_connection = True
        finally:
            resp.close()

    def _relay(self, resp) -> None:
        code = getattr(resp, "code", None) or getattr(resp, "status", 500)
        headers = resp.headers
        self.send_response(code)
        for h in PASSTHROUGH_HEADERS:
            v = headers.get(h)
            if v is not None:
                self.send_header(h, v)
        buffered = None
        has_body = code not in (204, 304)
        content_length = headers.get("Content-Length")
        if content_length is not None:
            self.send_header("Content-Length", content_length)
        elif has_body:
            # No length from upstream: buffer once so the HTTP/1.1 framing stays correct.
            buffered = resp.read()
            self.send_header("Content-Length", str(len(buffered)))
        self.end_headers()
        if not has_body:
            return
        if buffered is not None:
            if buffered:
                self.wfile.write(buffered)
            return
        while True:
            chunk = resp.read(STREAM_CHUNK)
            if not chunk:
                break
            self.wfile.write(chunk)


def make_server(host: str = "127.0.0.1", port: int = 0, upstream: str | None = None,
                static_dir: str | None = None) -> http.server.ThreadingHTTPServer:
    """Bind the v2 server; port 0 picks a free port (tests use this)."""
    httpd = http.server.ThreadingHTTPServer((host, port), V2Handler)
    httpd.v2_upstream = (upstream or os.environ.get("SANTA_V2_UPSTREAM") or DEFAULT_UPSTREAM).rstrip("/")
    httpd.v2_static_dir = Path(static_dir).resolve() if static_dir else STATIC_DIR.resolve()
    return httpd


def run_server() -> None:
    port = int(os.environ.get("SANTA_V2_PORT") or DEFAULT_PORT)
    upstream = os.environ.get("SANTA_V2_UPSTREAM") or DEFAULT_UPSTREAM
    httpd = make_server("127.0.0.1", port, upstream)
    print(f"🎅 SantaWork dashboard v2 → http://127.0.0.1:{httpd.server_address[1]} "
          f"(proxying /api/* to {httpd.v2_upstream})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    run_server()
