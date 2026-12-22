"""Service tab: chat — web UI backend for driving the Claude Code CLI.

Endpoints:
    GET  /api/svc/chat/overview
    GET  /api/svc/chat/ping
    GET  /api/svc/chat/sessions?q=<text>&cwd=<abs path>&no_project=1
    GET  /api/svc/chat/models[?refresh=1]
    GET  /api/svc/chat/history?session_id=<uuid>&limit=<int>&before=<offset>
    GET  /api/svc/chat/tail?session_id=<uuid>&offset=<int>
    POST /api/svc/chat/send
    POST /api/svc/chat/steer
    POST /api/svc/chat/stop
    POST /api/svc/chat/rename
    POST /api/svc/chat/settings
    POST /api/svc/chat/delete
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import mimetypes
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Union

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import provider_gateway
import svc_common
from chat_registry import registry_owners, validate_registry
from boss_policy import blocked_tools_for, load_harnesses, load_prompts, plans_dir_for, resolve_boss_context, maki_skills, project_roots  # noqa: E402
try:
    import svc_goals  # noqa: E402
except Exception:  # pragma: no cover
    svc_goals = None  # type: ignore[assignment]

CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
PROJECTS_DIR = Path.home() / "projects"
STATE_DIR = svc_common.santawork_home() / "chat"
SANTA_CLI = Path(__file__).resolve().parent.parent / "mods" / "claude-mod" / "dist" / "index.js"
BOSS_MODE = True

TRANSIENT_CHAT_ERROR_RE = re.compile(
    r"\A(?!.*(?:stopped_by_user|credit balance|invalid_api_key|model_not_found))"
    r".*?(?:upstream connection lost|UND_ERR_BODY_TIMEOUT|Body Timeout|ENETUNREACH|ECONNRESET|"
    r"ECONNREFUSED|ETIMEDOUT|socket hang up|fetch failed|EPIPE|502 Bad Gateway|"
    r"503 Service Unavailable|504 Gateway Timeout|overloaded_error)", re.IGNORECASE | re.DOTALL)
_NON_TRANSIENT_CHAT_ERROR_RE = re.compile(
    r"stopped_by_user|credit balance|invalid_api_key|model_not_found", re.IGNORECASE)

def _retry_config() -> tuple[int, tuple[float, ...]]:
    try:
        count = max(0, int(os.environ.get("SANTA_CHAT_TRANSIENT_RETRIES", "3")))
    except ValueError:
        count = 3
    try:
        delays = tuple(float(x) for x in os.environ.get("SANTA_CHAT_TRANSIENT_BACKOFF", "5,15,45").split(","))
        if not delays or any(not 0 <= x < float("inf") for x in delays):
            raise ValueError("invalid backoff")
    except ValueError:
        delays = (5.0, 15.0, 45.0)
    return count, delays

TRANSIENT_RETRY_MAX, TRANSIENT_RETRY_DELAYS = _retry_config()

ALLOWED_PERMISSION_MODES = [
    "bypassPermissions",
    "acceptEdits",
    "auto",
    "manual",
    "dontAsk",
    "plan",
]
DEFAULT_PERMISSION_MODE = "bypassPermissions"

_SESSION_ID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")
_MAX_BLOCK_TEXT_LEN = 20000
MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_ATTACHMENTS_BYTES = 50 * 1024 * 1024
IMAGE_MIME_TYPES = frozenset(("image/png", "image/jpeg", "image/gif", "image/webp"))
_UPLOAD_NAME_RE = re.compile(r"^[0-9]+-[A-Za-z0-9._-]+$")
_PROMPTS = load_prompts()
_ATTACHMENT_NOTE_HEADER = _PROMPTS["attachmentNoteHeader"]
_StdinFrame = Union[bytes, Callable[[], AbstractContextManager[Union[bytes, Callable[[], bytes]]]]]
_ATTACHMENT_NOTE_LINE = re.compile(r"^- (/.+) \(([^()\n]+), ([0-9]+) bytes\)$")
# Never serialize a 20 MB image into history/tail JSON. Saved uploads have a URL instead.
_MAX_INLINE_IMAGE_BASE64 = 256 * 1024


@dataclass(frozen=True)
class Attachment:
    name: str
    mime: str
    data: bytes


def _clean_attachment_name(name: str) -> str:
    """Keep only a portable basename, never a path or a special dot filename."""
    basename = name.replace("\\", "/").split("/")[-1]
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", basename)[:160].strip(".")
    if not safe:
        raise ValueError("attachment name must contain a filename")
    return safe


def _validate_attachments(raw: Any) -> list[Attachment]:
    if not isinstance(raw, list):
        raise ValueError("attachments must be an array")
    if len(raw) > MAX_ATTACHMENTS:
        raise ValueError(f"too many attachments (maximum {MAX_ATTACHMENTS})")
    total = 0
    attachments: list[Attachment] = []
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"]:
            raise ValueError(f"attachment {index} needs a filename")
        name = _clean_attachment_name(item["name"])
        mime = item.get("mime")
        if not isinstance(mime, str) or not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", mime):
            raise ValueError(f"attachment {index} has an invalid MIME type")
        data_b64 = item.get("data_base64")
        if not isinstance(data_b64, str):
            raise ValueError(f"attachment {index} needs base64 data")
        # Refuse enormous strings before allocating memory for a decoded copy.
        if len(data_b64) > ((MAX_ATTACHMENT_BYTES + 2) // 3) * 4:
            raise ValueError(f"attachment {index} exceeds 20 MB")
        try:
            data = base64.b64decode(data_b64, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError(f"attachment {index} has invalid base64") from None
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"attachment {index} exceeds 20 MB")
        total += len(data)
        if total > MAX_ATTACHMENTS_BYTES:
            raise ValueError("attachments exceed 50 MB total")
        attachments.append(Attachment(name, mime.lower(), data))
    return attachments


def _uploads_dir(session_id: str) -> Path:
    return Path(STATE_DIR) / "uploads" / session_id


def _save_attachments(session_id: str, attachments: list[Attachment]) -> list[tuple[Attachment, Path]]:
    directory = _uploads_dir(session_id)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = str(time.time_ns())
    saved: list[tuple[Attachment, Path]] = []
    try:
        for i, attachment in enumerate(attachments):
            # Prefix keeps names unique across turns; the ordinal dedupes identical names in a turn.
            path = directory / f"{stamp}-{i}-{attachment.name}"
            try:
                with path.open("xb") as target:
                    target.write(attachment.data)
            except OSError:
                path.unlink(missing_ok=True)
                raise
            saved.append((attachment, path.resolve()))
    except OSError:
        for _, path in saved:
            path.unlink(missing_ok=True)
        raise
    return saved


def _attachment_prompt(prompt: Any, attachments: list[Attachment]) -> str:
    if not isinstance(prompt, str):
        return ""
    return prompt if prompt.strip() else (_PROMPTS["attachmentFallback"] if attachments else "")

def _attachment_note(saved: list[tuple[Attachment, Path]]) -> str:
    return "\n\n" + _ATTACHMENT_NOTE_HEADER + "\n" + "\n".join(
        f"- {path} ({attachment.mime}, {len(attachment.data)} bytes)" for attachment, path in saved
    )


def _upload_path(session_id: str, name: str) -> Path | None:
    if not _is_valid_session_id(session_id) or not isinstance(name, str) or not _UPLOAD_NAME_RE.fullmatch(name):
        return None
    directory = _uploads_dir(session_id).resolve()
    path = (directory / name).resolve()
    return path if path.parent == directory and path.is_file() else None


def _upload_display_name(name: str) -> str:
    """Strip the uniqueness prefix added on save: '{stamp}-{i}-{filename}'."""
    return name.split("-", 2)[-1]


def _drop_uploads(*session_ids: str) -> None:
    """Delete the saved attachments of the given chats (used when a chat goes away)."""
    for session_id in {sid for sid in session_ids if _is_valid_session_id(sid)}:
        shutil.rmtree(_uploads_dir(session_id), ignore_errors=True)


def _upload_url(session_id: str, name: str) -> str:
    from urllib.parse import urlencode
    return "/api/svc/chat/upload?" + urlencode({"session_id": session_id, "name": name})


def _attachment_blocks(text: str, session_id: str) -> tuple[str, list[dict[str, Any]]]:
    """Turn our own path note into file chips while keeping the user's text separate."""
    if not _is_valid_session_id(session_id):
        return text, []
    marker = "\n\n" + _ATTACHMENT_NOTE_HEADER + "\n"
    before, sep, note = text.rpartition(marker)
    if not sep:
        return text, []
    lines = note.splitlines()
    blocks = []
    for line in lines:
        match = _ATTACHMENT_NOTE_LINE.fullmatch(line)
        if not match:
            return text, []
        path = _upload_path(session_id, Path(match.group(1)).name)
        if path is None or str(path) != match.group(1):
            return text, []
        size = int(match.group(3))
        try:
            if size != path.stat().st_size:
                return text, []
        except OSError:
            # The upload went away between the is_file() check and here.
            return text, []
        mime = match.group(2)
        blocks.append({"type": "file", "name": _upload_display_name(path.name), "mime": mime,
                       "size": size, "url": _upload_url(session_id, path.name)})
    return (before, blocks) if blocks else (text, [])


def handle_get_upload(query: dict[str, list[str]]) -> tuple[int, dict[str, Any] | tuple[Path, str]]:
    sid = (query.get("session_id") or [""])[0]
    name = (query.get("name") or [""])[0]
    if not isinstance(sid, str) or not _is_valid_session_id(sid) or not isinstance(name, str) or not _UPLOAD_NAME_RE.fullmatch(name):
        return 400, {"status": "error", "message": "invalid upload path"}
    path = _upload_path(sid, name)
    if path is None:
        path = _upload_path(_old_to_new_session_id.get(sid, sid), name)
    if path is None:
        old_sid = next((old for old, new in _old_to_new_session_id.items() if new == sid), sid)
        path = _upload_path(old_sid, name)
    if path is None:
        return 404, {"status": "error", "message": "upload not found"}
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return 200, (path, mime)


# Single source for non-chat model ids: server.py NON_CHAT and scripts/check-chat-models.py reuse this object.
NON_CHAT_MODELS = re.compile(r"tts|voice|^emb/|embedding|image|whisper|rerank|(?:^|[/_.-])jev(?:$|[/_.-])", re.I)
CHAT_HIDDEN_MODELS_PATH = Path(__file__).resolve().parent.parent / "config" / "chat_hidden_models.json"

SWARM_ENV_KEYS = {
    "SANTA_TASK_ID",
    "SANTA_SWARM",
    "SANTA_ROLE",
    "SANTA_PIPELINE_ID",
    "SANTA_PARENT_SESSION",
    "SANTA_PROJECT",
}

_EXPLICIT_HOST_KEYS = {
    "CLAUDECODE",
    "CLAUDE_PID",
    "CLAUDE_EFFORT",
    "CLAUDE_AGENT_SDK_VERSION",
    "CLAUDE_PREVIEW_CLASSIFIER_FLOOR",
}

logger = logging.getLogger(__name__)


def child_env(base: Mapping[str, str]) -> dict[str, str]:
    env = dict(base)

    # (a) removes the SANTA_* keys as today
    for k in list(env.keys()):
        if k.startswith("SANTA_") or k in SWARM_ENV_KEYS or re.search(r"(?:^|_)(?:KEY|TOKEN|PASSWORD|SECRET)$", k, re.I):
            env.pop(k, None)

    # Read settings.json if available
    settings_env: dict[str, Any] = {}
    spath = Path(CLAUDE_SETTINGS)
    try:
        if spath.is_file():
            data = json.loads(spath.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("env"), dict):
                settings_env = data["env"]
    except (OSError, ValueError) as err:
        logger.warning("Failed to read settings file %s: %s", spath, err)
        settings_env = {}

    if settings_env.get("ANTHROPIC_BASE_URL"):
        env.pop("ANTHROPIC_BASE_URL", None)

    # (c) removes CLAUDECODE, CLAUDE_PID, CLAUDE_EFFORT, CLAUDE_AGENT_SDK_VERSION,
    # CLAUDE_PREVIEW_CLASSIFIER_FLOOR and every key starting with CLAUDE_CODE_ -
    # EXCEPT keys that the settings.json env block itself defines (keep those as they are)
    for k in list(env.keys()):
        if k in _EXPLICIT_HOST_KEYS or k.startswith("CLAUDE_CODE_"):
            if k not in settings_env:
                env.pop(k, None)

    # (d) sets the two BASH_*_TIMEOUT_MS values as today
    env["BASH_DEFAULT_TIMEOUT_MS"] = "3600000"
    env["BASH_MAX_TIMEOUT_MS"] = "7200000"

    return env


CONFIG_PATH = svc_common.config_path()
DASHBOARD_URL = svc_common.local_url(*svc_common.listen_address())
PI_AGENT_DIR = Path(os.environ.get("PI_CODING_AGENT_DIR") or (Path.home() / ".pi" / "agent"))
PI_SESSIONS = PI_AGENT_DIR / "sessions"
PI_MOD_EXT = Path(__file__).resolve().parent.parent / "mods" / "pi-mod" / "extensions" / "santaclaude" / "index.js"
PI_MOD_SKILLS = Path(__file__).resolve().parent.parent / "mods" / "pi-mod" / "skills"

CLI_BIN_DIRS = ("~/.local/bin", "~/.bun/bin", "~/.cargo/bin", "/opt/homebrew/bin", "/usr/local/bin")


def _executable(p: str) -> bool:
    return os.path.isfile(p) and os.access(p, os.X_OK)


def _auto_bin(name: str) -> str | None:
    """launchd starts the dashboard with a bare PATH, so also probe the usual install dirs."""
    found = shutil.which(name)
    if found:
        return found
    for d in CLI_BIN_DIRS:
        p = os.path.join(os.path.expanduser(d), name)
        if _executable(p):
            return p
    return None


