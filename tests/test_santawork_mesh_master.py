"""M5 SantaWork Mesh (Req 10): two real HTTP servers in one process — NodeA master, NodeB joins by invite,
B receives central services from A, master role moves to B, then A leaves."""
from __future__ import annotations

import hashlib
import json
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for p in (REPO_ROOT, REPO_ROOT / "dashboard", REPO_ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import agent_bus  # noqa: E402
import agent_bus_store  # noqa: E402
import mesh_manager  # noqa: E402
import svc_mesh  # noqa: E402
from dashboard.central.cpu_embedder import CpuEmbedder  # noqa: E402
from dashboard.central.router import CentralServicesManager  # noqa: E402
from test_builtin_central_cpu import make_tiny_stack  # noqa: E402

FACT = {"text": "Master fact from NodeA: the deploy target is port 8080", "kind": "fact", "origin": "human",
        "role": "boss", "session_id": "s1"}


class Node:
    def __init__(self, root: Path, node_id: str):
        self.home = root / f"home-{node_id}"
        self.bus = self.home / ".santawork" / "agent-bus"
        self.bus.mkdir(parents=True)
        (root / f"stack-{node_id}").mkdir()
        onnx, tok = make_tiny_stack(root / f"stack-{node_id}")
        self.central = CentralServicesManager(root / "central", embedder=CpuEmbedder(onnx_path=str(onnx), tokenizer_path=str(tok), dim=8))
        self.mesh = mesh_manager.MeshManager(self.home)
        self.mesh.start_background(central_manager=self.central, interval=3600)  # server.py boot hook
        node = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: D401 - silent test server
                pass

            def _serve(self, body):
                u = urlsplit(self.path)
                q = {k: v for k, v in parse_qs(u.query).items()}
                headers = dict(self.headers.items())
                parts = u.path.split("/", 4)
                if u.path.startswith("/api/mesh/"):
                    res = svc_mesh.handle_api(self.command, u.path, q, body, headers, manager=node.mesh)
                elif u.path.startswith("/api/central/") and len(parts) == 5:
                    res = node.central.handle_http(parts[3], self.command, parts[4], {k: v[0] for k, v in q.items()}, body, headers)
                else:
                    res = (404, {"error": "not_found"})
                data = json.dumps(res[1]).encode()
                self.send_response(res[0])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._serve({})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self._serve(json.loads(self.rfile.read(n) or b"{}"))

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def http(self, method, path, body=None, headers=None):
        return svc_mesh.handle_api(method, path, {}, body, headers, manager=self.mesh)

    def stop(self):
        self.mesh.stop_background()
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture()
def nodes(tmp_path, monkeypatch):
    # The real bus runtime (threads, CLI watcher) is out of scope here; record reloads instead of starting it.
    reloads = []
    monkeypatch.setattr(agent_bus, "reload_or_restart", lambda home=None: reloads.append(home))
    a, b = Node(tmp_path, "node-a"), Node(tmp_path, "node-b")
    yield a, b, reloads
    b.stop()
    a.stop()


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_mesh_master_switch_end_to_end(nodes):
    a, b, reloads = nodes
    # (a) NodeA becomes master and stores a memory + a skill in its own CPU central services.
    assert a.mesh.init_master("node-a", "Node A", a.url)["role"] == "master"
    assert "mesh_secret" not in a.http("GET", "/api/mesh/status")[1]
    assert a.central.is_master() and a.central.embedder.status()["loaded"] is False
    assert a.central.handle_http("worker-memory", "POST", "v1/santa/remember", {}, FACT)[0] == 200
    assert a.central.embedder.status()["loaded"] is True
    st, res = a.central.handle_http("skill-resolver", "POST", "rpc", {}, {"action": "learn_skill", "payload": {
        "skill_id": "skill_mesh", "skill_name": "mesh-skill", "skill_md": "---\nname: mesh-skill\ndescription: mesh skills\n---\nMesh skills.",
        "companion_files": [], "source_dir": "/skills/mesh-skill", "owner_client_id": "cli-a"}})
    assert st == 200 and res["status"] == "ok"
    assert a.http("GET", "/api/mesh/ping")[0] == 401                      # peer routes need the mesh bearer
    assert a.http("POST", "/api/mesh/topology-sync", {"master_epoch": 99})[0] == 401
    assert a.http("POST", "/api/mesh/accept-join", {"invite_token": "nope", "node_id": "x", "node_name": "x",
                                                     "advertise_url": b.url})[0] == 403

    # (b) NodeB joins by invite: agent bus provisioned on both sides, B forwards central services to A.
    inv = a.mesh.create_invite(ttl_seconds=600)
    assert "token" not in a.http("GET", "/api/mesh/status")[1]["invites"][0]
    b.central.handle_http("worker-memory", "POST", "v1/santa/remember", {}, {**FACT, "text": "B local fact"})
    assert b.central.embedder.status()["loaded"] is True
    assert b.mesh.join_mesh(a.url, inv["invite_token"], "node-b", "Node B", b.url)["role"] == "peer"
    assert a.http("POST", "/api/mesh/accept-join", {"invite_token": inv["invite_token"], "node_id": "node-c", "node_name": "C",
                                                     "advertise_url": b.url})[0] == 403   # single-use invite consumed
    assert b.central.embedder.status()["loaded"] is False and b.central.is_master() is False
    assert _mode(agent_bus.bus_dir(b.home) / "client.json") == 0o600
    host, port = a.url.rsplit(":", 1)
    assert json.loads((agent_bus.bus_dir(b.home) / "client.json").read_text())["po_url"] == f"{host}:{int(port) + 1}/api/agents/po"
    for name in ("po.json", "po-keys.json", "client.json"):
        assert _mode(agent_bus.bus_dir(a.home) / name) == 0o600
    keys = json.loads((agent_bus.bus_dir(a.home) / "po-keys.json").read_text())
    assert set(keys) == {"hosts", "mail_keys"}
    a_client = json.loads((agent_bus.bus_dir(a.home) / "client.json").read_text())
    b_client = json.loads((agent_bus.bus_dir(b.home) / "client.json").read_text())
    assert keys["hosts"]["node-a"] == hashlib.sha256(a_client["key"].encode()).hexdigest()
    assert keys["hosts"]["node-b"] == hashlib.sha256(b_client["key"].encode()).hexdigest()
    assert a_client["key"] != b_client["key"]                       # unique bearer per peer
    assert keys["mail_keys"]["node-b"] == b_client["mail_key"] and len(b_client["mail_key"]) == 64
    # the real PostOffice must accept the provisioned po-keys.json (no 401 / schema ValueError)
    po = agent_bus_store.PostOffice(db_path=agent_bus.bus_dir(a.home) / "po.db",
                                    keys_path=agent_bus.bus_dir(a.home) / "po-keys.json")
    assert po.authenticate("Bearer " + a_client["key"]) == "node-a"
    assert po.authenticate("Bearer " + b_client["key"]) == "node-b"
    assert po.authenticate("Bearer wrong") is None
    assert po.dispatch("GET", "status", "node-a")[0] == 200
    st, res = b.central.handle_http("worker-memory", "POST", "v1/santa/recall", {}, {"query": "Master fact from NodeA", "limit": 5})
    assert st == 200 and "Master fact from NodeA" in json.dumps(res)
    assert b.central.handle_http("skill-resolver", "GET", "health", {}, None)[0] == 200
    assert [p["node_id"] for p in a.mesh.status()["peers"]] == ["node-b"]
    assert b.mesh.heartbeat_once()["ok"] is True
    assert a.mesh.status()["peers"][0]["healthy"] is True
    assert a.http("POST", "/api/mesh/topology-sync", {"master_epoch": 5}, {"Authorization": "Bearer wrong"})[0] == 401
    assert reloads, "master switch must ask the agent bus to reload"

    # (c) A (master) promotes B: epoch increments on both, B serves locally, A forwards to B.
    res = a.mesh.set_master("node-b")
    assert res["master_epoch"] == 2 and a.mesh.status()["role"] == "peer" and b.mesh.status()["role"] == "master"
    assert b.mesh.status()["master_epoch"] == a.mesh.status()["master_epoch"] == 2
    assert [p["node_id"] for p in b.mesh.status()["peers"]] == ["node-a"]
    assert b.central.is_master() is True and a.central.is_master() is False
    assert a.mesh.status()["master_url"] == b.url
    assert b.central.handle_http("worker-memory", "POST", "v1/santa/remember", {}, FACT)[0] == 200
    assert b.central.embedder.status()["loaded"] is True
    assert a.central.handle_http("worker-memory", "POST", "v1/santa/recall", {}, {"query": "Master fact from NodeA"})[0] == 200
    # a peer forwards set-master to the current master
    assert b.mesh.set_master("node-b")["already_master"] is True
    assert a.mesh.set_master("node-b")["master_node_id"] == "node-b" and b.mesh.status()["role"] == "master"

    # (d) A leaves: standalone again with local CPU services.
    st = a.mesh.leave_mesh()
    assert st["role"] == "standalone" and st["master_epoch"] == 0 and st["peers"] == []
    assert a.central.is_master() is True and a.mesh.status()["central_services"] == "local"


def test_peer_force_takeover_when_master_unreachable(nodes):
    a, b, _ = nodes
    a.mesh.init_master("node-a", "Node A", a.url)
    inv = a.mesh.create_invite()
    b.mesh.join_mesh(a.url, inv["invite_token"], "node-b", "Node B", b.url)
    a.srv.shutdown()
    a.srv.server_close()                             # master gone: only a forced takeover works
    with pytest.raises(mesh_manager.MeshError) as e:
        b.mesh.set_master("node-b")
    assert e.value.status == 502
    res = b.mesh.set_master("node-b", force=True)
    assert res["master_epoch"] == 2 and b.mesh.status()["role"] == "master" and b.central.is_master() is True
    assert [p["node_id"] for p in b.mesh.status()["peers"]] == ["node-a"]


def test_join_validates_input(tmp_path):
    m = mesh_manager.MeshManager(tmp_path)
    with pytest.raises(mesh_manager.MeshError) as e:
        m.join_mesh("ftp://x", "tok", "node-b", "B", "http://127.0.0.1:1")
    assert e.value.status == 400
    with pytest.raises(mesh_manager.MeshError) as e:
        m.join_mesh("http://127.0.0.1:1", "tok", "bad id!", "B", "http://127.0.0.1:1")
    assert e.value.status == 400
    assert m.status()["role"] == "standalone" and not (tmp_path / "mesh.json").exists()


def test_preferred_ip_prefers_tailscale_then_falls_back(monkeypatch):
    monkeypatch.setattr(mesh_manager.subprocess, "check_output", lambda *a, **k: "100.101.102.103\n")
    assert mesh_manager._preferred_ip() == "100.101.102.103"
    monkeypatch.setattr(mesh_manager, "_lan_ip", lambda: "192.168.1.7")
    monkeypatch.setattr(mesh_manager.subprocess, "check_output", lambda *a, **k: "192.168.1.7\n")
    assert mesh_manager._preferred_ip() == "192.168.1.7"          # non-CGNAT -> _lan_ip() fallback

    def _no_tailscale(*a, **k):
        raise OSError("no tailscale")

    monkeypatch.setattr(mesh_manager.subprocess, "check_output", _no_tailscale)
    assert mesh_manager._preferred_ip() == "192.168.1.7"          # tailscale absent -> _lan_ip() fallback

def test_node_id_and_bus_credentials_survive_reprovision(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_bus, "reload_or_restart", lambda home=None: None)
    home = tmp_path / "home"
    m = mesh_manager.MeshManager(home)
    assert m.init_master("node-x", "X", "http://10.0.0.5:12345")["node_id"] == "node-x"
    bus = agent_bus.bus_dir(home)
    client = json.loads((bus / "client.json").read_text())
    keys = json.loads((bus / "po-keys.json").read_text())
    assert json.loads((bus / "po.json").read_text())["listen"] == ["10.0.0.5:12346"]  # base_port + 1 default
    assert keys["hosts"]["node-x"] == hashlib.sha256(client["key"].encode()).hexdigest()
    assert keys["mail_keys"]["node-x"] == client["mail_key"]
    (bus / "client.json").write_text(json.dumps({**client, "accept_requests": False, "spawn_effort": "high",
                                                 "projects_root": "/p"}))
    (bus / "po.json").write_text(json.dumps({"listen": ["10.0.0.5:12399"], "db": str(tmp_path / "custom.db")}))
    m.init_master()                      # re-provision: creds, po.json db/listen port, optional client keys kept
    client2 = json.loads((bus / "client.json").read_text())
    assert (client2["key"], client2["mail_key"]) == (client["key"], client["mail_key"])
    assert {k: client2[k] for k in ("accept_requests", "spawn_effort", "projects_root")} == {
        "accept_requests": False, "spawn_effort": "high", "projects_root": "/p"}
    assert json.loads((bus / "po.json").read_text()) == {"listen": ["10.0.0.5:12399"],
                                                         "db": str(tmp_path / "custom.db")}
    (home / "mesh.json").unlink()
    assert mesh_manager.MeshManager(home).status()["node_id"] == "node-x"  # node_id adopted from client.json host
    mesh_id = m.status()["mesh_id"]
    st = m.topology_sync({"mesh_id": mesh_id, "mesh_secret": "s" * 64, "master_node_id": "node-y",
                          "master_url": "http://10.0.0.9:2222", "master_epoch": 9,
                          "peers": [{"node_id": "node-y", "url": "http://10.0.0.9:2222"}],
                          "peer_bus": {"node-x": {"po_url": "http://10.0.0.9:2223/api/agents/po",
                                                  "bearer": "peer-bearer", "mail_key": "1" * 64}}})
    assert st["role"] == "peer"                                       # master switch away: per-peer creds adopted
    client3 = json.loads((bus / "client.json").read_text())
    assert (client3["host"], client3["key"], client3["mail_key"]) == ("node-x", "peer-bearer", "1" * 64)
    assert client3["spawn_effort"] == "high" and not (bus / "po.json").exists()
    st = m.topology_sync({"mesh_id": mesh_id, "mesh_secret": "s" * 64, "master_node_id": "node-x",
                          "master_url": "http://10.0.0.5:12345", "master_epoch": 10,
                          "peers": [{"node_id": "node-y", "url": "http://10.0.0.9:2222"}]})
    assert st["role"] == "master" and m.status()["node_id"] == "node-x"   # promotion keeps node_id
    client4 = json.loads((bus / "client.json").read_text())
    keys4 = json.loads((bus / "po-keys.json").read_text())
    assert keys4["hosts"]["node-x"] == hashlib.sha256(client4["key"].encode()).hexdigest()
    assert keys4["mail_keys"]["node-x"] == client4["mail_key"] == client["mail_key"]
    assert st["peer_bus"]["node-y"]["mail_key"] == keys4["mail_keys"]["node-y"]
