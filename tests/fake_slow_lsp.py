"""Scripted slow language-server stand-in for the C# cold-start tests.

Modes (FAKE_SLOW_LSP_MODE):
  cold      - answers initialize, then stays silent: project load never
              finishes, no publishDiagnostics, and a definition request is
              queued forever (a cold csharp-ls still loading the project).
  hang-init - never answers initialize.
  warm      - publishes diagnostics for the opened file (the csharp
              readiness signal), then answers definition.

Every request method seen is appended to $FAKE_SLOW_LSP_LOG when set, so a
test can prove the adapter did NOT send the real request on the cold path."""
from __future__ import annotations

import json
import os
import sys

MODE = os.environ.get("FAKE_SLOW_LSP_MODE", "cold")
LOG = os.environ.get("FAKE_SLOW_LSP_LOG", "")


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
    while True:
        msg = read_msg()
        if msg is None:
            return 0
        method = msg.get("method")
        if LOG and "id" in msg:
            with open(LOG, "a", encoding="utf-8") as fh:
                fh.write(str(method) + "\n")
        if method == "initialize":
            if MODE == "hang-init":
                continue  # never answered: the adapter deadline must fire
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {"capabilities": {
                "definitionProvider": True, "hoverProvider": True}}})
        elif method == "textDocument/didOpen":
            opened_uri = msg["params"]["textDocument"]["uri"]
            if MODE == "warm":
                send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                      "params": {"uri": opened_uri, "diagnostics": []}})
        elif method in ("textDocument/definition", "textDocument/hover",
                        "textDocument/references") and "id" in msg:
            if MODE != "warm":
                continue  # queued behind the unfinished project load, forever
            if method == "textDocument/hover":
                send({"jsonrpc": "2.0", "id": msg["id"],
                      "result": {"contents": {"value": "class Model"}}})
            else:
                sibling = opened_uri.rsplit("/", 1)[0] + "/Model.cs"
                loc = {"uri": sibling, "range": {"start": {"line": 1, "character": 15},
                                                 "end": {"line": 1, "character": 20}}}
                send({"jsonrpc": "2.0", "id": msg["id"], "result": [loc]})
        elif "id" in msg:
            send({"jsonrpc": "2.0", "id": msg["id"], "result": None})


if __name__ == "__main__":
    sys.exit(main())
