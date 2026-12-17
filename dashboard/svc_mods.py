"""Supported Harness Mods manager — inspect, Add Mod, and Remove Mod for all 5 SantaClaude harnesses.

Harnesses (SSOT: templates/harnesses.json, excluding runtimeOnly "maki"):
  * claude — Claude Code (~/.claude/settings.json + ~/.claude/plugins/*)
  * agy    — Antigravity (~/.gemini/config/plugins/santaclaude -> mods/antigravity-mod)
  * codex  — Codex (~/.codex/hooks.json + ~/.codex/AGENTS.md + ~/.codex/skills/santa-*)
  * pi     — Pi (~/.pi/agent/extensions/santaclaude + ~/.pi/agent/AGENTS.md + ~/.pi/agent/skills/santa-*)
  * zcode  — ZCode (~/.zcode/AGENTS.md + ~/.zcode/santaclaude-root + ~/.zcode/skills/santa-*)
"""
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

if __package__:
    from .svc_common import ROOT_DIR, ServiceError
else:
    from svc_common import ROOT_DIR, ServiceError

_MOD_LOCK = threading.Lock()
MARKER_START = "<!-- SANTACLAUDE:START -->"
MARKER_END = "<!-- SANTACLAUDE:END -->"

HARNESS_ORDER = ("claude", "agy", "codex", "pi", "zcode")
HARNESS_META = {
    "claude": {"name": "Claude Code", "repo_dir": "mods/claude-mod", "slash_prefix": "/santaclaude:"},
    "agy": {"name": "Antigravity", "repo_dir": "mods/antigravity-mod", "slash_prefix": "/santa-"},
    "codex": {"name": "Codex", "repo_dir": "mods/codex-mod", "slash_prefix": "$santa-"},
    "pi": {"name": "Pi", "repo_dir": "mods/pi-mod", "slash_prefix": "/santa-"},
    "zcode": {"name": "ZCode", "repo_dir": "mods/zcode-mod", "slash_prefix": "/santa-"},
}

_CODEX_OWNED_CMD = re.compile(
    r'^node\s+"[^\n]*/(?:mods/)?codex-mod/hooks/adapter\.cjs"\s+(SessionStart|UserPromptSubmit|PreToolUse|PostToolUse|Stop)$'
)


def _home() -> Path:
    env_home = (os.environ.get("HOME") or "").strip()
    return Path(env_home) if env_home else Path.home()


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    target = path.resolve() if path.is_symlink() and path.exists() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        try:
            mode = target.stat().st_mode & 0o777
        except OSError:
            pass
    tmp = target.with_name(f".{target.name}.santa-{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, target)


def _atomic_write_json(path: Path, data: object) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2) + "\n")


