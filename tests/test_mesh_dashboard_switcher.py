"""End-to-end tests for multi-node mesh discovery and cross-machine dashboard switching (`/mesh-node/<id>/...`)."""
from __future__ import annotations

import http.client
import http.server
import importlib.util
import json
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASH = ROOT / "dashboard"
if str(DASH) not in sys.path:
    sys.path.insert(0, str(DASH))


def _load_server_module(tmp_home: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_home))
    monkeypatch.setenv("SANTAWORK_HOME", str(tmp_home / ".santawork"))
    monkeypatch.setenv("SANTAWORK_CONFIG", str(tmp_home / "santawork.json"))
    spec = importlib.util.spec_from_file_location("santa_server_mesh_test", DASH / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@contextmanager
def _run_http(handler_cls):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv.server_port
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def _req(port: int, method: str, path: str, body: dict | None = None, headers: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        hdrs = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        hdr_map = {k.lower(): v for k, v in resp.getheaders()}
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            parsed = raw.decode("utf-8", errors="replace")
        return resp.status, hdr_map, parsed
    finally:
        conn.close()


def test_three_node_mesh_discovery_and_dashboard_proxy(tmp_path, monkeypatch):
    from mesh_manager import MeshManager
    import svc_mesh

    # Create 3 independent MeshManagers (studio=master, mac=peer1, mini=peer2) backed by real HTTP servers.
    server_mod = _load_server_module(tmp_path / "host_a", monkeypatch)

    mgr_studio = MeshManager(home=tmp_path / "studio_home")
    mgr_mac = MeshManager(home=tmp_path / "mac_home")
    mgr_mini = MeshManager(home=tmp_path / "mini_home")

    request_node = threading.local()
    monkeypatch.setattr(svc_mesh, "get_manager", lambda: request_node.manager)

    def make_handler(mesh_mgr: MeshManager, label: str):
        class NodeHandler(server_mod.SantaDashboardHandler):
            def _dispatch(self):
                request_node.manager = mesh_mgr
                if self.path == "/api/test-whoami":
                    if not (self._is_loopback_client() or self._is_mesh_dashboard_proxy()):
                        self._json(401, {"error": "access token required"})
                        return
                    self._json(200, {"whoami": label, "proxied": self._is_mesh_dashboard_proxy()})
                elif self.path == "/api/test-redirect" and self._is_mesh_dashboard_proxy():
                    self.send_response(302)
                    self.send_header("Location", "/api/test-whoami")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    super()._dispatch()

        return NodeHandler

    class CentralManager:
        def handle_http(self, service, method, path, query, body, headers=None):
            return 200, {"node": request_node.manager.status()["node_id"], "method": method,
                         "service": service, "path": path, "query": query,
                         "body": json.loads(body) if body else None}

    monkeypatch.setattr(server_mod.svc_common, "get_central_manager", CentralManager)

    with (
        _run_http(make_handler(mgr_studio, "studio")) as port_studio,
        _run_http(make_handler(mgr_mac, "mac")) as port_mac,
        _run_http(make_handler(mgr_mini, "mini")) as port_mini,
    ):
        url_studio = f"http://127.0.0.1:{port_studio}"
        url_mac = f"http://127.0.0.1:{port_mac}"
        url_mini = f"http://127.0.0.1:{port_mini}"

        # 1. Initialize studio as Master, join mac and mini.
        mgr_studio.init_master("studio", "Mac Studio", url_studio)
        inv1 = mgr_studio.create_invite()
        mgr_mac.join_mesh(url_studio, inv1["invite_token"], "mac", "MacBook Air", url_mac)

        inv2 = mgr_studio.create_invite()
        mgr_mini.join_mesh(url_studio, inv2["invite_token"], "mini", "Mac Mini", url_mini)

        # Heartbeat once so every peer refreshes topology & latency from master.
        mgr_studio.heartbeat_once()
        mgr_mac.heartbeat_once()
        mgr_mini.heartbeat_once()

        # 2. All 3 machines must see all 3 nodes in /api/mesh/nodes!
        for port, expected_self in ((port_studio, "studio"), (port_mac, "mac"), (port_mini, "mini")):
            code, _, data = _req(port, "GET", "/api/mesh/nodes")
            assert code == 200
            assert data["node_id"] == expected_self
            ids = {n["node_id"]: n for n in data["nodes"]}
            assert set(ids.keys()) == {"studio", "mac", "mini"}
            assert ids[expected_self]["is_self"] is True
            assert ids[expected_self]["view_path"] == "/"
            for other_id in ({"studio", "mac", "mini"} - {expected_self}):
                assert ids[other_id]["is_self"] is False
                assert ids[other_id]["view_path"] == f"/mesh-node/{other_id}/"
            assert ids["studio"]["node_name"] == "Mac Studio"
            assert ids["mac"]["node_name"] == "MacBook Air"
            assert ids["mini"]["node_name"] == "Mac Mini"

        # 3. Redirects: `/mesh-node/studio` -> `/mesh-node/studio/`, `/mesh-node/mac/` on mac -> `/`
        code, hdrs, _ = _req(port_mac, "GET", "/mesh-node/studio")
        assert code == 302
        assert hdrs["location"] == "/mesh-node/studio/"

        code, hdrs, _ = _req(port_mac, "GET", "/mesh-node/mac/")
        assert code == 302
        assert hdrs["location"] == "/"

        # 4. Cross-machine GET (Peer -> Master AND Peer -> Sibling Peer AND Master -> Peer):
        code, hdrs, html = _req(port_mac, "GET", "/mesh-node/studio/")
        assert code == 200
        assert "text/html" in hdrs.get("content-type", "")
        assert "SantaWork" in html

        code, hdrs, _ = _req(port_mac, "GET", "/mesh-node/studio/api/test-redirect")
        assert code == 302 and hdrs["location"] == "/mesh-node/studio/api/test-whoami"
        code, _, who = _req(port_mac, "GET", "/mesh-node/studio/api/test-whoami")
        assert code == 200 and who == {"whoami": "studio", "proxied": True}

        code, _, who_sib = _req(port_mac, "GET", "/mesh-node/mini/api/test-whoami")
        assert code == 200 and who_sib == {"whoami": "mini", "proxied": True}

        code, _, who_rev = _req(port_studio, "GET", "/mesh-node/mac/api/test-whoami")
        assert code == 200 and who_rev == {"whoami": "mac", "proxied": True}

        # 5. Cross-machine POST enforces local CSRF same-origin check first, then proxies cleanly:
        code_bad, _, err_bad = _req(
            port_mac, "POST", "/mesh-node/studio/api/central/worker-memory/echo?tag=example",
            body={"hello": "world"},
            headers={"Origin": "https://evil.example", "Host": f"127.0.0.1:{port_mac}"},
        )
        assert code_bad == 403
        assert "cross-origin" in err_bad["error"]

        code_ok, _, ok_data = _req(
            port_mac, "POST", "/mesh-node/studio/api/central/worker-memory/echo?tag=example",
            body={"hello": "studio"},
            headers={"Origin": f"http://127.0.0.1:{port_mac}", "Host": f"127.0.0.1:{port_mac}"},
        )
        assert code_ok == 200
        assert ok_data == {"node": "studio", "method": "POST", "service": "worker-memory", "path": "/echo",
                           "query": {"tag": "example"}, "body": {"hello": "studio"}}
        for method in ("PUT", "DELETE"):
            code, _, data = _req(port_mac, method, "/mesh-node/studio/api/central/worker-memory/echo",
                                 body={"hello": method})
            assert code == 200 and data["method"] == method and data["body"] == {"hello": method}

        # 6. Hop-loop guard rejects multi-hop forwarding with 508:
        code_hop, _, _ = _req(
            port_mac, "GET", "/mesh-node/studio/api/test-whoami",
            headers={"X-SantaWork-Mesh-Proxy-Hop": "1"},
        )
        assert code_hop == 508

        forwarded = {"X-Forwarded-For": "192.0.2.1"}
        forged = {**forwarded, "X-SantaWork-Mesh-Proxy": "1", "Authorization": "Bearer wrong-secret"}
        assert _req(port_mac, "GET", "/mesh-node/studio/api/status", headers=forged)[0] == 401

        config_sync = "/api/mesh/config-sync"
        assert _req(port_mac, "POST", config_sync, body={}, headers=forwarded)[0] == 401
        peer = {**forwarded, "Authorization": f"Bearer {mgr_studio.secret}"}
        assert _req(port_mac, "POST", config_sync, body={}, headers=peer)[0] == 200
        assert _req(port_mac, "POST", "/api/mesh/config-sync-now", body={}, headers=peer)[0] == 401

        for port, role in ((port_studio, "Storage Host · Central store"), (port_mac, "Client · Uses Mac Studio")):
            code, _, data = _req(port, "GET", "/api/status")
            assert code == 200 and len(data["services"]) == 3
            assert all(service["role_label"] == role for service in data["services"].values())

    server_mod._writer.shutdown()