def _cli_paths_from_cfg(cfg: dict) -> dict:
    ep = cfg.get("engine_policy") if isinstance(cfg, dict) else None
    raw = ep.get("cli_paths") if isinstance(ep, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    return {k: raw[k] if isinstance(raw.get(k), str) else "" for k in ("pi", "maki")}


def _configured_bin(name: str, cfg: dict) -> tuple[bool, str | None]:
    """(explicit, path): an explicitly configured path that is not executable resolves to None, never to PATH."""
    p = os.path.expanduser(_cli_paths_from_cfg(cfg).get(name, "").strip())
    if not p:
        return False, None
    return True, os.path.abspath(p) if _executable(p) else None


def resolve_cli_bin(name: str, cfg: dict | None = None) -> str | None:
    """SANTA_<NAME>_BIN, then engine_policy.cli_paths.<name>, then PATH + common install dirs."""
    env = os.environ.get(f"SANTA_{name.upper()}_BIN")
    if env:
        return env
    if cfg is None:
        cfg = {"engine_policy": _json_section(CONFIG_PATH, "engine_policy")}
    explicit, path = _configured_bin(name, cfg)
    return path if explicit else _auto_bin(name)


def _find_pi_bin() -> str | None:
    override = os.environ.get("SANTA_PI_BIN")
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return os.path.abspath(override)
    return _auto_bin("pi")

PI_BIN: str | None = _find_pi_bin()

_VALID_CLIS = ("pi", "maki")
MAKI_BOSS_PLUGIN = Path(__file__).resolve().parent / "maki_boss_plugin.lua"
MAKI_PROMPT_ENRICH: bool = True
_SANTA_CTX_OPEN = "<santaclaude-context>"
_SANTA_CTX_CLOSE = "</santaclaude-context>"

def _find_maki_bin() -> str | None:
    override = os.environ.get("SANTA_MAKI_BIN")
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return os.path.abspath(override)
    return _auto_bin("maki")

MAKI_BIN: str | None = _find_maki_bin()

def _json_section(path: Path, key: str) -> dict:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(obj, dict) and isinstance(obj.get(key), dict):
            return obj[key]
    except (ValueError, OSError):
        pass
    return {}

def _configured_default_cli() -> str:
    raw = _json_section(CONFIG_PATH, "engine_policy").get("default_cli")
    return raw if raw in _VALID_CLIS else "maki"

def _chat_cli(chat: dict) -> str:
    return chat.get("cli") if chat.get("cli") in _VALID_CLIS else _configured_default_cli()


def _cli_bin(cli: str) -> str | None:
    if cli not in _VALID_CLIS:
        return None
    env = os.environ.get(f"SANTA_{cli.upper()}_BIN")
    if env:
        return env if os.path.exists(env) else None
    explicit, path = _configured_bin(cli, {"engine_policy": _json_section(CONFIG_PATH, "engine_policy")})
    if explicit:
        return path
    # import-time auto-detect (tests monkeypatch these); re-probe in case the CLI was installed later
    binary = {"maki": MAKI_BIN, "pi": PI_BIN}.get(cli)
    return binary if binary and os.path.exists(binary) else None


def _effective_cli(default: str) -> str:
    if not _cli_bin(default):
        other = "pi" if default == "maki" else "maki"
        if _cli_bin(other):
            return other
    return default


def boss_policy(no_project: bool = False, cwd: str | os.PathLike | None = None, harness: str = "maki",
                role: str = "boss") -> str:
    return _boss_context(no_project, cwd, harness, role)["text"]

def _boss_context(no_project, cwd, harness, role, *, home=None):
    # Render for the web chat child, not the dashboard's (possibly swarm-worker) session.
    env = os.environ.copy()
    env.pop("SANTA_SWARM", None)
    env.pop("SANTA_NO_PROJECT", None)
    if home is not None:
        env["HOME"] = str(home)
    ctx = resolve_boss_context(harness=harness, no_project=no_project, cwd=cwd,
                               santa_cli=str(SANTA_CLI), env=env, channel="dashboard", role=role,
                               watcher_available=_watcher_ready())
    try:
        lang = str(json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("response_language") or "")
    except (OSError, ValueError, AttributeError):
        lang = ""
    lang = lang.strip() or "English"
    if lang.lower() == "auto":
        lang = "the same language as the user's message"
    if isinstance(ctx, dict) and isinstance(ctx.get("text"), str) and ctx.get("text") and "[Human Response Language:" not in ctx["text"]:
        ctx = {**ctx, "text": ctx["text"].rstrip() + f"\n\n[Human Response Language: Reply to the human user in {lang}.]"}
    return ctx

def no_project_dir() -> Path:
    """Directory for chats without a project; derived from STATE_DIR at call time
    (so tests can redirect STATE_DIR and this follows)."""
    return Path(STATE_DIR) / "no-project"


def _maki_state_dir() -> Path:
    """Persistent Maki XDG state home (session transcripts for --resume); derived from STATE_DIR at call time."""
    return Path(STATE_DIR) / "maki-state"


def _maki_data_dir() -> Path:
    """Persistent Maki XDG data home; derived from STATE_DIR at call time."""
    return Path(STATE_DIR) / "maki-data"


def _chat_cfg_dir(session_id: str) -> Path:
    """Per-session harness configuration; no provider credentials on disk."""
    return Path(STATE_DIR) / "maki-cfg" / session_id


def _drop_chat_cfg(*session_ids: str) -> None:
    """Delete the generated harness config tree of the given chats (used when a chat goes away)."""
    for session_id in {sid for sid in session_ids if _is_valid_session_id(sid)}:
        shutil.rmtree(_chat_cfg_dir(session_id), ignore_errors=True)


_MAKI_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")


def _host_of(url: str) -> str | None:
    """host:port (or host) of a URL, for Maki's net_hosts / allowed_private_hosts (cliBackends.ts hostOf)."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port  # ValueError on an invalid port, like new URL() throwing
        hostname = parts.hostname
    except ValueError:
        return None
    if not hostname:
        return None
    if port and port != (443 if parts.scheme == "https" else 80):
        return f"{hostname}:{port}"
    return hostname


def _lua_quote(value: str) -> str:
    """A double-quoted Lua string literal: quotes/backslashes escaped, control bytes as 3-digit decimal escapes."""
    out = ['"']
    for ch in value:
        code = ord(ch)
        if ch in ('"', "\\"):
            out.append("\\" + ch)
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\{code:03d}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _maki_server_name(name: str, used: set[str]) -> str:
    """Maki server names must be ASCII alphanumerics + hyphens (no dots); keep them deterministic and unique."""
    base = re.sub(r"^-+|-+$", "", re.sub(r"[^A-Za-z0-9-]+", "-", name)) or "server"
    candidate, i = base, 2
    while candidate in used:
        candidate = f"{base}-{i}"
        i += 1
    used.add(candidate)
    return candidate


def _toml_key(name: str) -> str:
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name)


def _toml_inline_table(record: dict[str, Any]) -> str:
    return "{ " + ", ".join(f"{_toml_key(k)} = {json.dumps(str(v))}" for k, v in record.items()) + " }"


def _maki_mcp_toml(mcp_servers: dict[str, Any]) -> str:
    """Claude-style { mcpServers } → Maki mcp.toml ([mcp.<name>] command/environment or url/headers, timeout)."""
    used: set[str] = set()
    sections: list[str] = []
    for name, entry in mcp_servers.items():
        if not isinstance(entry, dict):
            raise ValueError("Invalid scoped MCP config")
        lines = [f"[mcp.{_maki_server_name(str(name), used)}]"]
        etype = entry.get("type") if isinstance(entry.get("type"), str) else ("http" if entry.get("url") else "stdio")
        if etype == "stdio":
            command = entry.get("command")
            if not isinstance(command, str) or not command:
                raise ValueError("Invalid scoped MCP config")
            args = [str(a) for a in entry.get("args")] if isinstance(entry.get("args"), list) else []
            lines.append("command = [" + ", ".join(json.dumps(s) for s in [command, *args]) + "]")
            if isinstance(entry.get("env"), dict):
                lines.append(f"environment = {_toml_inline_table(entry['env'])}")
        else:
            url = entry.get("url")
            if not isinstance(url, str) or not url:
                raise ValueError("Invalid scoped MCP config")
            lines.append(f"url = {json.dumps(url)}")
            if isinstance(entry.get("headers"), dict):
                lines.append(f"headers = {_toml_inline_table(entry['headers'])}")
        raw_timeout = entry.get("timeout")
        if raw_timeout is None:
            raw_timeout = entry.get("startup_timeout")
        timeout: int | None = None
        if isinstance(raw_timeout, bool):
            timeout = int(raw_timeout)
        elif isinstance(raw_timeout, int):
            timeout = raw_timeout
        elif isinstance(raw_timeout, float) and raw_timeout.is_integer():
            timeout = int(raw_timeout)
        elif isinstance(raw_timeout, str):
            try:
                value = float(raw_timeout)
                timeout = int(value) if value.is_integer() else None
            except ValueError:
                timeout = None
        if timeout is not None and timeout > 0:
            lines.append(f"timeout = {timeout}")
        sections.append("\n".join(lines))
    return "\n\n".join(sections) + "\n" if sections else ""


def _chat_provider(model: str) -> tuple[dict | None, str]:
    providers = provider_gateway.custom_providers(CONFIG_PATH)
    if not model:
        for p in providers:
            if p.get("enabled", True) and _active_models(p):
                return p, _active_models(p)[0]
        return None, ""
    slug, _, upstream = model.partition("/")
    for p in providers:
        if slug == p["id"] and upstream:
            if not p.get("enabled", True):
                raise ValueError("selected provider is disabled")
            return p, upstream
    return None, model


def _api_format(provider) -> str:
    return provider_gateway.API_FORMATS.get(provider.get("api_format"), "openai-completions")


def _gateway_url(provider) -> str:
    root = f"{DASHBOARD_URL}/api/provider-gateway/{provider['id']}"
    return root if _api_format(provider) == "anthropic-messages" else root + "/v1"


def _prepare_chat_env(cli, *, session_id, model, effort, mcp, perm_mode):
    if cli == "maki":
        return _prepare_maki_chat_env(session_id=session_id, model=model, effort=effort, mcp=mcp, perm_mode=perm_mode)
    provider, model_id = _chat_provider(model)
    if not provider:
        return model_id, {}
    agent_dir = _chat_cfg_dir(session_id) / "pi"
    agent_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in ("auth.json", "mcp.json", "settings.json", "extensions", "bin"):
        source = PI_AGENT_DIR / name
        if source.exists() and not (agent_dir / name).is_symlink():
            (agent_dir / name).symlink_to(source.resolve())
    providers = _json_section(PI_AGENT_DIR / "models.json", "providers")
    providers[provider["id"]] = {"baseUrl": _gateway_url(provider), "api": _api_format(provider),
                                 "authHeader": True, "apiKey": "$SANTA_PI_GATEWAY_KEY",
                                 "models": [{"id": model_id, "name": model_id}]}
    svc_common.write_json(agent_dir / "models.json", {"providers": providers})
    return f"{provider['id']}/{model_id}", {"PI_CODING_AGENT_DIR": str(agent_dir),
                                            "SANTA_PI_GATEWAY_KEY": provider_gateway.client_token()}


def _read_worker_memory_token() -> str:
    env_tok = os.environ.get("SANTA_WORKER_MEMORY_TOKEN", "").strip()
    if env_tok:
        return env_tok
    base = svc_common.santawork_home()
    for name in ("worker-memory.token", "worker-memory-token"):
        try:
            tok = (base / name).read_text(encoding="utf-8").strip()
            if tok:
                return tok
        except OSError:
            continue
    return ""


def _prepare_maki_chat_env(*, session_id: str, model: str, effort: str, mcp: bool,
                           perm_mode: str) -> tuple[str, dict[str, str]]:
    """Build the per-session isolated Maki XDG config tree (parity with cliBackends.ts prepareMakiAgentDir)
    and the child env for one Dashboard Chat Boss turn. The gateway key only ever flows back via the
    returned env (SANTA_MAKI_GATEWAY_KEY): it is NEVER written to disk.
    Returns (resolved_model_id, extra_env)."""
    provider, model_id = _chat_provider(model)
    fmt = _api_format(provider) if provider else "anthropic-messages"
    codec = {"anthropic-messages": "anthropic", "openai-completions": "openai",
             "openai-responses": "openai-responses"}[fmt]
    family = "generic" if codec == "anthropic" else "gpt"
    provider_base_url = _gateway_url(provider) if provider else None
    slug = provider["id"] if provider else ""
    context_window = 1000000 if "[1m]" in model_id else 200000

    cfg_dir = _chat_cfg_dir(session_id)
    maki_dir = cfg_dir / "maki"
    state_dir = _maki_state_dir()
    data_dir = _maki_data_dir()
    for directory in (cfg_dir, maki_dir, maki_dir / "lua", state_dir, data_dir):
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)

    mesh_host = svc_common.services_host()
    dash_port = urllib.parse.urlparse(DASHBOARD_URL).port or 19898
    mesh_dash = f"http://{mesh_host}:{dash_port}" if mesh_host and mesh_host not in ("127.0.0.1", "localhost") else ""
    hosts = list(dict.fromkeys(filter(None, (
        _host_of(DASHBOARD_URL),
        _host_of(provider_base_url or ""),
        _host_of(os.environ.get("SANTAWORK_SERVER_URL", "")),
        _host_of(os.environ.get("SANTAWORK_URL", "")),
        _host_of(mesh_dash),
    ))))

    def _write_private(name: str, text: str) -> None:
        path = maki_dir / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        os.chmod(path, 0o600)

    # Maki only sends plugin auth() credentials over plain HTTP to an origin the user declared here.
    provider_file = maki_dir / "providers.toml"
    if provider_file.is_symlink():
        provider_file.unlink()
    if provider:
        _write_private("providers.toml", f"[{_toml_key(slug)}]\nbase_url = {json.dumps(provider_base_url)}\n")
    else:
        provider_file.unlink(missing_ok=True)
        native_cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "maki"
        if (native_cfg / "providers.toml").is_file():
            provider_file.symlink_to((native_cfg / "providers.toml").resolve())
        native_auth = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")) / "maki" / "auth"
        if native_auth.is_dir() and not (state_dir / "maki" / "auth").exists():
            (state_dir / "maki").mkdir(exist_ok=True)
            (state_dir / "maki" / "auth").symlink_to(native_auth.resolve())
    _write_private("plugin.toml", "[permissions]\nenv = true\nfs_read = true\nrun = true\nsession_read = true\n"
                   "session_write = true\nnet = true\nnet_hosts = ["
                   + ", ".join(json.dumps(h) for h in hosts) + "]\n")

    have_boss_plugin = False
    if MAKI_BOSS_PLUGIN.is_file():
        try:
            plugin_target = maki_dir / "lua" / "santa_boss.lua"
            shutil.copyfile(MAKI_BOSS_PLUGIN, plugin_target)
            os.chmod(plugin_target, 0o600)
            have_boss_plugin = True
        except OSError as err:
            logger.warning("chat %s: cannot install the maki boss plugin: %s", session_id, err)

    auth_headers = ("{ authorization = 'Bearer ' .. token, ['x-api-key'] = token }" if codec == "anthropic"
                    else "{ authorization = 'Bearer ' .. token }")
    setup_lines = []
    if perm_mode == "bypassPermissions":
        setup_lines.append("  always_yolo = true,")
    if effort in _MAKI_EFFORTS:
        setup_lines.append(f"  always_thinking = {_lua_quote(effort)},")
    register = [
        f"local model_id = {_lua_quote(model_id)}",
        "maki.provider.register({",
        f"  slug = {_lua_quote(slug)},",
        f"  display_name = {_lua_quote(slug)},",
        f"  codec = {_lua_quote(codec)},",
        f"  family = {_lua_quote(family)},",
        "  accepts_arbitrary_models = true,",
        f"  context_window = {context_window},",
        "  max_output_tokens = 32000,",
        "  models = {",
        f"    {{ prefixes = {{ model_id }}, supports_vision = true, supports_thinking = true, context_window = {context_window}, max_output_tokens = 32000 }},",
        "  },",
        "  -- The model is fixed per session: no discovery round-trip to the gateway at startup.",
        "  list_models = function() return { { id = model_id } } end,",
        "  auth = function()",
        "    local token = maki.uv.os_getenv('SANTA_MAKI_GATEWAY_KEY')",
        "    -- Missing key: send no credentials; the gateway's 401 surfaces as the session's auth failure.",
        "    if token == nil or token == '' then return { headers = {} } end",
        f"    return {{ headers = {auth_headers} }}",
        "  end,",
        "})",
    ] if provider else []
    init_lua = "\n".join(register + [
        "maki.setup({",
        *setup_lines,
        "  instructions = { files = {} },",
        f"  net = {{ allowed_private_hosts = {{ {', '.join(_lua_quote(h) for h in hosts)} }} }},",
        "  plugins = { skill = { plugin_dev = false } },",
        "})",
    ] + (["require('santa_boss')"] if have_boss_plugin else []) + [""])
    _write_private("init.lua", init_lua)

    if mcp and perm_mode != "plan":
        servers: dict[str, Any] = {}
        for source in (Path.home() / ".claude.json", CLAUDE_SETTINGS):
            try:
                parsed = json.loads(source.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(parsed, dict) and isinstance(parsed.get("mcpServers"), dict):
                servers.update(parsed["mcpServers"])
        try:
            toml = _maki_mcp_toml(servers)
        except ValueError as err:
            logger.warning("chat %s: cannot convert MCP config for maki: %s", session_id, err)
            toml = ""
        if toml:
            _write_private("mcp.toml", toml)
        else:
            maki_dir.joinpath("mcp.toml").unlink(missing_ok=True)
    else:
        maki_dir.joinpath("mcp.toml").unlink(missing_ok=True)

    skills_dir = maki_dir / "skills"
    skills_dir.mkdir(mode=0o700, exist_ok=True)
    if skills_dir.is_symlink():
        raise OSError("invalid Maki skills directory")
    try:
        skills = maki_skills()
    except (ValueError, subprocess.SubprocessError) as err:
        raise OSError(f"cannot render Maki skills: {err}") from err
    for name, text in skills.items():
        if not re.fullmatch(r"santa-[a-z]+", name):
            raise OSError("invalid Maki skill name")
        folder = skills_dir / name
        if folder.is_symlink():
            folder.unlink()
        folder.mkdir(mode=0o700, exist_ok=True)
        _write_private(f"skills/{name}/SKILL.md", text)

    extra_env: dict[str, str] = {
        "XDG_CONFIG_HOME": str(cfg_dir),
        "XDG_STATE_HOME": str(state_dir),
        "XDG_DATA_HOME": str(data_dir),
        "CLAUDE_CODE_SESSION_ID": session_id,
        "SANTA_MAKI_MODEL": model_id,
    }
    if provider:
        extra_env["SANTA_MAKI_GATEWAY_KEY"] = provider_gateway.client_token()
    boss_mem_token = _read_worker_memory_token()
    if boss_mem_token:
        extra_env["SANTA_WORKER_MEMORY_TOKEN"] = boss_mem_token
    for key in ("SANTA_STUDIO_HOST", "SANTA_WORKER_MEMORY_PORT"):
        if key in os.environ:
            extra_env[key] = os.environ[key]
    return (f"{slug}/{model_id}" if provider else model_id), extra_env


_STDIN_CLOSE = object()
_FOLLOWUP_HISTORY = 50  # finished (delivered/dropped) follow-up records kept per chat for /tail polling


@dataclass(eq=False)
class _QueuedInput:
    """A /steer or /send accepted after the turn's result closed stdin (the CLI needs ~0.6 s more to exit).
    It runs in ONE follow-up turn started when the old process is gone."""
    id: str
    prompt: str
    saved: list[tuple[Attachment, Path]]
    token: str | None
    overrides: dict[str, Any]  # model/effort/mcp/permission_mode a queued /send asked for
    worker_mail: bool = False
    project_binding: list[str] | None = None


class SessionState:
    def __init__(self) -> None:
        self.busy: bool = False
        self.cli: str = "maki"
        self.live_blocks: list[dict[str, Any]] = []
        self.error: str | None = None
        self.result: dict[str, Any] | None = None
        self.process: subprocess.Popen | None = None
        self.stopped_by_user: bool = False
        self.transient_retries: int = 0
        self.retry_cancel: threading.Event | None = None
        self.flight_id = ""
        self.queue: queue.Queue[Any] = queue.Queue()
        self.inputs_sent: int = 0
        self.inputs_acked: int = 0
        self.input_pid: int | None = None
        self.input_closed: bool = True
        self.mail_fenced = False
        self.turn_id = ""
        self.checker = False
        self.mail_inputs: dict[int, list] = {}  # token metadata only; never retry an attempted pipe write
        # Follow-up inputs: accepted while no process can take them; never dropped except by Stop or spawn failure.
        self.followups: list[_QueuedInput] = []  # waiting (old process exiting, or new one just installed)
        self.reserved: list[_QueuedInput] = []   # taken by the hand-over that is starting the follow-up process
        self.handoff: bool = False               # old process gone, follow-up process not installed yet (busy)
        self.followup_log: list[dict[str, Any]] = []  # {id, status, input_pid, input_seq} for /tail
        self.followup_prompts: dict[str, str] = {}    # queued item.id -> prompt, for /tail pending_inputs
        self.steer_log: list[dict[str, Any]] = []     # {seq, pid, prompt, interrupted} of steered inputs
        self.dropped_inputs: int = 0
        # Approach A (reuse-process interrupt-and-steer): wait for the running turn to unwind on the SAME CLI process
        # after sending a native abort/interrupt, then write interrupt_bytes without closing stdin or respawning.
        self.interrupting: bool = False
        self.interrupt_req_id: str | None = None
        self.interrupt_pending: _QueuedInput | None = None
        self.interrupt_bytes: _StdinFrame | None = None
        self.interrupt_acked: bool = False
        self.interrupt_turn_done: bool = False


_turn_lock = threading.Lock()
_registry_lock = threading.Lock()
_session_states: dict[str, SessionState] = {}
_old_to_new_session_id: dict[str, str] = {}

# ── Agent mail hook (dashboard/agent_watcher.py) ──
_bus_sinks: tuple[Any, ...] = ()
_mail_token = None
_watcher_ready = lambda: False
_restore_binding = None
_bus_dropped = 0
_BUS_SINK_MAX = 20000
# Registry fields a mail-opened session may carry (set only through the keyword-only _bus argument below).
_BUS_REGISTRY_KEYS = ("origin", "parent", "hop", "spawn_kind", "claim_id", "thread", "letter_id", "checker_agent_id", "project_binding")


def _bus_emit(kind: str, sid: str, **data: Any) -> None:
    global _bus_dropped
    sinks = _bus_sinks
    if not sinks:
        return
    ev = {"kind": kind, "sid": sid, "t": time.time(), **data}
    for sink in sinks:
        if len(sink) < _BUS_SINK_MAX:
            sink.append(ev)
        else:
            _bus_dropped += 1

def _bus_live_tokens() -> set[str]:
    """Include inputs reserved for follow-up, not just those that already have a process."""
    with _turn_lock:
        live = set()
        for state in _session_states.values():
            if state.process is not None:
                live.update(t for tokens in state.mail_inputs.values() for t in tokens if t)
            live.update(i.token for i in state.followups + state.reserved if i.token)
            if state.interrupt_pending is not None and state.interrupt_pending.token:
                live.add(state.interrupt_pending.token)
        return live


def _reset_memory_state() -> None:
    with _turn_lock:
        for state in _session_states.values():
            _cancel_retry_locked(state)
        _session_states.clear()
        _old_to_new_session_id.clear()


_known_registries: dict[Path, dict] = {}


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate registry key")
    return fields


def _load_registry() -> dict[str, dict[str, Any]]:
    path = Path(STATE_DIR) / "chats.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    except FileNotFoundError:
        if path in _known_registries:
            raise
        return {}
    except ValueError as exc:
        raise OSError("invalid chat registry") from exc
    entries = data.get("sessions", data) if isinstance(data, dict) else data
    out = entries
    if isinstance(entries, list):
        out = {}
        for item in entries:
            sid = item.get("session_id") if isinstance(item, dict) else None
            if not isinstance(sid, str) or sid in out:
                raise OSError("invalid chat registry entry")
            out[sid] = item
    try:
        aliases = validate_registry(out, _known_registries.get(path))
    except ValueError as exc:
        raise OSError(str(exc)) from exc
    _old_to_new_session_id.update(aliases)
    _known_registries[path] = registry_owners(out)
    return out


def _save_registry(registry: dict[str, dict[str, Any]]) -> None:
    state_dir = Path(STATE_DIR)
    state_dir.mkdir(parents=True, exist_ok=True)
    target = state_dir / "chats.json"
    validate_registry(registry, _known_registries.get(target))
    tmp = state_dir / f"chats.{os.getpid()}.{time.time()}.tmp"
    data = {"sessions": registry}
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, target)
    _known_registries[target] = registry_owners(registry)


def list_interrupted_on_restart() -> list[str]:
    """Claim persisted interruptions once, atomically with other registry updates."""
    with _registry_lock:
        reg = _load_registry()
        interrupted = [sid for sid, chat in reg.items() if chat.get("in_flight_turn")]
        for sid in interrupted:
            reg[sid]["in_flight_turn"] = False
            reg[sid].pop("_flight_id", None)
        if interrupted:
            _save_registry(reg)
        return interrupted

def _clear_in_flight(sid: str, flight_id: str, *, stopped=False) -> None:
    """Clear a persisted flight only if a newer turn has not replaced it."""
    if not flight_id:
        return
    try:
        with _registry_lock:
            reg = _load_registry()
            if sid in reg and reg[sid].get("_flight_id", flight_id if stopped else None) == flight_id:
                if stopped:
                    reg[sid]["stopped_by_user"] = True
                reg[sid]["in_flight_turn"] = False
                reg[sid].pop("_flight_id", None)
                _save_registry(reg)
    except OSError as err:
        logger.warning("chat %s: cannot clear in-flight flag: %s", sid, err)


def _cancel_retry_locked(state: SessionState) -> None:
    if state.retry_cancel is not None:
        state.retry_cancel.set()
        state.retry_cancel = None

def _is_transient_error(error: str) -> bool:
    return bool(TRANSIENT_CHAT_ERROR_RE.search(error) and not _NON_TRANSIENT_CHAT_ERROR_RE.search(error))

def _is_valid_session_id(sid: str) -> bool:
    return bool(_SESSION_ID_RE.match(sid))


def _find_pi_transcript(session_id: str) -> Path | None:
    root = Path(PI_SESSIONS)
    return next(root.glob(f"*/*_{session_id}.jsonl"), None) or next(root.glob(f"*_{session_id}.jsonl"), None)


_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _uuid_to_base58(session_id: str) -> str | None:
    """Maki names session files by the Bitcoin-base58 encoding of the session uuid bytes."""
    try:
        payload = bytes.fromhex(session_id.replace("-", ""))
    except ValueError:
        return None
    if not payload:
        return None
    num = int.from_bytes(payload, "big")
    digits = ""
    while num > 0:
        num, rem = divmod(num, 58)
        digits = _BASE58_ALPHABET[rem] + digits
    return "1" * (len(payload) - len(payload.lstrip(b"\x00"))) + digits


def _find_maki_transcript(session_id: str) -> Path | None:
    roots = (_maki_state_dir() / "maki" / "sessions",
             Path.home() / ".local" / "state" / "maki" / "sessions")
    b58 = _uuid_to_base58(session_id)
    names = [f"{session_id}.jsonl"]
    if b58 and b58 != session_id:
        names.append(f"{b58}.jsonl")
    for root in roots:
        for name in names:
            candidate = root / name
            if candidate.is_file():
                return candidate
    return None


def _find_transcript_path(session_id: str, cli: str | None = None) -> Path | None:
    if not _is_valid_session_id(session_id):
        return None
    if cli == "maki":
        return _find_maki_transcript(session_id) or next(Path(CLAUDE_PROJECTS).glob(f"*/{session_id}.jsonl"), None)
    if cli != "pi":
        hit = next(Path(CLAUDE_PROJECTS).glob(f"*/{session_id}.jsonl"), None)
        if hit or cli == "claude":
            return hit
        return _find_pi_transcript(session_id) or _find_maki_transcript(session_id)
    return _find_pi_transcript(session_id)


def _normalize_message(line_dict: dict[str, Any], session_id: str = "", context=None) -> dict[str, Any] | None:
    if not isinstance(line_dict, dict):
        return None
    sender = line_dict.get("type")
    if line_dict.get("t") == "msg":
        # Maki v3 JSONL: {"t":"msg","id":...,"d":{"role":...,"id":...,"created_at":...,"content":...}};
        # unwrap into the Claude-shaped record the normalizer below already understands.
        d = line_dict.get("d")
        if not isinstance(d, dict) or d.get("role") not in ("user", "assistant"):
            return None
        sender = d["role"]
        line_dict = {"type": sender,
                     "uuid": d.get("id") or line_dict.get("id") or "",
                     "timestamp": d.get("created_at") if d.get("created_at") is not None else "",
                     "message": {"content": d.get("content")}}
    if sender == "message":
        msg = line_dict.get("message")
        if not isinstance(msg, dict):
            return None
        sender = msg.get("role")
        if sender == "toolResult":
            sender = "user"
            msg = {"content": [{"type": "tool_result", "tool_use_id": msg.get("toolCallId"),
                                "is_error": msg.get("isError"), "content": msg.get("content")}]}
        line_dict = {**line_dict, "uuid": line_dict.get("id"), "message": msg}
    attachment = line_dict.get("attachment")
    steer = sender == "attachment" and isinstance(attachment, dict) and attachment.get("type") == "queued_command"
    if steer:
        # Mid-turn inputs live only as attachments in CLI 2.1.301 transcripts.
        # Use the original input id, not the attachment envelope or rendered reminder.
        line_dict = {**line_dict, "type": "user",
                     "uuid": attachment.get("source_uuid") or line_dict.get("uuid"),
                     "message": {"content": attachment.get("prompt")}}
        sender = "user"
    if sender not in ("user", "assistant"):
        return None
    if line_dict.get("isSidechain") is True:
        return None

    uuid_val = line_dict.get("uuid") or ""
    ts = line_dict.get("timestamp") or line_dict.get("ts") or ""
    msg_obj = line_dict.get("message")
    if isinstance(msg_obj, dict):
        raw_content = msg_obj.get("content")
    elif "content" in line_dict:
        raw_content = line_dict.get("content")
    else:
        raw_content = None

    if sender == "user" and context:
        length, digest = context
        def original(text):
            return text[:length] if isinstance(text, str) and hashlib.sha256(text.encode()).hexdigest() == digest else text
        if isinstance(raw_content, list):
            raw_content = [dict(b, text=original(b["text"])) if isinstance(b, dict) and b.get("type") == "text" and "text" in b
                           else b for b in raw_content]
        else:
            raw_content = original(raw_content)
    blocks: list[dict[str, Any]] = []
    session_id = session_id or str(line_dict.get("sessionId") or "")
    upload_session_id = session_id
    if _is_valid_session_id(session_id) and not _uploads_dir(session_id).is_dir():
        upload_session_id = next((old for old, new in _old_to_new_session_id.items() if new == session_id), session_id)
    attached: list[dict[str, Any]] = []
    if sender == "user":
        texts = [raw_content] if isinstance(raw_content, str) else [
            b.get("text") for b in raw_content if isinstance(b, dict) and b.get("type") == "text"
        ] if isinstance(raw_content, list) else []
        for text in texts:
            if isinstance(text, str):
                _, found = _attachment_blocks(text, upload_session_id)
                attached.extend(found)
    image_files = [b for b in attached if b["mime"] in IMAGE_MIME_TYPES]
    image_index = 0
    matched_image_urls: set[str] = set()

    def add_text(text: str) -> None:
        if sender == "user":
            text, _ = _attachment_blocks(text, upload_session_id)
        if text:
            block: dict[str, Any] = {"type": "text", "text": text[:_MAX_BLOCK_TEXT_LEN]}
            if len(text) > _MAX_BLOCK_TEXT_LEN:
                block["truncated"] = True
            blocks.append(block)

    if isinstance(raw_content, str):
        add_text(raw_content)
    elif isinstance(raw_content, list):
        for item in raw_content:
            if not isinstance(item, dict):
                continue
            btype = item.get("type")
            if btype == "text":
                add_text(item.get("text") or "")
            elif btype == "image" and sender == "user":
                source = item if "mimeType" in item else item.get("source") or {}
                if not isinstance(source, dict):
                    continue
                mime = source.get("mimeType") or source.get("media_type")
                data = source.get("data")
                if mime not in IMAGE_MIME_TYPES:
                    continue
                # Prefer the saved upload URL; do not include multi-megabyte base64 in API responses.
                match = next((f for f in image_files[image_index:] if f["mime"] == mime), None)
                if match:
                    image_index = next(i + 1 for i in range(image_index, len(image_files)) if image_files[i] is match)
                    matched_image_urls.add(match["url"])
                    blocks.append({"type": "image", "media_type": mime, "url": match["url"],
                                   "name": match["name"], "size": match["size"]})
                elif isinstance(data, str) and len(data) <= _MAX_INLINE_IMAGE_BASE64:
                    blocks.append({"type": "image", "media_type": mime, "data": data})
            elif btype == "thinking":
                txt = item.get("thinking") or ""
                if len(txt) > _MAX_BLOCK_TEXT_LEN:
                    blocks.append({"type": "thinking", "text": txt[:_MAX_BLOCK_TEXT_LEN], "truncated": True})
                else:
                    blocks.append({"type": "thinking", "text": txt})
            elif btype in ("tool_use", "toolCall"):
                tid = item.get("id") or ""
                name = item.get("name") or ""
                inp = item.get("arguments" if btype == "toolCall" else "input")
                blocks.append({
                    "type": "tool_use",
                    "id": tid,
                    "name": name,
                    "input": inp if isinstance(inp, dict) else {},
                })
            elif btype == "tool_result":
                tuid = item.get("tool_use_id") or ""
                is_err = bool(item.get("is_error", False))
                c = item.get("content")
                if isinstance(c, str):
                    res_text = c
                elif isinstance(c, list):
                    parts = []
                    for part in c:
                        if isinstance(part, dict):
                            ptype = part.get("type")
                            if ptype == "text":
                                parts.append(part.get("text") or "")
                            elif ptype == "image":
                                parts.append("[image]")
                            else:
                                parts.append(str(part))
                        elif isinstance(part, str):
                            parts.append(part)
                        else:
                            parts.append(str(part))
                    res_text = "".join(parts)
                else:
                    res_text = str(c or "")

                blk: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": tuid,
                    "text": res_text[:_MAX_BLOCK_TEXT_LEN],
                    "is_error": is_err,
                }
                if len(res_text) > _MAX_BLOCK_TEXT_LEN:
                    blk["truncated"] = True
                blocks.append(blk)

    if attached:
        for attachment in attached:
            if attachment["mime"] in IMAGE_MIME_TYPES:
                if attachment["url"] not in matched_image_urls:
                    blocks.append({"type": "image", "media_type": attachment["mime"],
                                   "url": attachment["url"], "name": attachment["name"],
                                   "size": attachment["size"]})
            else:
                blocks.append(attachment)

    if not blocks:
        return None

    user_starts_with_bracket = False
    if sender == "user":
        if isinstance(raw_content, str):
            user_starts_with_bracket = raw_content.startswith("<")
        elif isinstance(raw_content, list):
            for b in raw_content:
                if isinstance(b, dict) and b.get("type") == "text":
                    t = b.get("text") or ""
                    if t.startswith("<"):
                        user_starts_with_bracket = True
                        break

    meta = bool(line_dict.get("isMeta") is True or user_starts_with_bracket)

    return {
        "uuid": uuid_val,
        "ts": ts,
        "sender": sender,
        "meta": meta,
        "blocks": blocks,
        **({"steer": True} if steer else {}),
    }


def _read_history(
    transcript_path: Path,
    limit: int = 80,
    before: int | None = None,
    session_id: str = "",
) -> tuple[list[dict[str, Any]], int, int, bool]:
    file_size = transcript_path.stat().st_size
    if file_size == 0:
        return [], 0, 0, False

    contexts = _history_contexts(transcript_path, session_id)
    with open(transcript_path, "rb") as f:
        if before is None:
            buf_len = min(file_size, 4096)
            f.seek(file_size - buf_len)
            tail = f.read(buf_len)
            last_nl = tail.rfind(b"\n")
            if last_nl == -1:
                f.seek(0)
                all_data = f.read()
                last_nl_all = all_data.rfind(b"\n")
                if last_nl_all == -1:
                    return [], 0, 0, False
                effective_end = last_nl_all + 1
            else:
                effective_end = (file_size - buf_len) + last_nl + 1
            end_offset = effective_end
        else:
            effective_end = before
            end_offset = before

        if effective_end <= 0:
            return [], 0, end_offset, False

        chunk_size = 256 * 1024
        pos = effective_end
        leftover = b""
        collected: list[tuple[int, dict[str, Any]]] = []
        has_more = False

        while pos > 0 and len(collected) < limit:
            to_read = min(pos, chunk_size)
            start_read = pos - to_read
            f.seek(start_read)
            raw = f.read(to_read)
            buffer = raw + leftover

            if start_read == 0:
                parts = buffer.split(b"\n")
                lines_to_process = parts[:-1] if buffer.endswith(b"\n") else parts
                cur_off = 0
                line_entries: list[tuple[int, bytes]] = []
                for p in lines_to_process:
                    line_entries.append((cur_off, p))
                    cur_off += len(p) + 1

                for line_start, line_bytes in reversed(line_entries):
                    line_str = line_bytes.decode("utf-8", errors="replace").strip()
                    if not line_str:
                        continue
                    try:
                        obj = json.loads(line_str)
                    except ValueError:
                        continue
                    msg = _normalize_message(obj, session_id, contexts.get(line_start))
                    if msg is not None:
                        if len(collected) < limit:
                            collected.append((line_start, msg))
                        else:
                            has_more = True
                            break
                pos = 0
                leftover = b""
                break

            idx = buffer.find(b"\n")
            if idx == -1:
                leftover = buffer
                pos = start_read
                continue

            slice_bytes = buffer[idx + 1:]
            leftover = buffer[:idx + 1]
            pos = start_read

            slice_start_off = start_read + idx + 1
            parts = slice_bytes.split(b"\n")
            lines_to_process = parts[:-1] if slice_bytes.endswith(b"\n") else parts
            cur_off = slice_start_off
            line_entries = []
            for p in lines_to_process:
                line_entries.append((cur_off, p))
                cur_off += len(p) + 1

            for line_start, line_bytes in reversed(line_entries):
                line_str = line_bytes.decode("utf-8", errors="replace").strip()
                if not line_str:
                    continue
                try:
                    obj = json.loads(line_str)
                except ValueError:
                    continue
                msg = _normalize_message(obj, session_id, contexts.get(line_start))
                if msg is not None:
                    if len(collected) < limit:
                        collected.append((line_start, msg))
                    else:
                        has_more = True
                        break

        if len(collected) == limit and not has_more and (pos > 0 or leftover):
            while (pos > 0 or leftover) and not has_more:
                if pos > 0:
                    to_read = min(pos, chunk_size)
                    start_read = pos - to_read
                    f.seek(start_read)
                    raw = f.read(to_read)
                    buffer = raw + leftover
                else:
                    start_read = 0
                    buffer = leftover

                if start_read == 0:
                    parts = buffer.split(b"\n")
                    lines_to_process = parts[:-1] if buffer.endswith(b"\n") else parts
                    for p in reversed(lines_to_process):
                        line_str = p.decode("utf-8", errors="replace").strip()
                        if not line_str:
                            continue
                        try:
                            obj = json.loads(line_str)
                        except ValueError:
                            continue
                        if _normalize_message(obj, session_id) is not None:
                            has_more = True
                            break
                    break

                idx = buffer.find(b"\n")
                if idx == -1:
                    leftover = buffer
                    pos = start_read
                    continue

                slice_bytes = buffer[idx + 1:]
                leftover = buffer[:idx + 1]
                pos = start_read
                parts = slice_bytes.split(b"\n")
                lines_to_process = parts[:-1] if slice_bytes.endswith(b"\n") else parts
                for p in reversed(lines_to_process):
                    line_str = p.decode("utf-8", errors="replace").strip()
                    if not line_str:
                        continue
                    try:
                        obj = json.loads(line_str)
                    except ValueError:
                        continue
                    if _normalize_message(obj, session_id) is not None:
                        has_more = True
                        break

        collected.reverse()
        messages = [m for _, m in collected]
        start_offset = collected[0][0] if collected else 0
        return messages, start_offset, end_offset, has_more


def _read_tail(transcript_path: Path, offset: int, session_id: str = "") -> tuple[list[dict[str, Any]], int]:
    if not transcript_path.is_file():
        return [], 0
    file_size = transcript_path.stat().st_size
    cur_offset = 0 if file_size < offset else offset
    if cur_offset == file_size:
        return [], cur_offset
    contexts = _history_contexts(transcript_path, session_id)
    with open(transcript_path, "rb") as f:
        f.seek(cur_offset)
        data = f.read()

    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        return [], cur_offset

    complete_bytes = data[:last_nl + 1]
    new_end = cur_offset + last_nl + 1
    lines = complete_bytes.split(b"\n")[:-1]
    messages: list[dict[str, Any]] = []
    for line in lines:
        line_start = cur_offset
        cur_offset += len(line) + 1
        line_str = line.decode("utf-8", errors="replace").strip()
        if not line_str:
            continue
        try:
            obj = json.loads(line_str)
        except ValueError:
            continue
        msg = _normalize_message(obj, session_id, contexts.get(line_start))
        if msg is not None:
            messages.append(msg)
    return messages, new_end


def _handle_rekey(old_sid: str, new_sid: str) -> None:
    with _registry_lock:
        reg = _load_registry()
        if (not isinstance(new_sid, str) or not _is_valid_session_id(new_sid) or new_sid in reg
                or _old_to_new_session_id.get(new_sid, old_sid) != old_sid):
            raise ValueError("invalid chat rekey")
        if old_sid not in reg:
            raise OSError("chat disappeared during rekey")
        entry = reg.pop(old_sid)
        entry.setdefault("mail_sid", entry.get("checker_agent_id") or old_sid)
        entry.setdefault("aliases", []).append(old_sid)
        entry["aliases"] = [alias for alias in entry["aliases"] if alias != new_sid]
        entry["session_id"] = new_sid
        reg[new_sid] = entry
        _save_registry(reg)
        _old_to_new_session_id.update(dict.fromkeys(entry["aliases"], new_sid))
        _old_to_new_session_id.pop(new_sid, None)
    with _turn_lock:
        if old_sid in _session_states:
            _session_states[new_sid] = _session_states[old_sid]
    if svc_goals is not None:
        try:
            db_p = (
                svc_goals.default_db_path()
                if STATE_DIR == svc_common.santawork_home() / "chat" and os.environ.get(svc_goals.GOALS_DB_ENV)
                else STATE_DIR.parent / "goals.db"
            )
            svc_goals.rekey_owner(old_sid, new_sid, db_path=db_p)
        except Exception:
            pass


@contextmanager
def _enrich_maki_prompt(prompt: str, saved, *, session_id: str, cwd: str, defer_write=False):
    """Run SantaClaude's SSOT `prompt-submit` hook for a Maki turn (code-index, JIT skill, memory recall)."""
    node_bin = shutil.which("node")
    if not MAKI_PROMPT_ENRICH or not prompt.strip() or not Path(SANTA_CLI).is_file() or not node_bin:
        yield _build_user_stdin_bytes(prompt, saved)
        return
    env = child_env(os.environ)
    env["SANTA_DASHBOARD_CHAT"] = "1"
    env["SANTAWORK_SERVER_URL"] = DASHBOARD_URL
    env["SANTA_BUS"] = "0"
    env["SANTA_STRUCTURED_PROMPT_SUBMIT"] = "1"
    env["SANTA_NO_SPAWN_DAEMONS"] = "1"
    for key in (
        "SANTA_DASHBOARD_PORT",
        "SANTA_STUDIO_HOST",
        "SANTA_WORKER_MEMORY_PORT",
        "SANTA_WORKER_MEMORY_TOKEN",
        "SANTA_SKILL_RESOLVER_URL",
        "SANTA_CODE_INDEX_URL",
        "SANTA_CODE_INDEX_PROJECT",
        "SANTA_CODE_INDEX_WORKTREE",
        "SANTA_CODE_INDEX_TOKEN",
    ):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    if not env.get("SANTA_WORKER_MEMORY_TOKEN"):
        tok = _read_worker_memory_token()
        if tok:
            env["SANTA_WORKER_MEMORY_TOKEN"] = tok
    token = uuid.uuid4().hex

    try:
        probe = subprocess.run([node_bin, str(SANTA_CLI), "first-turn", "capabilities"],
                               input="", text=True, capture_output=True, env=env, timeout=3, check=True)
        if probe.stdout.strip() != "fenced-prompt-v2":
            raise ValueError("missing fenced prompt APIs")
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        logger.warning("Incompatible SantaClaude Core; rebuild claude-mod for Maki enrichment: %s", err)
        yield _build_user_stdin_bytes(prompt, saved)
        return

    def finish(action: str) -> bool:
        try:
            subprocess.run([node_bin, str(SANTA_CLI), "first-turn", action, "maki", session_id],
                           input=token, text=True, capture_output=True, env=env, timeout=3, check=True)
            return True
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            logger.warning("Failed to %s first-turn reservation: %s", action, err)
            return False

    try:
        res = subprocess.run(
            [node_bin, str(SANTA_CLI), "prompt-submit"],
            input=json.dumps({"prompt": prompt, "session_id": session_id, "cwd": cwd, "harness": "maki",
                              "firstTurnToken": token}),
            text=True, capture_output=True, cwd=cwd if cwd and os.path.isdir(cwd) else None,
            env=env, timeout=6.0,
        )
        res.check_returncode()
        envelope = json.loads(res.stdout)
        hook = envelope["hookSpecificOutput"]
        context = hook["additionalContext"]
        owner = envelope["firstTurnToken"]
        if hook["hookEventName"] != "UserPromptSubmit" or not isinstance(context, str):
            raise ValueError("invalid prompt-submit output")
        if owner is not None and (owner != token or not context.strip()):
            raise ValueError("invalid first-turn output")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as err:
        logger.warning("Invalid or incompatible SantaClaude Core prompt-submit output: %s", err)
        finish("release")
        context, owner = "", None
    published = False
    try:
        context = context.strip()
        if context:
            text = prompt + (_attachment_note(saved) if saved else "")
            transcript = _find_maki_transcript(session_id)
            start = transcript.stat().st_size if transcript else 0
        frame = _build_user_stdin_bytes(prompt, saved, extra_context=context)

        def prepared_frame():
            nonlocal context, owner, published
            if owner and not finish("publish"):
                finish("release")
                context, owner = "", None
                return _build_user_stdin_bytes(prompt, saved)
            published = True
            return frame

        try:
            yield prepared_frame if defer_write and owner else prepared_frame()
        except _FrameNotSent:
            published = False
            raise
        if context:
            digest = hashlib.sha256(_with_context(text, context).encode()).hexdigest()
            try:
                log = _context_log(session_id)
                log.parent.mkdir(parents=True, exist_ok=True)
                with log.open("a") as stream:
                    stream.write(json.dumps([start, len(text), digest]) + "\n")
            except OSError as exc:
                logger.warning("Cannot save Maki context metadata: %s", exc)
    finally:
        if owner:
            finish("complete" if published else "release")


def _with_context(text, context):
    return f"{text}\n\n{_SANTA_CTX_OPEN}\n{context}\n{_SANTA_CTX_CLOSE}"


def _context_log(session_id):
    return _maki_state_dir() / "contexts" / hashlib.sha256(session_id.encode()).hexdigest()


def _history_contexts(transcript, session_id):
    contexts = {}
    if not session_id:
        return contexts
    try:
        with _context_log(session_id).open() as log, transcript.open("rb") as stream:
            for line in log:
                if not line.endswith("\n"):
                    break
                start, length, digest = json.loads(line)
                stream.seek(max(start, stream.tell()))
                while True:
                    pos = stream.tell()
                    row = stream.readline()
                    if not row.endswith(b"\n"):
                        break
                    doc = json.loads(row)
                    data = doc.get("d") if isinstance(doc, dict) and doc.get("t") == "msg" else None
                    if not isinstance(data, dict) or data.get("role") != "user":
                        continue
                    content = data.get("content")
                    if isinstance(content, str) or isinstance(content, list) and any(
                            isinstance(b, dict) and b.get("type") == "text" for b in content):
                        contexts[pos] = length, digest
                        break
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("Cannot read Maki context metadata: %s", exc)
    return contexts


def _build_user_stdin_bytes(prompt: str, saved: list[tuple[Attachment, Path]], *, extra_context: str = "") -> bytes:
    text = prompt + _attachment_note(saved) if saved else prompt
    if extra_context:
        text = _with_context(text, extra_context)
    content: list[dict[str, Any]] = [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": attachment.mime,
                "data": base64.b64encode(attachment.data).decode("ascii"),
            },
        }
        for attachment, _ in saved
        if attachment.mime in IMAGE_MIME_TYPES
    ]
    content.append({"type": "text", "text": text})
    return (json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n").encode("utf-8")


def _build_pi_stdin_bytes(prompt, saved, *, command="prompt", req_id=None) -> bytes:
    payload = {"id": req_id or uuid.uuid4().hex[:12], "type": command,
               "message": prompt + _attachment_note(saved) if saved else prompt}
    images = [{"type": "image", "data": base64.b64encode(att.data).decode("ascii"), "mimeType": att.mime}
              for att, _ in saved if att.mime in IMAGE_MIME_TYPES]
    if images:
        payload["images"] = images
    return (json.dumps(payload) + "\n").encode("utf-8")

def _worker_prompt(prompt: str, cli: str) -> str:
    profile = load_harnesses()["harnesses"][cli]
    return prompt + "\n" + _PROMPTS["mailToolHint"].format(display_name=profile["displayName"], **profile["tools"])


def _stdin_bytes(cli, prompt, saved, command="prompt", *, session_id: str = "", cwd: str = "", role: str = "boss") -> _StdinFrame:
    if cli == "pi":
        return _build_pi_stdin_bytes(prompt, saved, command=command)
    if cli == "maki" and session_id and session_id.strip() and role != "checker":
        return lambda: _enrich_maki_prompt(prompt, saved, session_id=session_id, cwd=cwd, defer_write=True)
    return _build_user_stdin_bytes(prompt, saved)


def _build_interrupt_bytes(cli: str, req_id: str) -> bytes:
    """Native mid-turn interrupt frame that aborts the active turn without terminating the CLI process."""
    if cli == "pi":
        return (json.dumps({"id": req_id, "type": "abort"}) + "\n").encode("utf-8")
    return (json.dumps({
        "type": "control_request",
        "request_id": req_id,
        "request": {"subtype": "interrupt"},
    }) + "\n").encode("utf-8")


def _clear_interrupt_locked(state: SessionState) -> None:
    """Caller holds _turn_lock."""
    state.interrupting = False
    state.interrupt_req_id = None
    state.interrupt_pending = None
    state.interrupt_bytes = None
    state.interrupt_acked = False
    state.interrupt_turn_done = False


def _release_interrupt_locked(state: SessionState, pi: Any | None = None) -> bool:
    """Caller holds _turn_lock. Write the deferred post-interrupt prompt onto the same process's stdin.
    Returns True when written and the caller should flush any follow-up steers queued during the abort window."""
    pending_bytes = state.interrupt_bytes
    _clear_interrupt_locked(state)
    state.mail_fenced = False
    state.result = None
    state.live_blocks.clear()
    if pi is not None:
        pi.reset_turn()
    if pending_bytes is None or state.input_closed or state.stopped_by_user or state.process is None:
        return False
    state.queue.put(pending_bytes)
    return True

def _merged_stdin_bytes(items: list[_QueuedInput], cli: str, command: str, *, session_id: str = "", cwd: str = "", role: str = "boss") -> _StdinFrame:
    """One user message for several queued inputs: prompts in acceptance order, every attachment kept."""
    prompts = (_worker_prompt(item.prompt, cli) if item.worker_mail else item.prompt for item in items)
    return _stdin_bytes(cli, "\n\n".join(prompts),
                        [pair for item in items for pair in item.saved], command,
                        session_id=session_id, cwd=cwd, role=role)


def _bus_tokens(items: list[_QueuedInput]) -> dict[str, Any]:
    """`tokens` lists every input merged into one stdin message (None for a human one); `token` stays the first
    real one for readers that only know a single token."""
    tokens = [item.token for item in items]
    return {"token": next((t for t in tokens if t), None), "tokens": tokens}


def _followup_window_locked(state: SessionState) -> bool:
    """Caller holds _turn_lock. True while the turn can no longer take stdin but a follow-up turn may still be
    queued: its result arrived and stdin is closed (the process is exiting), or the follow-up is being started."""
    return state.busy and not state.stopped_by_user and (
        state.handoff or (state.input_closed and state.result is not None))


def _queue_followup_locked(state: SessionState, prompt: str, saved: list[tuple[Attachment, Path]],
                           token: str | None, overrides: dict[str, Any], worker_mail: bool = False, project_binding=None) -> str:
    item = _QueuedInput(uuid.uuid4().hex, prompt, saved, token, dict(overrides), worker_mail, project_binding)
    state.followups.append(item)
    state.followup_prompts[item.id] = item.prompt
    state.followup_log.append({"id": item.id, "status": "queued", "input_pid": None, "input_seq": None})
    finished = [r for r in state.followup_log if r["status"] in ("delivered", "dropped")]
    if len(finished) > _FOLLOWUP_HISTORY:
        old = {id(r) for r in finished[:len(finished) - _FOLLOWUP_HISTORY]}
        state.followup_log = [r for r in state.followup_log if id(r) not in old]
    live_ids = {r["id"] for r in state.followup_log}
    state.followup_prompts = {k: v for k, v in state.followup_prompts.items() if k in live_ids}
    return item.id


def _mark_followups_locked(state: SessionState, items: list[_QueuedInput], status: str,
                           pid: int | None = None, seq: int | None = None) -> None:
    ids = {item.id for item in items}
    for rec in state.followup_log:
        if rec["id"] in ids:
            rec["status"] = status
            if pid is not None:
                rec["input_pid"], rec["input_seq"] = pid, seq


def _drop_followups_locked(state: SessionState, sid: str, reason: str) -> list[_QueuedInput]:
    """Caller holds _turn_lock. Drop every queued and reserved follow-up input (Stop or a failed follow-up)."""
    items = state.reserved + state.followups
    state.reserved, state.followups = [], []
    if items:
        state.dropped_inputs += len(items)
        _mark_followups_locked(state, items, "dropped")
        _bus_emit("dropped", sid, reason=reason, **_bus_tokens(items))
    return items


def _unlink_saved(items: list[_QueuedInput]) -> None:
    for item in items:
        for _, path in item.saved:
            path.unlink(missing_ok=True)


def _pi_encoded_cwd(cwd: str) -> str:
    return "--" + cwd.lstrip("/\\").replace("/", "-").replace("\\", "-").replace(":", "-") + "--"

def _pi_turn_cmd(pi_bin, *, mcp, effort, model, policy, cwd, session_id) -> list[str]:
    cmd = [pi_bin, "--mode", "rpc", "--session-id", session_id,
           "--session-dir", str(Path(PI_SESSIONS) / _pi_encoded_cwd(cwd))]
    if not mcp:
        cmd.append("--no-mcp")
    # Load SantaClaude's pi-mod straight from the repo so ~/.pi/agent can stay clean.
    # Context files (CLAUDE.md / AGENTS.md) intentionally stay enabled.
    if PI_MOD_EXT.is_file():
        cmd.extend(["-e", str(PI_MOD_EXT)])
    if PI_MOD_SKILLS.is_dir():
        cmd.extend(["--skill", str(PI_MOD_SKILLS)])
    if effort:
        cmd.extend(["--thinking", effort])
    if model:
        cmd.extend(["--model", model])
    if policy:
        cmd.extend(["--append-system-prompt", policy])
    return cmd

def _maki_turn_cmd(maki_bin, *, perm_mode, model, no_project, cwd, session_id, is_new, policy) -> list[str]:
    cmd = [
        maki_bin,
        "--print",
        "--output-format", "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--input-format", "stream-json",
    ]
    if perm_mode == "bypassPermissions":
        cmd.append("--yolo")
    else:
        cmd.extend(["--permission-mode", perm_mode])
    if model:
        cmd.extend(["--model", model])
    denied = blocked_tools_for("maki") if (policy and not no_project) or perm_mode == "plan" else []
    if perm_mode == "plan":
        denied.extend(["bash", "write", "edit", "multiedit", "edit_lines", "code_execution", "batch", "memory", "todo_write"])
    if denied:
        cmd.extend(["--disallowed-tools", ",".join(denied)])
    if policy:
        cmd.extend(["--append-system-prompt", policy])
    cmd.extend(["--session-id" if is_new else "--resume", session_id])
    return cmd

def _turn_cmd(binary: str, *, cli: str, perm_mode: str, add_dirs: list[str], mcp: bool, effort: str, model: str,
              no_project: bool, cwd: str, session_id: str, is_new: bool, role: str = "boss", context=None) -> list[str]:
    if role == "checker":
        perm_mode = "plan"
    if context is None:
        context = _boss_context(no_project, cwd, cli, role)
    policy = context["text"] if BOSS_MODE or role == "checker" else ""
    if cli == "pi":
        cmd = _pi_turn_cmd(binary, mcp=mcp and perm_mode != "plan", effort=effort, model=model,
                           policy=policy, cwd=cwd, session_id=session_id)
        if perm_mode == "plan":
            cmd.extend(["--tools", "read,grep,find,ls"])
        return cmd
    if cli == "maki":
        return _maki_turn_cmd(binary, perm_mode=perm_mode, model=model, no_project=context["mode"] != "project",
                              cwd=cwd, session_id=session_id, is_new=is_new, policy=policy)
    raise ValueError(f"unsupported chat harness: {cli}")


class _BindingChanged(Exception):
    def __init__(self):
        super().__init__("project_binding_changed")


def restore_mail_binding(session_id: str, binding: list[str]) -> bool:
    """Persist a verified legacy mail project_binding into chats.json without overwriting an existing one."""
    if not (isinstance(binding, list) and len(binding) == 3 and all(isinstance(x, str) and x for x in binding)):
        return False
    with _registry_lock:
        try:
            reg = _load_registry()
        except (OSError, ValueError):
            return False
        chat = reg.get(session_id)
        if not isinstance(chat, dict) or chat.get("origin") != "mail":
            return False
        if chat.get("project_binding") is not None:
            return chat.get("project_binding") == binding
        if chat.get("cwd") != binding[0]:
            return False
        chat["project_binding"] = list(binding)
        _save_registry(reg)
        return True


def _launch_context(chat, cli, items=()):
    binding = chat.get("project_binding")
    if binding is None and chat.get("origin") == "mail" and chat.get("spawn_kind") in ("worker", "checker"):
        raise _BindingChanged()
    if any(item.project_binding is not None and item.project_binding != binding for item in items):
        raise _BindingChanged()
    role = "checker" if chat.get("spawn_kind") == "checker" else "boss"
    cwd = chat.get("cwd")
    try:
        context = _boss_context(bool(chat.get("no_project")), cwd, cli, role,
                                home=STATE_DIR.parent.parent if binding is not None else None)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if binding is not None:
            raise _BindingChanged() from exc
        raise
    if binding is not None and (not BOSS_MODE or context["cwd"] != cwd
                                or (context["mode"] != "no_project" and context["physicalProject"] != cwd)
                                or context["mode"] != ("checker" if role == "checker" else ("no_project" if binding[2] == "no_project" else "project"))
                                or binding != [cwd, context["workDir"] if context["mode"] != "no_project" else cwd, context["mode"]]):
        raise _BindingChanged()
    if chat.get("origin") == "mail" and role != "checker":
        mail_auth = (_PROMPTS.get("watcher") or {}).get("mailAuthority")
        if isinstance(mail_auth, str) and mail_auth and mail_auth not in context.get("text", ""):
            context = dict(context, text=(context.get("text", "") + "\n\n" + mail_auth).strip())
    return context


def _chat_project(context, no_project):
    if no_project or context["kind"] != "project":
        return ""
    return context.get("project") or Path(context["cwd"]).name


def _policy_env(context, extra, role, sid):
    env = dict(extra, SANTA_CHAT_SID=sid)
    if role == "checker":
        env["SANTA_ROLE"] = role
    if role != "checker" and _mail_token:
        env["SANTA_MAIL_TOKEN"] = _mail_token(sid)
    if context["mode"] == "no_project":
        env["SANTA_NO_PROJECT"] = "1"
        env["SANTACLAUDE_PLANS_DIR"] = ""
    elif context["kind"] == "project" and os.environ.get("SANTACLAUDE_PLANS_DIR"):
        env["SANTACLAUDE_PLANS_DIR"] = context["plansDir"]
    return env

def _popen_turn(cmd: list[str], cwd: str, *, extra_env: Mapping[str, str] | None = None) -> subprocess.Popen:
    env = child_env(os.environ)
    if "--append-system-prompt" in cmd:
        env["SANTA_BOSS_INJECTED"] = "1"
    env["SANTA_DASHBOARD_CHAT"] = "1"
    env["SANTAWORK_SERVER_URL"] = DASHBOARD_URL
    env["SANTA_DASHBOARD_PORT"] = str(urllib.parse.urlsplit(DASHBOARD_URL).port)
    for flag in ("--session-id", "--resume"):
        if flag in cmd:
            env["SANTA_CHAT_SID"] = cmd[cmd.index(flag) + 1]
            break
    env["SANTA_NO_SPAWN_DAEMONS"] = "1"
    if extra_env:
        env.update(extra_env)
    svc_common.notify_active_cwd(cwd)
    return subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )


