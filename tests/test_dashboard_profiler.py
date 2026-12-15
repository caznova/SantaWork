"""Regression: the bottleneck profiler must time each agent against its own events only.

Old behaviour: one global sum of gaps between *consecutive rows across all sessions*. Two Claude
sessions working in parallel interleaved their events, so "Model TTFT" was a meaningless mix and
there was no way to tell the boss from its subagents.
"""
from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# server.py creates ~/.santaclaude/events.db at import; point HOME at a throwaway dir first.
_tmp_home = tempfile.TemporaryDirectory()
os.environ["HOME"] = _tmp_home.name

SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
spec = importlib.util.spec_from_file_location("dashboard_server", SERVER)
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

A = "aaaaaaaa-1111"  # boss session in project SantaClaude
B = "bbbbbbbb-2222"  # unrelated boss session in project DemoApp, running at the same time


def ev(ts, etype, sess, aid, tool, dur=0.0, role="boss", app="SantaClaude"):
    return (ts, etype, sess, aid, role, app, tool, dur)


def test_macos_notification_does_not_run_subprocess():
    with mock.patch.object(srv.subprocess, "run") as run:
        srv.send_macos_notification("t", "m")
    run.assert_not_called()


class AgentBreakdownTests(unittest.TestCase):
    def setUp(self) -> None:
        sub = "aaaaaaaa:5ub1d000"
        self.rows = [
            ev(100.0, "PreToolUse", A, "aaaaaaaa", "Bash"),
            ev(100.5, "PreToolUse", B, "bbbbbbbb", "Read", app="DemoApp"),   # B interleaves A
            ev(102.0, "PostToolUse", A, "aaaaaaaa", "Bash", 2000.0),
            ev(103.0, "PostToolUse", B, "bbbbbbbb", "Read", 2500.0, app="DemoApp"),
            ev(105.0, "PreToolUse", A, "aaaaaaaa", "Agent"),                  # A thought 3s
            ev(106.0, "PreToolUse", A, sub, "Grep", role="Explore"),
            ev(106.4, "PostToolUse", A, sub, "Grep", 400.0, role="Explore"),
            ev(107.4, "PreToolUse", A, sub, "Read", role="Explore"),          # sub thought 1s
            ev(107.6, "PostToolUse", A, sub, "Read", 200.0, role="Explore"),
            ev(110.0, "PostToolUse", A, "aaaaaaaa", "Agent", 5000.0),
            ev(400.0, "PreToolUse", A, "aaaaaaaa", "Bash"),                   # 290s gap = human idle
        ]

    def by_id(self) -> dict:
        return {a["agent_id"]: a for a in srv.compute_agent_breakdown(self.rows)}

    def test_each_agent_timed_separately(self) -> None:
        agents = self.by_id()
        self.assertEqual(set(agents), {"aaaaaaaa", "bbbbbbbb", "aaaaaaaa:5ub1d000"})
        boss = agents["aaaaaaaa"]
        self.assertEqual((boss["think_ms"], boss["bash_ms"], boss["delegate_ms"], boss["tools_ms"]), (3000, 2000, 5000, 0))
        sub = agents["aaaaaaaa:5ub1d000"]
        self.assertEqual((sub["think_ms"], sub["tools_ms"]), (1000, 600))
        self.assertEqual(agents["bbbbbbbb"]["tools_ms"], 2500)
        self.assertEqual(agents["bbbbbbbb"]["think_ms"], 0)  # no cross-session gaps leak in

    def test_boss_vs_subagent_and_ordering(self) -> None:
        # _order_agents: alphabetical by project ("DemoApp" < "SantaClaude"), then boss, then children in spawn order.
        out = srv.compute_agent_breakdown(self.rows)
        self.assertEqual([a["agent_id"] for a in out], ["bbbbbbbb", "aaaaaaaa", "aaaaaaaa:5ub1d000"])
        self.assertEqual([a["is_boss"] for a in out], [True, True, False])
        self.assertEqual(out[2]["role"], "Explore")
        self.assertEqual(out[0]["project"], "DemoApp")

    def test_legacy_rows_still_count_as_boss(self) -> None:
        out = srv.compute_agent_breakdown([ev(1.0, "PreToolUse", A, "aaaaaaaa", "Bash", role="QA Boss")])
        self.assertTrue(out[0]["is_boss"])
        self.assertEqual(out[0]["role"], "boss")

    def test_get_bottleneck_metrics_reads_db(self) -> None:
        now = srv.time.time()
        srv.record_event({"timestamp": now - 5, "event_type": "PreToolUse", "session_id": A, "agent_id": "aaaaaaaa", "tool_name": "Bash", "tool_input": "ls"})
        srv.record_event({"timestamp": now - 4, "event_type": "PostToolUse", "session_id": A, "agent_id": "aaaaaaaa", "tool_name": "Bash", "tool_input": "ls"})
        m = srv.get_bottleneck_metrics()
        self.assertEqual(m["window_s"], 900)
        self.assertEqual(m["agents"][0]["bash_ms"], 1000)


class ZoomClipTests(unittest.TestCase):
    def test_breakdown_counts_only_visible_part_of_spans(self) -> None:
        rows = [ev(100.0, "PreToolUse", A, "aaaaaaaa", "Bash"), ev(110.0, "PostToolUse", A, "aaaaaaaa", "Bash", 10000.0)]
        out = srv.compute_agent_breakdown(rows, since=105.0, until=108.0)
        self.assertEqual(out[0]["bash_ms"], 3000)

    def test_unfinished_tool_is_running_span(self) -> None:
        _, spans = srv.compute_spans([ev(100.0, "PreToolUse", A, "aaaaaaaa", "Bash")], now=130.0)
        self.assertEqual([(s["kind"], s["start"], s["end"]) for s in spans], [("running", 100.0, 130.0)])


class WorkerCardTests(unittest.TestCase):
    """Regression: a finished /santaclaude:run pipeline stayed on the dashboard forever."""

    def write(self, data: dict, age_s: float) -> Path:
        d = Path(tempfile.mkdtemp())
        f = d / "active_pipeline.json"
        f.write_text(srv.json.dumps(data))
        t = srv.time.time() - age_s
        os.utime(f, (t, t))
        return f

    def test_finished_pipeline_expires(self) -> None:
        f = self.write({"status": "completed", "tasks": [{"id": "r", "status": "completed", "worktree": "/nope"}]}, 3600)
        self.assertEqual(srv._load_pipeline_cards(f, srv.time.time()), [])

    def test_finished_workers_leave_immediately(self) -> None:
        # Regression: completed cards lingered for 10 minutes; they must disappear as soon as they finish.
        f = self.write({"status": "running", "tasks": [
            {"id": "a", "status": "completed"}, {"id": "b", "status": "failed"}, {"id": "c", "status": "running"}]}, 5)
        self.assertEqual([t["id"] for t in srv._load_pipeline_cards(f, srv.time.time())], ["c"])

    def test_recent_or_running_pipeline_shown_with_worktree_flag(self) -> None:
        f = self.write({"status": "running", "cwd": "/x", "tasks": [{"id": "r", "status": "running", "worktree": "/nope"}]}, 3600)
        cards = srv._load_pipeline_cards(f, srv.time.time())
        self.assertEqual(len(cards), 1)
        self.assertFalse(cards[0]["worktree_exists"])
        self.assertEqual(cards[0]["launch_cwd"], "/x")


