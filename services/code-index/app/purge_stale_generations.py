#!/usr/bin/env python3
"""Thin admin client for POST /api/v1/admin/purge_stale.

Reclaims stale generations from code-index Qdrant collections by asking
the RUNNING SERVICE to do it. The service performs the purge under its
per-project publish lock (the same serialization every commit takes
before its first upsert), refuses a collection on any semantic-head or
state read/parse error, refuses a 0-point head, and PATCHes the
collection to vectors/hnsw on-disk afterwards.

This CLI NEVER talks to Qdrant and NEVER deletes anything by itself: its
only side effect is one authenticated HTTP POST. Dry-run by default;
--apply asks the service to act (the endpoint body carries
dry_run=false).

The admin token is read from ~/.code-index/admin.token — the same file
every other admin client in this repo uses (dashboard/svc_codeindex,
the launchd watchers) — and is never printed.

(Placed in app/ next to harvest_legacy_vectors.py: services/code-index/tools
is a tracked symlink to VM-local third-party binaries and cannot hold
committed scripts.)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_SERVER_JSON = Path(__file__).resolve().parent.parent / "etc" / "server.json"
# Under $HOME, exactly like dashboard/svc_codeindex.TOKEN_REL.
TOKEN_REL = ".code-index/admin.token"
ENDPOINT = "/api/v1/admin/purge_stale"


def read_token(path: Path) -> str:
    """Token file contents, stripped; "" when absent/unreadable. Never logged."""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def post_json(url: str, body: dict, token: str, timeout: float = 300.0) -> dict:
    req = urllib.request.Request(
        url, json.dumps(body).encode("utf-8"),
        {"Content-Type": "application/json",
         "Authorization": "Bearer " + token},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Purge stale generations through the running code-index "
                    "service (in-service admin endpoint). Dry-run by "
                    "default; --apply asks the service to delete stale "
                    "generations and PATCH the collection to on-disk "
                    "storage. This client never touches Qdrant itself.")
    ap.add_argument("--server-json", type=Path, default=DEFAULT_SERVER_JSON,
                    help=f"service config (default: {DEFAULT_SERVER_JSON})")
    ap.add_argument("--url", default=None,
                    help="service base URL (default: $CODEINDEX_URL or "
                         "http://127.0.0.1:<port from server.json>)")
    ap.add_argument("--project", default=None,
                    help="limit to one project key (pid::wt or pid|wt)")
    ap.add_argument("--collection", default=None,
                    help="limit to one collection (mapped to its project)")
    ap.add_argument("--token-file", type=Path, default=None,
                    help=f"admin token file (default: ~/{TOKEN_REL})")
    ap.add_argument("--apply", action="store_true",
                    help="ask the service to actually delete stale "
                         "generations and PATCH on-disk storage")
    args = ap.parse_args()

    if not args.server_json.exists():
        print(f"server config not found: {args.server_json}")
        return 2
    try:
        raw = json.loads(args.server_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"cannot read server config {args.server_json}: {e}")
        return 2

    token_file = args.token_file or (Path.home() / TOKEN_REL)
    token = read_token(token_file)
    if not token:
        # The token value itself is never printed, not even on failure.
        print(f"admin token missing ({token_file}); the service's other "
              f"admin clients read ~/{TOKEN_REL}")
        return 2

    project = args.project
    if args.collection:
        if project:
            print("--collection and --project are mutually exclusive")
            return 2
        matches = [p for p in raw.get("projects", [])
                   if p.get("collection") == args.collection]
        if not matches:
            print(f"collection {args.collection!r} not found in "
                  f"{args.server_json}")
            return 2
        project = (f"{matches[0]['project_id']}"
                   f"::{matches[0]['worktree_id']}")

    base = (args.url or os.environ.get("CODEINDEX_URL")
            or f"http://127.0.0.1:{int(raw.get('port', 9631))}")
    body: dict = {"dry_run": not args.apply}
    if project:
        body["project"] = project
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"service: {base}{ENDPOINT}  mode: {mode}"
          + (f"  project: {project}" if project else ""))

    try:
        res = post_json(base + ENDPOINT, body, token)
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode("utf-8", "replace")
        print(f"service refused: HTTP {e.code}: {detail}")
        return 1
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        print(f"service unreachable: {e}")
        return 2

    failures = 0
    for proj in res.get("projects", []):
        tag = (f"{proj.get('collection')} "
               f"({proj.get('project_id')}/{proj.get('worktree_id')})")
        status = proj.get("status")
        if status == "refused":
            failures += 1
            print(f"  REFUSED {tag}: {proj.get('reason')}")
            continue
        if status == "error":
            failures += 1
            print(f"  ERROR {tag}: {proj.get('reason')}")
            continue
        stale = proj.get("stale") or {}
        print(f"  {tag}: serving {proj.get('serving')}, "
              f"{sum(stale.values())} stale point(s) in "
              f"{len(stale)} generation(s)"
              + (f" -> deleted {proj.get('deleted_points')}"
                 if status == "purged" else " (would delete)"))
        for gen in sorted(stale):
            print(f"    {gen}: {stale[gen]}")
        if status == "purged":
            print(f"    patched on-disk: {proj.get('patched')}")
    if failures:
        print(f"REFUSED/ERROR ({failures})")
        return 1
    if res.get("dry_run", True):
        print("dry-run complete; re-run with --apply to act")
    else:
        print("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