def _install_turn_locked(state: SessionState, proc: subprocess.Popen, stdin_bytes: _StdinFrame) -> queue.Queue[Any]:
    """Caller holds _turn_lock: the process owns the chat from here and its first input is queued (no I/O)."""
    turn_queue: queue.Queue[Any] = queue.Queue()
    state.process = proc
    state.input_pid = proc.pid
    state.queue = turn_queue
    state.inputs_acked = 0
    state.inputs_sent = 1
    state.input_closed = False
    state.mail_fenced = False
    state.turn_id = uuid.uuid4().hex
    state.mail_inputs = {}
    state.steer_log = []
    _clear_interrupt_locked(state)
    turn_queue.put(stdin_bytes)
    return turn_queue


def _input_event_locked(state: SessionState, sid: str, new: bool, token: str | None, tokens: list) -> None:
    if token:
        state.mail_inputs[state.inputs_sent] = tokens
    _bus_emit("input", sid, pid=state.input_pid, turn_id=state.turn_id, seq=state.inputs_sent,
              new=new, token=token, tokens=tokens)


def _start_turn_threads(sid: str, proc: subprocess.Popen, state: SessionState, turn_queue: queue.Queue[Any]) -> None:
    writer_thread = threading.Thread(target=_stdin_writer, args=(proc, turn_queue, state), daemon=True)
    writer_thread.start()
    threading.Thread(target=_turn_worker, args=(sid, proc, state, writer_thread), daemon=True).start()


