"""Service tab: settings — Mod Connect URLs, response language, remote access & auto-tunnel
(Tailscale Funnel / Cloudflare Tunnel), Jev decision model, supported harness mods, Code Index watcher,
Memory Reorganize schedule, Network Config Sync, Pi/Maki CLI model sync, desktop app server config.

GET  /api/svc/settings/overview
POST /api/svc/settings/{preferences,jev,jev_test,tunnel_*,remote_auth,codeindex_watcher,
                        memory_reorganize,desktop,mod_add,mod_remove,mesh_sync,mesh_sync_now,cli_models_sync}
"""
from __future__ import annotations

import importlib
import json
import os
import socket
from pathlib import Path

import jev_config
import remote_access
import svc_common
import svc_mods
import tunnel_manager
from svc_common import CODE_INDEX_URL, WORKER_MEMORY_URL, ServiceError, config_path, listen_address, svc_json

DESKTOP_CONFIG = Path.home() / ".santawork" / "desktop.json"
DESKTOP_KEYS = ("server_url", "port", "host", "open_at_login")
SUPPORTED_LANGUAGES = ["English", "Thai", "Japanese", "Chinese (Simplified)", "Chinese (Traditional)",
                       "Korean", "Vietnamese", "Spanish", "French", "German", "Portuguese",
                       "Indonesian", "Auto"]
DEFAULT_MESH_SYNC = {"enabled": True, "custom_providers": True, "ignore_list": True, "cards": True}

