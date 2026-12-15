#!/usr/bin/env python3
"""Compatibility bridge to render-harness.cjs. Overrides trim Unicode White_Space
(including U+0085) plus U+FEFF at both ends; cwd is never trimmed."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = ROOT / "templates"


def _load_json(name: str) -> dict[str, Any]:
    with open(TEMPLATES_DIR / name, "r", encoding="utf-8") as fh:
        return json.load(fh)


def load_harnesses() -> dict[str, Any]:
    return _load_json("harnesses.json")


def load_prompts() -> dict[str, Any]:
    raw = _load_json("prompts.json")
    # checkerReply and friends carry {response_language}; fill it the way the JS renderer does so Python-only
    # consumers (dashboard/agent_watcher) send the same text as the rendered policy.
    return _fill_language(raw, _response_language())


def _response_language(env: Mapping[str, str] | None = None) -> str:
    source = _env_of(env)
    value = (source.get("SANTAWORK_RESPONSE_LANGUAGE") or "").strip()
    for file in (Path(source.get("SANTAWORK_HOME") or Path(_home_of(source, None)) / ".santawork") / "config.json",
                 ROOT / "config" / "santawork.json"):
        if value:
            break
        try:
            raw = json.loads(file.read_text(encoding="utf-8")).get("response_language")
        except (OSError, ValueError, AttributeError):
            continue
        value = raw.strip() if isinstance(raw, str) else ""
    return "the user's language" if value.lower() == "auto" else value or "English"


def _fill_language(obj: Any, language: str) -> Any:
    if isinstance(obj, str):
        return obj.replace("{response_language}", language)
    if isinstance(obj, list):
        return [_fill_language(v, language) for v in obj]
    if isinstance(obj, dict):
        return {k: _fill_language(v, language) for k, v in obj.items()}
    return obj


def load_boss_policy() -> dict[str, Any]:
    return _load_json("boss-policy.json")


def _env_of(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _home_of(env: Mapping[str, str], home: str | None) -> str:
    if home:
        return home
    return env.get("HOME") or os.path.expanduser("~")


def _harness_profile(harness: str) -> dict[str, Any]:
    data = load_harnesses()
    profiles = data.get("harnesses", {})
    if harness not in profiles:
        known = ", ".join(sorted(profiles))
        raise KeyError(f'unknown harness "{harness}" (known: {known})')
    return profiles[harness]


def _slash_command(profile: Mapping[str, Any], cmd: str) -> str:
    return profile["slashPrefix"] + cmd


# ---------------------------------------------------------------- session rules
def _node(method: str, env=None, **options):
    source = _env_of(env)
    options["env"] = {k: source[k] for k in ("HOME", "SANTAWORK_HOME", "SANTAWORK_ROOT", "SANTACLAUDE_ROOT", "SANTA_SWARM", "SANTA_DASHBOARD_CHAT", "SANTA_NO_PROJECT",
                      "SANTACLAUDE_PLANS_DIR", "SANTACLAUDE_CLI", "SANTAWORK_RESPONSE_LANGUAGE") if k in source}
    result = subprocess.run(["node", str(ROOT / "scripts/render-harness.cjs"), "--bridge", method],
                            input=json.dumps(options, default=os.fspath), capture_output=True,
                            text=True, encoding="utf-8", timeout=3,
                            env={k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ})
    if result.returncode:
        error = KeyError if result.stderr.startswith("unknown harness") else ValueError
        raise error(result.stderr.rstrip())
    return json.loads(result.stdout)

def project_roots(home=None, config=None):
    return _node("projectRoots", home=home, config=config)

def maki_skills():
    return _node("makiSkills")

def _project(cwd, home):
    return _node("resolveSession", cwd=cwd, home=home)["project"]

def _boss_paths(cwd, env, home=None) -> tuple[Path, Path]:
    paths = _node("resolveSession", env, cwd=cwd, home=home)
    return Path(paths["plansDir"]), Path(paths["workDir"])

def _resolve_path(value: str, home: str) -> Path:
    return Path(_node("resolvePath", value=value, home=home))

def plans_dir_for(
    cwd: str | os.PathLike | None = None,
    env: Mapping[str, str] | None = None,
    home: str | None = None,
) -> Path:
    return _boss_paths(cwd, _env_of(env), home)[0]


def session_kind(
    cwd: str | os.PathLike | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    return _node("sessionKind", env, cwd=cwd)

def boss_bypassed(env: Mapping[str, str] | None = None) -> bool:
    return _node("bossBypassed", env)

def _default_santa_cli(env: Mapping[str, str]) -> str:
    return _node("resolveBossContext", env)["cli"]

def blocked_tools_for(harness: str) -> list[str]:
    return _harness_profile(harness)["blockedFanout"]


def resolve_boss_context(
    harness: str = "claude",
    no_project: bool = False,
    free_session: bool = False,
    cwd: str | os.PathLike | None = None,
    santa_cli: str | None = None,
    env: Mapping[str, str] | None = None,
    channel: str | None = None,
    role: str = "boss",
    watcher_available: bool = True,
    projects_roots=None,
) -> dict[str, str]:
    return _node("resolveBossContext", env, harness=harness, cwd=cwd, noProject=no_project,
                 freeSession=free_session, santaCli=santa_cli, channel=channel, role=role,
                 watcherAvailable=watcher_available, projectsRoots=projects_roots)

def render_boss_policy(
    harness: str = "claude",
    no_project: bool = False,
    free_session: bool = False,
    cwd: str | os.PathLike | None = None,
    santa_cli: str | None = None,
    env: Mapping[str, str] | None = None,
    channel: str | None = None,
    role: str = "boss",
    watcher_available: bool = True,
) -> str:
    return resolve_boss_context(harness, no_project, free_session, cwd, santa_cli, env, channel, role, watcher_available)["text"]


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render the SantaClaude Smart Boss Mode policy (SSOT templates).")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--render-prompt", action="store_true", help="print the boss system prompt for a harness")
    modes.add_argument("--print-plans-dir", action="store_true", help="print the plans dir for a cwd (svc_chat rule)")
    modes.add_argument("--session-kind", action="store_true", help='print "project" or "free" for a cwd (guard rule)')
    parser.add_argument("--harness", default="claude", help="harness id from templates/harnesses.json (default: claude)")
    parser.add_argument("--channel", choices=("cli", "dashboard"))
    parser.add_argument("--role", choices=("boss", "checker"), default="boss", help="checker: read-only verification via chat reply only")
    parser.add_argument("--no-watcher", action="store_false", dest="watcher_available", help="wait in the foreground in Dashboard Chat")
    parser.add_argument("--cwd", default=None, help="session cwd (default: process cwd)")
    parser.add_argument("dir", nargs="?", default=None, help="optional positional cwd for --print-plans-dir / --session-kind")
    parser.add_argument("--no-project", action="store_true", help="render the no-project policy")
    parser.add_argument("--free-session", action="store_true", help="render only the free-session paragraph")
    parser.add_argument("--santa-cli", default=None, help="explicit SantaClaude CLI path (default: <repo>/mods/claude-mod/dist/index.js)")
    args = parser.parse_args(argv)

    cwd_arg: str | None = args.dir or args.cwd
    if args.render_prompt:
        try:
            print(render_boss_policy(
                harness=args.harness,
                channel=args.channel, role=args.role, watcher_available=args.watcher_available,
                no_project=args.no_project,
                free_session=args.free_session,
                cwd=cwd_arg,
                santa_cli=args.santa_cli,
            ))
        except (KeyError, ValueError) as err:
            print(f"error: {err.args[0] if err.args else err}", file=sys.stderr)
            return 2
        return 0
    if args.print_plans_dir:
        print(plans_dir_for(cwd_arg))
        return 0
    print(session_kind(cwd_arg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
