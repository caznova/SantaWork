"""Regression: Swarm page cards re-ordered by last activity on every poll, so the card being read jumped away.

Projects must stay alphabetical and bosses in start order, regardless of which agent got the newest hook event.
"""
from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

# server.py creates ~/.santaclaude/events.db at import; point HOME at a throwaway dir first.
# HOME is restored right after import: leaving it hijacked pollutes every later module
# (Path.home() is called at runtime by pipeline_files() etc.).
_tmp_home = tempfile.TemporaryDirectory()
_prev_home = os.environ.get("HOME")
os.environ["HOME"] = _tmp_home.name

SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
spec = importlib.util.spec_from_file_location("dashboard_server_order", SERVER)
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

if _prev_home is not None:
    os.environ["HOME"] = _prev_home


def boss(sess: str, project: str, first_seen: float, last_seen: float) -> dict:
    return {"id": f"{sess}|{sess[:8]}", "session_id": sess, "agent_id": sess[:8], "project": project,
            "type": "boss", "role": "boss", "status": "active", "last_seen": last_seen,
            "first_seen": first_seen, "events": 1}


class HierarchyOrderTests(unittest.TestCase):
    """build_hierarchy must return projects/bosses in a stable order, not by recency."""

    def test_projects_alphabetical_even_when_another_project_is_newer(self) -> None:
        nodes = [boss("sess-zeta-0001", "zeta", 10.0, 300.0),      # newest event: must NOT jump to front
                 boss("sess-alpha-0001", "Alpha", 20.0, 100.0),
                 boss("sess-beta-0001", "beta", 30.0, 200.0)]
        names = [p["name"] for p in srv.build_hierarchy(nodes, [], [], [], None)]
        self.assertEqual(names, ["Alpha", "beta", "zeta"])

    def test_bosses_stay_in_start_order_after_the_later_one_gets_a_newer_event(self) -> None:
        first, second = "sess-first-0001", "sess-second001"
        nodes = [boss(first, "P", 10.0, 50.0),
                 boss(second, "P", 20.0, 300.0)]  # started later and is now the most active
        projects = srv.build_hierarchy(nodes, [], [], [], None)
        self.assertEqual([b["session_id"] for b in projects[0]["bosses"]], [first, second])

    def test_worker_without_launch_session_attaches_to_most_recently_active_boss(self) -> None:
        # Attachment still means "most recently active boss", even though the card list no longer sorts by that.
        older, newer = "sess-older-0001", "sess-newer-0001"
        nodes = [boss(older, "P", 10.0, 50.0),
                 boss(newer, "P", 20.0, 300.0)]
        workers = [{"id": "w1", "title": "probe", "type": "llm_worker", "status": "running",
                    "launch_project": "P"}]  # no launch_session
        projects = srv.build_hierarchy(nodes, [], [], workers, "P")
        children = {b["session_id"]: b["children"] for b in projects[0]["bosses"]}
        self.assertEqual(children[older], [])
        self.assertEqual(len(children[newer]), 1)
        self.assertEqual(children[newer][0]["attached_by"], "project")

    def test_mixed_origins_webchat_with_and_without_project(self) -> None:
        import json
        chat, mail, bound, cli = "sess-webchat-01", "sess-mailboss-1", "sess-bound-0001", "sess-claude-001"
        reg = {chat: {"session_id": chat, "project": ""},
               mail: {"session_id": mail, "project": "", "origin": "mail"},
               bound: {"session_id": bound, "project": "SantaClaude"}}
        old_dir = srv.svc_chat.STATE_DIR
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "chats.json").write_text(json.dumps({"sessions": reg}))
            srv.svc_chat.STATE_DIR = d
            try:
                web = srv.webchat_sessions()
            finally:
                srv.svc_chat.STATE_DIR = old_dir
        self.assertEqual(web, {chat, bound})
        nodes = [boss(chat, "SantaClaude", 10.0, 50.0), boss(mail, "SantaClaude", 20.0, 50.0),
                 boss(bound, "SantaClaude", 30.0, 50.0), boss(cli, "SantaClaude", 40.0, 50.0),
                 dict(boss("sess-agy-000001", "Foo", 5.0, 50.0), harness="agy"),
                 {**boss(chat, "SantaClaude", 11.0, 50.0), "id": f"{chat}|sub1", "agent_id": "sub1", "type": "subagent"}]
        edges = [{"source": f"{chat}|{chat[:8]}", "target": f"{chat}|sub1"}]
        workers = [{"id": "w1", "title": "t", "type": "llm_worker", "status": "running", "launch_session": chat}]
        projects = {p["name"]: p for p in srv.build_hierarchy(nodes, edges, [], workers, "SantaClaude", web)}
        self.assertEqual(sorted(projects), ["Foo", "SantaClaude", "WebChat"])
        self.assertEqual([b["session_id"] for b in projects["SantaClaude"]["bosses"]], [mail, cli])
        wb, other = projects["WebChat"]["bosses"]
        self.assertEqual(other["session_id"], bound)
        self.assertEqual((wb["id"], wb["session_id"]), (f"{chat}|{chat[:8]}", chat))  # stable ids for selection/collapse
        self.assertEqual(sorted(c.get("kind") for c in wb["children"]), ["subagent", "swarm"])
        self.assertEqual(projects["Foo"]["bosses"][0]["harness"], "agy")

class OrderAgentsTests(unittest.TestCase):
    """_order_agents must give the same lane order no matter which agent last fired a hook."""

    def agent(self, sess: str, project: str, first: float, last: float, is_boss: bool = True) -> dict:
        return {"session_id": sess, "agent_id": sess[:8], "project": project, "is_boss": is_boss,
                "first_seen": first, "last_seen": last}

    def test_order_stable_after_bumping_last_seen(self) -> None:
        a = self.agent("sess-alpha-0001", "Alpha", 10.0, 100.0)
        b = self.agent("sess-beta-0001", "beta", 20.0, 50.0)
        before = [x["session_id"] for x in srv._order_agents([a, b])]
        b["last_seen"] = 999.0  # the last card gets a fresh event mid-read
        after = [x["session_id"] for x in srv._order_agents([a, b])]
        self.assertEqual(before, ["sess-alpha-0001", "sess-beta-0001"])
        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