def _desktop() -> dict:
    try:
        data = json.loads(DESKTOP_CONFIG.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def _sibling(name: str):
    """Lazy import of mesh_config_sync / cli_model_sync (None when absent)."""
    try:
        return importlib.import_module(f"{__package__}.{name}" if __package__ else name)
    except ImportError:
        return None

def _mesh_sync_from_cfg(cfg_path) -> dict:
    cfg = svc_common.read_json(cfg_path)
    stored = cfg.get("mesh_sync") if isinstance(cfg, dict) and isinstance(cfg.get("mesh_sync"), dict) else {}
    return {**DEFAULT_MESH_SYNC, **{k: bool(stored[k]) for k in DEFAULT_MESH_SYNC if k in stored}}

def _get_mesh_sync_overview(cfg_path) -> dict:
    mod = _sibling("mesh_config_sync")
    if mod is not None and hasattr(mod, "get_sync_overview"):
        return mod.get_sync_overview(cfg_path)
    return {**_mesh_sync_from_cfg(cfg_path), "role": "standalone", "peer_count": 0}

def _save_mesh_sync(cfg_path, body: dict) -> dict:
    mod = _sibling("mesh_config_sync")
    if mod is not None and hasattr(mod, "save_sync_settings"):
        return mod.save_sync_settings(cfg_path, body)
    with svc_common.CONFIG_LOCK:
        data = svc_common.read_json(cfg_path)
        merged = {**_mesh_sync_from_cfg(cfg_path), **{k: bool(body[k]) for k in DEFAULT_MESH_SYNC if k in body}}
        data["mesh_sync"] = merged
        svc_common.write_json(cfg_path, data)
    return merged

def _require(name: str, attr: str):
    mod = _sibling(name)
    if mod is None or not hasattr(mod, attr):
        raise ServiceError(503, f"{name} is not available on this install")
    return getattr(mod, attr)

def _safe(fn):
    try:
        return fn()
    except (ServiceError, ValueError, OSError) as e:
        return {"error": getattr(e, "message", str(e))}

def _lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(1)
            s.connect(("8.8.8.8", 53))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"

def handle_get(sub: str, query: dict) -> tuple[int, dict] | None:
    if sub != "overview":
        return None
    host, port = listen_address()
    auth_cfg = remote_access.load_auth()
    cfg = _safe(lambda: svc_common.read_json(config_path()))
    local_url = f"http://127.0.0.1:{port}"
    return 200, {"status": "ok",
                 "mod_connect": {"local_url": local_url,
                                 "lan_url": f"http://{_lan_ip()}:{port}",
                                 "remote_url": auth_cfg.get("public_url", ""),
                                 "install_cmd": f"./scripts/install-plugin.sh --url {local_url}"},
                 "preferences": {"response_language": cfg.get("response_language") or "English",
                                 "supported_languages": SUPPORTED_LANGUAGES},
                 "jev": _safe(lambda: jev_config.get_jev_public(config_path())),
                 "mods": _safe(svc_mods.list_mods),
                 "tunnel": _safe(lambda: tunnel_manager.get_manager().status(port)),
                 "remote_auth": {**remote_access.status({}, host, port, auth_cfg),
                                 "access_token": auth_cfg.get("access_token", "")},
                 "codeindex_watcher": _safe(lambda: svc_json(CODE_INDEX_URL + "/api/v1/watchers")),
                 "memory_reorganize": _safe(lambda: svc_json(WORKER_MEMORY_URL + "/v1/santa/reorganize/status")),
                 "mesh_sync": _safe(lambda: _get_mesh_sync_overview(config_path())),
                 "desktop": {"path": str(DESKTOP_CONFIG), "config": _desktop()}}

def handle_post(sub: str, body: dict) -> tuple[int, dict] | None:
    body = body or {}
    try:
        return _post(sub, body)
    except ValueError as e:
        raise ServiceError(400, str(e))

def _post(sub: str, body: dict) -> tuple[int, dict] | None:
    if sub == "preferences":
        language = str(body.get("response_language") or "").strip()
        if not language or len(language) > 64:
            raise ValueError("response_language required (max 64 chars)")
        with svc_common.CONFIG_LOCK:
            data = svc_common.read_json(config_path())
            data["response_language"] = language
            svc_common.write_json(config_path(), data)
        return 200, {"status": "ok", "response_language": language}
    if sub == "jev":
        return 200, {"status": "ok", "jev": jev_config.save_jev_config(config_path(), body)}
    if sub == "jev_test":
        return 200, {"status": "ok", "result": jev_config.test_jev(config_path())}
    if sub == "mod_add":
        return 200, svc_mods.install_mod(str(body.get("harness") or ""))
    if sub == "mod_remove":
        return 200, svc_mods.remove_mod(str(body.get("harness") or ""))
    if sub == "tunnel_configure":
        return 200, {"status": "ok", "config": tunnel_manager.get_manager().configure(body)}
    if sub == "tunnel_start":
        _, port = listen_address()
        return 200, {"status": "ok", "result": tunnel_manager.get_manager().start(port, body)}
    if sub == "tunnel_stop":
        return 200, {"status": "ok", "result": tunnel_manager.get_manager().stop()}
    if sub == "tunnel_tailscale_login":
        return 200, {"status": "ok", "result": tunnel_manager.get_manager().tailscale_login()}
    if sub == "tunnel_cloudflare_login":
        return 200, {"status": "ok", "result": tunnel_manager.get_manager().cloudflare_login()}
    if sub == "tunnel_install_cloudflared":
        return 200, {"status": "ok", "result": tunnel_manager.get_manager().install_cloudflared()}
    if sub == "remote_auth":
        return 200, remote_access.configure(body)
    if sub == "codeindex_watcher":
        return 200, svc_json(CODE_INDEX_URL + "/api/v1/watchers/settings", body)
    if sub == "memory_reorganize":
        return 200, svc_json(WORKER_MEMORY_URL + "/v1/santa/reorganize/settings", body)
    if sub == "mesh_sync":
        return 200, {"status": "ok", "mesh_sync": _save_mesh_sync(config_path(), body)}
    if sub == "mesh_sync_now":
        return 200, {"status": "ok", "result": _require("mesh_config_sync", "sync_with_mesh_now")(config_path())}
    if sub == "cli_models_sync":
        targets = body.get("targets") or ("pi", "maki")
        return 200, _require("cli_model_sync", "sync_cli_models")(config_path(), targets=targets)
    if sub == "desktop":
        cfg = _desktop()
        cfg.update({k: body[k] for k in DESKTOP_KEYS if k in body})
        url = str(cfg.get("server_url") or "")
        if url and not url.startswith(("http://", "https://")):
            raise ServiceError(400, "server_url must be http(s)://")
        DESKTOP_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        tmp = DESKTOP_CONFIG.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2))
        os.replace(tmp, DESKTOP_CONFIG)
        return 200, {"status": "ok", "config": cfg}
    return None