class PoolTests(unittest.TestCase):
    POOL_OUT = """🎅 SantaClaude Model Pools
fast  (20/40/40, low):
  1. [a/gemini-3.8-flash] effort=low
  2. [a/glm-5.3-flash] effort=low  ◀ next
normal (40/40/10/10, medium):
  1. [a/glm-5.3-flash] effort=medium
  2. [a/grok-4.7] effort=medium  ◀ next
"""

    def test_next_pick_is_fast_only(self) -> None:
        # a weighted random draw has no upcoming pick, so normal must never show a stale or invented one
        self.assertEqual(srv.parse_next_picks(self.POOL_OUT), {"fast": "glm-5.3-flash", "normal": None})

    def test_pinned_section_does_not_leak_into_normal_pick(self) -> None:
        # `santa pool` prints a third section; its ◀ next must never leak into fast or normal
        out = self.POOL_OUT + """pinned (45/35, high):
  1. [agy/claude-opus-5-5-high] effort=high  ◀ next
  2. [agy/gemini-4-argon-high] effort=high
"""
        self.assertEqual(srv.parse_next_picks(out), {"fast": "glm-5.3-flash", "normal": None})

    def test_next_pick_keeps_1m_suffix_and_slashes(self) -> None:
        # old code cut at the first "]" → "gpt-6-sol[1m", which matched no pool model → swarm chip showed "?"
        out = """fast  (40/10, low):
  1. [a/zai/glm-5.3] effort=low  ◀ next
  2. [a/gpt-5.6-luna[1m]] effort=low
normal (20/20, medium)  50% · 50%:
  1. [a/gpt-6-sol[1m]] effort=medium
  2. [a/mimo-v2.6-pro] effort=medium
"""
        picks = srv.parse_next_picks(out)
        self.assertEqual(picks, {"fast": "zai/glm-5.3", "normal": None})
        cfg = {"mode_routes": {"fast": {"rotation": [{"provider": "a", "model": "zai/glm-5.3", "effort": "low"}]}},
               "shared_pool": {"rotation": [{"provider": "a", "model": "gpt-6-sol[1m]", "weight": 20},
                                            {"provider": "a", "model": "mimo-v2.6-pro", "weight": 20}]}}
        pools = {p["name"]: p for p in srv.get_model_pools(cfg, picks)}
        self.assertEqual([m["model"] for m in pools["fast"]["models"] if m["next"]], ["a/zai/glm-5.3"])
        self.assertEqual([m["model"] for m in pools["normal"]["models"] if m["next"]], [])  # never a fake next

    def test_all_pools_listed_and_sorted_by_weight(self) -> None:
        cfg = {
            "mode_routes": {"fast": {"rotation": [
                {"provider": "a", "model": "gemini", "effort": "low"}, {"provider": "a", "model": "glm", "effort": "low"}]}},
            "shared_pool": {"rotation": [{"provider": "a", "model": "grok", "weight": 10}, {"provider": "a", "model": "mimo", "weight": 40}]},
        }
        pools = {p["name"]: p for p in srv.get_model_pools(cfg, {"fast": "glm", "normal": "grok"})}
        self.assertEqual(list(pools), ["fast", "normal"])
        # fast is equal turns: config order, no weight sorting, and only fast can carry the next pick
        self.assertEqual([m["model"] for m in pools["fast"]["models"]], ["a/gemini", "a/glm"])
        self.assertEqual([m["weight"] for m in pools["fast"]["models"]], [1, 1])
        self.assertEqual([m["share"] for m in pools["fast"]["models"]], [50, 50])
        self.assertTrue(pools["fast"]["models"][1]["next"])
        # normal keeps its weights and sorts by them; its next is never set
        self.assertEqual([m["model"] for m in pools["normal"]["models"]], ["a/mimo", "a/grok"])
        self.assertEqual([m["share"] for m in pools["normal"]["models"]], [80, 20])
        self.assertFalse(any(m["next"] for m in pools["normal"]["models"]))


class CliCatalogTests(unittest.TestCase):
    """The pool editor lists agy / muse models next to the 9router ones, each tagged with the provider the pool needs."""

    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        self.agy = d / "agy"
        self.agy.write_text("#!/bin/sh\n[ \"$1\" = models ] || exit 2\necho 'Fetching available models...'\n"
                            "printf 'gemini-3.8-flash-high\\tGemini 3.8 Flash (High)\\n'\n"
                            "printf 'claude-sonnet-5-5-high\\tClaude Sonnet 5.5 (High)\\n'\n")
        self.agy.chmod(0o755)
        self.muse = d / "muse"
        self.muse.write_text("#!/bin/sh\nexit 0\n")
        self.muse.chmod(0o755)
        self.cfg = d / "santaclaude.json"
        self.cfg.write_text('{"mode_routes": {"fast": {"rotation": [{"provider": "agy", "model": "gemini-3.1-pro-low", "weight": 1},'
                            ' {"provider": "a", "model": "glm-5.3-flash", "weight": 1}]}}, "shared_pool": {"rotation": []}}')
        self.saved = (srv._cli_path, srv.CONFIG_PATH)
        srv.CONFIG_PATH = self.cfg

    def tearDown(self) -> None:
        srv._cli_path, srv.CONFIG_PATH = self.saved
        self.dir.cleanup()

    def test_agy_models_muse_known_and_pool_entries_listed_with_their_provider(self) -> None:
        srv._cli_path = lambda n: str({"agy": self.agy, "muse": self.muse}[n])
        models, errors = srv.cli_catalog()
        self.assertEqual(errors, [])
        muse = [("muse", f"{m}-{e}") for m in ("muse-spark-1.3", "muse-wonder-1.0")
                for e in ("high", "low", "max", "medium", "xhigh")]   # one entry per effort, sorted by id
        self.assertEqual([(m["pool_provider"], m["model"]) for m in models],
                         [("agy", "claude-sonnet-5-5-high"), ("agy", "gemini-3.1-pro-low"), ("agy", "gemini-3.8-flash-high"), *muse])
        self.assertTrue(all(m["usable"] for m in models), "agy serves claude-* ids itself: not the gateway deny-list")
        labels = {m["model"]: m["label"] for m in models}
        self.assertEqual(labels["gemini-3.8-flash-high"], "Gemini 3.8 Flash (High)")
        self.assertEqual(labels["muse-wonder-1.0-xhigh"], "muse-wonder-1.0 (Xhigh)")

    def test_missing_clis_are_reported_and_pool_entries_still_listed(self) -> None:
        srv._cli_path = lambda n: None
        models, errors = srv.cli_catalog()
        self.assertEqual(errors, ["agy: not installed", "muse: not installed"])
        self.assertEqual([(m["pool_provider"], m["model"]) for m in models], [("agy", "gemini-3.1-pro-low")])


