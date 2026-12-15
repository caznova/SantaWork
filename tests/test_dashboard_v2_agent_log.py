"""Contract tests for the local read-only dashboard v2 transcript endpoint."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("serve_v2_agent_log_under_test", ROOT / "dashboard/v2/serve_v2.py")
v2 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v2)


def row(second: int, blocks: list[dict], *, kind: str = "assistant") -> str:
    return json.dumps({"type": kind, "timestamp": f"2026-10-17T00:00:{second:02d}.000Z",
                       "message": {"content": blocks}}) + "\n"


def write_jsonl(path: Path, *records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")

def epoch(second: int) -> float:
    return datetime(2026, 10, 17, 0, 0, second, tzinfo=timezone.utc).timestamp()


class AgentLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.root = self.home / ".claude/projects"
        self.project = self.root / "-Users-alice-projects-SantaClaude"
        self.project.mkdir(parents=True)
        self.session = "session-123"
        self.transcript = self.project / f"{self.session}.jsonl"
        self.home_patch = patch.object(v2.Path, "home", return_value=self.home)
        self.home_patch.start()
        self.addCleanup(self.home_patch.stop)
        self.server = v2.make_server("127.0.0.1", 0, "http://127.0.0.1:1")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, params: str = "session_id=session-123") -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=20)
        try:
            conn.request("GET", "/v2api/agent_log?" + params)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_main_extraction_order_and_empty_thinking(self):
        self.transcript.write_text(
            row(1, [{"type": "thinking", "thinking": "hidden idea"},
                    {"type": "text", "text": "visible answer"},
                    {"type": "tool_use", "name": "Bash", "input": {"command": "pwd"}}])
            + row(2, [{"type": "thinking", "thinking": ""}, {"type": "text", "text": "later"}])
            + row(3, [{"type": "text", "text": "not assistant"}], kind="user"), encoding="utf-8")
        status, data = self.request()
        self.assertEqual(status, 200)
        self.assertTrue(data["available"])
        self.assertEqual(data["source"], "session-123.jsonl")
        entries = data["entries"]
        self.assertEqual([item["kind"] for item in entries], ["thinking", "text", "tool_use", "text"])
        self.assertEqual([item["text"] for item in entries[:2]], ["hidden idea", "visible answer"])
        self.assertEqual(entries[2]["tool"], "Bash")
        self.assertIn('Bash {"command": "pwd"}', entries[2]["text"])
        self.assertEqual(entries[0]["ts"], epoch(1))
        self.assertEqual(data["next_since"], epoch(2))

    def test_since_limit_truncation_and_cache_invalidation(self):
        self.transcript.write_text(
            row(1, [{"type": "text", "text": "first"}])
            + row(2, [{"type": "text", "text": "second"}])
            + row(3, [{"type": "thinking", "thinking": "x" * 20010}]), encoding="utf-8")
        status, data = self.request(f"session_id={self.session}&since={epoch(1)}&limit=2")
        self.assertEqual(status, 200)
        self.assertEqual([entry["kind"] for entry in data["entries"]], ["text", "thinking"])
        self.assertEqual(len(data["entries"][1]["text"]), 20000)
        self.assertTrue(data["entries"][1]["truncated"])
        self.assertEqual(data["next_since"], epoch(3))
        self.assertEqual(self.request(f"session_id={self.session}&limit=1")[1]["entries"][0]["ts"], epoch(3))
        with self.transcript.open("a", encoding="utf-8") as file:
            file.write(row(4, [{"type": "text", "text": "new"}]))
        self.assertEqual(self.request(f"session_id={self.session}&limit=1")[1]["entries"][0]["text"], "new")
        self.assertEqual(self.request(f"session_id={self.session}&since={epoch(4)}")[1]["entries"], [])

    def test_subagent_and_worktree_lookup(self):
        self.transcript.write_text(row(1, [{"type": "text", "text": "main"}]), encoding="utf-8")
        subagents = self.project / self.session / "subagents"
        subagents.mkdir(parents=True)
        (subagents / "agent-a1.jsonl").write_text(row(2, [{"type": "thinking", "thinking": "sub"}]), encoding="utf-8")
        status, data = self.request(f"session_id={self.session}&agent_id=a1")
        self.assertEqual(status, 200)
        self.assertEqual(data["source"], "agent-a1.jsonl")
        self.assertEqual(data["entries"][0]["text"], "sub")
        worktree = "/Users/alice/projects/SantaClaude/.worktrees/task_example"
        worker_project = self.root / "-Users-alice-projects-SantaClaude--worktrees-task-example"
        worker_project.mkdir()
        (worker_project / "old.jsonl").write_text(row(1, [{"type": "text", "text": "old"}]), encoding="utf-8")
        newer = worker_project / "new.jsonl"
        newer.write_text(row(3, [{"type": "thinking", "thinking": "worker"}]), encoding="utf-8")
        status, data = self.request(f"session_id={self.session}&worktree={quote(worktree)}")
        self.assertEqual(status, 200)
        self.assertEqual(data["source"], "new.jsonl")
        self.assertEqual(data["entries"][0]["text"], "worker")
        dotted_worktree = "/Users/alice/projects/SantaClaude/.worktrees/task_v2.1_fix"
        dotted_project = self.root / "-Users-alice-projects-SantaClaude--worktrees-task-v2-1-fix"
        dotted_project.mkdir()
        (dotted_project / "dot.jsonl").write_text(row(4, [{"type": "thinking", "thinking": "dotted"}]), encoding="utf-8")
        status, data = self.request(f"session_id={self.session}&worktree={quote(dotted_worktree)}")
        self.assertEqual(status, 200)
        self.assertEqual(data["source"], "dot.jsonl")
        self.assertEqual(data["entries"][0]["text"], "dotted")

    def test_pi_boss_and_agy_boss_precedence(self):
        pi = self.home / f".pi/agent/sessions/project/date_{self.session}.jsonl"
        write_jsonl(pi, {"type": "session"}, {"type": "message", "message": {
            "role": "assistant", "timestamp": int(epoch(1) * 1000), "content": [
                {"type": "thinking", "thinking": "Pi thought"},
                {"type": "toolCall", "name": "bash", "arguments": {"command": "pwd"}},
            ]}})
        status, data = self.request()
        self.assertEqual((status, data["source"]), (200, pi.name))
        self.assertEqual(data["entries"][0], {"kind": "thinking", "text": "Pi thought", "ts": epoch(1)})
        self.assertEqual(json.loads(data["entries"][1]["value"]), {"command": "pwd"})
        agy = self.home / ".gemini/antigravity/brain" / self.session / ".system_generated/logs/transcript.jsonl"
        write_jsonl(agy, {"type": "PLANNER_RESPONSE", "created_at": "2026-10-17T00:00:02.123456789Z",
                         "thinking": "Agy thought", "content": "Agy answer", "tool_calls": [
                             {"function": {"name": "run_command", "arguments": {"CommandLine": "pwd"}}},
                             {"name": "read_file", "input": {"path": "README.md"}}]})
        status, data = self.request()
        self.assertEqual((status, data["source"]), (200, agy.name))
        self.assertEqual([e["kind"] for e in data["entries"]], ["thinking", "text", "tool_use", "tool_use"])
        self.assertEqual([e["text"] for e in data["entries"][:2]], ["Agy thought", "Agy answer"])
        self.assertEqual(data["entries"][2]["tool"], "run_command")
        self.assertEqual(json.loads(data["entries"][3]["value"]), {"path": "README.md"})
        self.assertEqual(data["next_since"], epoch(2) + 0.123456)
        self.transcript.write_text(row(1, [{"type": "text", "text": "Claude wins"}]))
        self.assertEqual(self.request()[1]["source"], self.transcript.name)

    def test_pi_worker_stream_and_worktree_fallback(self):
        worktree = "/Users/alice/projects/SantaClaude/.worktrees/pi_worker"
        worker = self.home / ".santaclaude/runs/p1/worker-1.log"

        def update(thinking):
            return {"type": "message_update", "assistantMessageEvent": {"type": "thinking_end", "content": thinking}}

        write_jsonl(worker, update("complete thought"), {"type": "message_update", "assistantMessageEvent": {"type": "text_delta"}},
                    {"type": "message_end", "message": {"role": "assistant", "timestamp": epoch(1), "content": [
                        {"type": "thinking", "thinking": "complete thought"}, {"type": "text", "text": "answer"}]}},
                    {"type": "message_start"}, update("live thought"))
        os.utime(worker, (epoch(3), epoch(3)))
        explicit = f"session_id={self.session}&pipeline_id=p1&task_id=worker-1"
        status, data = self.request(explicit)
        self.assertEqual((status, data["source"]), (200, worker.name))
        self.assertEqual([(e["text"], e["ts"]) for e in data["entries"]], [
            ("complete thought", epoch(1)), ("answer", epoch(1)), ("live thought", epoch(3))])
        self.assertEqual(self.request(explicit + f"&since={epoch(1)}")[1]["entries"], data["entries"][-1:])
        state = self.home / ".santaclaude/pipelines/p1.json"
        write_jsonl(state, {"pipelineId": "p1", "tasks": [{"id": "worker-1", "worktree": worktree}]})
        os.utime(state, (epoch(2), epoch(2)))
        older = self.home / ".santaclaude/runs/p0/worker-0.log"
        write_jsonl(older, {"type": "message_start"})
        older_state = state.with_name("p0.json")
        write_jsonl(older_state, {"tasks": [{"id": "worker-0", "worktree": worktree}]})
        os.utime(older_state, (epoch(1), epoch(1)))
        implicit = f"session_id={self.session}&worktree={quote(worktree)}"
        self.assertEqual(self.request(implicit)[1]["source"], worker.name)
        claude = self.root / "-Users-alice-projects-SantaClaude--worktrees-pi-worker/worker.jsonl"
        write_jsonl(claude, {"type": "assistant", "message": {"content": [{"type": "text", "text": "Claude"}]}})
        os.utime(claude, (epoch(2), epoch(2)))
        self.assertEqual(self.request(implicit)[1]["source"], claude.name)
        both = explicit + f"&worktree={quote(worktree)}"
        self.assertEqual(self.request(both)[1]["source"], worker.name)
        os.utime(claude, (epoch(4), epoch(4)))
        self.assertEqual(self.request(both)[1]["entries"], [{"kind": "text", "text": "Claude", "ts": epoch(4)}])
        worker.unlink()
        self.assertEqual(self.request(both)[1]["source"], claude.name)

    def test_worker_log_symlink_outside_runs_is_unavailable(self):
        worker = self.home / ".santaclaude/runs/p1/worker-1.log"
        worker.parent.mkdir(parents=True)
        self.transcript.write_text(row(1, [{"type": "text", "text": "outside"}]))
        worker.symlink_to(self.transcript)
        base = f"session_id={self.session}"
        self.assertFalse(self.request(base + "&pipeline_id=p1&task_id=worker-1")[1]["available"])
        state = self.home / ".santaclaude/pipelines/p1.json"
        worktree = "/Users/alice/projects/SantaClaude/.worktrees/pi_worker"
        write_jsonl(state, {"tasks": [{"id": "worker-1", "worktree": worktree}]})
        self.assertFalse(self.request(base + "&worktree=" + quote(worktree))[1]["available"])

    def test_worktree_symlink_outside_root_is_unavailable(self):
        worktree = "/Users/alice/projects/SantaClaude/.worktrees/task_escape"
        outside = self.home / "outside"
        outside.mkdir()
        (outside / "secret.jsonl").write_text(row(1, [{"type": "thinking", "thinking": "outside"}]), encoding="utf-8")
        (self.root / "-Users-alice-projects-SantaClaude--worktrees-task-escape").symlink_to(outside, target_is_directory=True)
        status, data = self.request(f"session_id={self.session}&worktree={quote(worktree)}")
        self.assertEqual(status, 200)
        self.assertFalse(data["available"])

    def test_bad_parameters_and_unavailable(self):
        for params in ("", "session_id=../secret", "session_id=%2e%2e", "session_id=a/b",
                       "session_id=a&agent_id=../../secret", "session_id=a&agent_id=%2e%2e",
                       "session_id=a&worktree=/tmp/not-a-worktree",
                       "session_id=a&worktree=/Users/alice/projects/X/.worktrees/../escape",
                       "session_id=a&since=NaN", "session_id=a&limit=0",
                       "session_id=a&limit=2001", "session_id=a&limit=abc",
                       "session_id=a&session_id=b", "session_id=a&agent_id=b&worktree=/Users/alice/projects/X/.worktrees/y",
                       "session_id=a&pipeline_id=p", "session_id=a&task_id=t", "session_id=a&pipeline_id=%2e%2e&task_id=t",
                       "session_id=a&pipeline_id=p&task_id=t%2Fx", "session_id=a&pipeline_id=p&task_id="):
            with self.subTest(params=params):
                self.assertEqual(self.request(params)[0], 400)
        status, data = self.request()
        self.assertEqual(status, 200)
        self.assertFalse(data["available"])
        self.assertIn("reason", data)

    def test_symlink_outside_transcript_root_is_unavailable(self):
        outside = self.home / "private.jsonl"
        outside.write_text(row(1, [{"type": "thinking", "thinking": "outside"}]), encoding="utf-8")
        self.transcript.symlink_to(outside)
        status, data = self.request()
        self.assertEqual(status, 200)
        self.assertFalse(data["available"])
        self.assertNotIn("entries", data)

    def test_non_entry_tail_lines_still_find_requested_entry_count(self):
        self.transcript.write_text(
            row(1, [{"type": "thinking", "thinking": "old"}])
            + row(2, [{"type": "thinking", "thinking": ""}])
            + row(3, [{"type": "text", "text": "ignored user"}], kind="user")
            + row(4, [{"type": "text", "text": "new"}]), encoding="utf-8")
        status, data = self.request(f"session_id={self.session}&limit=2")
        self.assertEqual(status, 200)
        self.assertEqual([entry["text"] for entry in data["entries"]], ["old", "new"])

    def test_reads_only_tail_of_large_transcript(self):
        # A sparse 20 MiB first line makes a full-file read observably different
        # from a reverse chunk scan; the needed assistant records are at EOF.
        with self.transcript.open("wb") as file:
            file.write(b" " * (20 * 1024 * 1024) + b"\n")
            file.write(row(1, [{"type": "text", "text": "tail one"}]).encode())
            file.write(row(2, [{"type": "thinking", "thinking": "tail two"}]).encode())
        original = v2.Path.open
        bytes_read = []

        class CountingFile:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self.stream.__exit__(*args)

            def __getattr__(self, name):
                return getattr(self.stream, name)

            def read(self, n=-1):
                data = self.stream.read(n)
                bytes_read.append(len(data))
                return data

        def tracked_open(path, *args, **kwargs):
            stream = original(path, *args, **kwargs)
            return CountingFile(stream) if path == self.transcript else stream

        with patch.object(v2.Path, "open", tracked_open):
            status, data = self.request(f"session_id={self.session}&limit=2")
        self.assertEqual(status, 200)
        self.assertEqual([e["text"] for e in data["entries"]], ["tail one", "tail two"])
        self.assertLess(sum(bytes_read), 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
