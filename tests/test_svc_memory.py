"""Memory tab (dashboard/svc_memory.py) against a fake worker-memory gateway.

Exercises the real handlers through server.py's svc_dispatch router: request paths + auth header sent upstream,
aggregation of the overview, filtering, caching, write proxying and upstream-error status passthrough.
"""
from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# server.py creates ~/.santaclaude/events.db at import; point HOME at a throwaway dir first. Restore it right
# after: other test modules (test_dashboard_profiler) loaded server.py with their own HOME and read it at call time.
_tmp_home = tempfile.TemporaryDirectory()
_prev_home = os.environ.get("HOME")
os.environ["HOME"] = _tmp_home.name
try:
    SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
    spec = importlib.util.spec_from_file_location("dashboard_server_svc_memory", SERVER)
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)
finally:
    if _prev_home is not None:
        os.environ["HOME"] = _prev_home
mem = srv.svc_memory

TOKEN = "test-token-not-real"


def m(mid, scope, project, kind, text, ts, **kw):
    return dict(mem_id=mid, scope=scope, project=project, kind=kind, text=text, status="approved", revision=1,
                lineage_id="lin_" + mid, source_host="h", source_role="r", approved_by="adm", updated_at=ts, **kw)


LISTS = {
    "shared": [m("mem_s1", "shared", None, "fact", "Tailscale port is 19642", 10),
               m("mem_s2", "shared", None, "preference", "operator prefers Thai", 20)],
    "alpha": [m("mem_a1", "project", "alpha", "decision", "Alpha uses SQLite", 30)],
    "beta": [m("mem_b1", "project", "beta", "fact", "Beta port 8080", 5)],
    "gamma": [m("mem_g1", "project", "gamma", "fact", "gamma project works", 7)],
}
PENDING = [dict(m("mem_p1", "project", "alpha", "fact", "pending Alpha proposal", 40), status="pending")]
UNPUB = [m("mem_u1", "project", "alpha", "fact", "approved but unindexed", 50)]
AUDIT = [
    {"id": 9, "ts": 90, "actor_host": "controller", "actor_role": "admin", "actor_kind": "admin", "project": None,
     "action": "memory.delete", "target": "mem_x", "ok": 1, "detail": None},
    {"id": 8, "ts": 80, "actor_host": "controller", "actor_role": "admin", "actor_kind": "admin", "project": "beta",
     "action": "memory.update", "target": "mem_y", "ok": 0, "detail": None},
    {"id": 7, "ts": 70, "actor_host": "controller", "actor_role": "admin", "actor_kind": "admin", "project": None,
     "action": "memory.reject", "target": "mem_z", "ok": 1, "detail": None},
    {"id": 6, "ts": 60, "actor_host": "w1", "actor_role": "chat", "actor_kind": "run", "project": None,
     "action": "memory.propose", "target": "mem_s2", "ok": 0, "detail": None},
]