class OriginGuardTests(unittest.TestCase):
    def test_cross_site_post_rejected(self) -> None:
        self.assertFalse(srv.is_same_origin("https://evil.example", "127.0.0.1:19888"))
        self.assertFalse(srv.is_same_origin("http://127.0.0.1:9999", "127.0.0.1:19888"))
        self.assertTrue(srv.is_same_origin("http://127.0.0.1:19888", "127.0.0.1:19888"))
        self.assertTrue(srv.is_same_origin(None, "127.0.0.1:19888"))  # the node hook sends no Origin

    def test_tunnel_hosts_allowed(self) -> None:
        # iPhone app loads the dashboard through the Cloudflare tunnel; cloudflared forwards the public Host.
        self.assertTrue(srv.is_same_origin("https://node-a.example.com", "node-a.example.com", local=False))
        self.assertTrue(srv.is_same_origin("https://node-b.example.com", "node-b.example.com", local=False))
        self.assertFalse(srv.is_same_origin("https://node-a.example.com", "node-b.example.com", local=False))
        self.assertFalse(srv.is_same_origin("http://node-a.example.com", "node-a.example.com"))  # local rejects non-loopback
        # DNS rebinding: attacker domain pointed at 127.0.0.1 makes Origin and Host agree -- still rejected
        self.assertFalse(srv.is_same_origin("http://evil.example:19888", "evil.example:19888"))


class DiffAndProjectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp()) / "proj"
        (self.repo / "sub").mkdir(parents=True)
        run = lambda *a: srv.subprocess.run(["git", *a], cwd=self.repo, check=True, capture_output=True)
        run("init", "-q")
        run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")

    def test_subdir_cwd_maps_to_repo_name(self) -> None:
        # old code used basename(cwd): a session that ran `cd sub` became project "sub"
        self.assertEqual(srv.project_name(str(self.repo / "sub"), "sub"), "proj")

    def test_git_status_does_not_refresh_index(self) -> None:
        tracked = self.repo / "tracked.txt"
        tracked.write_text("unchanged content\n")
        old_ns = tracked.stat().st_mtime_ns - 10_000_000_000
        os.utime(tracked, ns=(old_ns, old_ns))
        srv.subprocess.run(["git", "add", "tracked.txt"], cwd=self.repo, check=True, capture_output=True)
        srv.subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "tracked"],
                           cwd=self.repo, check=True, capture_output=True)
        index = self.repo / ".git" / "index"
        before = index.stat()
        before_bytes = index.read_bytes()
        # Identical content, different stat data: status would normally refresh the index.
        tracked.write_text("unchanged content\n")
        os.utime(tracked, ns=(old_ns + 2_000_000_000, old_ns + 2_000_000_000))
        with mock.patch.dict(os.environ, {"GIT_OPTIONAL_LOCKS": "1"}):
            result = srv._git(["status", "--porcelain"], str(self.repo))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        after = index.stat()
        self.assertEqual((after.st_ino, after.st_mtime_ns, after.st_size, index.read_bytes()),
                         (before.st_ino, before.st_mtime_ns, before.st_size, before_bytes))
        self.assertFalse((self.repo / ".git" / "index.lock").exists())

    def test_git_timeout_logs_warning_and_propagates(self) -> None:
        with tempfile.TemporaryDirectory() as bindir:
            git = Path(bindir) / "git"
            git.write_text("#!/bin/sh\nexec /bin/sleep 5\n")
            git.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": bindir}):
                with self.assertLogs(srv.__name__, level="WARNING") as logs:
                    with self.assertRaises(srv.subprocess.TimeoutExpired) as raised:
                        srv._git(["status", "--porcelain"], str(self.repo), timeout=0.1)
        self.assertEqual(raised.exception.timeout, 0.1)
        self.assertEqual(raised.exception.cmd, ["git", "--no-optional-locks", "status", "--porcelain"])
        self.assertEqual(len(logs.records), 1)
        record = logs.records[0]
        self.assertEqual(record.levelname, "WARNING")
        message = record.getMessage()
        self.assertEqual(len(message.splitlines()), 1)
        self.assertRegex(message, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z git timeout ")
        self.assertIn(f"cwd={str(self.repo)!r}", message)
        self.assertIn(f"argv={raised.exception.cmd!r}", message)
        self.assertIn("timeout=0.1s", message)
        self.assertRegex(message, r"elapsed=\d+\.\d{3}s$")


class HierarchyTests(unittest.TestCase):
    def test_project_boss_children(self) -> None:
        nodes = [
            {"id": f"{A}|aaaaaaaa", "session_id": A, "agent_id": "aaaaaaaa", "project": "P", "type": "boss", "role": "boss", "status": "active", "last_seen": 10, "events": 2},
            {"id": f"{A}|aaaaaaaa:s1", "session_id": A, "agent_id": "aaaaaaaa:s1", "project": "P", "type": "subagent", "role": "Explore", "status": "idle", "last_seen": 9, "events": 1},
        ]
        edges = [{"source": f"{A}|aaaaaaaa", "target": f"{A}|aaaaaaaa:s1"}]
        events = [{"id": 1, "ts": 10, "event_type": "PreToolUse", "session_id": A, "agent_id": "aaaaaaaa", "tool_name": "Bash"}]
        workers = [{"id": "w", "type": "script_only", "status": "running"}, {"id": "x", "type": "llm_worker", "status": "running", "launch_session": A}]
        projects = srv.build_hierarchy(nodes, edges, events, workers, "P")
        boss = projects[0]["bosses"][0]
        self.assertEqual(projects[0]["name"], "P")
        self.assertEqual(boss["event_count"], 2)
        self.assertEqual(len(boss["events"]), 1)
        self.assertEqual(sorted(c["kind"] for c in boss["children"]), ["script", "subagent", "swarm"])
        self.assertEqual(next(c for c in boss["children"] if c["kind"] == "script")["attached_by"], "project")

    def test_swarm_event_node_folds_into_pipeline_card(self) -> None:
        # Regression: a worker showed twice — as a pipeline card and as a "<boss>:w-<id>" event node.
        nodes = [
            {"id": f"{A}|aaaaaaaa", "session_id": A, "agent_id": "aaaaaaaa", "project": "P", "type": "boss", "role": "boss", "status": "active", "last_seen": 10, "events": 1},
            {"id": f"{A}|aaaaaaaa:w-s01", "session_id": A, "agent_id": "aaaaaaaa:w-s01", "project": "P", "type": "subagent", "role": "swarm", "status": "active", "last_seen": 9, "events": 2},
        ]
        edges = [{"source": f"{A}|aaaaaaaa", "target": f"{A}|aaaaaaaa:w-s01"}]
        events = [{"id": 7, "ts": 9, "event_type": "PostToolUse", "session_id": A, "agent_id": "aaaaaaaa:w-s01", "tool_name": "Read"}]
        workers = [{"id": "s01", "title": "probe 01 readme", "type": "llm_worker", "status": "completed", "launch_session": A}]
        boss = srv.build_hierarchy(nodes, edges, events, workers, "P")[0]["bosses"][0]
        self.assertEqual([c["kind"] for c in boss["children"]], ["swarm"])   # one card, not two
        self.assertEqual(boss["children"][0]["label"], "s01:probe …")
        self.assertEqual([e["id"] for e in boss["children"][0]["events"]], [7])


class FullTitleTests(unittest.TestCase):
    def test_hierarchy_and_timeline_carry_full_title_beside_compact_label(self) -> None:
        S = "f1f1f1f1-full-title"
        long_title = "Make every swarm name show in full on hover"
        n = srv.register_session(S, long_title)["n"]
        now = srv.time.time()
        for i, (aid, role) in enumerate([("f1f1f1f1", "boss"), ("f1f1f1f1:sub0full", "Very Long Explorer Role")]):
            for et in ("PreToolUse", "PostToolUse"):
                srv.record_event({"timestamp": now - 3 + i, "event_type": et, "session_id": S, "agent_id": aid,
                                  "role": role, "tool_name": "Bash", "tool_input": f"t{i}{et}"})
        with mock.patch.object(srv, "transcript_title", return_value=None):
            nodes = {nd["agent_id"]: nd for nd in srv.get_agent_graph()["nodes"] if nd["session_id"] == S}
            tl = {a["agent_id"]: a for a in srv.get_timeline(now - 60, now)["agents"] if a["session_id"] == S}
        srv._timeline_cache.clear()  # don't leak this live snapshot into later tests
        for got in (nodes, tl):
            self.assertEqual(got["f1f1f1f1"]["title"], f"{n}: {long_title}")
            self.assertEqual(got["f1f1f1f1"]["label"], f"{n}:Make e…")
            self.assertEqual(got["f1f1f1f1:sub0full"]["title"], "Very Long Explorer Role")
            self.assertEqual(got["f1f1f1f1:sub0full"]["label"], "Very L…")
        rows = [ev(1.0, "PreToolUse", A, "aaaaaaaa", "Bash")]
        agents, _ = srv.compute_spans(rows, now=2.0, labels={A: "1:abc…"}, titles={A: "1: abcdef full"})
        self.assertEqual(agents[(A, "aaaaaaaa")]["title"], "1: abcdef full")

class EndedAgentTests(unittest.TestCase):
    def _ev(self, sess, aid, role="boss"):
        srv.record_event({"timestamp": srv.time.time(), "event_type": "PreToolUse", "session_id": sess,
                          "agent_id": aid, "role": role, "tool_name": "Bash", "tool_input": f"x{srv.time.time()}"})

    def ids(self):
        return {n["agent_id"] for n in srv.get_agent_graph()["nodes"]}

    def test_ended_boss_and_its_children_vanish_then_resume_revives(self) -> None:
        S = "e1e1e1e1-boss-session"
        self._ev(S, "e1e1e1e1")
        self._ev(S, "e1e1e1e1:sub00001", role="Explore")
        self.assertTrue({"e1e1e1e1", "e1e1e1e1:sub00001"} <= self.ids())
        srv.mark_ended(S, "e1e1e1e1", "prompt_input_exit")          # SessionEnd of the boss
        self.assertFalse({"e1e1e1e1", "e1e1e1e1:sub00001"} & self.ids())
        self._ev(S, "e1e1e1e1")                                      # resumed: new tool call
        self.assertIn("e1e1e1e1", self.ids())

    def test_subagent_stop_hides_only_that_subagent(self) -> None:
        S = "e2e2e2e2-boss-session"
        self._ev(S, "e2e2e2e2")
        self._ev(S, "e2e2e2e2:sub00002", role="Plan")
        srv.mark_ended(S, "e2e2e2e2:sub00002", "SubagentStop")
        ids = self.ids()
        self.assertIn("e2e2e2e2", ids)
        self.assertNotIn("e2e2e2e2:sub00002", ids)

    def _workflow(self, sess: str, status: str, agents: dict[str, str]) -> None:
        d = Path(_tmp_home.name) / ".claude" / "projects" / "-tmp-wf" / sess / "workflows"
        d.mkdir(parents=True, exist_ok=True)
        srv.CLAUDE_PROJECTS = d.parents[2]
        progress = [{"type": "workflow_phase", "index": 1, "title": "Verify"}] + [
            {"type": "workflow_agent", "agentId": a, "state": st, "label": a[:4]} for a, st in agents.items()]
        (d / "wf_test-0001.json").write_text(srv.json.dumps({"runId": "wf_test-0001", "status": status,
                                                              "workflowProgress": progress}))

    def test_workflow_subagents_without_subagent_stop_leave_when_the_run_is_over(self) -> None:
        # Regression: SubagentStop never arrived for 16 of 42 workflow agents (dropped while the dashboard was
        # busy) and a killed run fires none at all, so their idle cards stayed until GRAPH_WINDOW_S expired.
        S = "e3e3e3e3-boss-session"
        self._ev(S, "e3e3e3e3")
        for a in ("a9a14758", "ad1a31d9", "a0c1fb87"):
            self._ev(S, f"e3e3e3e3:{a}", role="workflow-subagent")
        self._workflow(S, "running", {"a9a14758adf2ee04c": "done", "ad1a31d9ec54b0a18": "progress"})
        ids = self.ids()
        self.assertNotIn("e3e3e3e3:a9a14758", ids)                  # done while the run goes on
        self.assertTrue({"e3e3e3e3", "e3e3e3e3:ad1a31d9", "e3e3e3e3:a0c1fb87"} <= ids)
        self._workflow(S, "killed", {"a9a14758adf2ee04c": "done", "ad1a31d9ec54b0a18": "progress"})
        ids = self.ids()
        self.assertNotIn("e3e3e3e3:ad1a31d9", ids)                  # killed run: its in-progress agents are over too
        self.assertTrue({"e3e3e3e3", "e3e3e3e3:a0c1fb87"} <= ids)   # boss and agents of other runs stay
        now = srv.time.time()
        timeline = {a["agent_id"] for a in srv.get_timeline(now - 60, now)["agents"]}
        self.assertFalse({"e3e3e3e3:a9a14758", "e3e3e3e3:ad1a31d9"} & timeline)
        self.assertIn("e3e3e3e3", timeline)


class ProjectStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self.proj = Path(_tmp_home.name) / ".claude" / "projects" / "-tmp-ps"
        (self.proj / "s-ps-1" / "subagents").mkdir(parents=True, exist_ok=True)
        srv.CLAUDE_PROJECTS = self.proj.parent
        srv._transcript_path.clear()
        (self.proj / "s-ps-1.jsonl").write_text(
            '{"type":"assistant","message":{"model":"claude-sonnet-5-5"}}\n'
            '{"type":"attachment","x":"[SantaClaude Active Skill: git-repo-hygiene (score 0.61)]"}\n'
            '{"type":"attachment","x":"[SantaClaude Active Skill: git-repo-hygiene (score 0.58)]"}\n'
            '{"type":"attachment","x":"[SantaClaude Active Skill: unity-cli (score 0.70)]"}\n'
            '{"type":"assistant","message":{"model":"claude-opus-5-5"}}\n')
        (self.proj / "s-ps-1" / "subagents" / "agent-abc12345deadbeef.jsonl").write_text(
            '{"type":"user"}\n{"type":"assistant","message":{"model":"claude-haiku-4-5-20251001"}}\n')

    def test_memory_project_id_matches_plugin_aliases(self) -> None:
        self.assertEqual(srv.memory_project_id("SantaClaude"), "santaclaude")
        self.assertEqual(srv.memory_project_id("DemoApp"), "demoapp")
        self.assertEqual(srv._clean_project("demo-app"), "demo-app")
        with mock.patch.dict(srv.PROJECT_ALIASES, {"legacy-app": "lapp"}):
            self.assertEqual(srv.memory_project_id("legacy-app"), "lapp")
            self.assertEqual(srv._clean_project("legacy-app"), "legacy-app")

    def test_agent_model_from_transcripts(self) -> None:
        self.assertEqual(srv.agent_model("s-ps-1", "s-ps-1"[:8]), "claude-opus-5-5")         # boss: latest model
        self.assertEqual(srv.agent_model("s-ps-1", "s-ps-1"[:8] + ":abc12345"), "claude-haiku-4-5-20251001")
        self.assertIsNone(srv.agent_model("s-ps-1", "s-ps-1"[:8] + ":w-s01"))                  # swarm: from pipeline

    def test_skill_injections_counted_from_transcript(self) -> None:
        r = srv._skills_injected(["s-ps-1"])
        self.assertEqual((r["injected"], r["distinct"], r["top"][0]), (3, 2, "git-repo-hygiene"))


class EventIngestTests(unittest.TestCase):
    """Regression: with ~40 agents reporting at once the dashboard held its db lock most of the time, so the hooks'
    500/800 ms POSTs timed out (~900 BrokenPipe) and SubagentStop / tool events were lost."""

    class CountingLock:
        def __init__(self, inner):
            self.inner, self.n = inner, 0

        def __enter__(self):
            self.inner.acquire()
            self.n += 1

        def __exit__(self, *a):
            self.inner.release()

        def locked(self):
            return self.inner.locked()

    def setUp(self) -> None:
        self.real_lock, self.real_notify = srv._db_lock, srv.send_macos_notification
        srv._db_lock = self.CountingLock(self.real_lock)

    def tearDown(self) -> None:
        srv._db_lock, srv.send_macos_notification = self.real_lock, self.real_notify

    def _pre(self, inp: str) -> dict:
        return srv.record_event({"event_type": "PreToolUse", "session_id": "ingest-1", "agent_id": "ingest-1",
                                 "tool_name": "Read", "tool_input": inp})

    def test_one_lock_acquisition_per_event(self) -> None:
        self._pre("one-lock")                       # old code: duration/loop/ended/insert each took the lock
        srv.record_event({"event_type": "PostToolUse", "session_id": "ingest-1", "agent_id": "ingest-1",
                          "tool_name": "Read", "tool_input": "one-lock"})
        self.assertEqual(srv._db_lock.n, 2)

    def test_loop_alert_never_runs_under_the_db_lock(self) -> None:
        # osascript blocks up to 1.5 s; old code ran it while holding the lock every hook request waits on
        seen = srv.threading.Event()
        held = []
        srv.send_macos_notification = lambda *a: (held.append(srv._db_lock.locked()), seen.set())
        for _ in range(3):
            r = self._pre("same-input-3x")
        self.assertTrue(r["is_loop"])
        self.assertTrue(seen.wait(2))
        self.assertEqual(held, [False])

    def test_hot_lookups_use_composite_indexes_and_wal(self) -> None:
        with srv._db() as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            loop = " ".join(r[-1] for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT count(*) FROM events WHERE ts > ? AND event_type = 'PreToolUse' "
                "AND tool_name = ? AND tool_input = ?", (0, "Read", "x")))
            dur = " ".join(r[-1] for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT ts FROM events WHERE event_type = 'PreToolUse' AND session_id = ? "
                "AND tool_name = ? AND tool_input = ? ORDER BY id DESC LIMIT 1", ("s", "Read", "x")))
        self.assertIn("idx_events_type_ts", loop)   # old: idx_events_type = every PreToolUse ever stored
        self.assertIn("idx_events_sess_tool", dur)

    def test_fd_soft_limit_raised_from_launchd_default(self) -> None:
        res = srv.resource
        soft, hard = res.getrlimit(res.RLIMIT_NOFILE)
        try:
            res.setrlimit(res.RLIMIT_NOFILE, (256, hard))
            srv._raise_fd_limit()
            new_soft = res.getrlimit(res.RLIMIT_NOFILE)[0]
            self.assertGreaterEqual(new_soft, 4096 if hard == res.RLIM_INFINITY else min(4096, hard))
        finally:
            res.setrlimit(res.RLIMIT_NOFILE, (soft, hard))


