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

def detect_project_root(path_str: str) -> Path | None:
    cur = Path(path_str).expanduser().resolve()
    if ".worktrees" in cur.parts or any(str(cur).startswith(p) for p in TEMP_PREFIXES):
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

def server_url() -> str:
    url = os.environ.get("SANTAWORK_SERVER_URL") or os.environ.get("SANTAWORK_URL")
    if url:
        return url.rstrip("/")
    cfg = Path(__file__).resolve().parent / "mod_config.cjs"
    try:
        out = subprocess.run(["node", "-e", "const m=require(process.argv[1]);"
                              "const c=(m.resolveModConnection||(()=>({})))();"
                              "process.stdout.write(c.serverUrl||c.server_url||'')", str(cfg)],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        if out.startswith(("http://", "https://")):
            return out.rstrip("/")
    except (OSError, subprocess.SubprocessError):
        pass
    return DEFAULT_SERVER_URL

def main() -> None:
    parser = argparse.ArgumentParser(description="Register a project with the SantaWork in-app watcher")
    parser.add_argument("--path", default=os.getcwd(), help="Any directory inside the project")
    parser.add_argument("--id", default=None, help="Explicit project identifier")
    args, _unknown = parser.parse_known_args()
    root = detect_project_root(args.path)
    if root is None:
        print(json.dumps({"ok": False, "skipped": True, "reason": "not a primary git checkout"}))
        return
    body = {"path": str(root), "project_id": args.id or normalize_project_id(root.name)}
    req = urllib.request.Request(server_url() + "/api/central/code-index/api/v1/watchers/add",
                                 json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            print(json.dumps({"ok": True, **body, "result": json.loads(r.read() or b"{}")}))
    except Exception as exc:  # app not running: nothing to do, never fall back to launchd
        print(json.dumps({"ok": False, **body, "error": str(exc)[:300]}))

if __name__ == "__main__":
    main()