def _stop_process(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if pipe is not None:
                pipe.close()
        except OSError:
            pass


def _flush_followups(sid: str, state: SessionState, proc: subprocess.Popen) -> None:
    """Inputs queued while the follow-up process was being installed go to that process as one steer, after its
    first message. An item leaves `followups` only in the same locked step that queues it to stdin; if the process
    stops taking input first, the items stay queued for the next follow-up (or Stop drops them)."""
    while True:
        with _turn_lock:
            if state.process is not proc or state.input_closed or state.mail_fenced or state.stopped_by_user or state.interrupting or not state.followups:
                return
            items = list(state.followups)
        chat_cwd, role = "", "boss"
        bound = any(item.project_binding is not None for item in items)
        if state.cli == "maki" or bound:
            with _registry_lock:
                current = _load_registry().get(sid) or {}
                chat_cwd = str(current.get("cwd") or "")
                role = current.get("spawn_kind") or "boss"
            if bound:
                try:
                    _launch_context(current, state.cli, items)
                except _BindingChanged:
                    return
        data = _merged_stdin_bytes(items, state.cli, "steer", session_id=sid, cwd=chat_cwd, role=role)  # outside the lock
        with _turn_lock:
            if state.process is not proc or state.input_closed or state.mail_fenced or state.stopped_by_user or state.interrupting:
                return
            head = state.followups[:len(items)]
            if len(head) != len(items) or any(a is not b for a, b in zip(head, items)):
                continue
            del state.followups[:len(items)]
            state.queue.put(data)
            state.inputs_sent += 1
            _mark_followups_locked(state, items, "sent", proc.pid, state.inputs_sent)
            _input_event_locked(state, sid, new=False, **_bus_tokens(items))


def _run_followup(sid: str, state: SessionState) -> None:
    """Start the ONE follow-up turn for the inputs reserved when the previous process exited, through the same
    command/spawn/install path as /send. Registry settings apply, overridden by queued /send choices in order."""
    with _turn_lock:
        if state.stopped_by_user or not state.handoff:
            _finish_idle_locked(state)
            return
        items = list(state.reserved)
    try:
        with _registry_lock:
            chat = dict(_load_registry().get(sid) or {})
    except OSError as exc:
        logger.warning("Cannot load chat for follow-up: %s", exc)
        with _turn_lock:
            dropped = _drop_followups_locked(state, sid, "followup_failed")
            _finish_idle_locked(state)
        _unlink_saved(dropped)
        _clear_in_flight(sid, state.flight_id)
        return
    overrides: dict[str, Any] = {}
    for item in items:
        overrides.update(item.overrides)
    binary = _cli_bin(state.cli)
    cwd = chat.get("cwd")
    error: str | None = None
    proc: subprocess.Popen | None = None
    data = b""
    harness_env: dict[str, str] = {}
    if chat.get("spawn_kind") == "checker":
        overrides["permission_mode"] = "plan"
    role = "checker" if chat.get("spawn_kind") == "checker" else "boss"
    turn_model = overrides.get("model", chat.get("model", ""))
    if chat.get("origin") == "mail" and role != "checker":
        enforced = _resolve_pinned_boss_model(turn_model)
        if enforced and enforced != turn_model:
            turn_model = enforced
            overrides["model"] = enforced
            chat["model"] = enforced
    if not binary:
        error = f"the {state.cli} binary cannot be found"
    elif not chat:
        error = f"session {sid} not found"
    elif not cwd or not os.path.isdir(cwd):
        if chat.get("project_binding") is not None:
            raise _BindingChanged()
        error = "the chat's directory no longer exists"
    else:
        try:
            context = _launch_context(chat, state.cli, items)
            cwd = context["cwd"]
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            error = f"failed to resolve {state.cli} policy: {err}"
        if error is None:
            try:
                turn_model, harness_env = _prepare_chat_env(state.cli,
                    session_id=sid, model=turn_model,
                    effort=overrides.get("effort", chat.get("effort", "")),
                    mcp=overrides.get("mcp", chat.get("mcp", False)),
                    perm_mode=overrides.get("permission_mode", chat.get("permission_mode", DEFAULT_PERMISSION_MODE)))
            except (OSError, ValueError) as err:  # noqa: PERF203 - reported on the chat and in the dropped inputs
                error = f"failed to prepare {state.cli} config: {err}"
        if error is None:
            data = _merged_stdin_bytes(items, state.cli, "prompt", session_id=sid, cwd=cwd, role=role)
            cmd = _turn_cmd(
                binary, cli=state.cli, role=role, context=context,
                perm_mode=overrides.get("permission_mode", chat.get("permission_mode", DEFAULT_PERMISSION_MODE)),
                add_dirs=sorted({str(path.parent) for item in items for _, path in item.saved}),
                mcp=overrides.get("mcp", chat.get("mcp", False)),
                effort=overrides.get("effort", chat.get("effort", "")),
                model=turn_model,
                no_project=bool(chat.get("no_project")), cwd=cwd, session_id=sid, is_new=False)
            with _turn_lock:
                cancelled = state.stopped_by_user or not state.handoff
            if not cancelled:
                try:
                    env = _policy_env(context, harness_env, role, chat.get("mail_sid", sid))
                    if chat.get("project_binding") is not None:
                        _launch_context(chat, state.cli, items)
                    proc = _popen_turn(cmd, cwd, extra_env=env)
                except _BindingChanged:
                    raise
                except Exception as err:  # noqa: BLE001 - reported on the chat and in the dropped inputs
                    error = f"failed to spawn {state.cli}: {err}"

    turn_queue = None
    dropped: list[_QueuedInput] = []
    with _turn_lock:
        cancelled = state.stopped_by_user or not state.handoff
        if proc is not None and not cancelled:
            state.reserved = []
            state.handoff = False
            state.error = None
            state.result = None
            state.live_blocks = []
            turn_queue = _install_turn_locked(state, proc, data)
            _mark_followups_locked(state, items, "sent", proc.pid, 1)
            # under _turn_lock: ordered before this input's replay ack (non-blocking put, no I/O)
            _input_event_locked(state, sid, new=False, **_bus_tokens(items))
        elif proc is None:
            dropped = _drop_followups_locked(state, sid, "followup_failed")
            _finish_idle_locked(state)
            if error and not cancelled:
                state.error = error
    if turn_queue is None and proc is not None:
        _stop_process(proc)  # Stop arrived while it was starting: it never received any input
        with _turn_lock:
            dropped = _drop_followups_locked(state, sid, "dropped_on_stop")
            _finish_idle_locked(state)
    _unlink_saved(dropped)
    if turn_queue is None or proc is None:
        _clear_in_flight(sid, state.flight_id)
        return
    _start_turn_threads(sid, proc, state, turn_queue)
    _flush_followups(sid, state, proc)
    if overrides:  # the settings a queued /send chose stay the chat's settings, as for a direct /send
        try:
            with _registry_lock:
                reg = _load_registry()
                if sid in reg:
                    reg[sid].update(overrides)
                    _save_registry(reg)
        except OSError as err:
            logger.warning("chat %s: cannot save follow-up settings %s: %s", sid, sorted(overrides), err)


def _finish_idle_locked(state: SessionState) -> None:
    state.busy = False
    state.handoff = False
    state.input_closed = True
    state.steer_log = []
    state.live_blocks.clear()
    state.process = None


def _is_replayed_user_event(ev: dict[str, Any]) -> bool:
    if ev.get("type") != "user" or ev.get("parent_tool_use_id") is not None:
        return False
    if ev.get("isReplay") is True:
        return True
    if ev.get("isReplay") is False or "tool_use_result" in ev or ev.get("isMeta") is True:
        return False
    msg = ev.get("message")
    content = msg.get("content") if isinstance(msg, dict) else ev.get("content")
    if isinstance(content, list):
        return bool(content) and not any(
            isinstance(item, dict) and item.get("type") == "tool_result" for item in content
        )
    return isinstance(content, str) and bool(content)


class _FrameNotSent(BrokenPipeError):
    pass


def _stdin_writer(proc: subprocess.Popen, q: queue.Queue[Any], state: SessionState) -> None:
    def failed():
        with _turn_lock:
            if state.queue is q:
                state.input_closed = True
                tokens = [t for seq, batch in state.mail_inputs.items() if seq > state.inputs_acked for t in batch if t]
                if tokens:
                    _bus_emit("write_failed", "", pid=proc.pid, turn_id=state.turn_id, tokens=tokens)

    stdin = proc.stdin
    if stdin is None:
        failed()
        return
    try:
        while True:
            item = q.get()
            if item is _STDIN_CLOSE:
                break
            deferred = callable(item)
            if deferred and (state.stopped_by_user or proc.poll() is not None):
                break
            with item() if deferred else nullcontext(item) as frame:
                if deferred and (state.stopped_by_user or proc.poll() is not None):
                    raise BrokenPipeError("turn stopped during enrichment")
                if callable(frame):
                    frame = frame()
                    if state.stopped_by_user or proc.poll() is not None:
                        raise _FrameNotSent("turn stopped before publication")
                try:
                    written = stdin.write(frame)
                except BrokenPipeError as err:
                    raise _FrameNotSent(str(err)) from err
                if written == 0:
                    raise _FrameNotSent("empty stdin write")
                if written != len(frame):
                    raise BrokenPipeError("short stdin write")
                stdin.flush()
    except (OSError, ValueError) as err:
        failed()
        logger.warning("Failed to write to %s stdin (pid=%s): %s", state.cli, proc.pid, err)
    finally:
        with _turn_lock:
            if state.queue is q:
                state.input_closed = True
        try:
            stdin.close()
        except OSError as err:
            logger.warning("Failed to close chat stdin (pid=%s): %s", proc.pid, err)


_FINISH_KEYS = ("stopReason", "stop_reason", "finishReason", "finish_reason")
_FAILURE_KEYS = ("error", "errors", "errorMessage", "tool_use", "tool_calls", "toolCalls", "partial",
                 "intermediate", "aborted", "is_error", "parent_tool_use_id")
_TOOL_BLOCK_TYPES = ("tool_use", "toolCall", "tool_call", "server_tool_use")


def _has_tool_block(content) -> bool:
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") in _TOOL_BLOCK_TYPES for b in content
    )