class WorkerLivenessTests(unittest.TestCase):
    """Regression: finished swarm workers stayed on the timeline because `claude --print` never fires SessionEnd."""

    def test_worker_id_matches_hook_format(self) -> None:
        self.assertEqual(srv.worker_agent_id("d43e5dae-xxxx", "chainA"), "d43e5dae:w-chainA")
        self.assertEqual(srv.worker_agent_id("d43e5dae-xxxx", "branches"), "d43e5dae:w-branch")  # hook slices to 8

    def test_only_running_pipeline_workers_are_live(self) -> None:
        pf = Path(_tmp_home.name) / ".santaclaude" / "active_pipeline.json"
        pf.parent.mkdir(parents=True, exist_ok=True)
        pf.write_text(srv.json.dumps({"session_id": "d43e5dae-xxxx", "status": "running", "tasks": [
            {"id": "run1", "status": "running"}, {"id": "done1", "status": "completed"}]}))
        live = srv.running_workers()
        self.assertFalse(srv.is_dead_worker("d43e5dae-xxxx", "d43e5dae:w-run1", live))
        self.assertTrue(srv.is_dead_worker("d43e5dae-xxxx", "d43e5dae:w-done1", live))
        self.assertTrue(srv.is_dead_worker("d43e5dae-xxxx", "d43e5dae:w-oldrun", live))   # from an earlier pipeline
        self.assertFalse(srv.is_dead_worker("d43e5dae-xxxx", "d43e5dae:sub12345", live))  # subagents: not workers