class FakeGateway(BaseHTTPRequestHandler):
    calls: list = []
    fail: dict = {}  # path -> status

    def log_message(self, *a):
        pass

    def _send(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, method):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n)) if n else None
        FakeGateway.calls.append({"method": method, "path": u.path, "query": q, "body": body,
                                  "auth": self.headers.get("Authorization")})
        if u.path in FakeGateway.fail:
            return self._send(FakeGateway.fail[u.path], {"detail": "nope"})
        if u.path == "/healthz":
            return self._send(200, {"ok": True})
        if u.path == "/v1/whoami":
            return self._send(200, {"kind": "admin", "host_id": "controller", "role": "admin",
                                    "permissions": ["read", "propose", "admin"], "allowed_projects": []})
        if u.path == "/v1/admin/pending":
            return self._send(200, {"results": PENDING})
        if u.path == "/v1/admin/unpublished":
            return self._send(200, {"results": UNPUB, "count": len(UNPUB)})
        if u.path == "/v1/admin/audit":
            return self._send(200, {"results": AUDIT})
        if u.path == "/v1/admin/chat-keys":
            return self._send(200, {"chat_keys": [{"key_id": "chk_1", "label": "mac", "host_id": "h",
                                                   "created_at": 1, "revoked_at": None, "key_hash": "SECRET"}]})
        if u.path == "/v1/memories":
            key = "shared" if q["scope"] == ["shared"] else q["project"][0]
            return self._send(200, {"results": LISTS.get(key, [])})
        if u.path == "/v1/export":
            key = "shared" if q["scope"] == ["shared"] else q["project"][0]
            return self._send(200, {"results": LISTS.get(key, [])})
        if u.path == "/v1/memories/search":
            key = "shared" if body["scope"] == "shared" else body["project"]
            return self._send(200, {"results": [dict(r, score=0.5 + 0.1 * len(key)) for r in LISTS.get(key, [])]})
        if u.path == "/v1/memories/propose":
            return self._send(200, {"mem_id": "mem_new", "status": "pending"})
        if u.path in ("/v1/admin/approve", "/v1/admin/update"):
            return self._send(200, {"mem_id": body["mem_id"], "published": True})
        if u.path == "/v1/admin/reject":
            return self._send(200, {"mem_id": body["mem_id"], "status": "rejected"})
        if method == "DELETE" and u.path.startswith("/v1/admin/memories/"):
            return self._send(202, {"mem_id": u.path.rsplit("/", 1)[1], "fully_purged": False})
        return self._send(404, {"detail": "not found"})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_DELETE(self):
        self._handle("DELETE")


class SvcMemoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeGateway)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self) -> None:
        self.home = tempfile.TemporaryDirectory()
        self.old_home = os.environ.get("HOME")
        os.environ["HOME"] = self.home.name
        h = Path(self.home.name)
        (h / ".santaclaude").mkdir()
        (h / ".santaclaude" / "worker-memory.token").write_text(TOKEN + "\n")
        for d in ("Alpha", "gamma", ".hidden"):
            (h / "projects" / d).mkdir(parents=True)
        (h / "projects" / "notes.sh").write_text("")  # files are not projects
        self.old_url = mem.BASE_URL
        mem.BASE_URL = self.url
        mem.clear_cache()
        FakeGateway.calls = []
        FakeGateway.fail = {}

    def tearDown(self) -> None:
        mem.BASE_URL = self.old_url
        mem.clear_cache()
        os.environ["HOME"] = self.old_home
        self.home.cleanup()

    def get(self, sub, **q):
        return srv.svc_dispatch("GET", "/api/svc/memory/" + sub, {k: [str(v)] for k, v in q.items()})

    def post(self, sub, body):
        return srv.svc_dispatch("POST", "/api/svc/memory/" + sub, body)

    def paths(self):
        return [(c["method"], c["path"]) for c in FakeGateway.calls]

    # ---------------------------------------------------------------- reads

    def test_overview_aggregates_and_authenticates(self) -> None:
        status, d = self.get("overview")
        self.assertEqual(status, 200)
        s = d["summary"]
        self.assertEqual(s["active_memories"], 5)
        self.assertEqual(s["shared_memories"], 2)
        self.assertEqual((s["pending_proposals"], s["approved_unindexed"]), (1, 1))
        self.assertEqual(s["history"], {"deleted": 1, "superseded": 1, "rejected": 1, "total": 3,
                                        "source": "audit", "window_full": False})
        self.assertEqual(s["audit_events"], 9)
        self.assertIsNone(s["enrolled_hosts"])  # no host list API -> unavailable, not invented
        self.assertIn("enrolled_hosts", d["unavailable"])
        self.assertEqual(d["project_breakdown"], {"shared": 2, "alpha": 1, "beta": 1, "gamma": 1})
        self.assertEqual(d["kind_breakdown"], {"fact": 3, "preference": 1, "decision": 1})
        # projects: ~/projects dirs (cleaned + aliased), audit/pending projects, and "default"
        self.assertEqual(d["projects"], ["alpha", "beta", "default", "gamma", "shared"])
        self.assertTrue(d["gateway"]["healthy"])
        self.assertEqual(d["gateway"]["identity"]["role"], "admin")

        authed = [c for c in FakeGateway.calls if c["path"] != "/healthz"]
        self.assertTrue(authed)
        self.assertTrue(all(c["auth"] == "Bearer " + TOKEN for c in authed))
        listed = sorted(c["query"].get("project", ["<shared>"])[0] for c in FakeGateway.calls if c["path"] == "/v1/memories")
        self.assertEqual(listed, ["<shared>", "alpha", "beta", "default", "gamma"])
        self.assertTrue(all(c["query"]["limit"] == ["500"] for c in FakeGateway.calls if c["path"] == "/v1/memories"))
        self.assertNotIn(TOKEN, json.dumps(d))

    def test_reads_are_cached_until_refresh(self) -> None:
        self.get("overview")
        n = len(FakeGateway.calls)
        self.get("overview")
        self.assertEqual([p for p in self.paths()[n:]], [("GET", "/healthz")])  # liveness probe only
        self.get("overview", refresh=1)
        self.assertIn(("GET", "/v1/admin/pending"), self.paths()[n + 1:])

    def test_memories_filtering_and_paging(self) -> None:
        status, d = self.get("memories", project="alpha", status="all")
        self.assertEqual(status, 200)
        self.assertEqual([r["mem_id"] for r in d["results"]], ["mem_u1", "mem_p1", "mem_a1"])  # newest first
        self.assertEqual(d["results"][1]["status"], "pending")
        self.assertTrue(d["results"][0]["unpublished"])
        _, d = self.get("memories", project="all", search="PORT")
        self.assertEqual({r["mem_id"] for r in d["results"]}, {"mem_s1", "mem_b1"})
        _, d = self.get("memories", project="shared", kind="preference")
        self.assertEqual([r["mem_id"] for r in d["results"]], ["mem_s2"])
        _, d = self.get("memories", project="all", limit=2, offset=2)
        self.assertEqual((d["total"], len(d["results"])), (5, 2))
        self.assertEqual(self.get("memories", status="deleted")[0], 400)

    def test_hosts_audit_export(self) -> None:
        _, h = self.get("hosts")
        self.assertIsNone(h["hosts"])
        self.assertIsNone(h["run_tokens"])
        self.assertEqual(h["chat_keys"][0]["key_id"], "chk_1")
        self.assertNotIn("key_hash", h["chat_keys"][0])  # only whitelisted fields leave the server
        actors = {a["actor_host"]: a for a in h["audit_actors"]}
        self.assertEqual((actors["controller"]["events"], actors["w1"]["denied"]), (3, 1))

        _, a = self.get("audit", action="memory.delete")
        self.assertEqual([r["id"] for r in a["results"]], [9])
        self.assertIn("memory.propose", a["actions"])
        self.assertEqual(a["total_events"], 9)

        status, e = self.get("export", scope="project", project="alpha")
        self.assertEqual((status, e["count"]), (200, 1))
        exp = [c for c in FakeGateway.calls if c["path"] == "/v1/export"][-1]
        self.assertEqual(exp["query"], {"scope": ["project"], "project": ["alpha"]})
        self.assertEqual(self.get("export", scope="project")[0], 400)

    def test_upstream_error_status_passthrough(self) -> None:
        FakeGateway.fail = {"/v1/admin/pending": 403}
        status, d = self.get("pending")
        self.assertEqual(status, 403)
        self.assertEqual(d["status"], "error")
        self.assertIn("nope", d["message"])
        mem.BASE_URL = "http://127.0.0.1:9"  # nothing listens -> 502
        self.assertEqual(self.get("overview")[0], 502)

    def test_missing_token_is_503_and_unknown_sub_404(self) -> None:
        (Path(self.home.name) / ".santaclaude" / "worker-memory.token").unlink()
        self.assertEqual(self.get("pending")[0], 503)
        self.assertEqual(self.get("nope")[0], 404)
        self.assertEqual(self.post("mint", {})[0], 404)  # no token minting from the dashboard

    # ---------------------------------------------------------------- writes

    def test_write_actions_proxy_and_clear_cache(self) -> None:
        self.get("pending")
        status, d = self.post("approve", {"mem_id": "mem_p1", "expected_revision": 1})
        self.assertEqual((status, d["result"]["published"]), (200, True))
        call = FakeGateway.calls[-1]
        self.assertEqual((call["method"], call["path"], call["body"]), ("POST", "/v1/admin/approve",
                                                                       {"mem_id": "mem_p1", "expected_revision": 1}))
        self.assertEqual(call["auth"], "Bearer " + TOKEN)
        self.get("pending")  # cache was cleared by the write -> refetched
        self.assertEqual(FakeGateway.calls[-1]["path"], "/v1/admin/pending")

        self.post("reject", {"mem_id": "mem_p1"})
        self.assertEqual(FakeGateway.calls[-1]["body"], {"mem_id": "mem_p1"})
        self.post("update", {"mem_id": "mem_a1", "text": " new text ", "expected_revision": 3})
        self.assertEqual(FakeGateway.calls[-1]["body"], {"mem_id": "mem_a1", "text": "new text", "expected_revision": 3})
        status, d = self.post("delete", {"mem_id": "mem_a1"})
        self.assertEqual((FakeGateway.calls[-1]["method"], FakeGateway.calls[-1]["path"]), ("DELETE", "/v1/admin/memories/mem_a1"))
        self.assertFalse(d["result"]["fully_purged"])  # 202 body surfaced, not hidden

    def test_create_proposes_then_approves(self) -> None:
        status, d = self.post("create", {"text": "x", "scope": "project", "project": "alpha", "kind": "decision", "auto_approve": True})
        self.assertEqual((status, d["mem_id"]), (200, "mem_new"))
        self.assertEqual(self.paths()[-2:], [("POST", "/v1/memories/propose"), ("POST", "/v1/admin/approve")])
        self.assertEqual(FakeGateway.calls[-2]["body"], {"scope": "project", "kind": "decision", "text": "x", "project": "alpha"})
        FakeGateway.calls = []
        self.post("create", {"text": "y", "scope": "shared", "project": "ignored"})
        self.assertEqual(self.paths(), [("POST", "/v1/memories/propose")])  # no auto-approve requested
        self.assertNotIn("project", FakeGateway.calls[0]["body"])
        # approve failure after a successful propose is reported, not swallowed
        FakeGateway.fail = {"/v1/admin/approve": 409}
        status, d = self.post("create", {"text": "z", "scope": "shared", "auto_approve": True})
        self.assertEqual(status, 200)
        self.assertIn("409", d["approve_error"])

    def test_write_validation_never_reaches_gateway(self) -> None:
        self.assertEqual(self.post("approve", {"mem_id": "../hosts"})[0], 400)
        self.assertEqual(self.post("delete", {})[0], 400)
        self.assertEqual(self.post("update", {"mem_id": "mem_a1", "text": "t"})[0], 400)  # expected_revision required
        self.assertEqual(self.post("create", {"text": "t", "scope": "project"})[0], 400)  # project required
        self.assertEqual(self.post("create", {"text": "t", "scope": "shared", "kind": "rumor"})[0], 400)
        self.assertEqual(FakeGateway.calls, [])

    def test_semantic_search_all_merges_by_score(self) -> None:
        status, d = self.post("search", {"query": "port", "project": "all", "limit": 3})
        self.assertEqual(status, 200)
        self.assertEqual(sorted(d["searched"]), ["alpha", "beta", "gamma", "shared"])  # only scopes with memories
        scores = [r["score"] for r in d["results"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(len(d["results"]), 3)
        self.assertEqual(self.post("search", {"query": ""})[0], 400)


if __name__ == "__main__":
    unittest.main()
