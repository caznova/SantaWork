// `forget` had no CLI path: memories could only be deleted from the dashboard. Exercises the real dist CLI
// against a fake gateway that enforces admin like services/worker-memory (DELETE /v1/admin/memories/{id}).
const test = require('node:test');
const assert = require('node:assert');
const http = require('http');
const path = require('path');
const fs = require('fs');
const os = require('os');
const { spawn } = require('child_process');
const { cleanEnv } = require('./helpers/env');

const CLI = path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'index.js');
const ADMIN = 'admin-tok', WORKER = 'run-tok';

function gateway() {
  const seen = [];
  const srv = http.createServer((req, res) => {
    seen.push({ method: req.method, url: req.url, auth: req.headers.authorization });
    const m = req.method === 'DELETE' && req.url.match(/^\/v1\/admin\/memories\/(.+)$/);
    const send = (code, body) => { res.writeHead(code, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(body)); };
    if (!m) return send(404, { detail: 'no route' });
    if (req.headers.authorization !== `Bearer ${ADMIN}`) return send(403, { detail: 'admin required' });
    const id = decodeURIComponent(m[1]);
    if (id === 'mem_missing') return send(404, { detail: 'not found' });
    if (id === 'mem_lagging') return send(202, { mem_id: id, fully_purged: false });
    send(200, { mem_id: id, fully_purged: true });
  });
  return new Promise(r => srv.listen(0, '127.0.0.1', () => r({ srv, seen, port: srv.address().port })));
}

function run(port, token, args) {
  // the bridge hardcodes worker-memory port 19642: a --require preload redirects http.request to the fake gateway
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'fg-'));
  const preload = path.join(home, 'redirect.js');
  fs.writeFileSync(preload, `const http = require('http'); const orig = http.request;
    http.request = (o, cb) => orig({ ...o, port: ${port} }, cb);`);
  return new Promise(r => {
    const p = spawn(process.execPath, ['--require', preload, CLI, 'forget', ...args],
      { env: cleanEnv({ SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_TOKEN: token, HOME: home }) });
    let out = '', err = '';
    p.stdout.on('data', d => out += d); p.stderr.on('data', d => err += d);
    p.on('close', code => r({ code, out, err }));
  });
}

test('admin key deletes via DELETE /v1/admin/memories/{id}', async () => {
  const g = await gateway();
  try {
    const r = await run(g.port, ADMIN, ['mem_7e4435f6', 'mem_lagging']);
    assert.strictEqual(r.code, 0, r.err);
    assert.match(r.out, /deleted mem_7e4435f6/);
    assert.match(r.out, /deleted mem_lagging \(vector index purge pending\)/);
    assert.deepStrictEqual(g.seen.map(s => [s.method, s.url, s.auth]), [
      ['DELETE', '/v1/admin/memories/mem_7e4435f6', `Bearer ${ADMIN}`],
      ['DELETE', '/v1/admin/memories/mem_lagging', `Bearer ${ADMIN}`]]);
  } finally { g.srv.close(); }
});

test('non-admin token is refused and exits non-zero', async () => {
  const g = await gateway();
  try {
    const r = await run(g.port, WORKER, ['mem_7e4435f6']);
    assert.strictEqual(r.code, 1);
    assert.match(r.err, /HTTP 403\): admin key required/);
  } finally { g.srv.close(); }
});

test('unknown id reports not found; bad id is rejected before any request', async () => {
  const g = await gateway();
  try {
    const r = await run(g.port, ADMIN, ['mem_missing']);
    assert.strictEqual(r.code, 1);
    assert.match(r.err, /HTTP 404\): not found/);
    const bad = await run(g.port, ADMIN, ['../admin/hosts']);
    assert.strictEqual(bad.code, 2);
    assert.strictEqual(g.seen.length, 1);
  } finally { g.srv.close(); }
});