class KillWorkerTests(unittest.TestCase):
    """Dashboard SIGKILL button: kills the worker's whole group, and never a pid that is no longer that worker."""

    def setUp(self) -> None:
        self.f = Path(tempfile.mkdtemp()) / "active_pipeline.json"
        # worker = own process group (like the runner's detached spawn) with a grandchild; this test is its runner
        self.proc = srv.subprocess.Popen(["/bin/sh", "-c", "sleep 60 & wait"], start_new_session=True)
        self.addCleanup(self._reap)

    def _reap(self) -> None:
        try:
            os.killpg(self.proc.pid, srv.signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait(5)

    def write(self, runner: int, status: str = "running") -> None:
        self.f.write_text(srv.json.dumps({"runner_pid": runner, "status": "running",
                                          "tasks": [{"id": "w1", "status": status, "pid": self.proc.pid}]}))

    def group_alive(self) -> bool:
        r = srv.subprocess.run(["pgrep", "-g", str(self.proc.pid)], capture_output=True, text=True)
        return bool(r.stdout.strip())

    def test_kills_worker_and_its_subprocesses(self) -> None:
        self.write(os.getpid())
        srv.time.sleep(0.2)  # let sh start its sleep child
        code, resp = srv.kill_worker("w1", self.f)
        self.assertEqual(code, 200, resp)
        self.assertEqual(self.proc.wait(5), -srv.signal.SIGKILL)
        srv.time.sleep(0.2)
        self.assertFalse(self.group_alive())

    def test_records_relay_reason_before_signalling(self) -> None:
        self.write(os.getpid())
        real_killpg = os.killpg

        def checked_killpg(pid, sig):
            marker = srv.json.loads(Path(f"{self.f}.{pid}.relay.json").read_text())
            self.assertEqual(marker["task"], "w1")
            self.assertEqual(marker["action"], "relay")
            self.assertEqual(marker["by"], "dashboard")
            self.assertEqual(marker["reason"], "killed from the dashboard")
            self.assertEqual(marker["pid"], self.proc.pid)
            self.assertIn("at", marker)
            real_killpg(pid, sig)

        with mock.patch.object(srv.os, "killpg", side_effect=checked_killpg):
            self.assertEqual(srv.kill_worker("w1", self.f)[0], 200)
        self.assertEqual(self.proc.wait(5), -srv.signal.SIGKILL)

    def test_request_sidecars_are_not_pipeline_files(self) -> None:
        self.write(os.getpid())
        for name in ("other.cancel.json", "other.json.123.relay.json"):
            (self.f.parent / name).write_text('{"task": "w1", "by": "cli"}')
        with mock.patch.object(srv, "pipelines_dir", return_value=self.f.parent), \
             mock.patch.object(srv, "legacy_pipeline_file", return_value=self.f.parent / "absent"):
            self.assertEqual(srv.pipeline_files(), [self.f])

    def test_refuses_pid_not_owned_by_the_runner(self) -> None:
        self.write(1)  # stale file / recycled pid: the process is not this runner's child
        code, _ = srv.kill_worker("w1", self.f)
        self.assertEqual(code, 409)
        self.assertIsNone(self.proc.poll())

    def test_refuses_finished_or_unknown_task(self) -> None:
        self.write(os.getpid(), status="completed")
        self.assertEqual(srv.kill_worker("w1", self.f)[0], 404)
        self.assertEqual(srv.kill_worker("nope", self.f)[0], 404)
        self.assertIsNone(self.proc.poll())


class ConcurrentPipelinesTests(unittest.TestCase):
    """Regression: /santa run kept ONE global ~/.santaclaude/active_pipeline.json, so a swarm started from another
    project (DemoApp) overwrote this one's state and the dashboard showed only one of two running pipelines."""

    @classmethod
    def setUpClass(cls) -> None:
        import threading
        cls.httpd = srv._ThreadedServer(("127.0.0.1", 0), srv.SantaDashboardHandler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self) -> None:
        self.home = Path(_tmp_home.name) / ".santaclaude"
        self.dir = self.home / "pipelines"
        self._clean()
        self.addCleanup(self._clean)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _clean(self) -> None:
        for f in (list(self.dir.glob("*")) if self.dir.exists() else []) + [self.home / "active_pipeline.json"]:
            f.unlink(missing_ok=True)

    def pipe(self, pipe_id: str, name: str, sess: str, runner: int | None = None, age_s: float = 0, **task) -> dict:
        data = {"pipelineId": pipe_id, "name": name, "status": "running", "cwd": f"/nowhere/{name}", "session_id": sess,
                "runner_pid": runner if runner is not None else os.getpid(),
                "tasks": [dict({"id": "t1", "title": f"{name} task", "status": "running", "worktree": "/nope"}, **task)]}
        f = self.dir / f"{pipe_id}.json"
        f.write_text(srv.json.dumps(data))
        if age_s:
            t = srv.time.time() - age_s
            os.utime(f, (t, t))
        return data

    def get(self, path: str) -> dict:
        with srv.urllib.request.urlopen(self.base + path, timeout=10) as r:
            return srv.json.loads(r.read())

    def test_static_files_always_revalidate(self) -> None:
        # without it the browser kept a heuristically-cached old JS next to the new index.html
        for path in ("/", "/app.js", "/tabs/chat.js"):
            with srv.urllib.request.urlopen(self.base + path, timeout=10) as r:
                self.assertEqual(r.headers.get("Cache-Control"), "no-cache", path)

    def test_pages_stamp_asset_urls_with_mtime(self) -> None:
        # the Cloudflare edge kept old assets under the same URL; a new ?v= per change forces a fresh fetch
        app_mtime = int((srv.V2_STATIC_DIR / "app.js").stat().st_mtime)
        chat_mtime = int((srv.V2_STATIC_DIR / "tabs/chat.js").stat().st_mtime)
        with srv.urllib.request.urlopen(self.base + "/?theme=dark", timeout=10) as r:
            html = r.read().decode()
            self.assertEqual(r.headers.get("Cache-Control"), "no-cache")
        self.assertIn(f'src="app.js?v={app_mtime}"', html)
        self.assertIn(f'src="tabs/chat.js?v={chat_mtime}"', html)
        self.assertRegex(html, r'href="base\.css\?v=\d+"')

    def test_status_endpoint_returns_both_running_pipelines(self) -> None:
        self.pipe("pipe_demo", "demo-swarm", "dddddddd-9")
        b = self.pipe("pipe_santa", "santa-swarm", "ssssssss-2")
        (self.home / "active_pipeline.json").write_text(srv.json.dumps(b))  # legacy mirror of the newest: no duplicate
        workers = self.get("/api/status")["workers"]
        self.assertEqual(sorted((w["pipeline_id"], w["pipeline"], w["id"]) for w in workers),
                         [("pipe_demo", "demo-swarm", "t1"), ("pipe_santa", "santa-swarm", "t1")])

    def test_hierarchy_endpoint_shows_workers_of_both_pipelines(self) -> None:
        self.pipe("pipe_demo", "demo-swarm", "dddddddd-9")
        self.pipe("pipe_santa", "santa-swarm", "ssssssss-2")
        kids = [c for p in self.get("/api/hierarchy")["projects"]
                for c in p.get("orphans", []) + [k for b in p["bosses"] for k in b["children"]]]
        self.assertEqual(sorted(c["pipeline"] for c in kids if c.get("kind") == "swarm"), ["demo-swarm", "santa-swarm"])

    def test_running_workers_from_every_pipeline(self) -> None:
        self.pipe("pipe_demo", "demo-swarm", "dddddddd-9")
        self.pipe("pipe_santa", "santa-swarm", "ssssssss-2")
        live = srv.running_workers()
        self.assertFalse(srv.is_dead_worker("dddddddd-9", "dddddddd:w-t1", live))
        self.assertFalse(srv.is_dead_worker("ssssssss-2", "ssssssss:w-t1", live))

    def test_legacy_only_file_from_old_runner_still_shown(self) -> None:
        (self.home / "active_pipeline.json").write_text(srv.json.dumps(
            {"pipelineId": "pipe_old", "name": "old", "status": "running", "tasks": [{"id": "x", "status": "running"}]}))
        self.pipe("pipe_new", "new", "nnnnnnnn-1")
        self.assertEqual(sorted(w["pipeline"] for w in srv.get_worker_cards()), ["new", "old"])

    def test_pipeline_of_a_killed_runner_expires(self) -> None:
        dead = srv.subprocess.Popen(["true"])
        dead.wait()
        self.pipe("pipe_dead", "dead", "dddddddd-1", runner=dead.pid, age_s=3600)  # SIGKILLed: still says running
        self.pipe("pipe_live", "live", "llllllll-1", age_s=3600)
        self.assertEqual([w["pipeline"] for w in srv.get_worker_cards()], ["live"])
        self.assertNotIn(("dddddddd-1", "dddddddd:w-t1"), srv.running_workers())

    def test_kill_needs_pipeline_id_when_task_ids_collide(self) -> None:
        self.pipe("pipe_demo", "demo-swarm", "dddddddd-9", runner=1, pid=999999)
        self.pipe("pipe_santa", "santa-swarm", "ssssssss-2", runner=1, pid=999998)
        code, resp = srv.kill_worker("t1")
        self.assertEqual(code, 409)
        self.assertIn("pipeline_id", resp["message"])
        code, resp = srv.kill_worker("t1", pipeline_id="pipe_santa")  # resolved to one task; pid not the runner's child
        self.assertEqual(code, 409)
        self.assertIn("999998", resp["message"])
        self.assertEqual(srv.kill_worker("t1", pipeline_id="pipe_nope")[0], 404)


class PoolEditorTests(unittest.TestCase):
    """Pool editor writes config/santaclaude.json; run against a temp copy so the real config is never touched."""

    def setUp(self) -> None:
        d = Path(tempfile.mkdtemp())
        self.cfg = d / "santaclaude.json"
        self.cfg.write_text(srv.json.dumps({"keep": "me", "mode_routes": {"fast": {"note": "n", "rotation": [
            {"provider": "a", "model": "glm-5.3-flash", "weight": 40}]}}, "shared_pool": {"rotation": [
            {"provider": "a", "model": "grok-4.7", "weight": 10}]}}))
        (d / "default.json").write_text(srv.json.dumps({"fast": [{"model": "gemini-3.8-flash", "weight": 20}],
                                                        "normal": [{"model": "glm-5.3-flash", "weight": 40}]}))
        self._orig = (srv.CONFIG_PATH, srv.DEFAULT_POOLS_PATH, srv.POOL_HISTORY_PATH, srv._refresh_next_fast)
        srv.CONFIG_PATH, srv.DEFAULT_POOLS_PATH, srv.POOL_HISTORY_PATH = self.cfg, d / "default.json", d / "hist.jsonl"
        srv._refresh_next_fast = lambda: None

    def tearDown(self) -> None:
        srv.CONFIG_PATH, srv.DEFAULT_POOLS_PATH, srv.POOL_HISTORY_PATH, srv._refresh_next_fast = self._orig

    def test_save_writes_pools_keeps_other_keys_and_logs_changes(self) -> None:
        base = srv.read_pool_config()["hash"]
        code, r = srv.write_pools({"fast": [{"model": "glm-5.3-flash", "weight": 30}, {"model": "mimo-v2.6-flash", "weight": 70}],
                                   "normal": [{"model": "grok-4.7", "weight": 10}]}, base, "save")
        self.assertEqual(code, 200)
        saved = srv.json.loads(self.cfg.read_text())
        self.assertEqual(saved["keep"], "me")
        self.assertEqual(saved["mode_routes"]["fast"]["note"], "n")
        # fast is equal turns and fixed low effort: incoming weights and per-entry efforts are dropped
        self.assertEqual(saved["mode_routes"]["fast"]["rotation"],
                         [{"provider": "a", "model": "glm-5.3-flash"},
                          {"provider": "a", "model": "mimo-v2.6-flash"}])
        self.assertEqual(r["changes"], ["fast: + a/mimo-v2.6-flash"])
        self.assertEqual(srv.pool_history()[0]["action"], "save")

    def test_normal_weight_changes_are_logged_and_fast_weight_changes_are_not(self) -> None:
        base = srv.read_pool_config()["hash"]
        code, r = srv.write_pools({"fast": [{"model": "glm-5.3-flash"}],
                                   "normal": [{"model": "grok-4.7", "weight": 55}]}, base, "save")
        self.assertEqual(code, 200)
        self.assertEqual(r["changes"], ["normal: a/grok-4.7 w10 -> w55"])

    def test_stale_editor_gets_409_and_nothing_is_written(self) -> None:
        before = self.cfg.read_text()
        code, r = srv.write_pools({"fast": [{"model": "x", "weight": 1}], "normal": [{"model": "y", "weight": 1}]}, "stale-hash", "save")
        self.assertEqual((code, r["status"]), (409, "conflict"))
        self.assertEqual(self.cfg.read_text(), before)

    def test_save_preserves_pinned_pool(self) -> None:
        # the editor only knows fast + normal; the pinned pool (critical work, high effort) must survive a save as-is
        pinned = {"rotation": [{"provider": "agy", "model": "claude-opus-5-5-high", "weight": 45, "effort": "high"},
                               {"provider": "agy", "model": "gemini-4-argon-high", "weight": 35, "effort": "high"}],
                  "note": "critical work — BenchLM 2026-10-19"}
        cfg = srv.json.loads(self.cfg.read_text())
        cfg["mode_routes"]["pinned"] = pinned
        self.cfg.write_text(srv.json.dumps(cfg, indent=2, ensure_ascii=False))
        base = srv.read_pool_config()["hash"]
        code, _ = srv.write_pools({"fast": [{"model": "mimo-v2.6-flash", "weight": 7}],
                                   "normal": [{"model": "grok-4.7", "weight": 3}]}, base, "save")
        self.assertEqual(code, 200)
        saved = srv.json.loads(self.cfg.read_text())
        self.assertEqual(saved["mode_routes"]["pinned"], pinned)
        self.assertEqual(srv.json.dumps(saved["mode_routes"]["pinned"], ensure_ascii=False),
                         srv.json.dumps(pinned, ensure_ascii=False))  # same keys, same order
        self.assertEqual([m["model"] for m in saved["mode_routes"]["fast"]["rotation"]], ["mimo-v2.6-flash"])

    def test_validation_rejects_bad_input(self) -> None:
        _, errs = srv.validate_pools({"fast": [{"model": "claude-opus-5-5"}, {"model": "b"}, {"model": "b"}],
                                      "normal": [{"model": "a", "weight": 0}, {"model": "c", "weight": 1},
                                                 {"model": "c", "weight": 2}]})
        joined = " | ".join(errs)
        for frag in ("fast: b listed twice", "normal: a weight must be 1-100", "normal: c listed twice"):
            self.assertIn(frag, joined)
        self.assertNotIn("claude-opus-5-5", joined)
        _, errs = srv.validate_pools({"fast": [], "normal": []})
        self.assertIn("fast: needs at least one model", errs)
        self.assertIn("normal: needs at least one model", errs)

    def test_agy_and_muse_entries_save_with_their_provider(self) -> None:
        # agy/muse keep their provider (stored as base); gateway claude-* models are allowed in pools (run on Pi, skipped on Claude CLI)
        pools, errs = srv.validate_pools({"fast": [{"provider": "agy", "model": "claude-opus-5-5-high", "weight": 2},
                                                   {"provider": "muse", "model": "muse-spark-1.3", "weight": 1}],
                                          "normal": [{"provider": "a", "model": "claude-opus-5-5", "weight": 1}]})
        self.assertEqual(errs, [])
        self.assertEqual([(m["provider"], m["model"]) for m in pools["fast"]],
                         [("agy", "claude-opus-5-5"), ("muse", "muse-spark-1.3")])
        self.assertEqual([(m["provider"], m["model"]) for m in pools["normal"]],
                         [("a", "claude-opus-5-5")])
        self.assertFalse(srv.cli_usable("claude-opus-5-5", "a", "claude"))
        self.assertTrue(srv.cli_usable("claude-opus-5-5", "a", "pi"))

    def test_agy_and_muse_effort_suffix_and_per_entry_effort_are_stripped(self) -> None:
        # agy and muse entries strip their tier suffix to base; `a` ids keep any `-low` in their real model name; no entry has an effort key
        pools, errs = srv.validate_pools({"fast": [{"provider": "agy", "model": "gemini-4-argon-medium", "weight": 1, "effort": "low"},
                                                   {"provider": "muse", "model": "muse-wonder-1.0-xhigh", "weight": 1, "effort": "low"},
                                                   {"provider": "muse", "model": "muse-spark-1.3", "weight": 1, "effort": "high"},
                                                   {"provider": "a", "model": "glm-5.3-flash-low", "weight": 1, "effort": "medium"}],
                                          "normal": [{"provider": "a", "model": "y", "weight": 1, "effort": "high"}]})
        self.assertEqual(errs, [])
        self.assertEqual([m["model"] for m in pools["fast"]],
                         ["gemini-4-argon", "muse-wonder-1.0", "muse-spark-1.3", "glm-5.3-flash-low"])
        for p in ("fast", "normal"):
            for m in pools[p]:
                self.assertNotIn("effort", m)

    def test_reset_restores_defaults(self) -> None:
        code, _ = srv.reset_pools(srv.read_pool_config()["hash"])
        self.assertEqual(code, 200)
        cfg = srv.read_pool_config()
        self.assertEqual([m["model"] for m in cfg["fast"]], ["gemini-3.8-flash"])
        self.assertEqual(srv.pool_history()[0]["action"], "reset-default")


class SessionNumberTests(unittest.TestCase):
    def test_numbers_are_daily_sequential_and_idempotent(self) -> None:
        a = srv.register_session("s-day1-a", "Parallel Worker Cards stuck", day="2099-01-01")
        b = srv.register_session("s-day1-b", None, day="2099-01-01")
        again = srv.register_session("s-day1-a", "other title", day="2099-01-01")
        self.assertEqual((a["n"], b["n"]), (1, 2))
        self.assertEqual(again["n"], 1)                          # same session keeps its number
        self.assertEqual(again["title"], "Parallel Worker Cards stuck")  # first title wins
        self.assertEqual(a["label"], "1:Parall…")

    def test_resume_on_new_day_renumbers(self) -> None:
        srv.register_session("s-r-old", "Old work", day="2099-04-01")
        srv.register_session("s-r-new", "today first", day="2099-04-02")
        r = srv.register_session("s-r-old", None, day="2099-04-02", renew=True)
        self.assertEqual((r["day"], r["n"], r["title"]), ("2099-04-02", 2, "Old work"))
        self.assertEqual(srv.register_session("s-r-old", None, day="2099-04-02", renew=True)["n"], 2)  # same day: stable

    def test_numbering_restarts_next_day(self) -> None:
        srv.register_session("s-d2-a", "x", day="2099-02-01")
        self.assertEqual(srv.register_session("s-d2-b", "y", day="2099-02-02")["n"], 1)

    def test_concurrent_registration_never_duplicates(self) -> None:
        import threading
        out: list[int] = []
        ts = [threading.Thread(target=lambda i=i: out.append(srv.register_session(f"s-c-{i}", day="2099-03-01")["n"]))
              for i in range(20)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(sorted(out), list(range(1, 21)))

    def test_lazy_numbering_follows_start_order_and_skips_non_sessions(self) -> None:
        # Regression: numbers were handed out per panel query, so a later session could get #1.
        proj = Path(_tmp_home.name) / ".claude" / "projects" / "-tmp-lazy"
        proj.mkdir(parents=True, exist_ok=True)
        srv.CLAUDE_PROJECTS = proj.parent
        srv._transcript_path.clear()
        base = srv.time.mktime(srv.time.strptime("2099-05-01", "%Y-%m-%d")) + 3600
        for i, sid in enumerate(["s-lz-early", "s-lz-mid", "s-lz-late"]):
            (proj / f"{sid}.jsonl").write_text(f'{{"type":"custom-title","customTitle":"Task {i}"}}\n')
            srv.record_event({"timestamp": base + i * 60, "event_type": "PreToolUse", "session_id": sid, "tool_name": "Bash"})
        srv.record_event({"timestamp": base + 10, "event_type": "PreToolUse", "session_id": "loop-test", "tool_name": "Bash"})
        late_first = srv.session_labels({"s-lz-late"})   # the late one is asked about first
        allv = srv.session_labels({"s-lz-early", "s-lz-mid", "s-lz-late", "loop-test"})
        self.assertEqual(late_first["s-lz-late"], "3:Task 2")
        self.assertEqual([allv[k] for k in ("s-lz-early", "s-lz-mid")], ["1:Task 0", "2:Task 1"])
        self.assertEqual(allv["loop-test"], "loop-t…")    # no transcript → not a real session, not numbered
        self.assertEqual(srv.session_label(3, "Fix", "zz"), "3:Fix")

    def test_title_read_from_transcript_and_number_prefix_stripped(self) -> None:
        proj = Path(_tmp_home.name) / ".claude" / "projects" / "-tmp-x"
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "s-tr-1.jsonl").write_text(
            '{"type":"user","message":{"content":"first prompt here"}}\n'
            '{"type":"custom-title","customTitle":"Old"}\n'
            '{"type":"custom-title","customTitle":"4:Parallel worker cards"}\n')
        srv.CLAUDE_PROJECTS = proj.parent
        self.assertEqual(srv.transcript_title("s-tr-1"), "Parallel worker cards")
        (proj / "s-tr-2.jsonl").write_text('{"type":"user","message":{"content":"Fix the login bug"}}\n')
        self.assertEqual(srv.transcript_title("s-tr-2"), "Fix the login bug")


if __name__ == "__main__":
    unittest.main()