def _read_json_obj(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _strip_marker_block(path: Path) -> bool:
    if not path.exists() and not path.is_symlink():
        return False
    target = path.resolve() if path.is_symlink() and path.exists() else path
    if not target.is_file():
        return False
    original = target.read_text(encoding="utf-8")
    i = original.find(MARKER_START)
    j = original.find(MARKER_END)
    if i < 0 or j < i:
        return False
    before = original[:i]
    after = original[j + len(MARKER_END):]
    if after.startswith("\n"):
        after = after[1:]
    updated = before + after
    if not updated.strip():
        try:
            target.unlink()
        except OSError:
            _atomic_write_text(target, "")
    else:
        _atomic_write_text(target, updated)
    return True


def _unlink_owned_skills(skills_dir: Path, bundle_skills_dir: Path) -> int:
    removed = 0
    if not skills_dir.is_dir():
        return 0
    bundle_resolved = bundle_skills_dir.resolve()
    for entry in list(skills_dir.iterdir()):
        if not entry.name.startswith("santa-") or not entry.is_symlink():
            continue
        try:
            target = Path(os.readlink(entry))
            resolved = (entry.parent / target).resolve() if not target.is_absolute() else target.resolve()
        except OSError:
            resolved = None
        if resolved is None or str(resolved).startswith(str(bundle_resolved)) or "SantaClaude" in str(os.readlink(entry)):
            try:
                entry.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def _which_or_paths(binary: str, extra_paths: list[Path]) -> bool:
    if shutil.which(binary):
        return True
    return any(p.exists() for p in extra_paths)


def _claude_dir() -> Path:
    return _home() / ".claude"


def _agy_plugins_dir() -> Path:
    raw = (os.environ.get("ANTIGRAVITY_PLUGINS_DIR") or "").strip()
    return Path(raw) if raw else (_home() / ".gemini" / "config" / "plugins")


def _codex_dir() -> Path:
    raw = (os.environ.get("CODEX_HOME") or "").strip()
    return Path(raw) if raw else (_home() / ".codex")


def _pi_dir() -> Path:
    raw = (os.environ.get("PI_CODING_AGENT_DIR") or "").strip()
    return Path(raw) if raw else (_home() / ".pi" / "agent")


def _zcode_dir() -> Path:
    raw = (os.environ.get("ZCODE_HOME") or "").strip()
    return Path(raw) if raw else (_home() / ".zcode")


def _status_one(harness_id: str) -> dict:
    meta = HARNESS_META[harness_id]
    home = _home()
    bundle = ROOT_DIR / meta["repo_dir"]

    if harness_id == "claude":
        cdir = _claude_dir()
        settings = _read_json_obj(cdir / "settings.json")
        enabled = settings.get("enabledPlugins")
        mod_on = bool(isinstance(enabled, dict) and enabled.get("santaclaude@santaclaude") is True)
        cli_on = _which_or_paths("claude", [home / ".local/bin/claude", Path("/Applications/Claude.app")])
        target = cdir / "settings.json"
        details = "Enabled in ~/.claude/settings.json (santaclaude@santaclaude)" if mod_on else "Not enabled in ~/.claude/settings.json"
    elif harness_id == "agy":
        link = _agy_plugins_dir() / "santaclaude"
        mod_on = link.is_symlink() or link.is_dir()
        cli_on = _which_or_paths("agy", [Path("/Applications/Antigravity.app"), home / ".gemini/antigravity"])
        target = link
        if link.is_symlink():
            try:
                details = f"Linked -> {os.readlink(link)}"
            except OSError:
                details = "Symlink installed"
        else:
            details = "Directory present" if mod_on else "Not linked in Antigravity plugins"
    elif harness_id == "codex":
        ddir = _codex_dir()
        rules_ok = (ddir / "AGENTS.md").is_file() and MARKER_START in (ddir / "AGENTS.md").read_text(encoding="utf-8", errors="ignore")
        hooks_raw = (ddir / "hooks.json").read_text(encoding="utf-8", errors="ignore") if (ddir / "hooks.json").is_file() else ""
        hooks_ok = "codex-mod/hooks/adapter.cjs" in hooks_raw
        mod_on = bool(rules_ok and hooks_ok)
        cli_on = _which_or_paths("codex", [home / ".local/bin/codex", Path("/Applications/Codex.app")])
        target = ddir
        details = "Hooks, AGENTS.md rules & santa-* skills installed" if mod_on else "Not installed in CODEX_HOME"
    elif harness_id == "pi":
        pdir = _pi_dir()
        ext = pdir / "extensions" / "santaclaude"
        rules_ok = (pdir / "AGENTS.md").is_file() and MARKER_START in (pdir / "AGENTS.md").read_text(encoding="utf-8", errors="ignore")
        mod_on = bool((ext.is_symlink() or ext.exists()) and rules_ok)
        cli_on = _which_or_paths("pi", [home / ".local/bin/pi", home / ".bun/bin/pi"])
        target = pdir
        details = "Extension symlink, AGENTS.md rules & santa-* skills installed" if mod_on else "Not installed in ~/.pi/agent"
    elif harness_id == "zcode":
        zdir = _zcode_dir()
        root_marker = (zdir / "santaclaude-root").is_file()
        rules_ok = (zdir / "AGENTS.md").is_file() and MARKER_START in (zdir / "AGENTS.md").read_text(encoding="utf-8", errors="ignore")
        mod_on = bool(root_marker and rules_ok)
        cli_on = _which_or_paths("zcode", [Path("/Applications/ZCode.app")])
        target = zdir
        details = "ZCode rules, root marker & santa-* skills installed" if mod_on else "Not installed in ~/.zcode"
    else:
        raise ServiceError(400, f"Unknown harness: {harness_id}")

    return {
        "id": harness_id,
        "name": meta["name"],
        "slash_prefix": meta["slash_prefix"],
        "cli_installed": bool(cli_on),
        "mod_installed": bool(mod_on),
        "target_path": str(target),
        "bundle_path": str(bundle),
        "details": details,
    }


def list_mods() -> list[dict]:
    return [_status_one(hid) for hid in HARNESS_ORDER]


def _run_install_script(script_path: Path, extra_env: dict[str, str] | None = None) -> None:
    if not script_path.is_file():
        raise ServiceError(500, f"Install script missing: {script_path}")
    env = dict(os.environ)
    env["HOME"] = str(_home())
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        ["/bin/sh", str(script_path)],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise ServiceError(400, f"Mod install failed: {err[:400]}")


def _install_claude() -> None:
    cdir = _claude_dir()
    bundle = ROOT_DIR / "mods" / "claude-mod"
    plugin_manifest = _read_json_obj(bundle / ".claude-plugin" / "plugin.json")
    version = str(plugin_manifest.get("version") or "1.3.51").strip() or "1.3.51"
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    # 1. ~/.claude/settings.json
    settings_path = cdir / "settings.json"
    settings = _read_json_obj(settings_path)
    extra_mkts = settings.get("extraKnownMarketplaces")
    if not isinstance(extra_mkts, dict):
        extra_mkts = {}
    extra_mkts["santaclaude"] = {"source": {"source": "directory", "path": str(ROOT_DIR)}}
    settings["extraKnownMarketplaces"] = extra_mkts

    enabled = settings.get("enabledPlugins")
    if not isinstance(enabled, dict):
        enabled = {}
    enabled["santaclaude@santaclaude"] = True
    settings["enabledPlugins"] = enabled
    _atomic_write_json(settings_path, settings)

    # 2. ~/.claude/plugins/known_marketplaces.json
    plugins_dir = cdir / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    known_path = plugins_dir / "known_marketplaces.json"
    known = _read_json_obj(known_path)
    known["santaclaude"] = {
        "source": {"source": "directory", "path": str(ROOT_DIR)},
        "installLocation": str(ROOT_DIR),
        "lastUpdated": now_iso,
    }
    _atomic_write_json(known_path, known)

    # 3. Symlink ~/.claude/plugins/cache/santaclaude/santaclaude/<version> -> mods/claude-mod
    cache_parent = plugins_dir / "cache" / "santaclaude" / "santaclaude"
    cache_parent.mkdir(parents=True, exist_ok=True)
    cache_entry = cache_parent / version
    if cache_entry.is_symlink():
        cache_entry.unlink()
    elif cache_entry.is_dir():
        shutil.rmtree(cache_entry)
    elif cache_entry.exists():
        cache_entry.unlink()
    cache_entry.symlink_to(bundle)

    # 4. ~/.claude/plugins/installed_plugins.json
    inst_path = plugins_dir / "installed_plugins.json"
    inst = _read_json_obj(inst_path)
    if not isinstance(inst.get("version"), int):
        inst["version"] = 2
    plugins_map = inst.get("plugins")
    if not isinstance(plugins_map, dict):
        plugins_map = {}
    prev_entries = plugins_map.get("santaclaude@santaclaude")
    installed_at = (
        prev_entries[0].get("installedAt")
        if isinstance(prev_entries, list) and prev_entries and isinstance(prev_entries[0], dict)
        else None
    ) or now_iso
    plugins_map["santaclaude@santaclaude"] = [
        {
            "scope": "user",
            "installPath": str(cache_entry),
            "version": version,
            "installedAt": installed_at,
            "lastUpdated": now_iso,
        }
    ]
    inst["plugins"] = plugins_map
    _atomic_write_json(inst_path, inst)


def _remove_claude() -> None:
    cdir = _claude_dir()
    settings_path = cdir / "settings.json"
    if settings_path.is_file():
        settings = _read_json_obj(settings_path)
        enabled = settings.get("enabledPlugins")
        if isinstance(enabled, dict) and "santaclaude@santaclaude" in enabled:
            enabled.pop("santaclaude@santaclaude", None)
        extra_mkts = settings.get("extraKnownMarketplaces")
        if isinstance(extra_mkts, dict) and "santaclaude" in extra_mkts:
            extra_mkts.pop("santaclaude", None)
        _atomic_write_json(settings_path, settings)

    plugins_dir = cdir / "plugins"
    known_path = plugins_dir / "known_marketplaces.json"
    if known_path.is_file():
        known = _read_json_obj(known_path)
        if "santaclaude" in known:
            known.pop("santaclaude", None)
            _atomic_write_json(known_path, known)

    inst_path = plugins_dir / "installed_plugins.json"
    if inst_path.is_file():
        inst = _read_json_obj(inst_path)
        pmap = inst.get("plugins")
        if isinstance(pmap, dict) and "santaclaude@santaclaude" in pmap:
            pmap.pop("santaclaude@santaclaude", None)
            _atomic_write_json(inst_path, inst)

    cache_root = plugins_dir / "cache" / "santaclaude"
    if cache_root.is_symlink():
        cache_root.unlink()
    elif cache_root.is_dir():
        shutil.rmtree(cache_root, ignore_errors=True)

    _strip_marker_block(cdir / "CLAUDE.md")


def _remove_agy() -> None:
    link = _agy_plugins_dir() / "santaclaude"
    if link.is_symlink():
        link.unlink()
    elif link.exists():
        raise ServiceError(400, f"Refusing to remove non-symlink directory: {link}")


def _remove_codex() -> None:
    ddir = _codex_dir()
    bundle = ROOT_DIR / "mods" / "codex-mod"
    hooks_path = ddir / "hooks.json"
    if hooks_path.is_file():
        cfg = _read_json_obj(hooks_path)
        hooks = cfg.get("hooks")
        if isinstance(hooks, dict):
            for event in list(hooks.keys()):
                groups = hooks.get(event)
                if not isinstance(groups, list):
                    continue
                kept_groups = []
                for g in groups:
                    if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
                        kept_groups.append(g)
                        continue
                    rest = [
                        h for h in g["hooks"]
                        if not (
                            isinstance(h, dict)
                            and isinstance(h.get("command"), str)
                            and (_CODEX_OWNED_CMD.match(h["command"]) or "codex-mod/hooks/adapter.cjs" in h["command"])
                        )
                    ]
                    if rest:
                        kept_groups.append({**g, "hooks": rest})
                if kept_groups:
                    hooks[event] = kept_groups
                else:
                    hooks.pop(event, None)
            _atomic_write_json(hooks_path, cfg)

    _strip_marker_block(ddir / "AGENTS.md")
    _unlink_owned_skills(ddir / "skills", bundle / "skills")

    # Best-effort strip [marketplaces.santaclaude-codex] & [plugins."santaclaude@santaclaude-codex"] in config.toml
    toml_path = ddir / "config.toml"
    if toml_path.is_file():
        raw = toml_path.read_text(encoding="utf-8", errors="ignore")
        cleaned = re.sub(
            r'(?ms)^\[(?:marketplaces\.santaclaude-codex|plugins\."santaclaude@santaclaude-codex")\]\n(?:(?!\[).*\n?)*',
            "",
            raw,
        )
        if cleaned != raw:
            _atomic_write_text(toml_path, cleaned)


def _remove_pi() -> None:
    pdir = _pi_dir()
    bundle = ROOT_DIR / "mods" / "pi-mod"
    ext = pdir / "extensions" / "santaclaude"
    if ext.is_symlink():
        ext.unlink()
    elif ext.exists():
        raise ServiceError(400, f"Refusing to remove non-symlink extension: {ext}")
    _strip_marker_block(pdir / "AGENTS.md")
    _unlink_owned_skills(pdir / "skills", bundle / "skills")


def _remove_zcode() -> None:
    zdir = _zcode_dir()
    bundle = ROOT_DIR / "mods" / "zcode-mod"
    marker = zdir / "santaclaude-root"
    if marker.is_file() or marker.is_symlink():
        marker.unlink()
    _strip_marker_block(zdir / "AGENTS.md")
    _unlink_owned_skills(zdir / "skills", bundle / "skills")


def install_mod(harness_id: str) -> dict:
    hid = str(harness_id or "").strip().lower()
    if hid not in HARNESS_META:
        raise ServiceError(400, f"Unsupported harness '{hid}' (expected one of {', '.join(HARNESS_ORDER)})")
    with _MOD_LOCK:
        if hid == "claude":
            _install_claude()
        elif hid == "agy":
            _run_install_script(ROOT_DIR / "mods" / "antigravity-mod" / "scripts" / "install-plugin.sh")
        elif hid == "codex":
            _run_install_script(ROOT_DIR / "mods" / "codex-mod" / "scripts" / "install-plugin.sh")
        elif hid == "pi":
            _run_install_script(ROOT_DIR / "mods" / "pi-mod" / "scripts" / "install-plugin.sh")
        elif hid == "zcode":
            _run_install_script(ROOT_DIR / "mods" / "zcode-mod" / "scripts" / "install-plugin.sh")
    return {"status": "ok", "harness": hid, "action": "added", "mod": _status_one(hid), "mods": list_mods()}


def remove_mod(harness_id: str) -> dict:
    hid = str(harness_id or "").strip().lower()
    if hid not in HARNESS_META:
        raise ServiceError(400, f"Unsupported harness '{hid}' (expected one of {', '.join(HARNESS_ORDER)})")
    with _MOD_LOCK:
        if hid == "claude":
            _remove_claude()
        elif hid == "agy":
            _remove_agy()
        elif hid == "codex":
            _remove_codex()
        elif hid == "pi":
            _remove_pi()
        elif hid == "zcode":
            _remove_zcode()
    return {"status": "ok", "harness": hid, "action": "removed", "mod": _status_one(hid), "mods": list_mods()}
