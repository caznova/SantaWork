#!/usr/bin/env python3
"""SantaWork - register a project with the built-in in-app Code Index watcher.

No launchd, no LaunchAgents plist: detect the git project root of --path (skipping linked
.worktrees and temp dirs) and POST {path, project_id} to the running SantaWork app at
/api/central/code-index/api/v1/watchers/add. Server URL: SANTAWORK_SERVER_URL / SANTAWORK_URL,
else scripts/mod_config.cjs, else http://127.0.0.1:19898.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import urllib.request
from pathlib import Path

DEFAULT_SERVER_URL = "http://127.0.0.1:19898"
TEMP_PREFIXES = ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders",
                 os.path.realpath(tempfile.gettempdir()))

def is_temp_path(cur: Path) -> bool:
    return any(cur == Path(p) or Path(p) in cur.parents for p in TEMP_PREFIXES)


def detect_project_root(path_str: str) -> Path | None:
    cur = Path(path_str).expanduser().resolve()
    if ".worktrees" in cur.parts or is_temp_path(cur):
        return None
    for d in (cur, *cur.parents):
        git = d / ".git"
        if git.is_dir():
            return d
        if git.exists():  # .git file = linked worktree
            return None
    return None

def normalize_project_id(name: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "_", name.lower()).strip("_") or "project"

def connection() -> dict:
    cfg = Path(__file__).resolve().parent / "mod_config.cjs"
    mod_dir = cfg.parents[1] / "mods" / "claude-mod"
    try:
        out = subprocess.run(["node", "-e", "const {resolveModConnection}=require(process.argv[1]);"
                              "process.stdout.write(JSON.stringify(resolveModConnection({modDir:process.argv[2]})))",
                              str(cfg), str(mod_dir)], capture_output=True, text=True, timeout=5, check=True)
        return json.loads(out.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        url = (os.environ.get("SANTAWORK_SERVER_URL") or os.environ.get("SANTAWORK_URL") or "").strip()
        port = os.environ.get("SANTAWORK_PORT") or os.environ.get("SANTA_DASHBOARD_PORT") or ""
        if not url.startswith(("http://", "https://")):
            url = f"http://127.0.0.1:{port}" if re.fullmatch(r"[0-9]{1,5}", port) and 1 <= int(port) <= 65535 else DEFAULT_SERVER_URL
        return {"serverUrl": url.rstrip("/"), "authToken": os.environ.get("SANTAWORK_AUTH_TOKEN", ""), "enabled": True}

def ensure_watcher(path_str: str, project_id: str | None = None) -> dict:
    root = detect_project_root(path_str)
    if root is None:
        return {"ok": False, "skipped": True, "reason": "not a primary git checkout"}
    pid = project_id or normalize_project_id(root.name)
    if pid.startswith("task_"):
        return {"ok": False, "skipped": True, "reason": "ephemeral task project"}
    conn = connection()
    if not conn["enabled"]:
        return {"ok": False, "skipped": True, "reason": "the SantaWork connection is disabled"}
    body = {"path": str(root), "project_id": pid}
    try:
        req = urllib.request.Request(conn["serverUrl"] + "/api/central/code-index/api/v1/watchers/add",
                                     json.dumps(body).encode(), {"Content-Type": "application/json"})
        if conn["authToken"]:
            req.add_unredirected_header("Authorization", "Bearer " + conn["authToken"])
        with urllib.request.urlopen(req, timeout=10) as r:
            result = json.loads(r.read() or b"{}")
        if isinstance(result, dict) and result.get("ok") is False:
            return {"ok": False, **body, "error": "watcher registration rejected"}
        return {"ok": True, **body, "result": result}
    except (OSError, ValueError) as exc:
        return {"ok": False, **body, "error": str(exc)[:300]}


def main() -> None:
    parser = argparse.ArgumentParser(description="Register a project with the SantaWork in-app watcher")
    parser.add_argument("--path", default=os.getcwd(), help="Any directory inside the project")
    parser.add_argument("--id", default=None, help="Explicit project identifier")
    args, _unknown = parser.parse_known_args()
    print(json.dumps(ensure_watcher(args.path, args.id)))

if __name__ == "__main__":
    main()
