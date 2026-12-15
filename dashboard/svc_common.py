"""Shared plumbing for the service tabs (Memory / Skills / Code Index) of the SantaClaude dashboard.

Each tab has a module `svc_<name>.py` exposing:

    handle_get(sub: str, query: dict[str, list[str]]) -> tuple[int, dict] | None
    handle_post(sub: str, body: dict) -> tuple[int, dict] | None

`sub` is the path after `/api/svc/<name>/` (e.g. "overview"). Return None for an unknown sub-path (→ 404).
"""
from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

if __name__ in ("svc_common", "dashboard.svc_common"):
    sys.modules.setdefault("svc_common" if __package__ else "dashboard.svc_common", sys.modules[__name__])

SANTA_ROOT = Path(__file__).resolve().parents[1]
WORKER_MEMORY_URL = "/api/central/worker-memory"
SKILL_RESOLVER_URL = "/api/central/skill-resolver"
CODE_INDEX_URL = "/api/central/code-index"
CONFIG_LOCK = threading.Lock()
_central_lock = threading.Lock()
_central_manager = None


def santawork_home() -> Path:
    return Path(os.environ.get("SANTAWORK_HOME") or (Path.home() / ".santawork"))


def config_path() -> Path:
    return SANTA_ROOT / "config" / "santawork.json"


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return data


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(json.dumps(data, indent=2) + "\n")
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def listen_address() -> tuple[str, int]:
    try:
        desktop = read_json(santawork_home() / "desktop.json")
    except (ValueError, OSError):
        desktop = {}
    port = os.environ.get("SANTAWORK_PORT") or os.environ.get("SANTA_DASHBOARD_PORT")
    if not port:
        port = desktop.get("port", 19898)
    try:
        port = int(str(port))
        if not 0 <= port <= 65535:
            raise ValueError
    except ValueError:
        port = 19898
    host = os.environ.get("SANTAWORK_HOST") or desktop.get("host")
    return host if isinstance(host, str) and host else "127.0.0.1", port


def local_url(host: str, port: int) -> str:
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    return f"http://{f'[{host}]' if ':' in host else host}:{port}"


def get_central_manager():
    global _central_manager
    with _central_lock:
        if _central_manager is None:
            if str(SANTA_ROOT) not in sys.path:
                sys.path.insert(0, str(SANTA_ROOT))
            from dashboard.central.router import CentralServicesManager

            manager = CentralServicesManager(santawork_home())
            if hasattr(manager, "start_background_daemons"):
                manager.start_background_daemons()
            _central_manager = manager
        return _central_manager


def notify_active_cwd(cwd: str | None) -> None:
    if cwd is not None and not isinstance(cwd, str):
        return
    try:
        mgr = get_central_manager()
        if hasattr(mgr, "notify_active_cwd"):
            mgr.notify_active_cwd(cwd)
    except Exception:
        logging.getLogger(__name__).debug("Could not notify central services of active cwd", exc_info=True)


class ServiceError(Exception):
    """Upstream service failed; `status` is the HTTP code to hand back to the browser."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def read_token(rel: str) -> str:
    """Token file under $HOME (e.g. ".santawork/worker-memory.token"); "" when absent."""
    try:
        return (Path.home() / rel).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def svc_json(url: str, body: dict | None = None, token: str = "", timeout: float = 6.0,
             method: str | None = None):
    """JSON request to a service. Raises ServiceError with the upstream status (502 when unreachable)."""
    method = method or ("POST" if body is not None else "GET")
    parsed = urllib.parse.urlsplit(url)
    for prefix in (WORKER_MEMORY_URL, SKILL_RESOLVER_URL, CODE_INDEX_URL):
        if not parsed.netloc and not parsed.scheme and (parsed.path == prefix or parsed.path.startswith(prefix + "/")):
            status, result = get_central_manager().handle_http(
                prefix.rsplit("/", 1)[1], method, parsed.path[len(prefix):] or "/",
                dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)), body)
            if not 200 <= status < 300:
                raise ServiceError(status, str(result.get("detail") or result.get("error") or result))
            return result
    headers = {"Content-Type": "application/json", "User-Agent": "SantaDashboard/1.0"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, headers, method=method or ("POST" if body is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("detail") or detail
        except (ValueError, AttributeError):
            pass
        raise ServiceError(e.code, f"{url.split('?')[0]} → HTTP {e.code}: {detail}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ServiceError(502, f"{url.split('?')[0]} unreachable: {e}") from e