def _pi_failed(event):
    return (any(event.get(k) for k in _FAILURE_KEYS)
            or _has_tool_block(event.get("content"))
            or any(event[k] not in ("stop", "end_turn") for k in _FINISH_KEYS if k in event))


class _PiTurn:
    """Consume RPC-only records; translate lifecycle events for the shared turn worker."""

    def __init__(self, state: SessionState):
        self.state = state
        self.started_at = time.monotonic()
        self.blocks: dict[int, dict] = {}
        self.num_turns = 0
        self.cost: float | None = None
        self.reset_turn()

    def reset_turn(self) -> None:
        self.assistant_open = False
        self.msg_tool_call = False
        self.failed = False
        self.blocks.clear()
        self.stop_reason = None
        self.last_error = None
        self.error = None

    def _reply(self, payload: dict | None):
        with _turn_lock:
            if self.state.input_closed:
                return
            if payload is None:
                if self.state.interrupting:
                    return
                self.state.input_closed = True
                self.state.queue.put(_STDIN_CLOSE)
            else:
                self.state.queue.put((json.dumps(payload) + "\n").encode())

    def _update(self, event: dict):
        kind, _, phase = event.get("type", "").partition("_")
        if kind not in ("thinking", "text", "toolcall") or phase not in ("start", "delta", "end"):
            return
        index = int(event.get("contentIndex", 0))
        if kind == "toolcall":
            self.msg_tool_call = True
            block = self.blocks.setdefault(index, {"type": "tool_use", "name": "", "input_json": ""})
            if event.get("toolName"):
                block["name"] = event["toolName"]
            parts = (event.get("partial") or {}).get("content") or []
            if 0 <= index < len(parts):
                block["name"] = parts[index].get("name") or block["name"]
            if phase == "delta":
                block["input_json"] += event.get("delta") or ""
            call = event.get("toolCall")
            if phase == "end" and isinstance(call, dict):
                block.update(name=call.get("name") or "", input_json=json.dumps(call.get("arguments") or {}))
        else:
            block = self.blocks.setdefault(index, {"type": kind, "text": ""})
            if phase == "delta":
                block["text"] += event.get("delta") or ""
            elif phase == "end" and isinstance(event.get("content"), str):
                block["text"] = event["content"]
        self.state.live_blocks = [dict(self.blocks[i]) for i in sorted(self.blocks)]

    def consume(self, ev: dict) -> dict | None:
        kind = ev.get("type")
        msg = ev.get("message") or {}
        if kind == "extension_ui_request":
            if ev.get("id") and ev.get("method") in ("select", "confirm", "input", "editor"):
                self._reply({"type": "extension_ui_response", "id": ev["id"], "cancelled": True})
        elif kind == "response":
            command = ev.get("command")
            data = ev.get("data") or {}
            if command == "abort" and ev.get("id"):
                return {"type": "interrupt_ack", "request_id": ev.get("id"), "ok": bool(ev.get("success", True))}
            if command == "prompt" and ev.get("success") is False:
                self.error = ev.get("error") or "Pi prompt failed"
                self.failed = True
                self._reply(None)
            elif command == "prompt" and ev.get("success") and data.get("disposition") == "handled":
                self._reply({"id": "idle-check", "type": "get_state"})
            elif command == "get_state" and ev.get("id") == "idle-check" and ev.get("success"):
                if not data.get("isStreaming") and not data.get("pendingMessageCount"):
                    self._reply(None)
        elif kind == "message_start":
            if msg.get("role") == "user":
                return {"type": "user", "isReplay": True}
            if msg.get("role") == "assistant":
                self.assistant_open = True
                self.msg_tool_call = False
                self.stop_reason = None
                self.blocks.clear()
                self.state.live_blocks = []
                return {"type": "assistant_start"}
        elif kind == "message_update":
            self._update(ev.get("assistantMessageEvent") or {})
        elif kind in ("tool_execution_start", "tool_execution_update", "tool_execution_end"):
            self.msg_tool_call = True
        elif kind == "message_end" and msg.get("role") == "assistant":
            self.assistant_open = False
            self.num_turns += 1
            cost = ((msg.get("usage") or {}).get("cost") or {}).get("total")
            if isinstance(cost, (int, float)):
                self.cost = (self.cost or 0) + cost
            saw_live_tool = self.msg_tool_call
            self.msg_tool_call = False
            msg_has_tool = _has_tool_block(msg.get("content"))
            self.failed |= _pi_failed(msg) or _pi_failed(ev) or (saw_live_tool and not msg_has_tool)
            self.stop_reason = next((src[k] for src in (msg, ev) for k in _FINISH_KEYS if k in src), None)
            self.last_error = msg.get("errorMessage") or ev.get("errorMessage") or self.last_error
            content = [{"type": "tool_use", "id": b.get("id"), "name": b.get("name"), "input": b.get("arguments") or {}}
                       if b.get("type") == "toolCall" else b for b in msg.get("content") or []]
            message = {**msg, "content": content}
            message.setdefault("stop_reason", "end_turn" if self.stop_reason == "stop" else self.stop_reason)
            if saw_live_tool:
                message["tool_use"] = True
            if self.failed:
                message["is_error"] = True
            return {"type": "assistant", "message": message}
        elif kind == "agent_settled":
            settled_tool = self.msg_tool_call or _has_tool_block(ev.get("content"))
            self.failed |= bool(self.assistant_open or self.error or self.last_error or settled_tool or _pi_failed(ev))
            if self.last_error and not self.error and not self.state.stopped_by_user:
                self.error = str(self.last_error)
            return {"type": "result", "is_error": self.failed, "num_turns": self.num_turns,
                    "pi_settled": True, "stop_reason": self.stop_reason, "subtype": ev.get("subtype"),
                    **({"tool_use": True} if settled_tool else {}),
                    **{k: ev[k] for k in _FAILURE_KEYS + _FINISH_KEYS if k in ev and k != "is_error"},
                    **({"result": ev["result"]} if "result" in ev else {}),
                    "duration_ms": int((time.monotonic() - self.started_at) * 1000), "total_cost_usd": self.cost}
        return None

