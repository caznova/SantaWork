"""End-to-end tests for BuiltinCodeIndex LSP status, read-only LSP tools, and MCP parity."""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASH = ROOT / "dashboard"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(DASH) not in sys.path:
    sys.path.insert(0, str(DASH))

import svc_codeindex  # noqa: E402
import svc_common  # noqa: E402


def test_builtin_codeindex_lsp_status_and_mcp_tools(tmp_path, monkeypatch):
    home = tmp_path / "santawork_home"
    home.mkdir()
    monkeypatch.setenv("SANTAWORK_HOME", str(home))
    monkeypatch.setattr(svc_common, "_central_manager", None)
    svc_common._central_managers.clear()
    svc_codeindex._cache.clear()

    mgr = svc_common.get_central_manager()
    mgr.watcher.temp_prefixes = []
    try:
        repo = tmp_path / "lsp_repo"
        repo.mkdir()
        (repo / "helper.py").write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")
        (repo / "caller.py").write_text(
            "from helper import greet\n\ndef run() -> str:\n    return greet('aof')\n",
            encoding="utf-8",
        )
        mgr.watcher.add_folder(str(repo), project_id="lsp_repo", index_now=True, async_index=False)

        # 1. Dashboard /api/svc/codeindex/lsp route works against built-in Central Code Index
        code_lsp, lsp_res = svc_codeindex.handle_get("lsp", {"project_id": ["lsp_repo"], "worktree_id": ["main"]})
        assert code_lsp == 200, lsp_res
        assert lsp_res["project_id"] == "lsp_repo"
        assert set(lsp_res["backends"]).issuperset({"swift", "typescript", "python", "csharp", "rust"})
        for b in lsp_res["backends"].values():
            assert isinstance(b["installed"], bool)
            assert "build_context" in b

        # 2. MCP tools: tools/list, search_symbols, read_source, dependencies, references, lsp_status
        _, listed = mgr.handle_http("code-index", "POST", "/mcp", {}, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tool_names = {t["name"] for t in listed["result"]["tools"]}
        assert {"lsp_status", "lsp_definition", "lsp_references", "lsp_hover",
                "search_symbols", "read_source", "references", "dependencies"}.issubset(tool_names)

        def mcp_call(name: str, arguments: dict) -> dict:
            code, payload = mgr.handle_http("code-index", "POST", "/mcp", {}, {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            assert code == 200 and "error" not in payload, payload
            assert not payload["result"].get("isError"), payload
            return json.loads(payload["result"]["content"][0]["text"])

        syms = mcp_call("search_symbols", {"project_id": "lsp_repo", "worktree_id": "main", "name": "greet"})
        assert syms["total"] == 1 and syms["results"][0]["path"] == "helper.py"

        src = mcp_call("read_source", {"project_id": "lsp_repo", "worktree_id": "main",
                                       "path": "caller.py", "start_line": 1, "end_line": 4})
        assert "return greet('aof')" in src["content"]
        assert len(src["file_sha256"]) == 64

        deps = mcp_call("dependencies", {"project_id": "lsp_repo", "worktree_id": "main", "path": "caller.py"})
        assert any(d["target"] == "helper" for d in deps["dependencies"]), deps

        refs = mcp_call("references", {"project_id": "lsp_repo", "worktree_id": "main", "target": "greet"})
        assert any(r["path"] == "caller.py" and r["edge_kind"] == "call" for r in refs["references"]), refs

        # 3. Remote peer delta-sync persists mirror files so read_source works without a local watched folder
        _, begin = mgr.handle_http("code-index", "POST", "/sync/begin", {}, {
            "project_id": "remote_only", "worktree_id": "main",
        })
        gen = begin["generation"]
        remote_body = "export function ping(): number {\n  return 42;\n}\n"
        mgr.handle_http("code-index", "POST", "/sync/files", {}, {
            "generation": gen,
            "files": [{"path": "src/ping.ts", "content_b64": base64.b64encode(remote_body.encode()).decode()}],
        })
        mgr.handle_http("code-index", "POST", "/sync/commit", {}, {
            "generation": gen, "manifest": {"files": {"src/ping.ts": "deadbeef"}},
        })
        remote_src = mcp_call("read_source", {"project_id": "remote_only", "worktree_id": "main",
                                              "path": "src/ping.ts", "start_line": 1, "end_line": 5})
        assert "return 42;" in remote_src["content"]

        # 4. End-to-end lsp_definition & lsp_hover through BuiltinCodeIndex -> lsp_adapter snapshot
        from dashboard.central.builtin_codeindex import _load_lsp_modules

        lsp_adapter, _, _ = _load_lsp_modules(home)
        fake_lsp = ROOT / "tests" / "fake_ts_lsp.py"
        mod_ts = "import { helper } from './helpers';\nconst x = helper();\n"
        helpers_ts = "export function helper(): number {\n  return 1;\n}\n"
        _, begin2 = mgr.handle_http("code-index", "POST", "/sync/begin", {}, {
            "project_id": "ts_lsp", "worktree_id": "main",
        })
        gen2 = begin2["generation"]
        mgr.handle_http("code-index", "POST", "/sync/files", {}, {
            "generation": gen2,
            "files": [
                {"path": "src/mod.ts", "content_b64": base64.b64encode(mod_ts.encode()).decode()},
                {"path": "src/helpers.ts", "content_b64": base64.b64encode(helpers_ts.encode()).decode()},
            ],
        })
        mgr.handle_http("code-index", "POST", "/sync/commit", {}, {
            "generation": gen2,
            "manifest": {"files": {"src/mod.ts": "a", "src/helpers.ts": "b"}},
        })
        saved_cmd = lsp_adapter.LSP_SERVERS["typescript"]["cmd"]
        lsp_adapter.LSP_SERVERS["typescript"]["cmd"] = [sys.executable, str(fake_lsp)]
        try:
            defn = mcp_call("lsp_definition", {
                "project_id": "ts_lsp", "worktree_id": "main",
                "path": "src/mod.ts", "line": 2, "col_utf16": 10,
            })
            assert defn["count"] == 1 and defn["definitions"][0]["path"] == "src/helpers.ts"
            hov = mcp_call("lsp_hover", {
                "project_id": "ts_lsp", "worktree_id": "main",
                "path": "src/mod.ts", "line": 2, "col_utf16": 10,
            })
            assert hov["hover_available"] is True and "function helper(): number" in hov["hover"]["value"]
        finally:
            lsp_adapter.LSP_SERVERS["typescript"]["cmd"] = saved_cmd
    finally:
        svc_common._central_managers.clear()
        svc_codeindex._cache.clear()
