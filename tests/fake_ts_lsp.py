"""Scripted typescript-language-server stand-in: answers the first N requests the
way tsserver does while its project is still loading (definition/hover resolve
through the import site), then with the loaded-program answer. Drives the real
lsp_adapter pipeline deterministically in tests/test_lsp_adapter_settle.py."""
from __future__ import annotations

import json
import os
import sys

WRONG_ANSWERS = int(os.environ.get("FAKE_TS_LSP_WRONG_N", "1"))


def read_msg():
    line = sys.stdin.buffer.readline()
    if not line:
        return None
    headers = {}
    while line not in (b"\r\n", b"\n"):
        k, _, v = line.partition(b":")
        headers[k.strip().lower()] = int(v.strip())
        line = sys.stdin.buffer.readline()
    return json.loads(sys.stdin.buffer.read(headers[b"content-length"]))


def send(obj):
    body = json.dumps(obj).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
    sys.stdout.buffer.flush()


def main():
    opened_uri = None
    n = 0
    while True:
        msg = read_msg()
        if msg is None:
            return 0
        method = msg.get("method")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {"capabilities": {
                "definitionProvider": True, "hoverProvider": True}}})
        elif method == "textDocument/didOpen":
            opened_uri = msg["params"]["textDocument"]["uri"]
        elif method == "textDocument/definition" and "id" in msg:
            n += 1
            sibling = opened_uri.rsplit("/", 1)[0] + "/helpers.ts"
            if n <= WRONG_ANSWERS:
                loc = {"uri": opened_uri, "range": {"start": {"line": 0, "character": 9},
                                                    "end": {"line": 0, "character": 15}}}
            else:
                loc = {"uri": sibling, "range": {"start": {"line": 0, "character": 16},
                                                 "end": {"line": 0, "character": 22}}}
            send({"jsonrpc": "2.0", "id": msg["id"], "result": [loc]})
        elif method == "textDocument/hover" and "id" in msg:
            n += 1
            value = "import helper" if n <= WRONG_ANSWERS else "function helper(): number"
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {"contents": {"value": value}}})
        elif "id" in msg:
            send({"jsonrpc": "2.0", "id": msg["id"], "result": None})


if __name__ == "__main__":
    sys.exit(main())