def _turn_worker(
    sid: str,
    proc: subprocess.Popen,
    state: SessionState,
    writer_thread: threading.Thread | None = None,
) -> None:
    stderr_chunks: list[str] = []

    def _drain_stderr():
        try:
            if proc.stderr:
                while True:
                    chunk = proc.stderr.read(1024)
                    if not chunk:
                        break
                    stderr_chunks.append(chunk.decode("utf-8", errors="replace"))
                    total = sum(len(c) for c in stderr_chunks)
                    while total > 4000 and len(stderr_chunks) > 1:
                        total -= len(stderr_chunks.pop(0))
        except Exception:
            pass

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()

    active_sid = sid
    flight_id = state.flight_id
    pi = _PiTurn(state) if state.cli == "pi" else None
    last_mail_assistant = None
    result_error = None
    stop_reason = None
    maki_turn_acked = False
    pending_pi_result: dict[str, Any] | None = None

    def _flush_pending_pi_result(extra_error: str | None = None, force_failed: bool = False) -> bool:
        nonlocal pending_pi_result
        if pending_pi_result is None:
            return False
        payload = pending_pi_result
        pending_pi_result = None
        if force_failed or extra_error or (pi is not None and (pi.failed or pi.error or pi.assistant_open or pi.msg_tool_call)):
            payload["is_error"] = True
            err = extra_error or (pi.error if pi else None)
            if err and not payload.get("error"):
                payload["error"] = err
        _bus_emit("result", active_sid, **payload)
        return True

    def _ack_maki_input(force: bool = False) -> None:
        """Maki (unlike Claude) never replays user prompts on stdout: synthesize the input ack once per turn.
        Without it state.inputs_acked stays behind, stdin never closes after `result`, and Agent Mail never
        marks letters delivered/read."""
        nonlocal maki_turn_acked
        if state.cli != "maki" or not (force or (not maki_turn_acked and not state.interrupting)):
            return
        acked = 0
        tokens = None
        with _turn_lock:
            if state.inputs_acked < state.inputs_sent:
                state.inputs_acked += 1
                acked = state.inputs_acked
                for rec in state.followup_log:
                    if rec["input_pid"] == proc.pid and rec["input_seq"] == acked:
                        rec["status"] = "delivered"
                tokens = state.mail_inputs.get(acked)
                maki_turn_acked = True
        if acked:
            _bus_emit("ack", active_sid, pid=proc.pid, turn_id=state.turn_id, acked=acked, tokens=tokens)

    try:
        if proc.stdout:
            while True:
                line_bytes = proc.stdout.readline()
                if not line_bytes:
                    break
                line_str = line_bytes.decode("utf-8", errors="replace").strip()
                if not line_str:
                    continue
                try:
                    ev = json.loads(line_str)
                except ValueError:
                    continue

                if pi:
                    ev = pi.consume(ev)
                    if ev is None:
                        continue
                ev_type = ev.get("type")
                if ev_type == "system" and ev.get("subtype") == "init":
                    real_sid = ev.get("session_id")
                    if real_sid and real_sid != active_sid:
                        _handle_rekey(active_sid, real_sid)
                        _bus_emit("rekey", active_sid, new=real_sid)
                        active_sid = real_sid
                elif _is_replayed_user_event(ev):
                    if state.cli == "maki":
                        _ack_maki_input(force=True)
                        continue
                    if _flush_pending_pi_result() and pi is not None:
                        pi.reset_turn()
                    with _turn_lock:
                        state.inputs_acked += 1
                        acked = state.inputs_acked
                        for rec in state.followup_log:
                            if rec["input_pid"] == proc.pid and rec["input_seq"] == acked:
                                rec["status"] = "delivered"
                        tokens = state.mail_inputs.get(acked)
                    _bus_emit("ack", active_sid, pid=proc.pid, turn_id=state.turn_id, acked=acked, tokens=tokens)
                elif ev_type == "stream_event":
                    if ev.get("parent_tool_use_id") is not None:
                        continue
                    inner = ev.get("event") or {}
                    itype = inner.get("type")
                    if itype == "message_start":
                        _ack_maki_input()
                        state.live_blocks.clear()
                    elif itype == "content_block_start":
                        cb = inner.get("content_block") or {}
                        cb_type = cb.get("type")
                        if cb_type == "thinking":
                            state.live_blocks.append({"type": "thinking", "text": cb.get("thinking") or ""})
                        elif cb_type == "text":
                            state.live_blocks.append({"type": "text", "text": cb.get("text") or ""})
                        elif cb_type == "tool_use":
                            state.live_blocks.append({"type": "tool_use", "name": cb.get("name") or "", "input_json": ""})
                    elif itype == "content_block_delta":
                        idx = inner.get("index", 0)
                        delta = inner.get("delta") or {}
                        dtype = delta.get("type")
                        if 0 <= idx < len(state.live_blocks):
                            blk = state.live_blocks[idx]
                            if dtype == "thinking_delta":
                                blk["text"] = (blk.get("text") or "") + (delta.get("thinking") or "")
                            elif dtype == "text_delta":
                                blk["text"] = (blk.get("text") or "") + (delta.get("text") or "")
                            elif dtype == "input_json_delta":
                                blk["input_json"] = (blk.get("input_json") or "") + (delta.get("partial_json") or "")
                elif ev_type == "assistant_start" and pi:
                    stop_reason = last_mail_assistant = None
                    _bus_emit("assistant_start", active_sid, pid=proc.pid, turn_id=state.turn_id, acked=state.inputs_acked)
                elif ev_type == "assistant":
                    if ev.get("parent_tool_use_id") is None:
                        stop_reason = (ev.get("message") or {}).get("stop_reason")
                        _ack_maki_input()
                        state.live_blocks.clear()
                        if state.mail_inputs:
                            last_mail_assistant = (state.inputs_acked, ev.get("message"))
                        if stop_reason == "end_turn" or (pi and stop_reason == "stop"):
                            with _turn_lock:
                                state.mail_fenced = True
                        _bus_emit("assistant", active_sid, pid=proc.pid, turn_id=state.turn_id, acked=state.inputs_acked,
                                  message=ev.get("message"))
                elif ev_type == "interrupt_ack":
                    _flush_pending_pi_result()
                    # Pi RPC: response(command="abort", id=req_id) arrives strictly after waitForIdle() resolves.
                    flush_after = False
                    with _turn_lock:
                        if state.interrupting and ev.get("request_id") == state.interrupt_req_id:
                            flush_after = _release_interrupt_locked(state, pi)
                    if flush_after:
                        _flush_followups(active_sid, state, proc)
                elif ev_type == "control_response":
                    # Claude CLI: control_request(interrupt) emits control_response + result (either order).
                    resp = ev.get("response") or {}
                    if isinstance(resp, dict) and resp.get("request_id"):
                        flush_after = False
                        with _turn_lock:
                            if state.interrupting and resp.get("request_id") == state.interrupt_req_id:
                                if resp.get("subtype") == "error":
                                    # Graceful fallback: CLI refused interrupt, release prompt now so it is never lost.
                                    flush_after = _release_interrupt_locked(state, pi)
                                else:
                                    state.interrupt_acked = True
                                    if state.interrupt_turn_done:
                                        flush_after = _release_interrupt_locked(state, pi)
                        if flush_after:
                            maki_turn_acked = False
                            _flush_followups(active_sid, state, proc)
                elif ev_type == "result":
                    if ev.get("parent_tool_use_id") is not None:
                        continue
                    flush_after = False
                    swallowed = False
                    with _turn_lock:
                        if state.interrupting:
                            swallowed = True
                            state.live_blocks.clear()
                            if pi is not None:
                                pi.reset_turn()
                            state.interrupt_turn_done = True
                            if state.cli != "pi" and state.interrupt_acked:
                                flush_after = _release_interrupt_locked(state, pi)
                    if swallowed:
                        if state.cli == "maki" and not maki_turn_acked:
                            # The aborted turn ends without a message_start: account for its unacked input here
                            # so the post-interrupt prompt's seq stays balanced.
                            _ack_maki_input(force=True)
                        if flush_after:
                            maki_turn_acked = False
                            _flush_followups(active_sid, state, proc)
                        continue
                    _ack_maki_input()
                    if state.cli == "maki":
                        # Maki starts the next queued user turn on this same open-stdin process.
                        maki_turn_acked = False
                    # A successful turn's `result` is the answer text, never an error.
                    result_error = (ev.get("error") or ev.get("errors") or ev.get("errorMessage")
                                    or (ev.get("result") if ev.get("is_error") else None))
                    stop_reason = ev.get("stop_reason") or stop_reason
                    res_obj = {
                        "is_error": bool(ev.get("is_error", False)),
                        "duration_ms": int(ev.get("duration_ms", 0)),
                        "num_turns": int(ev.get("num_turns", 0)),
                        "total_cost_usd": ev.get("total_cost_usd"),
                    }
                    with _turn_lock:
                        state.result = res_obj
                        if state.cli == "maki" and state.inputs_acked < state.inputs_sent:
                            # Maki keeps the process (and stdin) open for the next queued turn: a steer acked
                            # by that turn's own message_start is already in flight, so do not fence yet.
                            state.mail_fenced = False
                        else:
                            state.mail_fenced = True
                        acked = state.inputs_acked
                        if state.inputs_acked >= state.inputs_sent and not state.input_closed:
                            state.input_closed = True
                            state.queue.put(_STDIN_CLOSE)
                    result_payload = {
                        "pid": proc.pid,
                        "turn_id": state.turn_id,
                        "acked": acked,
                        "is_error": ev.get("is_error") is not False or bool(result_error),
                        "stop_reason": stop_reason,
                        "subtype": ev.get("subtype"),
                        **{k: ev[k] for k in _FAILURE_KEYS + _FINISH_KEYS
                           if k in ev and k not in ("is_error", "stop_reason")},
                        "pi_settled": bool(pi and ev.get("pi_settled")),
                        **({"result": ev["result"]} if "result" in ev else {}),
                    }
                    if pi is not None:
                        _flush_pending_pi_result()
                        pending_pi_result = result_payload
                    else:
                        _bus_emit("result", active_sid, **result_payload)
    except Exception:
        pass
    finally:
        with _turn_lock:
            if not state.input_closed:
                state.input_closed = True
                state.queue.put(_STDIN_CLOSE)
        if writer_thread is not None:
            writer_thread.join(timeout=2.0)
        proc.wait()
        err_thread.join(timeout=1.0)
        stderr_tail = "".join(stderr_chunks)[-2000:]
        followup = False
        dropped: list[_QueuedInput] = []
        with _turn_lock:
            state.input_closed = True
            state.live_blocks.clear()
            state.process = None
            # The process is gone: its steered inputs can never be acked any more (only the rolled-over
            # interrupt below lives on, as a queued follow-up for the next process).
            state.steer_log = [r for r in state.steer_log if r.get("pid") != proc.pid]
            rolled_over_interrupt = False
            dropped_interrupt: _QueuedInput | None = None
            if state.interrupt_pending is not None:
                if not state.stopped_by_user:
                    pending_item = state.interrupt_pending
                    state.followups.insert(0, pending_item)
                    state.followup_prompts[pending_item.id] = pending_item.prompt
                    state.followup_log.append({
                        "id": pending_item.id, "status": "queued", "input_pid": None, "input_seq": None,
                    })
                    rolled_over_interrupt = True
                else:
                    dropped_interrupt = state.interrupt_pending
            _clear_interrupt_locked(state)
            pi_error = pi.error if pi else None
            stop_reason = (pi.stop_reason if pi else None) or stop_reason
            if not state.stopped_by_user and not rolled_over_interrupt and (proc.returncode != 0 or pi_error):
                state.error = pi_error or stderr_tail.strip() or f"Process exited with code {proc.returncode}"
            else:
                state.error = None
            failed = bool(proc.returncode != 0 or pi_error or (state.result and state.result.get("is_error")))
            error = (state.error or (str(result_error) if result_error else None)) if failed else None
            transient_error = failed and _is_transient_error(" ".join(str(x) for x in (error, stderr_tail, stop_reason) if x))
            if failed and error and not state.stopped_by_user:
                state.error = error
            if failed and state.result is not None:
                state.result["is_error"] = True
            _flush_pending_pi_result(extra_error=error, force_failed=failed)
            if not failed and not state.stopped_by_user:
                state.transient_retries = 0
            retrying = bool(not state.stopped_by_user and transient_error and not state.followups
                            and state.transient_retries < TRANSIENT_RETRY_MAX)
            if retrying:
                state.transient_retries += 1
                attempt = state.transient_retries
                cancel = threading.Event()
                state.retry_cancel = cancel
            for rec in state.followup_log:
                if rec["input_pid"] == proc.pid and rec["status"] == "sent":
                    # No replay observed; never assume a second write would be safe.
                    rec["status"] = "dropped"
                    state.dropped_inputs += 1
            if state.followups and not state.stopped_by_user:
                # Reserve the queued inputs for ONE follow-up turn; the chat stays busy across the hand-over.
                state.reserved, state.followups = state.followups, []
                state.handoff = True
                followup = True
            else:
                dropped = _drop_followups_locked(state, active_sid, "dropped_on_stop")
                state.busy = False
            if dropped_interrupt is not None:
                dropped.append(dropped_interrupt)
            # Final snapshot after stdout EOF, before another generation can install or registry I/O fail.
            retry_tokens = state.mail_inputs.get(1) if state.inputs_sent == 1 else None
            retry_token = uuid.uuid4().hex if retrying and retry_tokens and len(retry_tokens) == 1 else None
            _bus_emit("exit", active_sid, retry_token=retry_token, pid=proc.pid, turn_id=state.turn_id, code=proc.returncode,
                      stopped=state.stopped_by_user, acked=state.inputs_acked, mail_inputs=state.mail_inputs,
                      last_mail_assistant=last_mail_assistant, error=error, stop_reason=stop_reason,
                      transient_error=bool(transient_error), retrying=retrying)
            state.mail_inputs = {}
        _unlink_saved(dropped)
        try:
            with _registry_lock:
                reg = _load_registry()
                if active_sid in reg:
                    reg[active_sid]["updated"] = time.time()
                    # A pending auto-retry keeps the turn in flight across its backoff (a restart then recovers it);
                    # _clear_in_flight releases it if the retry is cancelled or cannot start.
                    if not followup and not retrying and reg[active_sid].get("_flight_id") == flight_id:
                        reg[active_sid]["in_flight_turn"] = False
                        reg[active_sid].pop("_flight_id", None)
                    _save_registry(reg)
        except OSError as err:
            logger.warning("chat %s: cannot save turn timestamp: %s", active_sid, err)
        if retrying:
            checker = state.checker
            def _retry() -> None:
                delay = TRANSIENT_RETRY_DELAYS[min(attempt - 1, len(TRANSIENT_RETRY_DELAYS) - 1)]
                if cancel.wait(delay):
                    _clear_in_flight(active_sid, flight_id)
                    return
                snippet = " ".join(str(error or stderr_tail or stop_reason or "transport error").split())[:200]
                try:
                    prompt = (_PROMPTS["watcher"]["checkerRetry"] if checker else
                              f"[SantaClaude Auto-Resume (attempt {attempt}/{TRANSIENT_RETRY_MAX})] "
                              f"Previous turn failed with transient error ({snippet}). {_PROMPTS['recovery']}")
                    retry_bus = {"_bus": {"token": retry_token, "spawn_kind": "checker"}} if checker and retry_token else {}
                    res = handle_post_send({"session_id": active_sid, "prompt": prompt}, _retry=cancel, **retry_bus)
                except Exception as err:  # noqa: BLE001 - report unexpected send failures too
                    res = (500, {"message": str(err)})
                if not isinstance(res, tuple) or res[0] == 200:
                    return
                with _turn_lock:
                    # Validation may have returned before handle_post_send consumed the retry token.
                    if state.retry_cancel is cancel:
                        state.retry_cancel = None
                _clear_in_flight(active_sid, flight_id)
                if res[0] != 409:  # 409 means cancelled or superseded, not a failed spawn.
                    retry_error = f"auto-resume failed ({res[0]}): {res[1].get('message') or 'unknown error'}"
                    logger.warning("chat %s: %s", active_sid, retry_error)
                    _bus_emit("retry_failed", active_sid, error=retry_error)
            threading.Thread(target=_retry, daemon=True).start()
        if followup:
            try:
                while True:
                    try:
                        _run_followup(active_sid, state)
                        break
                    except _BindingChanged as err:
                        with _turn_lock:
                            if state.stopped_by_user or not state.handoff:
                                _finish_idle_locked(state)
                                break
                            state.error = str(err)
                        time.sleep(1)
            except Exception as err:  # noqa: BLE001 - never leave the chat busy forever with a half hand-over
                logger.warning("chat %s: follow-up turn failed to start: %s", active_sid, err)
                with _turn_lock:
                    if state.handoff:
                        dropped = _drop_followups_locked(state, active_sid, "followup_failed")
                        _finish_idle_locked(state)
                        state.error = f"follow-up turn failed to start: {err}"
                    else:
                        dropped = []
                _clear_in_flight(active_sid, flight_id)
                _unlink_saved(dropped)



def load_chat_hidden_models() -> set[str]:
    """Read once per catalog fetch; an unavailable or malformed list hides nothing."""
    try:
        data = json.loads(CHAT_HIDDEN_MODELS_PATH.read_text(encoding="utf-8"))
        hidden = data.get("hidden") if isinstance(data, dict) else None
        if not isinstance(hidden, list) or not all(isinstance(mid, str) for mid in hidden):
            raise ValueError("hidden must be an array of model ids")
        return set(hidden)
    except (OSError, ValueError) as err:
        logger.warning("Failed to read chat hidden models file %s: %s", CHAT_HIDDEN_MODELS_PATH, err)
        return set()


def filter_chat_models(raw_items: Any) -> list[dict[str, str]]:
    """Keep chat models only, excluding hidden ids; sort by id and retain owned_by."""
    hidden = load_chat_hidden_models()
    items = raw_items if isinstance(raw_items, list) else []
    out: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid or mid in hidden or NON_CHAT_MODELS.search(mid):
            continue
        entry: dict[str, str] = {"id": mid}
        owned = item.get("owned_by")
        if owned:
            entry["owned_by"] = str(owned)
        out.append(entry)
    out.sort(key=lambda m: m["id"])
    return out


def _active_models(p: dict) -> list:
    if hasattr(provider_gateway, "active_models"):
        return provider_gateway.active_models(p)
    ignored = set(p.get("ignored_models") or [])
    return [m for m in p.get("models", []) if m not in ignored]


