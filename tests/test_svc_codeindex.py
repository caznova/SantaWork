"""Code Index tab: svc_codeindex handlers against a fake MCP endpoint (real handlers, real HTTP, real dispatch)."""
from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from pathlib import Path

# server.py creates ~/.santaclaude/events.db at import; point HOME at a throwaway dir first. HOME is restored
# right after (and only re-pointed per test) so other test modules that read Path.home() keep their own temp HOME.
_tmp_home = tempfile.TemporaryDirectory()
_prev_home = os.environ.get("HOME")
os.environ["HOME"] = _tmp_home.name

SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
spec = importlib.util.spec_from_file_location("dashboard_server_ci", SERVER)
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)
ci = srv.svc_codeindex
if _prev_home is not None:
    os.environ["HOME"] = _prev_home

TOKEN = "test-admin-token-xyz"

STATUS_READY = {
    "project_id": "santaclaude", "worktree_id": "main", "ready_generation": "812b7b828eca4ef5",
    "ready": {"generation": "812b7b828eca4ef5", "branch": "main",
              "base_commit": "c0789e7cf84bb735592daf08dc7e0bb38cca3bfe", "source_instance": "operator-mac",
              "published": 1791156488.7, "seq": 201, "mirror": "/secret/mirror/path"},
    "state": "ready", "pending_generation": None, "last_error": None,
    "semantic_matches_structural": True,
    "structural_counts": {"files": 518, "symbols": 3459, "edges": 33622},
    "structural_capabilities": {"python": "ast", "swift": "tree_sitter", "tree_sitter_error": None,
                                "grammar_errors": None, "extraction_version": 3},
    "embedding_job": {"status": "ready", "stats": {"points_total": 4328}},
    "supported_modes": ["auto", "structural", "semantic", "hybrid"],
    "adaptive": {"huge": "x" * 5000},
}
STATUS_EMPTY = {"project_id": "alpha", "worktree_id": "main", "ready_generation": None, "ready": None,
                "state": "empty"}


def tool_text(payload, is_error=False):
    res = {"content": [{"type": "text", "text": payload if isinstance(payload, str) else json.dumps(payload)}]}
    if is_error:
        res["isError"] = True
    return {"jsonrpc": "2.0", "id": 1, "result": res}


def watcher_plist(agents: Path, home: Path, label: str, project_id: str, worktree_id: str) -> Path:
    config = home / ".santaclaude" / "code-index" / (label + ".json")
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"project_id": project_id, "worktree_id": worktree_id}))
    plist = agents / (label + ".plist")
    plist.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments":
                                     ["python", "code_index_sync.py", "watch", "--config", str(config)]}))
    return plist


