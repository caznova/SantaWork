"""Removed Diff Inspector endpoints and the standalone proxy write boundary."""
import http.client
import http.server
import importlib.util
import json
import threading
from contextlib import closing, contextmanager
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def load_module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    return load_module(ROOT / 'dashboard/server.py')


def test_collect_diff_removed(server):
    assert not hasattr(server, 'collect_diff')

@contextmanager
def running(srv):
    with srv:
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield srv.server_port
        finally:
            srv.shutdown()
            thread.join()


def post(port, path, payload=None, headers=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
    try:
        conn.request('POST', path, json.dumps(payload) if payload is not None else None, headers or {})
        res = conn.getresponse()
        return res.status, json.loads(res.read())
    finally:
        conn.close()


@pytest.mark.parametrize(('method', 'path', 'body'), [
    ('GET', '/api/diff', None),
    ('POST', '/api/review', '{}'),
])
def test_diff_inspector_endpoints_return_not_found(server, method, path, body):
    with running(http.server.ThreadingHTTPServer(('127.0.0.1', 0), server.SantaDashboardHandler)) as port:
        with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=3)) as conn:
            conn.request(method, path, body)
            assert conn.getresponse().status == 404

def test_proxy_write_boundary():
    v2 = load_module(ROOT / 'dashboard/v2/serve_v2.py')
    forwarded = []

    class Upstream(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            forwarded.append((self.path, self.headers['Origin']))
            self.send_response(200)
            self.send_header('Content-Length', '2')
            self.end_headers()
            self.wfile.write(b'{}')

    with running(http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)) as upstream_port:
        upstream = f'http://127.0.0.1:{upstream_port}'
        with running(v2.make_server(upstream=upstream)) as port:
            origin = f'http://127.0.0.1:{port}'
            for headers, status, message in [
                ({'Origin': 'https://evil.example'}, 403, 'cross-origin request blocked'),
                ({'Content-Length': '-1'}, 400, 'invalid Content-Length'),
                ({'Content-Length': str(64 * 1024 * 1024 + 1)}, 413, 'request body too large'),
            ]:
                assert post(port, '/api/pools', headers=headers) == (status, {'status': 'error', 'message': message})
            assert not forwarded
            assert post(port, '/api/pools', headers={'Origin': origin})[0] == 200
            assert forwarded == [('/api/pools', upstream)]
