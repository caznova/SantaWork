"""Shared plumbing for the service tabs (Memory / Skills / Code Index / Settings) of the SantaClaude dashboard.

Central Services (worker-memory, skill-resolver, code-index) run built-in in-process via
`dashboard.central.router.CentralServicesManager` at `/api/central/<service>`.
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
ROOT_DIR = SANTA_ROOT
DEFAULT_PORT = 19898
WORKER_MEMORY_URL = "/api/central/worker-memory"
SKILL_RESOLVER_URL = "/api/central/skill-resolver"
CODE_INDEX_URL = "/api/central/code-index"
CONFIG_LOCK = threading.RLock()
_central_lock = threading.Lock()
_central_manager = None
_central_managers: dict[str, object] = {}

def santawork_home() -> Path:
    return Path(os.environ.get("SANTAWORK_HOME") or (Path.home() / ".santawork"))

santaclaude_home = santawork_home

def config_path() -> Path:
    explicit = (os.environ.get("SANTAWORK_CONFIG") or "").strip()
    return Path(explicit) if explicit else (SANTA_ROOT / "config" / "santawork.json")

def read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{Path(path).name} must contain a JSON object")
    return data

def write_json(path: Path, data: dict, mode: int | None = None) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=target.name + ".", dir=target.parent)
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp, target)
    finally:
        Path(tmp).unlink(missing_ok=True)

def listen_address() -> tuple[str, int]:
    try:
        desktop = read_json(santawork_home() / "desktop.json")
    except (ValueError, OSError):
        desktop = {}
    raw_port = (os.environ.get("SANTAWORK_PORT")
                or os.environ.get("SANTA_DASHBOARD_PORT")
                or desktop.get("port", DEFAULT_PORT))
    try:
        port = int(str(raw_port))
        if not 0 <= port <= 65535:
            raise ValueError
    except ValueError:
        port = DEFAULT_PORT
    host = (os.environ.get("SANTAWORK_HOST")
            or os.environ.get("SANTA_DASHBOARD_HOST")
            or desktop.get("host"))
    return (host if isinstance(host, str) and host else "127.0.0.1"), port

def local_url(host: str, port: int) -> str:
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    return f"http://{f'[{host}]' if ':' in host else host}:{port}"

def services_host(home: Path | None = None) -> str:
    override = (os.environ.get("SANTA_SERVICES_HOST") or "").strip()
    if override:
        return override
    mesh_file = (Path(home) if home is not None else santawork_home()) / "mesh.json"
    try:
        state = json.loads(mesh_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if isinstance(state, dict) and state.get("role") in ("master", "peer"):
        master_url = state.get("master_url") or (state.get("advertise_url") if state.get("role") == "master" else "")
        if isinstance(master_url, str) and master_url:
            parsed = urllib.parse.urlsplit(master_url)
            if parsed.hostname:
                return parsed.hostname
    return "127.0.0.1"

def worker_memory_url(home: Path | None = None) -> str:
    return f"{local_url(*listen_address())}{WORKER_MEMORY_URL}"

def skill_resolver_url(home: Path | None = None) -> str:
    return f"{local_url(*listen_address())}{SKILL_RESOLVER_URL}"

def code_index_url(home: Path | None = None) -> str:
    return f"{local_url(*listen_address())}{CODE_INDEX_URL}"

def get_central_manager(start_daemons: bool = False):
    if _central_manager is not None:
        return _central_manager
    home = santawork_home().resolve()
    key = str(home)
    with _central_lock:
        mgr = _central_managers.get(key)
        if mgr is None:
            if str(SANTA_ROOT) not in sys.path:
                sys.path.insert(0, str(SANTA_ROOT))
            from dashboard.central.router import CentralServicesManager

            mgr = CentralServicesManager(home)
            # Apply current mesh role on creation so Peer nodes forward immediately.
            try:
                mesh_state = read_json(home / "mesh.json")
            except (ValueError, OSError):
                mesh_state = {}
            role = mesh_state.get("role")
            if role == "peer" and mesh_state.get("master_url"):
                mgr.configure_mesh_routing(False, str(mesh_state["master_url"]), str(mesh_state.get("mesh_secret") or ""))
            elif role == "master":
                mgr.configure_mesh_routing(True, None, str(mesh_state.get("mesh_secret") or ""))
            _central_managers[key] = mgr
        if start_daemons and hasattr(mgr, "start_background_daemons"):
            mgr.start_background_daemons()
        return mgr

def central_role_info() -> dict:
    """Describe whether this machine is the central Storage Host ('host'/'local') or a Mesh Client ('client')."""
    try:
        import svc_mesh
        st = svc_mesh.get_manager().status()
    except Exception:
        st = {}
    role = str(st.get("role") or "standalone")
    self_name = str(st.get("node_name") or st.get("node_id") or "This Mac")
    if role == "master":
        peers = st.get("peers") or []
        return {
            "role": "master",
            "storage_role": "host",
            "role_label": "Storage Host · Central store",
            "host_name": self_name,
            "host_node_id": st.get("node_id"),
            "host_url": st.get("advertise_url"),
            "peer_count": len(peers),
        }
    if role == "peer":
        master_id = str(st.get("master_node_id") or "")
        master_name = st.get("master_node_name")
        if not master_name:
            for n in (st.get("nodes") or []):
                if isinstance(n, dict) and n.get("node_id") == master_id:
                    master_name = n.get("node_name")
                    break
        host_name = str(master_name or master_id or "Master")
        return {
            "role": "peer",
            "storage_role": "client",
            "role_label": f"Client · Uses {host_name}",
            "host_name": host_name,
            "host_node_id": master_id or None,
            "host_url": st.get("master_url"),
            "peer_count": len(st.get("peers") or []),
        }
    return {
        "role": "standalone",
        "storage_role": "local",
        "role_label": "Local Storage · Stored on this machine",
        "host_name": self_name,
        "host_node_id": st.get("node_id"),
        "host_url": st.get("advertise_url"),
        "peer_count": 0,
    }

def notify_active_cwd(cwd: str | None) -> None:
    if not cwd or not isinstance(cwd, str):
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

def svc_json(url: str, body: dict | None = None, token: str = "", timeout: float = 10.0,
             method: str | None = None):
    """JSON request to a service. Routes relative `/api/central/...` calls directly in-process."""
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
    req = urllib.request.Request(url, data, headers, method=method)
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