class FakeIndex(BaseHTTPRequestHandler):
    calls: list = []
    health_status = 200
    delete_status = 200

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            return self._send(self.health_status, {"ok": True, "service": "code-index", "transport": "json-rpc-fake"})
        self._send(404, {"detail": "nope"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        params = body.get("params") or {}
        name, args = params.get("name"), params.get("arguments") or {}
        FakeIndex.calls.append({"name": name, "args": args, "auth": self.headers.get("Authorization"),
                                "method": body.get("method"), "path": self.path, "body": body})
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            return self._send(401, {"detail": "bad token"})
        if self.path == "/api/v1/admin/delete_project":
            if self.delete_status != 200:
                return self._send(self.delete_status, {"detail": "delete failed"})
            return self._send(200, {"deleted": True, "project_id": body["project_id"],
                                    "worktree_id": body["worktree_id"], "collections_dropped": ["c1"],
                                    "collections_failed": [], "mirror_removed": True,
                                    "state_removed": True, "staging_removed": True})
        if name == "list_projects":
            return self._send(200, tool_text([{"project_id": "alpha", "worktree_id": "main"},
                                              {"project_id": "santaclaude", "worktree_id": "main"},
                                              {"project_id": "broken", "worktree_id": "main"}]))
        if name == "index_status":
            if args["project_id"] == "broken":
                return self._send(200, tool_text("ERROR 500: boom", is_error=True))
            return self._send(200, tool_text(STATUS_READY if args["project_id"] == "santaclaude" else STATUS_EMPTY))
        if name == "search_code":
            if args["project_id"] == "busy":
                return self._send(200, tool_text('{"status": "busy", "retry": true, "detail": "embedding worker busy"}',
                                                 is_error=True))
            if args["project_id"] == "alpha":
                return self._send(200, tool_text("ERROR 409: no structural snapshot for this project/worktree yet",
                                                 is_error=True))
            return self._send(200, tool_text({"mode_used": args["mode"], "generation": "812b7b828eca4ef5",
                                              "branch": "main", "semantic_matches_structural": True,
                                              "results": [{"source": "structural", "match": "symbol",
                                                           "path": "dashboard/server.py", "name": "svc_dispatch",
                                                           "kind": "function", "start_line": 46, "end_line": 57,
                                                           "snippet": "def svc_dispatch(...):" + "y" * 1000}]}))
        if name == "lsp_status":
            return self._send(200, tool_text({"generation": "g1", "lifecycle": "one-shot",
                                              "backends": {"python": {"installed": True, "limitation": "long"},
                                                           "csharp": {"installed": False, "version": "0.28",
                                                                      "paths": {"dotnet": "/x"}}}}))
        if body.get("method") == "rpc_error":
            return self._send(200, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "nope"}})
        self._send(200, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": f"unknown tool {name}"}})


class CodeIndexTabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeIndex)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self) -> None:
        self.prev_home = os.environ.get("HOME")
        os.environ["HOME"] = _tmp_home.name
        tok = Path.home() / ".code-index" / "admin.token"
        tok.parent.mkdir(parents=True, exist_ok=True)
        tok.write_text(TOKEN + "\n")
        self.agents = tempfile.TemporaryDirectory()
        watcher_plist(Path(self.agents.name), Path(self.agents.name),
                      "io.santaclaude.codeindex.watcher.santaclaude", "santaclaude", "main")
        watcher_plist(Path(self.agents.name), Path(self.agents.name),
                      "io.santaclaude.codeindex.watcher.unloaded", "unloaded", "main")
        self.saved = (ci.CODE_INDEX_URL, ci.LAUNCH_AGENTS, ci._launchctl_list)
        ci.CODE_INDEX_URL = self.url
        ci.LAUNCH_AGENTS = Path(self.agents.name)
        ci._launchctl_list = lambda: ("PID\tStatus\tLabel\n15533\t0\tio.santaclaude.codeindex.watcher.santaclaude\n"
                                      "-\t78\tio.santaclaude.codeindex.watcher.demoapp\n913\t0\tai.codeindex.beta-mac\n")
        with ci._cache_lock:
            ci._cache.clear()
        FakeIndex.calls = []
        FakeIndex.health_status = 200
        FakeIndex.delete_status = 200

    def tearDown(self) -> None:
        ci.CODE_INDEX_URL, ci.LAUNCH_AGENTS, ci._launchctl_list = self.saved
        self.agents.cleanup()
        if self.prev_home is not None:
            os.environ["HOME"] = self.prev_home

    def get(self, sub: str, **q):
        return srv.svc_dispatch("GET", "/api/svc/codeindex/" + sub, {k: [v] for k, v in q.items()})

    def post(self, project_id="scratch-test", worktree_id="main", confirm="scratch-test/main"):
        return srv.svc_dispatch("POST", "/api/svc/codeindex/delete_project",
                                {"project_id": project_id, "worktree_id": worktree_id, "confirm": confirm})

    def test_overview_calls_tools_with_auth_and_shapes_cards(self) -> None:
        code, d = self.get("overview")
        self.assertEqual(code, 200)
        names = [(c["name"], c["args"].get("project_id")) for c in FakeIndex.calls]
        self.assertEqual(names[0], ("list_projects", None))
        self.assertEqual(sorted(n for n in names[1:]),
                         [("index_status", "alpha"), ("index_status", "broken"), ("index_status", "santaclaude")])
        for c in FakeIndex.calls:
            self.assertEqual((c["path"], c["method"], c["auth"]), ("/mcp", "tools/call", "Bearer " + TOKEN))
            if c["name"] == "index_status":
                self.assertEqual(c["args"]["worktree_id"], "main")

        self.assertTrue(d["upstream"]["ok"])
        self.assertEqual(d["upstream"]["transport"], "json-rpc-fake")
        self.assertIsInstance(d["upstream"]["latency_ms"], float)

        cards = {c["project_id"]: c for c in d["projects"]}
        self.assertEqual(d["projects"][0]["project_id"], "santaclaude")  # ready first
        sc = cards["santaclaude"]
        self.assertEqual((sc["state"], sc["ready_generation"], sc["branch"], sc["base_commit"], sc["seq"]),
                         ("ready", "812b7b828eca4ef5", "main", "c0789e7cf8", 201))
        self.assertEqual((sc["files"], sc["symbols"], sc["edges"]), (518, 3459, 33622))
        self.assertIs(sc["semantic_matches_structural"], True)
        self.assertEqual(sc["caps"], {"python": "ast", "swift": "tree_sitter", "extraction_version": 3})
        self.assertEqual(sc["embedding"], {"status": "ready", "points": 4328})
        self.assertEqual(sc["watcher"], {"label": "io.santaclaude.codeindex.watcher.santaclaude", "loaded": True,
                                         "pid": 15533})
        self.assertEqual(cards["alpha"]["state"], "empty")
        self.assertIsNone(cards["alpha"]["watcher"])
        self.assertIn("ERROR 500: boom", cards["broken"]["error"])
        self.assertNotIn("adaptive", sc)  # big upstream blobs are not forwarded

        watchers = {w["label"]: w for w in d["watchers"]}
        self.assertNotIn("ai.codeindex.beta-mac", watchers)
        self.assertEqual(watchers["io.santaclaude.codeindex.watcher.demoapp"],
                         {"label": "io.santaclaude.codeindex.watcher.demoapp", "project": "demoapp", "loaded": True,
                          "plist": False, "pid": None, "last_exit": "78"})
        self.assertEqual(watchers["io.santaclaude.codeindex.watcher.unloaded"]["loaded"], False)

        blob = json.dumps(d)
        self.assertNotIn(TOKEN, blob)
        self.assertNotIn("/secret/mirror/path", blob)

    def test_overview_is_cached_unless_fresh(self) -> None:
        self.get("overview")
        n = len(FakeIndex.calls)
        self.get("overview")
        self.assertEqual(len(FakeIndex.calls), n)
        self.get("overview", fresh="1")
        self.assertEqual(len(FakeIndex.calls), 2 * n)

    def test_overview_reports_upstream_down_without_raising(self) -> None:
        ci.CODE_INDEX_URL = "http://127.0.0.1:9"  # nothing listens on discard port
        code, d = self.get("overview")
        self.assertEqual(code, 200)
        self.assertFalse(d["upstream"]["ok"])
        self.assertIn("unreachable", d["upstream"]["error"])
        self.assertIn("unreachable", d["list_error"])
        self.assertEqual(d["projects"], [])

    def test_bad_token_passes_through_as_401_without_leaking(self) -> None:
        (Path.home() / ".code-index" / "admin.token").write_text("wrong-token")
        code, d = self.get("search", project_id="santaclaude", q="svc_dispatch")
        self.assertEqual(code, 401)
        self.assertIn("bad token", d["message"])
        self.assertNotIn("wrong-token", json.dumps(d))

    def test_search_arguments_and_result_shape(self) -> None:
        code, d = self.get("search", project_id="santaclaude", worktree_id="main", q="svc_dispatch",
                           mode="semantic", limit="999")
        self.assertEqual(code, 200)
        call = FakeIndex.calls[-1]
        self.assertEqual(call["name"], "search_code")
        self.assertEqual(call["args"], {"project_id": "santaclaude", "worktree_id": "main", "query": "svc_dispatch",
                                        "mode": "semantic", "limit": 50})
        self.assertEqual(call["auth"], "Bearer " + TOKEN)
        self.assertEqual(d["mode_used"], "semantic")
        r = d["results"][0]
        self.assertEqual((r["path"], r["line"], r["end_line"], r["name"], r["kind"]),
                         ("dashboard/server.py", 46, 57, "svc_dispatch", "function"))
        self.assertLessEqual(len(r["snippet"]), 401)

    def test_search_defaults_to_structural(self) -> None:
        self.get("search", project_id="santaclaude", q="x")
        self.assertEqual(FakeIndex.calls[-1]["args"]["mode"], "structural")
        self.assertEqual(FakeIndex.calls[-1]["args"]["limit"], 20)

    def test_search_tool_error_status_passthrough(self) -> None:
        code, d = self.get("search", project_id="alpha", q="x")
        self.assertEqual(code, 409)
        self.assertEqual(d["status"], "error")
        self.assertIn("no structural snapshot", d["message"])

    def test_search_busy_embedding_worker_is_503(self) -> None:
        code, d = self.get("search", project_id="busy", q="natural language", mode="semantic")
        self.assertEqual(code, 503)
        self.assertIn("embedding worker busy", d["message"])

    def test_search_validation(self) -> None:
        self.assertEqual(self.get("search", q="x")[0], 400)
        self.assertEqual(self.get("search", project_id="santaclaude")[0], 400)
        self.assertEqual(self.get("search", project_id="santaclaude", q="x", mode="evil")[0], 400)
        self.assertEqual(self.get("search", project_id="santaclaude", q="x", limit="abc")[0], 400)
        self.assertEqual(FakeIndex.calls, [])

    def test_lsp_shape(self) -> None:
        code, d = self.get("lsp", project_id="santaclaude")
        self.assertEqual(code, 200)
        self.assertEqual(FakeIndex.calls[-1]["args"], {"project_id": "santaclaude", "worktree_id": "main"})
        self.assertEqual(d["backends"], {"python": {"installed": True, "version": None, "build_context": None},
                                         "csharp": {"installed": False, "version": "0.28", "build_context": None}})

    def test_overview_shows_legacy_watcher_for_project(self) -> None:
        label = "ai.codeindex.alpha-mac"
        watcher_plist(ci.LAUNCH_AGENTS, Path(self.agents.name), label, "alpha", "main")
        code, d = self.get("overview")
        self.assertEqual(code, 200)
        card = next(c for c in d["projects"] if c["project_id"] == "alpha")
        self.assertEqual(card["watcher"], {"label": label, "loaded": False, "pid": None})

    def test_overview_matches_watchers_by_project_and_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            ci.LAUNCH_AGENTS = Path(home) / "Library" / "LaunchAgents"
            ci.LAUNCH_AGENTS.mkdir(parents=True)
            main_label = "io.santaclaude.codeindex.watcher.santaclaude"
            feature_label = "ai.codeindex.santaclaude-feature"
            watcher_plist(ci.LAUNCH_AGENTS, Path(home), main_label, "santaclaude", "main")
            watcher_plist(ci.LAUNCH_AGENTS, Path(home), feature_label, "santaclaude", "feature")
            ci._launchctl_list = lambda: (f"PID\tStatus\tLabel\n17\t0\t{main_label}\n18\t0\t{feature_label}\n")

            def rpc(name, args, timeout=8):
                if name == "list_projects":
                    return [{"project_id": "santaclaude", "worktree_id": wt} for wt in ("main", "feature")]
                return STATUS_READY

            with patch.object(ci, "_rpc", side_effect=rpc):
                code, data = self.get("overview", fresh="1")
            self.assertEqual(code, 200)
            cards = {card["worktree_id"]: card for card in data["projects"]}
            self.assertEqual(cards["main"]["watcher"]["label"], main_label)
            self.assertEqual(cards["feature"]["watcher"]["label"], feature_label)

    def test_delete_non_main_stops_matching_watcher_only(self) -> None:
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            token = Path(home) / ".code-index" / "admin.token"
            token.parent.mkdir(parents=True)
            token.write_text(TOKEN)
            ci.LAUNCH_AGENTS = Path(home) / "Library" / "LaunchAgents"
            ci.LAUNCH_AGENTS.mkdir(parents=True)
            main = watcher_plist(ci.LAUNCH_AGENTS, Path(home),
                                 "io.santaclaude.codeindex.watcher.scratch-test", "scratch-test", "main")
            feature = watcher_plist(ci.LAUNCH_AGENTS, Path(home),
                                    "ai.codeindex.scratch-test-feature", "scratch-test", "feature")
            original_feature = feature.read_bytes()
            with patch.object(ci.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                code, data = self.post(worktree_id="feature", confirm="scratch-test/feature")
            self.assertEqual(code, 200)
            self.assertEqual([call.args[0][-1] for call in run.call_args_list], [str(feature)])
            self.assertTrue(main.exists())
            self.assertFalse(feature.exists())
            self.assertEqual(Path(data["watcher"]["plist_backup"]).read_bytes(), original_feature)
            self.assertEqual(data["watcher"]["unverified"], [])

    def test_delete_finds_new_style_worktree_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            token = Path(home) / ".code-index" / "admin.token"
            token.parent.mkdir(parents=True)
            token.write_text(TOKEN)
            ci.LAUNCH_AGENTS = Path(home) / "Library" / "LaunchAgents"
            ci.LAUNCH_AGENTS.mkdir(parents=True)
            main = watcher_plist(ci.LAUNCH_AGENTS, Path(home),
                                 "io.santaclaude.codeindex.watcher.scratch-test", "scratch-test", "main")
            feature = watcher_plist(ci.LAUNCH_AGENTS, Path(home),
                                    "io.santaclaude.codeindex.watcher.scratch-test.feature", "scratch-test", "feature")
            with patch.object(ci.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                code, data = self.post(worktree_id="feature", confirm="scratch-test/feature")
            self.assertEqual(code, 200)
            self.assertEqual([call.args[0][-1] for call in run.call_args_list], [str(feature)])
            self.assertTrue(main.exists())
            self.assertFalse(feature.exists())
            self.assertEqual(data["watcher"]["label"], feature.stem)

    def test_delete_skips_unverifiable_watcher_and_reports_it(self) -> None:
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            token = Path(home) / ".code-index" / "admin.token"
            token.parent.mkdir(parents=True)
            token.write_text(TOKEN)
            ci.LAUNCH_AGENTS = Path(home) / "Library" / "LaunchAgents"
            ci.LAUNCH_AGENTS.mkdir(parents=True)
            label = "io.santaclaude.codeindex.watcher.scratch-test"
            plist = ci.LAUNCH_AGENTS / (label + ".plist")
            plist.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments":
                                             ["python", "watch", "--config", str(Path(home) / "missing.json")]}))
            with patch.object(ci.subprocess, "run") as run:
                code, data = self.post()
            self.assertEqual(code, 200)
            self.assertTrue(plist.exists())
            run.assert_not_called()
            self.assertFalse(data["watcher"]["stopped"])
            self.assertEqual(data["watcher"]["unverified"], [label])
            self.assertEqual(len(FakeIndex.calls), 1)

    def test_delete_skips_malformed_plist_and_reports_it(self) -> None:
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            token = Path(home) / ".code-index" / "admin.token"
            token.parent.mkdir(parents=True)
            token.write_text(TOKEN)
            ci.LAUNCH_AGENTS = Path(home) / "Library" / "LaunchAgents"
            ci.LAUNCH_AGENTS.mkdir(parents=True)
            label = "io.santaclaude.codeindex.watcher.scratch-test"
            plist = ci.LAUNCH_AGENTS / (label + ".plist")
            plist.write_text("<plist><dict><key>ProgramArguments</key><array>")
            with patch.object(ci.subprocess, "run") as run:
                code, data = self.post()
            self.assertEqual(code, 200)
            self.assertTrue(plist.exists())
            run.assert_not_called()
            self.assertEqual(data["watcher"]["unverified"], [label])

    def test_delete_uses_long_timeout_and_warns_when_server_may_still_be_deleting(self) -> None:
        with patch.object(ci, "svc_json", side_effect=ci.ServiceError(502, "request timed out")) as request:
            code, data = self.post()
        self.assertEqual(request.call_args.kwargs["timeout"], 120)
        self.assertEqual(code, 502)
        self.assertIn("may still be completing on the server", data["message"])

    def test_delete_requires_exact_confirmation_and_safe_ids(self) -> None:
        for project_id, worktree_id, confirm in (("scratch-test", "main", "wrong"),
                                                 ("../scratch-test", "main", "../scratch-test/main"),
                                                 ("scratch-test", "a/b", "scratch-test/a/b"),
                                                 ("", "main", "/main"),
                                                 ("scratch-test", "", "scratch-test/")):
            with self.subTest(project_id=project_id, worktree_id=worktree_id, confirm=confirm):
                code, _ = self.post(project_id, worktree_id, confirm)
                self.assertEqual(code, 400)
        self.assertEqual(FakeIndex.calls, [])

    def test_delete_calls_admin_endpoint_and_returns_service_result(self) -> None:
        code, d = self.post()
        self.assertEqual(code, 200)
        self.assertEqual(len(FakeIndex.calls), 1)
        call = FakeIndex.calls[0]
        self.assertEqual((call["path"], call["auth"]),
                         ("/api/v1/admin/delete_project", "Bearer " + TOKEN))
        self.assertEqual(call["body"], {"project_id": "scratch-test", "worktree_id": "main"})
        self.assertEqual((d["status"], d["project_id"], d["worktree_id"]),
                         ("ok", "scratch-test", "main"))
        self.assertEqual(d["service"]["collections_dropped"], ["c1"])
        self.assertEqual(d["watcher"], {"found": False, "label": None, "stopped": False,
                                        "plist_backup": None, "unverified": []})
        self.assertNotIn(TOKEN, json.dumps(d))

    def test_delete_missing_admin_token_does_not_stop_watcher(self) -> None:
        (Path.home() / ".code-index" / "admin.token").unlink()
        plist = ci.LAUNCH_AGENTS / "io.santaclaude.codeindex.watcher.scratch-test.plist"
        plist.write_text("x")
        with patch.object(ci.subprocess, "run") as launchctl:
            code, d = self.post()
        self.assertEqual(code, 503)
        self.assertIn("admin token missing", d["message"])
        self.assertTrue(plist.exists())
        launchctl.assert_not_called()
        self.assertEqual(FakeIndex.calls, [])

    def test_delete_maps_service_errors(self) -> None:
        for status, message in ((404, "not indexed"), (409, "indexing in progress"), (403, "403")):
            with self.subTest(status=status):
                FakeIndex.delete_status = status
                code, d = self.post()
                self.assertEqual(code, status)
                self.assertIn(message, d["message"])
        ci.CODE_INDEX_URL = "http://127.0.0.1:9"
        code, d = self.post()
        self.assertEqual(code, 502)
        self.assertIn("unreachable", d["message"])

    def test_delete_stops_and_backs_up_only_target_watcher(self) -> None:
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            token = Path(home) / ".code-index" / "admin.token"
            token.parent.mkdir(parents=True)
            token.write_text(TOKEN)
            ci.LAUNCH_AGENTS = Path(home) / "Library" / "LaunchAgents"
            ci.LAUNCH_AGENTS.mkdir(parents=True)
            label = "io.santaclaude.codeindex.watcher.scratch-test"
            plist = watcher_plist(ci.LAUNCH_AGENTS, Path(home), label, "scratch-test", "main")
            original = plist.read_bytes()
            other = watcher_plist(ci.LAUNCH_AGENTS, Path(home),
                                  "io.santaclaude.codeindex.watcher.other", "other", "main")
            calls = []

            def launchctl(args, **kwargs):
                calls.append(args)
                self.assertTrue(plist.exists())  # bootout happens before the move
                return subprocess.CompletedProcess(args, 0, "", "")

            with patch.object(ci.subprocess, "run", side_effect=launchctl):
                code, d = self.post()
            self.assertEqual(code, 200)
            self.assertEqual(calls, [["launchctl", "bootout", f"gui/{os.getuid()}", str(plist)]])
            backup = Path(d["watcher"]["plist_backup"])
            self.assertEqual(backup.parent.parent, Path(home) / ".code-index")
            self.assertTrue(backup.parent.name.startswith("backup_removed_"))
            self.assertEqual(backup.read_bytes(), original)
            self.assertFalse(plist.exists())
            self.assertTrue(other.exists())
            self.assertEqual(d["watcher"]["label"], label)
            self.assertTrue(d["watcher"]["found"])
            self.assertTrue(d["watcher"]["stopped"])

    def test_delete_stops_multiple_matching_watchers_without_touching_prefix_neighbor(self) -> None:
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            token = Path(home) / ".code-index" / "admin.token"
            token.parent.mkdir(parents=True)
            token.write_text(TOKEN)
            ci.LAUNCH_AGENTS = Path(home) / "Library" / "LaunchAgents"
            ci.LAUNCH_AGENTS.mkdir(parents=True)
            primary = watcher_plist(ci.LAUNCH_AGENTS, Path(home),
                                    "io.santaclaude.codeindex.watcher.scratch-test", "scratch-test", "main")
            legacy = watcher_plist(ci.LAUNCH_AGENTS, Path(home),
                                   "ai.codeindex.scratch-test-mac", "scratch-test", "main")
            neighbor = watcher_plist(ci.LAUNCH_AGENTS, Path(home),
                                     "ai.codeindex.scratch-testing-mac", "scratch-testing", "main")
            primary_bytes, legacy_bytes = primary.read_bytes(), legacy.read_bytes()
            with patch.object(ci.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                code, d = self.post()
            self.assertEqual(code, 200)
            self.assertEqual(run.call_count, 2)
            self.assertEqual({call.args[0][-1] for call in run.call_args_list}, {str(primary), str(legacy)})
            self.assertEqual(Path(d["watcher"]["plist_backup"]).read_bytes(), primary_bytes)
            self.assertEqual(Path(d["watcher"]["additional"][0]["plist_backup"]).read_bytes(), legacy_bytes)
            self.assertFalse(primary.exists())
            self.assertFalse(legacy.exists())
            self.assertTrue(neighbor.exists())

    def test_delete_service_failure_reports_stopped_watcher_backup(self) -> None:
        label = "ai.codeindex.scratch-test-mac"
        plist = watcher_plist(ci.LAUNCH_AGENTS, Path(self.agents.name), label, "scratch-test", "main")
        original = plist.read_bytes()
        FakeIndex.delete_status = 409
        with patch.object(ci.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            code, d = self.post()
        self.assertEqual(code, 409)
        self.assertIn("indexing in progress", d["message"])
        self.assertTrue(d["watcher"]["stopped"])
        self.assertEqual(d["watcher"]["label"], label)
        self.assertEqual(Path(d["watcher"]["plist_backup"]).read_bytes(), original)
        self.assertFalse(plist.exists())
        self.assertEqual(len(FakeIndex.calls), 1)

    def test_delete_invalidates_overview_cache(self) -> None:
        self.get("overview")
        self.get("search", project_id="santaclaude", q="x")
        before = len(FakeIndex.calls)
        self.assertEqual(self.post()[0], 200)
        self.get("overview")
        self.get("search", project_id="santaclaude", q="x")
        self.assertEqual(len(FakeIndex.calls), before * 2 + 1)

    def test_delete_rejects_duplicate_project_while_first_request_is_active(self) -> None:
        entered, resume = threading.Event(), threading.Event()
        real_svc_json = ci.svc_json
        calls = []

        def delayed_delete(url, *args, **kwargs):
            calls.append(url)
            entered.set()
            self.assertTrue(resume.wait(3))
            return real_svc_json(url, *args, **kwargs)

        results = []
        with patch.object(ci, "svc_json", side_effect=delayed_delete):
            thread = threading.Thread(target=lambda: results.append(self.post()))
            thread.start()
            try:
                self.assertTrue(entered.wait(3))
                code, d = self.post(worktree_id="other", confirm="scratch-test/other")
                self.assertEqual(code, 409)
                self.assertIn("already in progress", d["message"])
            finally:
                resume.set()
                thread.join(3)
        self.assertEqual(results[0][0], 200)
        self.assertEqual(len(calls), 1)

    def test_delete_does_not_overwrite_existing_backup(self) -> None:
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            token = Path(home) / ".code-index" / "admin.token"
            token.parent.mkdir(parents=True)
            token.write_text(TOKEN)
            ci.LAUNCH_AGENTS = Path(home) / "Library" / "LaunchAgents"
            ci.LAUNCH_AGENTS.mkdir(parents=True)
            plist = watcher_plist(ci.LAUNCH_AGENTS, Path(home),
                                  "io.santaclaude.codeindex.watcher.scratch-test", "scratch-test", "main")
            current = plist.read_bytes()
            backup = token.parent / ("backup_removed_" + ci.time.strftime("%Y%m%d")) / plist.name
            backup.parent.mkdir()
            backup.write_text("previous")
            with patch.object(ci.subprocess, "run") as launchctl:
                code, d = self.post()
            self.assertEqual(code, 409)
            self.assertIn(str(backup), d["message"])
            self.assertEqual(backup.read_text(), "previous")
            self.assertEqual(plist.read_bytes(), current)
            launchctl.assert_not_called()
            self.assertEqual(FakeIndex.calls, [])

    def test_unknown_sub_and_post_are_404(self) -> None:
        self.assertEqual(self.get("nope")[0], 404)
        self.assertEqual(srv.svc_dispatch("POST", "/api/svc/codeindex/restart", {"service": "x"})[0], 404)


if __name__ == "__main__":
    unittest.main()
