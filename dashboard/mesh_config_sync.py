"""Built-in multi-master Mesh Network Config Sync (stdlib-only).

Converges Custom Providers, Model Ignore List and Model Cards/Pools (`mode_routes`) across every
Mesh node whichever machine edits them. Hybrid logical clock (`<home>/mesh-config-sync.json`, 0600)
orders per-section revisions; identical fingerprints never rewrite disk. API keys travel with
`custom_providers` data but are stored ONLY in `<home>/provider-secrets.json` (0600), never in
`santawork.json`. `mesh_sync` settings themselves are per-machine and never synced.
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

if __package__:
    from . import provider_gateway, svc_common
else:
    import provider_gateway
    import svc_common

DEFAULT_MESH_SYNC = {"enabled": True, "custom_providers": True, "ignore_list": True, "cards": True}
SYNC_SECTIONS = ("custom_providers", "ignore_list", "cards")

_on_applied: list[Callable[[list[str]], None]] = []
_listeners_lock = threading.Lock()
_last_sync: dict[str, Any] = {"at": None, "error": None}
_bg_lock = threading.Lock()
_bg_pending: dict[tuple, set] = {}
_bg_busy: set = set()


def _state_path(home: Path | None) -> Path:
    return (Path(home) if home is not None else svc_common.santawork_home()) / "mesh-config-sync.json"


def _secrets_path(home: Path | None) -> Path:
    return (Path(home) if home is not None else svc_common.santawork_home()) / "provider-secrets.json"


def _read_state(home: Path | None) -> dict:
    try:
        data = json.loads(_state_path(home).read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(home: Path | None, state: dict) -> None:
    svc_common.write_json(_state_path(home), state, mode=0o600)


def _cfg(config_path) -> Path:
    return Path(config_path) if config_path else svc_common.config_path()


def get_sync_settings(config_path=None) -> dict:
    cfg = svc_common.read_json(_cfg(config_path))
    raw = cfg.get("mesh_sync") if isinstance(cfg.get("mesh_sync"), dict) else {}
    return {k: (raw[k] if isinstance(raw.get(k), bool) else True) for k in DEFAULT_MESH_SYNC}


def save_sync_settings(config_path=None, body: dict | None = None, manager=None) -> dict:
    body = body if isinstance(body, dict) else {}
    cpath = _cfg(config_path)
    with svc_common.CONFIG_LOCK:
        cfg = svc_common.read_json(cpath)
        cur = dict(cfg["mesh_sync"]) if isinstance(cfg.get("mesh_sync"), dict) else {}
        for k in DEFAULT_MESH_SYNC:
            if k in body:
                if not isinstance(body[k], bool):
                    raise ValueError(f"mesh_sync.{k} must be a boolean")
                cur[k] = body[k]
        for k, v in DEFAULT_MESH_SYNC.items():
            cur.setdefault(k, v)
        cfg["mesh_sync"] = cur
        svc_common.write_json(cpath, cfg)
        enabled = cur["enabled"]
    if enabled:
        trigger_sync_async(config_path=cpath, manager=manager)
    return get_sync_overview(config_path=cpath, manager=manager)


def get_sync_overview(config_path=None, manager=None) -> dict:
    out = dict(get_sync_settings(config_path))
    role, node_id, peer_count = "standalone", "", 0
    try:
        m = manager or _get_manager()
        st = m.status()
        nodes = [n for n in (st.get("nodes") or []) if isinstance(n, dict) and not n.get("is_self")]
        peers_len = len(nodes) if nodes else len(st.get("peers") or [])
        role, node_id, peer_count = str(st.get("role") or "standalone"), str(st.get("node_id") or ""), peers_len
    except Exception:  # noqa: BLE001
        pass
    out.update(role=role, node_id=node_id, peer_count=peer_count,
               last_sync_at=_last_sync["at"], last_sync_error=_last_sync["error"])
    return out


def register_on_applied(callback: Callable[[list[str]], None]) -> None:
    with _listeners_lock:
        _on_applied.append(callback)


def _get_manager(home: Path | None = None):
    if __package__:
        from . import svc_mesh
        from .mesh_manager import MeshManager
    else:
        import svc_mesh
        from mesh_manager import MeshManager
    target = Path(home) if home is not None else svc_common.santawork_home()
    m = svc_mesh.get_manager()
    m_home = getattr(m, "home", None)
    if m_home is None or Path(m_home).resolve() != target.resolve():
        return MeshManager(home=target)
    return m


def _node_id(manager=None, node_id: str | None = None, home: Path | None = None) -> str:
    if node_id:
        return str(node_id)
    try:
        return str((manager or _get_manager(home)).status().get("node_id") or "")
    except Exception:  # noqa: BLE001
        return ""


def _fp(sec: str, val: Any) -> str:
    view = val
    if sec == "custom_providers":
        view = [{"id": p.get("id"), "name": p.get("name"), "enabled": p.get("enabled"),
                 "api_format": p.get("api_format"), "base_url": p.get("base_url"),
                 "api_key": p.get("api_key")} for p in val]
    return hashlib.sha256(json.dumps(view, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:24]


def _section_data(cfg: dict, sec: str, home: Path | None) -> Any:
    if sec == "cards":
        routes = cfg.get("mode_routes")
        return routes if isinstance(routes, dict) else {}
    providers = provider_gateway._custom_providers(cfg)
    if sec == "ignore_list":
        return {p["id"]: list(p.get("ignored_models") or []) for p in providers}
    try:
        prov_secrets = json.loads(_secrets_path(home).read_text("utf-8"))
        prov_secrets = prov_secrets if isinstance(prov_secrets, dict) else {}
    except (OSError, ValueError):
        prov_secrets = {}
    out = []
    for p in providers:
        key = ((prov_secrets.get("providers") or {}).get(p["id"]) or {}).get("api_key") or ""
        out.append({"id": p["id"], "name": p.get("name", p["id"]), "enabled": p.get("enabled", True),
                    "api_format": p.get("api_format", "openai-completions"), "base_url": p.get("base_url", ""),
                    "api_key": key, "seed_models": list(p.get("models") or [])})
    return out


def _refresh(state: dict, cfg: dict, settings: dict, home: Path | None, config_path: Path,
             node_id: str, bump_sections=None) -> bool:
    changed = False
    for sec in SYNC_SECTIONS:
        if not (settings["enabled"] and settings[sec]):
            continue
        fp = _fp(sec, _section_data(cfg, sec, home))
        stored = state.get(sec)
        if not isinstance(stored, dict):
            try:
                ts = int(config_path.stat().st_mtime * 1000)
            except OSError:
                ts = int(time.time() * 1000)
            state[sec] = {"ts": ts, "origin": node_id, "fp": fp}
            changed = True
        elif fp != stored.get("fp") or (bump_sections and sec in tuple(bump_sections)):
            stored["ts"] = max(int(time.time() * 1000), int(stored.get("ts") or 0) + 1)
            stored["origin"] = node_id
            stored["fp"] = fp
            changed = True
    return changed


def _is_newer(a: dict, b: dict) -> bool:
    if str(a.get("fp") or "") == str(b.get("fp") or ""):
        return False
    return (int(a.get("ts") or 0), str(a.get("origin") or ""), str(a.get("fp") or "")) > \
           (int(b.get("ts") or 0), str(b.get("origin") or ""), str(b.get("fp") or ""))


def local_digests(config_path=None, home=None, node_id=None) -> dict:
    cpath, hpath = _cfg(config_path), (Path(home) if home is not None else svc_common.santawork_home())
    settings = get_sync_settings(cpath)
    if not settings["enabled"]:
        return {}
    nid = _node_id(node_id=node_id, home=hpath)
    with svc_common.CONFIG_LOCK:
        cfg = svc_common.read_json(cpath)
        state = _read_state(hpath)
        if _refresh(state, cfg, settings, hpath, cpath, nid):
            _write_state(hpath, state)
    return {sec: dict(state[sec]) for sec in SYNC_SECTIONS
            if settings[sec] and isinstance(state.get(sec), dict)}


def _local_payload(config_path: Path, home: Path | None, manager, node_id: str,
                   settings: dict, bump_sections=None) -> dict:
    with svc_common.CONFIG_LOCK:
        cfg = svc_common.read_json(config_path)
        state = _read_state(home)
        if _refresh(state, cfg, settings, home, config_path, node_id, bump_sections):
            _write_state(home, state)
        sections = {}
        for sec in SYNC_SECTIONS:
            if settings["enabled"] and settings[sec] and isinstance(state.get(sec), dict):
                sections[sec] = {**state[sec], "data": _section_data(cfg, sec, home)}
    return {"from_node": node_id, "sections": sections}


def _apply_incoming_sections(sections: dict, config_path: Path, home: Path | None,
                             settings: dict, node_id: str) -> dict:
    applied: list[str] = []
    newer: dict = {}
    reload_ids: list[str] = []
    need_reload = False
    with svc_common.CONFIG_LOCK:
        cfg = svc_common.read_json(config_path)
        state = _read_state(home)
        _refresh(state, cfg, settings, home, config_path, node_id)
        old_providers = {p["id"]: p for p in provider_gateway._custom_providers(cfg)}
        try:
            old_secrets = json.loads(_secrets_path(home).read_text("utf-8"))
            old_secrets = old_secrets if isinstance(old_secrets, dict) else {}
        except (OSError, ValueError):
            old_secrets = {}
        new_secrets = {**old_secrets, "providers": dict(old_secrets.get("providers") or {})}
        cfg_dirty = secrets_dirty = state_dirty = False
        cards_applied = False
        pool_cards_sec = "cards" in sections and settings["enabled"] and settings["cards"]
        considered = [sec for sec in SYNC_SECTIONS if settings["enabled"] and settings[sec]]
        decided: dict[str, dict] = {}
        for sec in considered:
            inc = sections.get(sec)
            if not isinstance(inc, dict) or "data" not in inc:
                continue
            local = state.get(sec) if isinstance(state.get(sec), dict) else {"ts": 0, "origin": "", "fp": ""}
            if _is_newer(inc, local):
                decided[sec] = inc
            else:
                if str(inc.get("fp") or "") == str(local.get("fp") or ""):
                    if (int(inc.get("ts") or 0), str(inc.get("origin") or "")) > (int(local.get("ts") or 0), str(local.get("origin") or "")):
                        state[sec] = {"ts": int(inc.get("ts") or 0), "origin": str(inc.get("origin") or ""), "fp": str(local.get("fp") or "")}
                        state_dirty = True
                if (int(local.get("ts") or 0), str(local.get("origin") or "")) > (int(inc.get("ts") or 0), str(inc.get("origin") or "")):
                    newer[sec] = {**state[sec], "data": _section_data(cfg, sec, home)}
        for sec in considered:
            if sec not in sections and isinstance(state.get(sec), dict):
                newer.setdefault(sec, {**state[sec], "data": _section_data(cfg, sec, home)})
        if "cards" in decided:
            data = decided["cards"]["data"]
            if isinstance(data, dict):
                cfg["mode_routes"] = copy.deepcopy(data)
                cfg_dirty = cards_applied = state_dirty = True
                state["cards"] = {"ts": int(decided["cards"].get("ts") or 0),
                                  "origin": str(decided["cards"].get("origin") or ""),
                                  "fp": str(decided["cards"].get("fp") or "")}
                applied.append("cards")
        if "custom_providers" in decided:
            data = decided["custom_providers"]["data"]
            try:
                incoming = provider_gateway._custom_providers({"custom_providers": data})
            except ValueError:
                incoming = []
            if isinstance(data, list) and (data == [] or incoming):
                rebuilt = []
                for p in incoming:
                    pid = p["id"]
                    old = old_providers.get(pid)
                    models = list(old.get("models") or []) if old and old.get("models") else list(p.get("seed_models") or [])
                    ignored = list(old.get("ignored_models") or []) if old else []
                    rebuilt.append({"id": pid, "name": p.get("name", pid), "enabled": p.get("enabled", True),
                                    "api_format": p.get("api_format", "openai-completions"),
                                    "base_url": p.get("base_url", ""), "models": models, "ignored_models": ignored})
                    key = str(p.get("api_key") or "")
                    rec = dict(new_secrets["providers"].get(pid) or {})
                    if key:
                        if rec.get("api_key") != key:
                            rec["api_key"] = key
                            secrets_dirty = True
                    elif rec.pop("api_key", None) is not None:
                        secrets_dirty = True
                    new_secrets["providers"][pid] = rec
                    old_key = str((old_secrets.get("providers") or {}).get(pid, {}).get("api_key") or "")
                    if old is None or not models or str(old.get("base_url") or "") != str(p.get("base_url") or "") or (key and key != old_key):
                        need_reload = True
                        reload_ids.append(pid)
                new_ids = {p["id"] for p in rebuilt}
                removed_models: list[tuple[str, set]] = []
                for pid in list(new_secrets["providers"]):
                    if pid not in new_ids:
                        new_secrets["providers"].pop(pid, None)
                        secrets_dirty = True
                        removed_models.append((pid, set(old_providers.get(pid, {}).get("models") or [])))
                if not new_secrets.get("gateway_token"):
                    import secrets as _secrets_mod
                    new_secrets["gateway_token"] = _secrets_mod.token_urlsafe(32)
                    secrets_dirty = True
                cfg["custom_providers"] = rebuilt
                cfg_dirty = state_dirty = True
                for pid, model_ids in removed_models:
                    if not cards_applied and not pool_cards_sec and model_ids:
                        provider_gateway._remove_provider_models_from_pools(cfg, pid, model_ids)
                state["custom_providers"] = {"ts": int(decided["custom_providers"].get("ts") or 0),
                                             "origin": str(decided["custom_providers"].get("origin") or ""),
                                             "fp": str(decided["custom_providers"].get("fp") or "")}
                applied.append("custom_providers")
        if "ignore_list" in decided:
            data = decided["ignore_list"]["data"]
            if isinstance(data, dict):
                for p in provider_gateway._custom_providers(cfg):
                    if p["id"] in data:
                        p["ignored_models"] = provider_gateway._model_ids(data[p["id"]], "ignored_models")
                        if not cards_applied and not pool_cards_sec:
                            provider_gateway._remove_provider_models_from_pools(cfg, p["id"], set(p["ignored_models"]))
                cfg_dirty = state_dirty = True
                state["ignore_list"] = {"ts": int(decided["ignore_list"].get("ts") or 0),
                                        "origin": str(decided["ignore_list"].get("origin") or ""),
                                        "fp": str(decided["ignore_list"].get("fp") or "")}
                applied.append("ignore_list")
        if secrets_dirty:
            svc_common.write_json(_secrets_path(home), new_secrets, mode=0o600)
        if cfg_dirty:
            svc_common.write_json(config_path, cfg)
        if state_dirty:
            _write_state(home, state)
    if applied:
        with _listeners_lock:
            listeners = list(_on_applied)
        for cb in listeners:
            try:
                cb(list(applied))
            except Exception:  # noqa: BLE001
                pass
        if need_reload:
            for rid in (reload_ids or [None]):
                try:
                    provider_gateway.trigger_auto_reload_async(config_path, provider_id=rid)
                except Exception:  # noqa: BLE001
                    pass
    return {"applied": applied, "newer": newer}


def apply_incoming_sync(payload: dict, *, config_path=None, home=None, manager=None) -> dict:
    payload = payload if isinstance(payload, dict) else {}
    sections = payload.get("sections") if isinstance(payload.get("sections"), dict) else {}
    cpath = _cfg(config_path)
    hpath = Path(home) if home is not None else svc_common.santawork_home()
    settings = get_sync_settings(cpath)
    node_id = _node_id(manager, home=hpath)
    res = {"ok": True, "applied": [], "newer": {}}
    if not settings["enabled"]:
        return res
    out = _apply_incoming_sections(sections, cpath, hpath, settings, node_id)
    res["applied"], res["newer"] = out["applied"], out["newer"]
    from_node = str(payload.get("from_node") or "")
    if out["applied"]:
        try:
            m = manager or _get_manager(hpath)
            if str(m.status().get("role") or "") == "master":
                _fan_out(cpath, hpath, m, node_id, from_node)
        except Exception:  # noqa: BLE001
            pass
    return res


def _fan_out(config_path: Path, home: Path | None, manager, node_id: str, from_node: str) -> None:
    try:
        targets = [n for n in manager.nodes() if not n.get("is_self") and n.get("url")
                   and n.get("node_id") != from_node and n.get("node_id") != node_id]
        if not targets:
            return
        settings = get_sync_settings(config_path)
        payload = _local_payload(config_path, home, manager, node_id, settings)
        token = manager.secret

        def run() -> None:
            for n in targets:
                try:
                    _post_sync(str(n["url"]), payload, token)
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=run, daemon=True).start()
    except Exception:  # noqa: BLE001
        pass


def _post_sync(base_url: str, payload: dict, token: str) -> dict:
    req = urllib.request.Request(base_url.rstrip("/") + "/api/mesh/config-sync",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}


def sync_with_mesh_now(config_path=None, home=None, manager=None, bump_sections=None) -> dict:
    cpath = _cfg(config_path)
    hpath = Path(home) if home is not None else svc_common.santawork_home()
    out = {"ok": True, "role": "standalone", "synced_nodes": 0, "applied": [], "pushed": [], "error": None}
    try:
        m = manager or _get_manager(hpath)
        st = m.status()
        out["role"] = str(st.get("role") or "standalone")
        settings = get_sync_settings(cpath)
        if out["role"] == "standalone" or not settings["enabled"]:
            return out
        node_id = str(st.get("node_id") or "")
        targets = [n for n in m.nodes() if not n.get("is_self") and n.get("url") and n.get("node_id")]
        payload = _local_payload(cpath, hpath, m, node_id, settings, bump_sections)
        token = m.secret
        applied: list[str] = []
        pushed: set = set()
        errors: list[str] = []
        for n in targets:
            res = _post_sync(str(n["url"]), payload, token)
            if not isinstance(res, dict) or res.get("ok") is not True:
                errors.append(str((res or {}).get("error") or f"unreachable node {n.get('node_id')}"))
                continue
            out["synced_nodes"] += 1
            pushed.update(str(s) for s in (res.get("applied") or []))
            newer = res.get("newer")
            if isinstance(newer, dict) and newer:
                got = _apply_incoming_sections(newer, cpath, hpath, settings, node_id)
                for s in got["applied"]:
                    if s not in applied:
                        applied.append(s)
        out["applied"], out["pushed"] = applied, sorted(pushed)
        if out["synced_nodes"] == 0 and errors:
            out["ok"] = False
            out["error"] = "; ".join(errors)[:300]
    except Exception as exc:  # noqa: BLE001
        out["ok"] = False
        out["error"] = str(exc)[:300]
    _last_sync["at"] = time.time()
    _last_sync["error"] = out["error"]
    return out


def _bg_worker(key: tuple) -> None:
    while True:
        with _bg_lock:
            bumps = _bg_pending.pop(key, None)
            if bumps is None:
                _bg_busy.discard(key)
                return
        try:
            sync_with_mesh_now(config_path=key[0] or None, home=key[1] or None,
                               manager=key[2], bump_sections=sorted(bumps) if bumps else None)
        except Exception:  # noqa: BLE001
            pass


def trigger_sync_async(config_path=None, home=None, manager=None, bump_sections=None) -> None:
    try:
        cpath = str(_cfg(config_path))
        hpath = str(Path(home) if home is not None else svc_common.santawork_home())
        key = (cpath, hpath, manager)
        with _bg_lock:
            pending = _bg_pending.setdefault(key, set())
            if bump_sections:
                pending.update(str(s) for s in bump_sections)
            if key in _bg_busy:
                return
            _bg_busy.add(key)
        threading.Thread(target=_bg_worker, args=(key,), daemon=True).start()
    except Exception:  # noqa: BLE001
        pass


__all__ = ["DEFAULT_MESH_SYNC", "SYNC_SECTIONS", "get_sync_settings", "save_sync_settings",
           "get_sync_overview", "register_on_applied", "local_digests", "apply_incoming_sync",
           "sync_with_mesh_now", "trigger_sync_async"]
