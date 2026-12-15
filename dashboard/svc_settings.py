"""Service tab: settings — Mod Connect URLs, response language, remote access & auto-tunnel
(Tailscale Funnel / Cloudflare Tunnel), Jev decision model, Code Index watcher,
Memory Reorganize schedule, desktop app server config.

GET  /api/svc/settings/overview
POST /api/svc/settings/{preferences,jev,jev_test,tunnel_*,remote_auth,codeindex_watcher,
                        memory_reorganize,desktop}
"""
from __future__ import annotations

import json
import os
import socket
from pathlib import Path

import jev_config
import remote_access
import svc_common
import tunnel_manager
from svc_common import CODE_INDEX_URL, WORKER_MEMORY_URL, ServiceError, config_path, listen_address, svc_json

DESKTOP_CONFIG = Path.home() / ".santawork" / "desktop.json"
DESKTOP_KEYS = ("server_url", "port", "host", "open_at_login")
SUPPORTED_LANGUAGES = ["English", "Thai", "Japanese", "Chinese (Simplified)", "Chinese (Traditional)",
                       "Korean", "Vietnamese", "Spanish", "French", "German", "Portuguese",
                       "Indonesian", "Auto"]

def _desktop() -> dict:
    try:
        data = json.loads(DESKTOP_CONFIG.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def _safe(fn):
    try:
        return fn()
    except ServiceError as e:
        return {"error": e.message}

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
                 "tunnel": _safe(lambda: tunnel_manager.get_manager().status(port)),
                 "remote_auth": {**remote_access.status({}, host, port, auth_cfg),
                                 "access_token": auth_cfg.get("access_token", "")},
                 "codeindex_watcher": _safe(lambda: svc_json(CODE_INDEX_URL + "/api/v1/watchers")),
                 "memory_reorganize": _safe(lambda: svc_json(WORKER_MEMORY_URL + "/v1/santa/reorganize/status")),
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
        data = svc_common.read_json(config_path())
        data["response_language"] = language
        svc_common.write_json(config_path(), data)
        return 200, {"status": "ok", "response_language": language}
    if sub == "jev":
        return 200, {"status": "ok", "jev": jev_config.save_jev_config(config_path(), body)}
    if sub == "jev_test":
        return 200, {"status": "ok", "result": jev_config.test_jev(config_path())}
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
