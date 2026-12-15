#!/usr/bin/env python3
"""wmctl — idempotent controller/client for the Memory Gateway.

Token hygiene (hard rules):
  * Secrets are read from 0600 files or WM_*_FILE env, never argv.
  * Minted secrets are written to 0600 files, never printed and never logged.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

# Keep this default aligned with the gateway port in bin/run-gateway.sh.
DEFAULT_BASE = os.environ.get("WM_GATEWAY", "http://127.0.0.1:19642")


def _read_token(path: str) -> str:
    if not os.path.exists(path):
        sys.exit(f"credential file not found: {path}")
    # POSIX mode bits are meaningless on Windows (NTFS uses ACLs), where every
    # file reports 0666 and this check would reject a correctly-ACL'd file.
    if os.name == "posix":
        st = os.stat(path)
        if st.st_mode & 0o077:
            sys.exit(f"refusing to use credential file with loose permissions: {path}")
    with open(path) as fh:
        return fh.read().strip()


def _write_secret(path: str, value: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(value + "\n")


def call(base: str, method: str, path: str, token: str, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {"detail": "error"}


def main() -> int:
    ap = argparse.ArgumentParser(prog="wmctl")
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--token-file", default=os.environ.get(
        "WM_TOKEN_FILE", os.path.expanduser("~/.config/worker-memory/host.key")))
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("whoami")

    p = sub.add_parser("mint", help="mint a scoped run token into a 0600 file")
    p.add_argument("--project", required=True)
    p.add_argument("--role", required=True)
    p.add_argument("--run-id", required=True)
    p.add_argument("--ttl", type=int, default=3600)
    p.add_argument("--perms", default="read,propose")
    p.add_argument("--out", required=True)

    p = sub.add_parser("search")
    p.add_argument("query")
    p.add_argument("--scope", default="project")
    p.add_argument("--project")
    p.add_argument("--limit", type=int, default=10)

    p = sub.add_parser("propose")
    p.add_argument("text")
    p.add_argument("--scope", default="project")
    p.add_argument("--project")
    p.add_argument("--kind", default="fact")

    p = sub.add_parser("list")
    p.add_argument("--scope", default="project")
    p.add_argument("--project")

    p = sub.add_parser("get")
    p.add_argument("mem_id")

    sub.add_parser("pending")

    p = sub.add_parser("approve")
    p.add_argument("mem_id")
    p.add_argument("--expected-revision", type=int)

    p = sub.add_parser("reject")
    p.add_argument("mem_id")

    p = sub.add_parser("update")
    p.add_argument("mem_id")
    p.add_argument("text")
    p.add_argument("--expected-revision", type=int, required=True)

    p = sub.add_parser("delete")
    p.add_argument("mem_id")

    p = sub.add_parser("enroll", help="admin: enroll a host, key -> 0600 file")
    p.add_argument("--host-id", required=True)
    p.add_argument("--ip")
    p.add_argument("--projects", default="")
    p.add_argument("--out", required=True)

    p = sub.add_parser("revoke-host")
    p.add_argument("host_id")

    p = sub.add_parser("revoke-token")
    p.add_argument("token_id")

    p = sub.add_parser("chat-key",
                       help="admin: provision a chat key (shared read+propose)")
    p.add_argument("--label", required=True)
    p.add_argument("--host-id", required=True)
    p.add_argument("--rotate", action="store_true")
    p.add_argument("--reactivate", action="store_true")
    p.add_argument("--out", required=True, help="0600 file for chat_<id>.<secret>")

    sub.add_parser("chat-keys", help="admin: list chat key IDs/labels")

    p = sub.add_parser("revoke-chat-key")
    p.add_argument("key_id")

    sub.add_parser("reconcile")
    p = sub.add_parser("audit")
    p.add_argument("--limit", type=int, default=50)

    a = ap.parse_args()
    tok = _read_token(a.token_file)
    b = a.base

    if a.cmd == "whoami":
        st, r = call(b, "GET", "/v1/whoami", tok)
    elif a.cmd == "mint":
        st, r = call(b, "POST", "/v1/run-tokens", tok, {
            "project": a.project, "role": a.role, "run_id": a.run_id,
            "ttl_seconds": a.ttl,
            "permissions": [x for x in a.perms.split(",") if x]})
        if st == 200 and "token" in r:
            _write_secret(a.out, r.pop("token"))
            r["token_written_to"] = a.out          # secret itself never printed
    elif a.cmd == "search":
        st, r = call(b, "POST", "/v1/memories/search", tok, {
            "query": a.query, "scope": a.scope, "project": a.project, "limit": a.limit})
    elif a.cmd == "propose":
        st, r = call(b, "POST", "/v1/memories/propose", tok, {
            "scope": a.scope, "project": a.project, "kind": a.kind, "text": a.text})
    elif a.cmd == "list":
        q = f"?scope={a.scope}" + (f"&project={a.project}" if a.project else "")
        st, r = call(b, "GET", "/v1/memories" + q, tok)
    elif a.cmd == "get":
        st, r = call(b, "GET", f"/v1/memories/{a.mem_id}", tok)
    elif a.cmd == "pending":
        st, r = call(b, "GET", "/v1/admin/pending", tok)
    elif a.cmd == "approve":
        st, r = call(b, "POST", "/v1/admin/approve", tok, {
            "mem_id": a.mem_id, "expected_revision": a.expected_revision})
    elif a.cmd == "reject":
        st, r = call(b, "POST", "/v1/admin/reject", tok, {"mem_id": a.mem_id})
    elif a.cmd == "update":
        st, r = call(b, "POST", "/v1/admin/update", tok, {
            "mem_id": a.mem_id, "text": a.text,
            "expected_revision": a.expected_revision})
    elif a.cmd == "delete":
        st, r = call(b, "DELETE", f"/v1/admin/memories/{a.mem_id}", tok)
    elif a.cmd == "enroll":
        st, r = call(b, "POST", "/v1/admin/hosts", tok, {
            "host_id": a.host_id, "tailscale_ip": a.ip,
            "allowed_projects": [x for x in a.projects.split(",") if x]})
        if st == 200 and "host_key" in r:
            _write_secret(a.out, r.pop("host_key"))
            r["host_key_written_to"] = a.out
    elif a.cmd == "revoke-host":
        st, r = call(b, "POST", f"/v1/admin/hosts/{a.host_id}/revoke", tok)
    elif a.cmd == "revoke-token":
        st, r = call(b, "POST", f"/v1/admin/run-tokens/{a.token_id}/revoke", tok)
    elif a.cmd == "chat-key":
        st, r = call(b, "POST", "/v1/admin/chat-keys", tok, {
            "label": a.label, "host_id": a.host_id,
            "rotate_key": a.rotate, "reactivate": a.reactivate})
        if st == 200 and "token" in r:
            _write_secret(a.out, r.pop("token"))
            r["token_written_to"] = a.out          # secret itself never printed
    elif a.cmd == "chat-keys":
        st, r = call(b, "GET", "/v1/admin/chat-keys", tok)
    elif a.cmd == "revoke-chat-key":
        st, r = call(b, "POST", f"/v1/admin/chat-keys/{a.key_id}/revoke", tok)
    elif a.cmd == "reconcile":
        st, r = call(b, "POST", "/v1/admin/reconcile", tok)
    elif a.cmd == "audit":
        st, r = call(b, "GET", f"/v1/admin/audit?limit={a.limit}", tok)
    else:
        return 2

    print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if st == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main())