def handle_get_models(query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    force = (query.get("refresh", [""])[0] if "refresh" in query else "").strip().lower() in ("1", "true", "yes")
    if force and hasattr(provider_gateway, "reload_provider_models") and provider_gateway.has_configured_providers(CONFIG_PATH):
        provider_gateway.reload_provider_models(CONFIG_PATH)
    try:
        models = [{"id": f"{p['id']}/{model}", "owned_by": p["id"]}
                  for p in provider_gateway.custom_providers(CONFIG_PATH) if p.get("enabled", True)
                  for model in _active_models(p)]
    except (ValueError, OSError):
        return 200, {"models": [], "error": "Cannot read custom providers"}
    return 200, {"models": filter_chat_models(models), "fetched_at": time.time(), "error": None}


def handle_get(sub: str, query: dict[str, list[str]]) -> tuple[int, dict[str, Any]] | None:
    if sub == "ping":
        # Liveness/latency probe for the web chat's connection indicator:
        # no I/O, no locks, just the server clock.
        return 200, {"ok": True, "ts": time.time()}

    if sub == "overview":
        projects = []
        roots = {Path(PROJECTS_DIR).resolve()}
        if (svc_common.santawork_home() / "agent-bus" / "client.json").is_file():
            try:
                roots.update(map(Path, project_roots()))
            except (OSError, ValueError, subprocess.SubprocessError) as err:
                logger.warning("Cannot list configured project roots: %s", err)
        for p_dir in sorted(roots):
            try:
                for entry in p_dir.iterdir():
                    if entry.is_dir() and not entry.name.startswith("."):
                        projects.append({"name": entry.name, "path": str(entry.resolve())})
            except OSError:
                pass
        projects.sort(key=lambda x: x["name"])
        pi_found = bool(_cli_bin("pi"))
        maki_found = bool(_cli_bin("maki"))
        default_cli = _configured_default_cli()
        return 200, {
            "home": str(Path.home()),
            "projects": projects,
            "permission_modes": ALLOWED_PERMISSION_MODES,
            "default_permission_mode": DEFAULT_PERMISSION_MODE,
            "pi_found": pi_found,
            "maki_found": maki_found,
            "default_cli": default_cli,
            "effective_cli": _effective_cli(default_cli),
            "boss_mode": bool(BOSS_MODE),
        }

    if sub == "models":
        return handle_get_models(query)

    if sub == "upload":
        return handle_get_upload(query)

    if sub == "sessions":
        q = (query.get("q", [""])[0] if "q" in query else "").strip()
        cwd_filter = (query.get("cwd", [""])[0] if "cwd" in query else "").strip()
        no_project_filter = (query.get("no_project", [""])[0] if "no_project" in query else "").strip().lower() in ("1", "true", "yes")
        try:
            with _registry_lock:
                reg = _load_registry()
        except OSError:
            return 503, {"status": "error", "message": "chat registry unavailable"}
        items = list(reg.values())
        if q:
            q_lower = q.lower()
            items = [s for s in items if q_lower in s.get("title", "").lower() or q_lower in s.get("cwd", "").lower()]
        if no_project_filter:
            items = [s for s in items if bool(s.get("no_project"))]
        if cwd_filter:
            try:
                target_real = os.path.realpath(cwd_filter)
                items = [s for s in items if os.path.realpath(s.get("cwd", "")) == target_real]
            except OSError:
                items = []

        items.sort(key=lambda s: s.get("updated", 0), reverse=True)
        sessions_out: list[dict[str, Any]] = []
        for s in items:
            sid = s.get("session_id", "")
            state = _session_states.get(sid)
            busy = state.busy if state else False
            no_project = bool(s.get("no_project"))
            sessions_out.append({
                "session_id": sid,
                "cli": _chat_cli(s),
                "title": s.get("title", ""),
                "cwd": s.get("cwd", ""),
                "project": "" if no_project else s.get("project", Path(s.get("cwd", "")).name),
                "no_project": no_project,
                "model": s.get("model", ""),
                "effort": s.get("effort", ""),
                "mcp": s.get("mcp", False),
                "permission_mode": s.get("permission_mode", DEFAULT_PERMISSION_MODE),
                "created": float(s.get("created", 0)),
                "updated": float(s.get("updated", 0)),
                "busy": busy,
            })
        return 200, {"total": len(sessions_out), "sessions": sessions_out}

    if sub == "history":
        sid = (query.get("session_id", [""])[0] if "session_id" in query else "").strip()
        if not sid or not _is_valid_session_id(sid):
            return 400, {"status": "error", "message": "malformed session_id"}
        with _registry_lock:
            reg = _load_registry()
            resolved_sid = _old_to_new_session_id.get(sid, sid)
            chat = reg.get(resolved_sid)
        if not chat:
            return 404, {"status": "error", "message": f"session {sid} not found"}

        limit_str = (query.get("limit", ["80"])[0] if "limit" in query else "80").strip()
        try:
            limit = int(limit_str)
            if limit <= 0:
                limit = 80
        except ValueError:
            limit = 80

        before_str = query.get("before", [None])[0] if "before" in query else None
        before: int | None = None
        if before_str is not None:
            try:
                before = int(before_str)
            except ValueError:
                before = None

        transcript_path = _find_transcript_path(resolved_sid, _chat_cli(chat))
        if not transcript_path or not transcript_path.is_file():
            return 200, {
                "session_id": resolved_sid,
                "cli": _chat_cli(chat),
                "title": chat.get("title", ""),
                "cwd": chat.get("cwd", ""),
                "model": chat.get("model", ""),
                "mcp": chat.get("mcp", False),
                "effort": chat.get("effort", ""),
                "permission_mode": chat.get("permission_mode", DEFAULT_PERMISSION_MODE),
                "messages": [],
                "start": 0,
                "end": 0,
                "has_more": False,
                "pending": True,
            }

        messages, start_off, end_off, has_more = _read_history(transcript_path, limit=limit, before=before, session_id=resolved_sid)
        return 200, {
            "session_id": resolved_sid,
            "cli": _chat_cli(chat),
            "title": chat.get("title", ""),
            "cwd": chat.get("cwd", ""),
            "model": chat.get("model", ""),
            "mcp": chat.get("mcp", False),
            "effort": chat.get("effort", ""),
            "permission_mode": chat.get("permission_mode", DEFAULT_PERMISSION_MODE),
            "messages": messages,
            "start": start_off,
            "end": end_off,
            "has_more": has_more,
            "pending": False,
        }

    if sub == "tail":
        sid = (query.get("session_id", [""])[0] if "session_id" in query else "").strip()
        if not sid or not _is_valid_session_id(sid):
            return 400, {"status": "error", "message": "malformed session_id"}
        with _registry_lock:
            reg = _load_registry()
            resolved_sid = _old_to_new_session_id.get(sid, sid)
            if resolved_sid not in reg:
                return 404, {"status": "error", "message": f"session {sid} not found"}

        offset_str = (query.get("offset", ["0"])[0] if "offset" in query else "0").strip()
        try:
            offset = int(offset_str)
            if offset < 0:
                offset = 0
        except ValueError:
            offset = 0

        transcript_path = _find_transcript_path(resolved_sid, _chat_cli(reg[resolved_sid]))
        if not transcript_path or not transcript_path.is_file():
            messages: list[dict[str, Any]] = []
            new_end = 0
        else:
            messages, new_end = _read_tail(transcript_path, offset=offset, session_id=resolved_sid)

        with _turn_lock:
            state = _session_states.get(resolved_sid)
            busy = state.busy if state else False
            live_blocks = [dict(b) for b in state.live_blocks] if state else []
            error = state.error if state else None
            result = state.result if state else None
            inputs_sent = state.inputs_sent if state else 0
            inputs_acked = state.inputs_acked if state else 0
            input_pid = state.input_pid if state else None
            followup_inputs = [dict(rec) for rec in state.followup_log] if state else []
            dropped_inputs = state.dropped_inputs if state else 0
            interrupting = state.interrupting if state else False
            pending_inputs: list[dict[str, Any]] = []
            if state:
                for rec in state.steer_log:
                    if busy and rec.get("pid") == input_pid and rec.get("seq", 0) > inputs_acked:
                        pending_inputs.append({"kind": "steer", "prompt": rec["prompt"], "input_pid": rec["pid"],
                                               "input_seq": rec["seq"], "interrupted": bool(rec.get("interrupted"))})
                for rec in state.followup_log:
                    if rec.get("status") in ("queued", "sent") and rec.get("id") in state.followup_prompts:
                        pending_inputs.append({"kind": "followup", "id": rec["id"],
                                               "prompt": state.followup_prompts[rec["id"]], "status": rec["status"],
                                               "input_pid": rec.get("input_pid"), "input_seq": rec.get("input_seq")})

        return 200, {
            "session_id": resolved_sid,
            "messages": messages,
            "end": new_end,
            "busy": busy,
            "interrupting": interrupting,
            "live": {"blocks": live_blocks},
            "error": error,
            "result": result,
            "inputs_sent": inputs_sent,
            "inputs_acked": inputs_acked,
            "input_pid": input_pid,
            "followup_inputs": followup_inputs,
            "dropped_inputs": dropped_inputs,
            "pending_inputs": pending_inputs,
        }

    return None


ALLOWED_EFFORTS = ("", "low", "medium", "high", "xhigh", "max")


def _resolve_pinned_boss_model(active_model: str) -> str:
    """Enforce mode_routes.pinned.default_boss card for mail-origin Boss sessions.

    Any model supplied in a mail request (or trapped on an older session, e.g. terra) that is NOT
    inside the configured `default_boss` pinned card is ignored and replaced by an eligible model
    from that card (gateway `a` and custom providers allowed; worker-only native CLIs are skipped
    everywhere: Swarm pool workers, never a Boss session model).
    """
    routes = _json_section(CONFIG_PATH, "mode_routes")
    pinned = routes.get("pinned") if isinstance(routes, dict) else None
    if not isinstance(pinned, dict):
        return active_model
    boss_label = pinned.get("default_boss")
    if not isinstance(boss_label, str) or not boss_label.strip():
        return active_model
    boss_label = boss_label.strip()
    raw_cards = pinned.get("cards") if isinstance(pinned.get("cards"), list) else []
    used: set[str] = set()
    target_card = None
    for idx, card in enumerate(raw_cards):
        if not isinstance(card, dict):
            continue
        title = str(card.get("title") or "").strip()
        if not title:
            names = card.get("names") if isinstance(card.get("names"), list) else []
            first = names[0] if names else None
            title = str(first.get("name") if isinstance(first, dict) else (first or "")).strip()
        base = title or f"card {idx + 1}"
        lbl = base
        if lbl in used:
            n = 2
            while f"{base} ({n})" in used:
                n += 1
            lbl = f"{base} ({n})"
        used.add(lbl)
        if lbl == boss_label:
            target_card = card
            break
    if not isinstance(target_card, dict):
        return active_model
    card_models: list[str] = []
    for entry in target_card.get("models") if isinstance(target_card.get("models"), list) else []:
        if not isinstance(entry, dict):
            continue
        prov = str(entry.get("provider") or "a").strip()
        if prov in provider_gateway.NATIVE_PROVIDERS:
            continue
        mid = str(entry.get("model") or "").strip()
        if not mid:
            continue
        cand = mid if prov == "a" else f"{prov}/{mid}"
        if cand not in card_models:
            card_models.append(cand)
    if not card_models:
        # ponytail: an all-native default_boss card falls back to the supplied model; hard-reject here too
        # if Boss sessions must never carry worker-only ids even on a misconfigured card.
        return active_model

    def _tiers(m: str) -> tuple[str, str, str]:
        base_m = m.rsplit("/", 1)[-1]
        return m, base_m, re.sub(r"\[[^\]]*\]$", "", base_m)

    cur = str(active_model or "").strip()
    if cur and cur.split("/", 1)[0] not in provider_gateway.NATIVE_PROVIDERS:
        cur_t = _tiers(cur)
        for cm in card_models:
            cm_t = _tiers(cm)
            if cur_t[0] == cm_t[0] or cur_t[1] == cm_t[1] or cur_t[2] == cm_t[2]:
                return cur

    # Active/supplied model is missing or NOT in default_boss card: pick from live catalogue matching card
    try:
        _, res = handle_get_models({})
        live = [x.get("id") for x in (res.get("models") or []) if isinstance(x, dict) and isinstance(x.get("id"), str)]
    except Exception:
        live = []
    resolved: list[str] = []
    for want in card_models:
        w_t = _tiers(want)
        hit = None
        for tier in range(3):
            hit = next((i for i in live if _tiers(i)[tier] == w_t[tier]), None)
            if hit:
                break
        if hit and hit not in resolved:
            resolved.append(hit)
    if resolved:
        return resolved[0]
    return card_models[0]


def handle_post_send(body: dict[str, Any], *, _bus: dict[str, Any] | None = None,
                     _retry: threading.Event | None = None) -> tuple[int, dict[str, Any]]:
    """`_bus` is for the in-process agent mail watcher only (the web route never passes it): `session_id`
    presets a new chat's id, `title` its title, `token` correlates the input with the stream events, and the
    `_BUS_REGISTRY_KEYS` fields are stored in the new chat's registry entry before its process can emit."""
    if not isinstance(body, dict):
        return 400, {"status": "error", "message": "invalid request body"}

    if _retry is None and isinstance(body.get("session_id"), str):
        with _turn_lock:
            st = _session_states.get(_old_to_new_session_id.get(body["session_id"], body["session_id"]))
            if st:
                _cancel_retry_locked(st)
                if _bus is None:
                    st.transient_retries = 0

    try:
        attachments = _validate_attachments(body.get("attachments", []))
    except ValueError as err:
        return 400, {"status": "error", "message": str(err)}

    prompt = _attachment_prompt(body.get("prompt"), attachments)
    if not prompt:
        return 400, {"status": "error", "message": "prompt is empty"}

    if "effort" in body and body["effort"] not in ALLOWED_EFFORTS:
        return 400, {"status": "error", "message": "unknown effort"}

    if "mcp" in body and not isinstance(body["mcp"], bool):
        return 400, {"status": "error", "message": "mcp must be a JSON boolean"}

    perm_mode = body.get("permission_mode")
    if perm_mode is not None:
        if perm_mode not in ALLOWED_PERMISSION_MODES:
            return 400, {"status": "error", "message": f"unknown permission_mode {perm_mode!r}"}

    session_id = body.get("session_id")
    context = None
    is_new = not bool(session_id)

    if session_id:
        if not _is_valid_session_id(session_id):
            return 400, {"status": "error", "message": "malformed session_id"}
        with _registry_lock:
            reg = _load_registry()
            session_id = _old_to_new_session_id.get(session_id, session_id)
            chat = reg.get(session_id)
            if not chat:
                return 404, {"status": "error", "message": f"session {session_id} not found"}
            active_cli = _chat_cli(chat)
            binary = _cli_bin(active_cli)
            if not binary:
                return 500, {"status": "error", "message": f"the {active_cli} binary cannot be found"}
            cwd = chat.get("cwd")
            if not cwd or not os.path.isdir(cwd):
                if chat.get("project_binding") is not None:
                    return 409, {"status": "error", "message": "project_binding_changed"}
                return 400, {"status": "error", "message": "the chat's directory no longer exists"}
            active_mcp = body.get("mcp", chat.get("mcp", False))
            active_effort = body.get("effort", chat.get("effort", ""))
            active_model = str(body["model"]) if "model" in body else chat.get("model", "")
            if chat.get("spawn_kind") == "checker":
                perm_mode = "plan"
            active_perm_mode = perm_mode if perm_mode is not None else chat.get("permission_mode", DEFAULT_PERMISSION_MODE)
    else:
        if _bus and _bus.get("spawn_kind") == "checker":
            perm_mode = "plan"
        active_cli = _effective_cli(_configured_default_cli())
        binary = _cli_bin(active_cli)
        if not binary:
            return 500, {"status": "error", "message": f"the {active_cli} binary cannot be found"}
        raw_cwd = body.get("cwd")
        bus_binding = (_bus or {}).get("project_binding")
        no_project = (
            raw_cwd is None
            or raw_cwd == ""
            or bool(body.get("no_project"))
            or (isinstance(bus_binding, list) and len(bus_binding) == 3 and bus_binding[2] == "no_project")
        )
        if no_project:
            try:
                no_project_dir().mkdir(parents=True, exist_ok=True)
            except OSError as mk_err:
                return 500, {"status": "error", "message": f"cannot create no-project directory: {mk_err}"}
            cwd = os.path.realpath(no_project_dir())
        elif isinstance(raw_cwd, str) and os.path.isdir(raw_cwd):
            cwd = raw_cwd
        else:
            if (_bus or {}).get("project_binding") is not None:
                return 409, {"status": "error", "message": "project_binding_changed"}
            return 400, {"status": "error", "message": "cwd missing or not an existing directory"}
        try:
            context = _launch_context(dict(_bus or {}, cwd=cwd, no_project=no_project), active_cli)
            if (_bus or {}).get("project_binding") and context["mode"] == "project":
                Path(context["workDir"]).mkdir(parents=True, exist_ok=True)
        except _BindingChanged as err:
            return 409, {"status": "error", "message": str(err)}
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            return 500, {"status": "error", "message": f"failed to spawn {active_cli}: policy unavailable: {err}"}
        cwd = context["cwd"]
        session_id = str(uuid.uuid4())
        if _bus and isinstance(_bus.get("session_id"), str) and _is_valid_session_id(_bus["session_id"]):
            session_id = _bus["session_id"]
        collapsed = " ".join(prompt.split())
        title = collapsed[:60] if collapsed else "New Chat"
        if _bus and isinstance(_bus.get("title"), str) and _bus["title"].strip():
            title = " ".join(_bus["title"].split())[:120]
        active_mcp = body.get("mcp", False)
        active_effort = body.get("effort", "")
        active_model = str(body.get("model", ""))
        active_perm_mode = perm_mode if perm_mode is not None else DEFAULT_PERMISSION_MODE
        now = time.time()
        chat = {
            "cli": active_cli,
            "session_id": session_id,
            "title": title,
            "cwd": cwd,
            "project": _chat_project(context, no_project),
            "no_project": no_project,
            "model": active_model,
            "effort": active_effort,
            "mcp": active_mcp,
            "permission_mode": active_perm_mode,
            "created": now,
            "updated": now,
        }
        if _bus:
            chat.update({k: _bus[k] for k in _BUS_REGISTRY_KEYS if _bus.get(k) is not None})

    is_mail_boss = (
        ((_bus is not None and _bus.get("spawn_kind") != "checker") or chat.get("origin") == "mail")
        and chat.get("spawn_kind") != "checker"
    )
    if is_mail_boss:
        enforced = _resolve_pinned_boss_model(active_model)
        if enforced and enforced != active_model:
            active_model = enforced
            chat["model"] = enforced
            body = dict(body, model=enforced)

    binding = (_bus or {}).get("project_binding", chat.get("project_binding"))
    if (binding is None and _bus is None and chat.get("origin") == "mail"
            and chat.get("spawn_kind") in ("worker", "checker") and _restore_binding is not None):
        restored = _restore_binding(session_id, chat)
        if restored is not None:
            binding = restored
    if binding is not None and "project_binding" not in chat and chat.get("origin") == "mail":
        chat = dict(chat, project_binding=binding)
    if binding != chat.get("project_binding"):
        err_body: dict[str, Any] = {"status": "error", "message": "project_binding_changed"}
        if chat.get("origin") == "mail" and chat.get("project_binding") is None:
            err_body["recovery"] = "restore the configured project root and restart the dashboard, or start a new chat"
        return 409, err_body
    svc_common.notify_active_cwd(cwd)
    worker_mail = (_bus or {}).get("spawn_kind") == "worker"

    # The settings this send asked for; a queued send applies them when its follow-up turn starts.
    overrides: dict[str, Any] = {}
    if "mcp" in body:
        overrides["mcp"] = active_mcp
    if "effort" in body:
        overrides["effort"] = active_effort
    if "model" in body:
        overrides["model"] = active_model
    if perm_mode is not None:
        overrides["permission_mode"] = active_perm_mode

    def _claim_locked(st: SessionState) -> None:
        st.cli = active_cli
        st.flight_id = uuid.uuid4().hex
        st.busy = True
        st.error = None
        st.result = None
        st.live_blocks = []
        st.stopped_by_user = False
        st.process = None
        st.queue = queue.Queue()
        st.inputs_sent = 0
        st.inputs_acked = 0
        st.input_pid = None
        st.input_closed = True
        _clear_interrupt_locked(st)

    busy_msg = {"status": "error", "message": "a turn is already running for this chat"}
    # Atomic busy check (Defect 3)
    with _turn_lock:
        if session_id not in _session_states:
            _session_states[session_id] = SessionState()
        state = _session_states[session_id]
        if (_bus or {}).get("pipeline") and (state.stopped_by_user or chat.get("stopped_by_user")):
            return 409, {"status": "error", "message": "chat stopped by user"}
        if _retry is not None:
            if state.retry_cancel is not _retry or _retry.is_set() or state.busy or state.stopped_by_user:
                return 409, busy_msg
            state.retry_cancel = None
        if state.busy:
            # The turn's result is in and its process is exiting (or the follow-up is starting): queue this input
            # for the follow-up turn instead of refusing it. A turn that still takes stdin keeps its 409 (steer it).
            if is_new or not _followup_window_locked(state):
                return 409, busy_msg
            claimed = False
        else:
            _claim_locked(state)
            claimed = True

    saved: list[tuple[Attachment, Path]] = []
    if attachments:
        try:
            saved = _save_attachments(session_id, attachments)
        except OSError as err:
            if claimed:
                with _turn_lock:
                    state.busy = False
                    state.input_closed = True
                    if is_new:
                        _session_states.pop(session_id, None)
            return 500, {"status": "error", "message": f"cannot save attachments: {err}"}

    if not claimed:
        # Re-check after the file I/O: the window may have closed meanwhile.
        flush_proc = None
        with _turn_lock:
            if _followup_window_locked(state):
                queued_id = _queue_followup_locked(state, prompt, saved, (_bus or {}).get("token"), overrides, worker_mail, binding)
            elif state.busy and not state.stopped_by_user and state.process is not None and not state.input_closed:
                # The follow-up process was installed meanwhile: this input goes to it right after its first one.
                queued_id = _queue_followup_locked(state, prompt, saved, (_bus or {}).get("token"), overrides, worker_mail, binding)
                flush_proc = state.process
            elif not state.busy:
                _claim_locked(state)
                claimed = True
                queued_id = ""
            else:
                queued_id = ""
        if not claimed:
            if not queued_id:
                for _, path in saved:
                    path.unlink(missing_ok=True)
                return 409, busy_msg
            if flush_proc is not None:
                if overrides:  # this process is already running: the settings apply from the next turn
                    with _registry_lock:
                        reg = _load_registry()
                        if session_id in reg:
                            reg[session_id].update(overrides)
                            _save_registry(reg)
                _flush_followups(session_id, state, flush_proc)
            return 200, {"status": "ok", "session_id": session_id, "cli": active_cli, "busy": True, "steered": False,
                         "queued": True, "queued_id": queued_id}

    try:
        turn_model, harness_env = _prepare_chat_env(active_cli,
            session_id=session_id, model=active_model, effort=active_effort,
            mcp=active_mcp, perm_mode=active_perm_mode)
    except (OSError, ValueError) as err:
        for _, path in saved:
            path.unlink(missing_ok=True)
        if is_new:
            _drop_uploads(session_id)
            _drop_chat_cfg(session_id)
        with _turn_lock:
            state.busy = False
            state.input_closed = True
            state.error = f"failed to prepare {active_cli} config: {err}"
            if is_new:
                _session_states.pop(session_id, None)
        return 500, {"status": "error", "message": f"failed to prepare {active_cli} config: {err}"}
    if worker_mail:
        prompt = _worker_prompt(prompt, active_cli)
    try:
        role = "checker" if chat.get("spawn_kind") == "checker" else "boss"
        if context is None:
            context = _launch_context(chat, active_cli)
            cwd = context["cwd"]
        stdin_bytes = _stdin_bytes(active_cli, prompt, saved, session_id=session_id, cwd=cwd, role=role)
        cli_is_new = is_new or (
            active_cli == "maki"
            and bool(chat.get("cli"))
            and chat.get("cli") != "maki"
            and _find_maki_transcript(session_id) is None
        )
        cmd = _turn_cmd(binary, cli=active_cli, perm_mode=active_perm_mode, context=context, role=role,
                        add_dirs=[str(_uploads_dir(session_id).resolve())] if attachments else [],
                        mcp=active_mcp, effort=active_effort, model=turn_model,
                        no_project=bool(chat.get("no_project")), cwd=cwd, session_id=session_id, is_new=cli_is_new)
        env = _policy_env(context, harness_env, role, chat.get("mail_sid", session_id))
        if binding is not None:
            _launch_context(chat, active_cli)
        proc = _popen_turn(cmd, cwd, extra_env=env)
    except Exception as e:
        for _, path in saved:
            path.unlink(missing_ok=True)
        if is_new:
            # Nothing else was ever written for this chat, so do not leave an
            # empty uploads directory behind. Older chats keep theirs.
            _drop_uploads(session_id)
            _drop_chat_cfg(session_id)
        with _turn_lock:
            state.busy = False
            state.input_closed = True
            state.error = f"failed to spawn {active_cli}: {e}"
            if is_new:
                _session_states.pop(session_id, None)
        if isinstance(e, _BindingChanged):
            err_body = {"status": "error", "message": str(e)}
            if chat.get("origin") == "mail" and chat.get("project_binding") is None:
                err_body["recovery"] = "restore the configured project root and restart the dashboard, or start a new chat"
            return 409, err_body
        return 500, {"status": "error", "message": f"failed to spawn {active_cli}: {e}"}

    try:
        with _registry_lock:
            reg = _load_registry()
            if is_new:
                reg[session_id] = chat
                reg[session_id]["in_flight_turn"] = True
                reg[session_id]["_flight_id"] = state.flight_id
                _save_registry(reg)
            elif session_id in reg:
                if _bus is None:
                    reg[session_id].pop("stopped_by_user", None)
                reg[session_id]["cli"] = active_cli
                reg[session_id]["cwd"] = cwd
                if binding is not None:
                    reg[session_id]["project_binding"] = binding
                reg[session_id]["project"] = _chat_project(context, chat.get("no_project"))
                reg[session_id]["in_flight_turn"] = True
                reg[session_id]["_flight_id"] = state.flight_id
                if "mcp" in body:
                    reg[session_id]["mcp"] = active_mcp
                if "effort" in body:
                    reg[session_id]["effort"] = active_effort
                if "model" in body:
                    reg[session_id]["model"] = active_model
                if perm_mode is not None:
                    reg[session_id]["permission_mode"] = active_perm_mode
                _save_registry(reg)
            else:
                raise OSError("chat disappeared during send")
        if _bus is None and svc_goals is not None:
            db_p = (
                svc_goals.default_db_path()
                if STATE_DIR == svc_common.santawork_home() / "chat" and os.environ.get(svc_goals.GOALS_DB_ENV)
                else STATE_DIR.parent / "goals.db"
            )
            svc_goals.note_session_activity(session_id, db_path=db_p)
    except OSError as exc:
        _stop_process(proc)
        with _turn_lock:
            _finish_idle_locked(state)
            if is_new:
                _session_states.pop(session_id, None)
        for _, path in saved:
            path.unlink(missing_ok=True)
        logger.warning("Cannot register chat turn: %s", exc)
        return 503, {"status": "error", "message": "chat registry unavailable"}

    with _turn_lock:
        state.checker = role == "checker"
        turn_queue = _install_turn_locked(state, proc, stdin_bytes)
        # under _turn_lock: ordered before this input's replay ack (non-blocking put, no I/O)
        token = (_bus or {}).get("token")
        _input_event_locked(state, session_id, new=is_new, token=token, tokens=[token])

    _start_turn_threads(session_id, proc, state, turn_queue)
    return 200, {"session_id": session_id, "busy": True, "cli": active_cli}


def handle_post_steer(body: dict[str, Any], *, _bus: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    """`_bus` (in-process agent mail watcher only): `token` correlates the steered input with its replay ack."""
    if not isinstance(body, dict):
        return 400, {"status": "error", "message": "invalid request body"}
    sid = body.get("session_id")
    if not sid or not isinstance(sid, str) or not _is_valid_session_id(sid):
        return 400, {"status": "error", "message": "malformed session_id"}

    try:
        attachments = _validate_attachments(body.get("attachments", []))
    except ValueError as err:
        return 400, {"status": "error", "message": str(err)}

    prompt = _attachment_prompt(body.get("prompt"), attachments)
    if not prompt:
        return 400, {"status": "error", "message": "prompt is empty"}

    resolved_sid = _old_to_new_session_id.get(sid, sid)
    with _turn_lock:
        state = _session_states.get(resolved_sid)
        if state:
            _cancel_retry_locked(state)
            if _bus is None:
                state.transient_retries = 0
    with _registry_lock:
        reg = _load_registry()
        resolved_sid = _old_to_new_session_id.get(sid, resolved_sid)
        if resolved_sid not in reg:
            return 404, {"status": "error", "message": f"session {sid} not found"}
        chat_cwd = str(reg[resolved_sid].get("cwd") or "")
        role = reg[resolved_sid].get("spawn_kind") or "boss"

    chat_entry = reg[resolved_sid]
    binding = (_bus or {}).get("project_binding", chat_entry.get("project_binding"))
    if (binding is None and _bus is None and chat_entry.get("origin") == "mail"
            and chat_entry.get("spawn_kind") in ("worker", "checker") and _restore_binding is not None):
        restored = _restore_binding(resolved_sid, chat_entry)
        if restored is not None:
            binding = restored
            chat_entry = dict(chat_entry, project_binding=binding)
    if binding != chat_entry.get("project_binding"):
        err_body = {"status": "error", "message": "project_binding_changed"}
        if chat_entry.get("origin") == "mail" and chat_entry.get("project_binding") is None:
            err_body["recovery"] = "restore the configured project root and restart the dashboard, or start a new chat"
        return 409, err_body
    if binding is not None or chat_entry.get("origin") == "mail":
        try:
            _launch_context(chat_entry, _chat_cli(chat_entry))
        except _BindingChanged as err:
            err_body = {"status": "error", "message": str(err)}
            if chat_entry.get("origin") == "mail" and chat_entry.get("project_binding") is None:
                err_body["recovery"] = "restore the configured project root and restart the dashboard, or start a new chat"
            return 409, err_body
    refused = {"status": "error", "steered": False, "message": "no running turn to steer"}

    def _running_locked(st: SessionState | None) -> bool:
        return bool(st and st.busy and st.process and not st.input_closed)

    saved: list[tuple[Attachment, Path]] = []
    if attachments:
        with _turn_lock:
            resolved_sid = _old_to_new_session_id.get(sid, resolved_sid)
            state = _session_states.get(resolved_sid)
            if not _running_locked(state) and not (state and _followup_window_locked(state)):
                return 409, refused
        try:
            saved = _save_attachments(resolved_sid, attachments)
        except OSError as err:
            return 500, {"status": "error", "message": f"cannot save attachments: {err}"}

    owner = _session_states.get(resolved_sid)
    active_cli = owner.cli if owner else _chat_cli(reg[resolved_sid])
    token = (_bus or {}).get("token")
    # Safety invariant: Agent Mail (_bus) must NEVER hard-interrupt a running turn.
    want_interrupt = bool(body.get("interrupt")) and _bus is None
    if want_interrupt:
        # Pre-build post-interrupt prompt bytes outside _turn_lock (pi expects "prompt" once idle after abort).
        req_id = f"int-{uuid.uuid4().hex[:12]}"
        interrupt_frame = _build_interrupt_bytes(active_cli, req_id)
        stdin_bytes = _stdin_bytes(active_cli, prompt, saved, "prompt", session_id=resolved_sid, cwd=chat_cwd, role=role)
    else:
        req_id = None
        interrupt_frame = None
        stdin_bytes = _stdin_bytes(active_cli, prompt, saved, "steer", session_id=resolved_sid, cwd=chat_cwd, role=role)

    queued_id = ""
    flush_proc = None
    interrupted = False
    with _turn_lock:
        resolved_sid = _old_to_new_session_id.get(sid, resolved_sid)
        state = _session_states.get(resolved_sid)
        if _running_locked(state) and not state.followups and not state.interrupting and not (token and state.mail_fenced):
            if want_interrupt:
                # Re-build only if the active process's CLI differs from the pre-lock read.
                if state.cli != active_cli:
                    interrupt_frame = _build_interrupt_bytes(state.cli, req_id)
                    stdin_bytes = _stdin_bytes(state.cli, prompt, saved, "prompt", session_id=resolved_sid, cwd=chat_cwd, role=role)
                state.interrupting = True
                state.interrupt_req_id = req_id
                state.interrupt_pending = _QueuedInput(uuid.uuid4().hex, prompt, saved, None, {})
                state.interrupt_bytes = stdin_bytes
                state.interrupt_acked = False
                state.interrupt_turn_done = False
                state.live_blocks.clear()
                state.queue.put(interrupt_frame)
                interrupted = True
            else:
                state.queue.put(stdin_bytes)
            state.inputs_sent += 1
            input_seq = state.inputs_sent
            input_pid = state.input_pid
            steered = True
            state.steer_log.append({"seq": input_seq, "pid": input_pid, "prompt": prompt, "interrupted": interrupted})
            _input_event_locked(state, resolved_sid, new=False, token=token, tokens=[token])
        elif state is not None and (_followup_window_locked(state) or _running_locked(state)):
            # Stdin is closed (result in, process exiting), an interrupt is unwinding, or a follow-up is starting:
            # queue for ordered delivery (flushed right after the interrupt prompt, or run in a follow-up turn).
            steered = False
            queued_id = _queue_followup_locked(state, prompt, saved, token, {}, project_binding=binding)
            if _running_locked(state) and not state.mail_fenced and not state.interrupting:
                flush_proc = state.process
        else:
            steered = False

    if flush_proc is not None:
        _flush_followups(resolved_sid, state, flush_proc)
    if queued_id:
        return 200, {"status": "ok", "steered": False, "queued": True, "queued_id": queued_id}
    if not steered:
        for _, path in saved:
            path.unlink(missing_ok=True)
        return 409, refused

    out: dict[str, Any] = {"status": "ok", "steered": True, "input_seq": input_seq, "input_pid": input_pid}
    if interrupted:
        out["interrupted"] = True
    return 200, out


def handle_post_stop(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if not isinstance(body, dict):
        return 400, {"status": "error", "message": "invalid request body"}
    sid = body.get("session_id")
    if not sid or not isinstance(sid, str) or not _is_valid_session_id(sid):
        return 400, {"status": "error", "message": "malformed session_id"}
    resolved_sid = _old_to_new_session_id.get(sid, sid)

    flight_id = ""
    with _turn_lock:
        state = _session_states.get(resolved_sid)
        if state:
            if state.retry_cancel is not None:
                flight_id = state.flight_id
            _cancel_retry_locked(state)
            state.stopped_by_user = True
            state.steer_log = []
        stopping_turn = bool(state and state.busy and (state.process or state.handoff))
        if stopping_turn:
            flight_id = state.flight_id
            proc = state.process
            cli = state.cli
            state.error = None
            if not state.input_closed:
                if state.cli == "pi":
                    state.queue.put(b'{"type":"abort"}\n')
                state.input_closed = True
                state.queue.put(_STDIN_CLOSE)
            # Queued and reserved follow-ups never run after Stop. During a hand-over (no process yet) the starting
            # follow-up sees stopped_by_user and kills whatever it spawned before it gets any input.
            dropped = _drop_followups_locked(state, resolved_sid, "dropped_on_stop")
            if state.interrupt_pending is not None:
                dropped.append(state.interrupt_pending)
                state.dropped_inputs += 1
            _clear_interrupt_locked(state)
    _clear_in_flight(resolved_sid, flight_id, stopped=True)
    if not stopping_turn:
        return 200, {"status": "ok", "stopped": False, "dropped_inputs": 0, "dropped_ids": []}
    _unlink_saved(dropped)
    stop_res = {"status": "ok", "stopped": True, "dropped_inputs": len(dropped),
                "dropped_ids": [item.id for item in dropped]}
    if proc is None:
        return 200, stop_res
    if cli == "pi":
        # Give the writer a chance to deliver abort and EOF before signalling.
        try:
            proc.wait(timeout=0.2)
            return 200, stop_res
        except subprocess.TimeoutExpired:
            pass

    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, OSError):
        pass

    try:
        proc.wait(timeout=0.2)
    except subprocess.TimeoutExpired:
        pass

    def _kill_after_delay(p: subprocess.Popen):
        time.sleep(2.0)
        if p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass

    threading.Thread(target=_kill_after_delay, args=(proc,), daemon=True).start()
    return 200, stop_res


def handle_post_rename(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if not isinstance(body, dict):
        return 400, {"status": "error", "message": "invalid request body"}
    sid = body.get("session_id")
    if not sid or not isinstance(sid, str) or not _is_valid_session_id(sid):
        return 400, {"status": "error", "message": "malformed session_id"}
    title = body.get("title")
    if not isinstance(title, str) or not title.strip():
        return 400, {"status": "error", "message": "title is empty"}
    with _registry_lock:
        reg = _load_registry()
        resolved_sid = _old_to_new_session_id.get(sid, sid)
        if resolved_sid not in reg:
            return 404, {"status": "error", "message": f"session {sid} not found"}
        reg[resolved_sid]["title"] = " ".join(title.split())
        _save_registry(reg)
    return 200, {"status": "ok"}


def handle_post_settings(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Save a chat's model, effort, MCP or permission mode without sending a turn."""
    if not isinstance(body, dict):
        return 400, {"status": "error", "message": "invalid request body"}
    sid = body.get("session_id")
    if not sid or not isinstance(sid, str) or not _is_valid_session_id(sid):
        return 400, {"status": "error", "message": "malformed session_id"}
    changes: dict[str, str | bool] = {}
    if "mcp" in body:
        if not isinstance(body["mcp"], bool):
            return 400, {"status": "error", "message": "mcp must be a JSON boolean"}
        changes["mcp"] = body["mcp"]
    if "effort" in body:
        if body["effort"] not in ALLOWED_EFFORTS:
            return 400, {"status": "error", "message": "unknown effort"}
        changes["effort"] = body["effort"]
    if "model" in body:
        model = body["model"]
        if not isinstance(model, str) or any(c.isspace() for c in model.strip()):
            return 400, {"status": "error", "message": "model must be a model id without spaces ('' = default)"}
        changes["model"] = model.strip()
    if "permission_mode" in body:
        if body["permission_mode"] not in ALLOWED_PERMISSION_MODES:
            return 400, {"status": "error", "message": f"unknown permission_mode {body['permission_mode']!r}"}
        changes["permission_mode"] = body["permission_mode"]
    if not changes:
        return 400, {"status": "error", "message": "nothing to save (model, effort, mcp and/or permission_mode)"}
    with _registry_lock:
        reg = _load_registry()
        resolved_sid = _old_to_new_session_id.get(sid, sid)
        if resolved_sid not in reg:
            return 404, {"status": "error", "message": f"session {sid} not found"}
        if reg[resolved_sid].get("spawn_kind") == "checker":
            changes["permission_mode"] = "plan"
        reg[resolved_sid].update(changes)
        _save_registry(reg)
    return 200, {"status": "ok", **changes}


def handle_post_delete(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if not isinstance(body, dict):
        return 400, {"status": "error", "message": "invalid request body"}
    sid = body.get("session_id")
    if not sid or not isinstance(sid, str) or not _is_valid_session_id(sid):
        return 400, {"status": "error", "message": "malformed session_id"}
    with _registry_lock:
        _load_registry()
        resolved_sid = _old_to_new_session_id.get(sid, sid)

    with _turn_lock:
        state = _session_states.get(resolved_sid)
        if state and state.busy:
            return 409, {"status": "error", "message": "cannot delete session while turn is running"}

    with _registry_lock:
        reg = _load_registry()
        if resolved_sid not in reg:
            return 404, {"status": "error", "message": f"session {sid} not found"}
        reg.pop(resolved_sid, None)
        _save_registry(reg)

    with _turn_lock:
        _session_states.pop(resolved_sid, None)
    _context_log(resolved_sid).unlink(missing_ok=True)

    # Attachments are saved under the id the turn was opened with, which a CLI
    # rekey can rename, so drop every directory this chat may have written.
    _drop_uploads(resolved_sid, sid,
                  *(old for old, new in _old_to_new_session_id.items() if new == resolved_sid))
    _drop_chat_cfg(resolved_sid, sid,
                   *(old for old, new in _old_to_new_session_id.items() if new == resolved_sid))

    return 200, {"status": "ok"}


def handle_post(sub: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
    if sub == "send":
        return handle_post_send(body)
    if sub == "steer":
        return handle_post_steer(body)
    if sub == "stop":
        return handle_post_stop(body)
    if sub == "rename":
        return handle_post_rename(body)
    if sub == "settings":
        return handle_post_settings(body)
    if sub == "delete":
        return handle_post_delete(body)
    return None
