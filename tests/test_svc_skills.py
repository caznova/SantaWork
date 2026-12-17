"""Skills service tab (dashboard/svc_skills.py) against a fake skill resolver.

Exercises the real handlers through server.py's /api/svc router: RPC actions/payloads/auth, the
fleet projection, this Mac's local sync status, JIT-injection counting, caching and error passthrough.
"""
from __future__ import annotations

import http.server
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

# server.py creates ~/.santawork/events.db at import; point HOME at a throwaway dir first, then restore it:
# other test modules loaded server.py with their own temp HOME and read Path.home() at call time.
_tmp_home = tempfile.TemporaryDirectory()
_prev_home = os.environ.get("HOME")
os.environ["HOME"] = _tmp_home.name
try:
    SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
    spec = importlib.util.spec_from_file_location("dashboard_server_skills", SERVER)
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)
finally:
    if _prev_home is not None:
        os.environ["HOME"] = _prev_home
sk = srv.svc_skills  # the exact module the router dispatches to

SHA_A, SHA_B, SHA_C, SHA_X = "a" * 64, "b" * 64, "c" * 64, "f" * 64
MUTATING = {"inventory_put", "learn_skill", "forget_skill", "share_grant", "share_revoke", "conflict_resolve"}


class FakeResolver:
    """POST /rpc → responses[action] (dict, or (status, dict)); records every call."""

    def __init__(self) -> None:
        self.calls: list = []
        self.responses: dict = {}
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                fake.calls.append({"path": self.path, "action": body.get("action"), "payload": body.get("payload"),
                                   "auth": self.headers.get("Authorization")})
                res = fake.responses.get(body.get("action"), (400, {"error": "BadRequest", "message": "Unknown action"}))
                code, doc = res if isinstance(res, tuple) else (200, res)
                data = json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a) -> None:
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def actions(self) -> list:
        return [c["action"] for c in self.calls]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def inventory(*rows) -> dict:
    return {"client_id": "santawork", "generation": 7,
            "skills": [{"id": i, "name": i, "sha256": s} for i, s in rows]}


UNAUTH = (401, {"error": "Unauthorized", "message": "Invalid or missing authentication token", "status_code": 401})


class DashboardLifecycleTests(unittest.TestCase):
    def test_import_does_not_start_background_workers(self) -> None:
        # The services poller invokes `pool` -> `agy models`, which writes .gemini
        # under the current HOME. Importing routes must not outlive a test's HOME.
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            spec = importlib.util.spec_from_file_location("dashboard_server_import_check", SERVER)
            module = importlib.util.module_from_spec(spec)
            with patch.object(threading.Thread, "start") as start:
                spec.loader.exec_module(module)
            start.assert_not_called()

    def test_run_server_starts_background_workers(self) -> None:
        with tempfile.TemporaryDirectory() as home, \
                patch.dict(os.environ, {"HOME": home, "SANTA_BUS": "0"}), \
                patch.object(srv, "_raise_fd_limit"), patch.object(srv, "_ThreadedServer") as server, \
                patch.object(threading.Thread, "start", autospec=True) as start:
            server.return_value.__enter__.return_value.server_address = ("127.0.0.1", 19898)  # run_server binds the URL
            srv.run_server()
        targets = [call.args[0]._target for call in start.call_args_list]
        for expected in (srv._background_services_poller, srv._background_events_pruner, srv.hierarchy_snapshot):
            self.assertIn(expected, targets)
        server.return_value.__enter__.return_value.serve_forever.assert_called_once_with()


class SkillsTabTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        # SantaWork keeps its state in SANTAWORK_HOME (~/.santawork); ~/.claude/skills is an opt-in scan root.
        env = patch.dict(os.environ, {"HOME": self.home.name, "SANTAWORK_HOME": str(Path(self.home.name) / ".santawork"),
                                      "SANTAWORK_SCAN_HARNESS_SKILLS": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.fake = FakeResolver()
        self._old_url = sk.SKILL_RESOLVER_URL
        sk.SKILL_RESOLVER_URL = self.fake.url
        sk._reset_caches()

    def tearDown(self) -> None:
        self.assertFalse(MUTATING & set(self.fake.actions()), "the Skills tab must never send a mutating RPC")
        sk.SKILL_RESOLVER_URL = self._old_url
        sk._reset_caches()
        self.fake.close()

    # helpers
    def write(self, rel: str, text: str, newline: str = "\n") -> Path:
        p = Path(self.home.name) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8", newline=newline) as fh:
            fh.write(text)
        return p

    def get(self, sub: str, query: dict = None):
        return srv.svc_dispatch("GET", f"/api/svc/skills/{sub}", query or {})

    def post(self, sub: str, body: dict):
        return srv.svc_dispatch("POST", f"/api/svc/skills/{sub}", body)

    # ── RPC wiring & fleet ──
    def test_overview_anonymous_fleet_unavailable(self) -> None:
        self.fake.responses = {"inventory_get": inventory(("alpha", SHA_A), ("beta", SHA_B)), "sync_status": UNAUTH}
        code, o = self.get("overview")
        self.assertEqual(code, 200)
        self.assertEqual(sorted(self.fake.actions()), ["inventory_get", "sync_status"])
        for c in self.fake.calls:
            self.assertEqual(c["path"], "/rpc")
            self.assertEqual(c["payload"], {})
            self.assertIsNone(c["auth"], "no token is provisioned, so none may be sent")
        self.assertEqual(o["central"]["skills_total"], 2)
        self.assertEqual(o["central"]["generation"], 7)
        self.assertFalse(o["fleet"]["available"])
        self.assertEqual(o["fleet"]["status"], 401)
        self.assertIn("skill-resolver.token", o["fleet"]["reason"])
        self.assertNotIn("conflicted", o["fleet"])  # no invented fleet data

    def test_fleet_projection_with_provisioned_token(self) -> None:
        self.write(".santawork/skill-resolver.token", "test-token-123\n")
        self.fake.responses = {
            "inventory_get": inventory(("alpha", SHA_A)),
            "sync_status": {
                "status": "ok",
                "clients": [{"client_id": "mac", "generation": 3, "updated_at": "2026-10-01 10:00:00", "skills_count": 3},
                            {"client_id": "remote", "generation": 9, "updated_at": "2026-10-02 10:00:00", "skills_count": 2}],
                "latest": {"alpha": {"last_client_id": "mac", "committed_at": "2026-10-01 09:00:00"},
                           "beta": {"last_client_id": "remote", "committed_at": "2026-10-02 09:00:00"},
                           "gamma": {"last_client_id": "mac", "committed_at": "2026-09-01 09:00:00"}},
                "coverage_gaps": {"gamma": ["mac"]},
                "conflicted": [{"skill_id": "beta", "hashes": {"mac": SHA_B, "remote": SHA_C},
                                "latest": {"last_client_id": "remote"}, "winner": {"client_id": "remote"}}],
                "shared_to_me": [{"skill_id": "beta", "owner_client_id": "remote"}],
                "conflict_resolutions": [{"skill_id": "beta", "winner_client_id": "remote"}],
            },
        }
        code, o = self.get("overview")
        self.assertEqual(code, 200)
        sync_call = next(c for c in self.fake.calls if c["action"] == "sync_status")
        self.assertEqual(sync_call["auth"], "Bearer test-token-123")
        inv_call = next(c for c in self.fake.calls if c["action"] == "inventory_get")
        self.assertIsNone(inv_call["auth"], "inventory stays on the santawork identity")
        f = o["fleet"]
        self.assertTrue(f["available"])
        self.assertEqual(f["client_ids"], ["mac", "remote"])
        self.assertEqual(f["skills_total"], 3)
        self.assertEqual(f["gaps"], 1)
        self.assertEqual(f["sync_pct"], 67)
        self.assertEqual([s["id"] for s in f["skills"]], ["beta", "alpha", "gamma"])  # newest edit first
        gamma = next(s for s in f["skills"] if s["id"] == "gamma")
        self.assertEqual(gamma["held_by"], {"mac": True, "remote": False})
        self.assertEqual(len(f["conflicted"]), 1)
        self.assertTrue(f["conflicted"][0]["decided"])
        self.assertEqual(f["shared_to_me"], [{"skill_id": "beta", "owner_client_id": "remote"}])
        self.assertNotIn("test-token-123", json.dumps(o), "tokens never reach the browser")

    # ── local sync status (this Mac vs central) ──
    def test_inventory_local_status(self) -> None:
        import hashlib
        synced = "---\nname: alpha\n---\nbody\n"
        crlf = "---\r\nname: crlf-skill\r\n---\r\nbody\r\n"
        self.write(".claude/skills/alpha/SKILL.md", synced)
        self.write(".santawork/skills/own/crlf-skill/SKILL.md", crlf.replace("\r\n", "\n"), newline="\r\n")
        self.write(".claude/skills/pend/SKILL.md", "edited after push\n")
        self.write(".santawork/skills/learned/learned-x/SKILL.md", "learned\n")
        self.write(".claude/skills/only-local/SKILL.md", "never synced\n")
        h = lambda t: hashlib.sha256(t.encode()).hexdigest()  # noqa: E731
        state = {"alpha": h(synced), "crlf-skill": h(crlf), "pend": SHA_B, "drifty": SHA_A, "gone": SHA_C}
        self.write(".santawork/skill-sync-state.json", json.dumps(state))
        self.fake.responses = {"inventory_get": inventory(
            ("alpha", h(synced)), ("crlf-skill", h(crlf)), ("pend", SHA_B), ("drifty", SHA_X),
            ("gone", SHA_C), ("learned-x", SHA_A), ("elsewhere", SHA_A))}
        code, d = self.get("inventory")
        self.assertEqual(code, 200)
        status = {s["id"]: s["local_status"] for s in d["skills"]}
        self.assertEqual(status, {"alpha": "synced", "crlf-skill": "synced", "pend": "pending", "drifty": "drift",
                                  "gone": "local-missing", "learned-x": "learned", "elsewhere": "central-only"})
        self.assertEqual(d["local_only"], [{"id": "only-local", "root": "claude"}])
        self.assertEqual(d["chat_health"], "unavailable")

    # ── JIT injections from transcripts ──
    def test_usage_counts_only_hook_injections(self) -> None:
        import datetime
        iso = lambda days_ago: (datetime.datetime.now(datetime.timezone.utc)  # noqa: E731
                                - datetime.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        mark = "--- [SantaWork Active Skill: unity-cli (score 0.71)] ---"  # the mark mods write for SantaWork
        self.write(".santawork/skill-stats.json", json.dumps({"reset_at": 0.0}))  # pre-SantaWork baseline: all count
        lines = [
            {"type": "attachment", "timestamp": iso(1),
             "attachment": {"type": "hook_success", "hookEvent": "UserPromptSubmit", "content": mark, "stdout": mark}},
            {"type": "attachment", "timestamp": iso(2),
             "attachment": {"type": "hook_success", "hookEvent": "UserPromptSubmit",
                            "content": "--- [SantaWork Active Skill: ocr (score 0.55)] ---"}},
            # assistant text quoting the marker (e.g. while debugging) must not count
            {"type": "assistant", "message": {"content": "grep says " + mark + " UserPromptSubmit"}},
            # outside the window by injection time, although the file itself is fresh
            {"type": "attachment", "timestamp": iso(60),
             "attachment": {"type": "hook_success", "hookEvent": "UserPromptSubmit",
                            "content": "--- [SantaWork Active Skill: ocr (score 0.9)] ---"}},
        ]
        self.write(".claude/projects/p1/s1.jsonl", "\n".join(json.dumps(x) for x in lines) + "\n")
        self.write(".claude/projects/p2/s2.jsonl", json.dumps(lines[0]) + "\n")
        code, u = self.get("usage", {"days": ["30"]})
        self.assertEqual(code, 200)
        rows = {r["id"]: r for r in u["skills"]}
        self.assertEqual(rows["unity-cli"]["count"], 2)       # once per hook line, not per repeated marker
        self.assertEqual(rows["unity-cli"]["transcripts"], 2)
        self.assertEqual(rows["unity-cli"]["last_score"], 0.71)
        self.assertEqual(rows["ocr"]["count"], 1)
        self.assertEqual(rows["ocr"]["last_score"], 0.55)
        self.assertEqual(u["injected"], 3)
        self.assertEqual(self.get("usage", {"days": ["90"]})[1]["injected"], 4)
        self.assertEqual(self.fake.calls, [])  # purely local

    # ── resolve ──
    def test_resolve_payload_and_shortlist(self) -> None:
        self.fake.responses = {"resolve": {"status": "ok", "shortlist": [
            {"id": "unity-cli", "description": "unity-cli", "score": 0.7}, {"id": "x", "score": 0.4}]}}
        code, r = self.post("resolve", {"query": "  render a prefab  ", "limit": 99})
        self.assertEqual(code, 200)
        self.assertEqual(self.fake.calls[0]["action"], "resolve")
        self.assertEqual(self.fake.calls[0]["payload"], {"query": "render a prefab", "limit": 20})  # trimmed, clamped
        self.assertEqual([s["id"] for s in r["shortlist"]], ["unity-cli", "x"])
        self.assertEqual(r["shortlist"][0]["score"], 0.7)
        self.assertEqual(self.post("resolve", {"query": "   "})[0], 400)
        self.assertEqual(len(self.fake.calls), 1)

    def test_resolve_passes_jev_selector_through(self) -> None:
        # the resolve box must show a Jev pick as injected even below the embedding cutoff
        self.fake.responses = {"resolve": {"status": "ok", "selector": "jev_choice", "shortlist": [
            {"id": "ios-xcode-simulator-loop", "score": 0.51, "selector": "jev_choice"}]}}
        r = self.post("resolve", {"query": "run on the simulator"})[1]
        self.assertEqual((r["selector"], r["jev_fallback"]), ("jev_choice", None))
        self.assertEqual(r["shortlist"][0]["selector"], "jev_choice")
        self.fake.responses = {"resolve": {"status": "ok", "selector": "embedding", "jev_fallback": "http_503",
                                           "shortlist": [{"id": "x", "score": 0.6}]}}
        r = self.post("resolve", {"query": "something else"})[1]
        self.assertEqual((r["selector"], r["jev_fallback"], r["shortlist"][0]["selector"]),
                         ("embedding", "http_503", "embedding"))

    # ── read-only surface ──
    def test_no_mutation_endpoints(self) -> None:
        for sub in ("conflict_resolve", "share_grant", "share_revoke", "forget", "learn"):
            self.assertEqual(self.post(sub, {"skill_id": "x"})[0], 404)
        self.assertEqual(self.get("resolve", {"q": ["x"]})[0], 404)  # queries stay out of URLs
        self.assertEqual(self.get("nope")[0], 404)
        self.assertEqual(self.fake.calls, [])

    # ── caching & errors ──
    def test_upstream_reads_are_cached(self) -> None:
        self.fake.responses = {"inventory_get": inventory(("alpha", SHA_A)), "sync_status": UNAUTH}
        self.get("overview")
        self.get("overview")
        self.get("inventory")
        self.assertEqual(self.fake.actions().count("inventory_get"), 1)
        self.assertEqual(self.fake.actions().count("sync_status"), 1)
        with sk._cache_lock:  # age the entries past the TTL
            for k, (at, ok, v) in list(sk._cache.items()):
                sk._cache[k] = (at - sk.CACHE_TTL_S - 1, ok, v)
        self.get("overview")
        self.assertEqual(self.fake.actions().count("inventory_get"), 2)

    def test_error_passthrough(self) -> None:
        self.fake.responses = {"inventory_get": (500, {"error": "InternalServerError", "message": "boom"}),
                               "sync_status": UNAUTH,
                               "resolve": (503, {"error": "ServiceUnavailable", "message": "Ranking service unavailable"})}
        code, body = self.get("inventory")
        self.assertEqual(code, 500)
        self.assertIn("HTTP 500", body["message"])
        code, body = self.post("resolve", {"query": "x"})
        self.assertEqual(code, 503)
        self.assertIn("Ranking service unavailable", body["message"])
        code, o = self.get("overview")  # partial page instead of a blank tab
        self.assertEqual(code, 200)
        self.assertFalse(o["central"]["ok"])
        self.assertEqual(o["central"]["status"], 500)

    def test_unreachable_resolver_is_502(self) -> None:
        sk.SKILL_RESOLVER_URL = "http://127.0.0.1:9"  # discard port: connection refused
        code, body = self.get("inventory")
        self.assertEqual(code, 502)
        self.assertIn("unreachable", body["message"])
        code, o = self.get("overview")
        self.assertEqual(code, 200)
        self.assertEqual(o["fleet"]["status"], 502)
        self.assertFalse(o["fleet"]["available"])


if __name__ == "__main__":
    unittest.main()
