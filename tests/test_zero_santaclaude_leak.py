"""SantaWork launched with HOME containing a live ~/.santaclaude/ install and SANTAWORK_HOME unset (Finder launch)
must never read old SantaClaude state or contact its Post Office."""
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
import svc_goals  # noqa: E402

LEAKY = ("SANTAWORK_HOME", "SANTACLAUDE_ROOT", "SANTA_STUDIO_HOST", "NINEROUTER_URL", "NINEROUTER_KEY",
         "SANTA_BUS", "SANTA_GOALS_DB", svc_goals.GOALS_DB_ENV)


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def test_old_santaclaude_home_never_leaks(tmp_path):
    hits = []

    class Trap(BaseHTTPRequestHandler):
        def _hit(self):
            hits.append((self.command, self.path))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")
        do_GET = do_POST = do_PUT = do_DELETE = _hit

        def log_message(self, *a):
            pass

    trap = ThreadingHTTPServer(("127.0.0.1", 0), Trap)
    threading.Thread(target=trap.serve_forever, daemon=True).start()
    poison_port = trap.server_address[1]

    home = tmp_path / "home"
    old = home / ".santaclaude"
    (old / "agent-bus").mkdir(parents=True)
    (old / "agent-bus" / "client.json").write_text(json.dumps({
        "enabled": True, "host": "old-host", "key": "x" * 32,
        "po_url": f"http://127.0.0.1:{poison_port}/api/agents/po"}))
    svc_goals.create_goal({"title": "OLD_SANTACLAUDE_GOAL", "cwd": str(tmp_path),
                           "milestones": [{"title": "m"}]}, db_path=old / "goals.db")
    with sqlite3.connect(old / "events.db") as db:
        db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, event_type TEXT "
                   "NOT NULL, source_app TEXT, session_id TEXT, agent_id TEXT, role TEXT, model TEXT, tool_name TEXT,"
                   " tool_input TEXT, tool_output TEXT, duration_ms REAL, is_loop INTEGER, payload TEXT)")
        db.execute("INSERT INTO events (ts, event_type, source_app) VALUES (?, 'POISON_EVENT', 'santaclaude')",
                   (time.time(),))

    config = tmp_path / "santawork.json"
    (tmp_path / "santawork-example.json").write_bytes((ROOT / "config/santawork-example.json").read_bytes())
    env = {k: v for k, v in os.environ.items() if k not in LEAKY}
    env.update(HOME=str(home), SANTAWORK_PORT="0", SANTA_DASHBOARD_PORT="0", SANTAWORK_HOST="127.0.0.1")
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", "import sys; from pathlib import Path; from dashboard import server; "
         "server.CONFIG_PATH = server.svc_chat.CONFIG_PATH = Path(sys.argv[1]); server.run_server()", str(config)],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        out, base, deadline = [], None, time.monotonic() + 20
        while base is None and time.monotonic() < deadline:
            line = proc.stdout.readline()
            assert line, "".join(out)
            out.append(line)
            m = re.search(r"running at (http://127\.0\.0\.1:\d+)", line)
            base = m and m.group(1)
        assert base, "".join(out)
        threading.Thread(target=proc.stdout.read, daemon=True).start()

        assert _get(base + "/api/status")[0] == 200
        status, agents = _get(base + "/api/agents/status")
        assert agents.get("configured") is False, (status, agents)
        status, goals = _get(base + "/api/svc/goals/list")
        assert status == 200 and "OLD_SANTACLAUDE_GOAL" not in json.dumps(goals)
        status, events = _get(base + "/api/events")
        assert status == 200 and events["events"] == [], events
        _get(base + "/api/svc/memory/overview")
        time.sleep(1)
        assert hits == [], hits
        assert (home / ".santawork").is_dir() and not (old / "agent-bus" / "outbox.db").exists()
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        trap.shutdown()
