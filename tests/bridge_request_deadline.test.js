// One hard deadline per bridgeClient request (mods/claude-mod/dist, real code): DNS + connect + response.
// http.request's `timeout` is an inactivity timeout, not a deadline — it only fires while the socket
// is idle, so a peer that trickles a body it never finishes keeps the call alive indefinitely, and a
// stalled connect is bounded only by whatever the OS does next. Every swarm worker launch goes through
// this path (skill resolver, recall, gate), so one dead service host must cost at most one budget and
// must leave no timer or socket behind for its process to wait on.
const test = require('node:test');
const assert = require('node:assert');
const net = require('net');
const http = require('http');
const path = require('path');
const { spawn } = require('child_process');
const { stripInheritedEnv } = require('./helpers/env');

stripInheritedEnv();

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { SantaServicesBridge } = require(path.join(DIST, 'services', 'bridgeClient.js'));

const TIMEOUT = 500;         // the per-call budget every request must respect
const SLACK = 250;           // event-loop noise on top of the budget
const CONNECT_BUDGET = 3000; // min(timeout, ~3000ms) for a socket that never reaches 'connect'

// The stall cases run in a bare child: a request that never settles must fail the test without taking
// the runner down with it (it leaves its socket open), and one that does settle must still leave its
// process able to exit. The child prints one JSON line when the call settles and then only tidies up —
// no process.exit — so the exit itself is the "no dangling handles" assertion.
const CHILD_SRC = `
const net = require('net');
const http = require('http');
const path = require('path');
const { SantaServicesBridge } = require(path.join(process.argv[1], 'services', 'bridgeClient.js'));
const [mode, timeoutMs, host, port] = [process.argv[2], Number(process.argv[3]), process.argv[4], Number(process.argv[5])];
const listen = make => new Promise(r => { const s = make(); s.listen(0, '127.0.0.1', () => r(s)); });

(async () => {
  let srv = null, targetHost = host, targetPort = port;
  if (mode === 'accept') {
    srv = await listen(() => net.createServer(sock => { sock.on('error', () => {}); }));
  } else if (mode === 'silent-body') {
    srv = await listen(() => http.createServer((req, res) => {
      res.writeHead(200, { 'Content-Type': 'application/json', 'Content-Length': '999' });
      res.write('{"partial":');
    }));
  } else if (mode === 'dribble-body') {
    srv = await listen(() => http.createServer((req, res) => {
      res.writeHead(200, { 'Content-Type': 'application/json', 'Content-Length': '999999' });
      res.write('{"partial":');
      const iv = setInterval(() => { try { res.write('x'); } catch { /* peer gone */ } }, 80);
      res.on('close', () => clearInterval(iv));
    }));
  }
  if (srv) { targetHost = '127.0.0.1'; targetPort = srv.address().port; }
  const t0 = Date.now();
  const body = await new SantaServicesBridge(targetHost, 1, targetPort, 1).resolveSkills('q', 1, timeoutMs);
  process.stdout.write(JSON.stringify({ elapsed: Date.now() - t0, body }) + '\\n');
  if (srv) srv.close();
})();`;

// Returns { line, exit, killed, wall }: line is the call's {elapsed, body} when it settled in time.
function runChild(mode, timeoutMs, windowMs, host = '127.0.0.1', port = 0) {
  return new Promise(resolve => {
    const t0 = Date.now();
    const child = spawn(process.execPath, ['-e', CHILD_SRC, DIST, mode, String(timeoutMs), host, String(port)],
                        { stdio: ['ignore', 'pipe', 'pipe'] });
    let out = '', err = '';
    child.stdout.on('data', d => out += d);
    child.stderr.on('data', d => err += d);
    let timer;
    const closed = new Promise(r => child.on('close', (code, sig) => r({ code, sig })));
    const guard = new Promise(r => { timer = setTimeout(() => r(null), windowMs); });
    Promise.race([closed, guard]).then(async first => {
      clearTimeout(timer);
      const killed = first === null;
      if (killed) { child.kill('SIGKILL'); await closed; }
      let line = null;
      try { line = JSON.parse(out.trim().split('\n').filter(Boolean).pop() || ''); } catch { /* not settled */ }
      resolve({ line, exit: killed ? null : first, killed, wall: Date.now() - t0, err });
    });
  });
}

function listen(makeServer) {
  return new Promise((resolve, reject) => {
    const srv = makeServer();
    srv.once('error', reject);
    srv.listen(0, '127.0.0.1', () => resolve(srv));
  });
}

// One call through the real path, plus the two guarantees the bug broke: it ends by the deadline and
// its process can still exit. The window reaches past the call's own timeout so a request that ends
// late is reported as late (rather than as a hang) — and one that never ends is killed and reported.
async function assertEndsByDeadline(name, mode, timeoutMs, budget, host, port) {
  const r = await runChild(mode, timeoutMs, Math.max(budget, timeoutMs) + SLACK + 900, host, port);
  assert.ok(r.line, `${name}: never settled within the test window (child ${r.killed ? 'killed' : 'exited'} after ${r.wall}ms)`);
  assert.ok(r.line.elapsed <= budget + SLACK, `${name}: elapsed ${r.line.elapsed}ms over deadline ${budget}ms + slack`);
  assert.ok(r.line.body && r.line.body.error, `${name}: transport failure expected, got ${JSON.stringify(r.line.body)}`);
  assert.ok(r.exit && r.exit.code === 0, `${name}: process did not exit cleanly — dangling handles (${JSON.stringify(r.exit)})`);
}

test('(a) a server that accepts and never writes: ends at the deadline, process can exit', async () => {
  await assertEndsByDeadline('(a)', 'accept', TIMEOUT, TIMEOUT);
  // callers' existing fallbacks still run: the JIT gate path answers null instead of throwing
  const srv = await listen(() => net.createServer(sock => { sock.on('error', () => {}); }));
  try {
    const b = new SantaServicesBridge('127.0.0.1', 1, srv.address().port, 1);
    const t0 = Date.now();
    const loaded = await b.resolveAndLoadFullSkill('q', { timeoutMs: TIMEOUT });
    assert.strictEqual(loaded, null, `fallback null expected, got ${JSON.stringify(loaded)}`);
    assert.ok(Date.now() - t0 <= TIMEOUT + SLACK, 'resolveAndLoadFullSkill blew its budget');
  } finally { srv.close(); }
});

test('(b) a server that sends headers and then stalls the body: settles by the deadline', async () => {
  // Headers plus a partial body, then a body that never arrives in full. Going silent is the polite
  // stall; a wedged upstream keeps dribbling instead, and dribbles are exactly what an inactivity
  // timeout cannot see. Both must still end at the deadline and leave nothing behind.
  await assertEndsByDeadline('(b) silent stall', 'silent-body', TIMEOUT, TIMEOUT);
  await assertEndsByDeadline('(b) dribbling stall', 'dribble-body', TIMEOUT, TIMEOUT);
});

test('(c) normal fast responses are unchanged', async () => {
  const body = { status: 'ok', shortlist: [{ id: 'kqs-skill', score: 0.9 }] };
  const srv = await listen(() => http.createServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify(body));
  }));
  try {
    // two calls back to back: a leftover deadline from the first must not kill the second
    for (let i = 0; i < 2; i++) {
      const b = new SantaServicesBridge('127.0.0.1', 1, srv.address().port, 1);
      const t0 = Date.now();
      const res = await b.resolveSkills('q', 1, TIMEOUT);
      const elapsed = Date.now() - t0;
      assert.ok(elapsed < 200, `fast call took ${elapsed}ms`);
      assert.deepStrictEqual(res, body);
    }
  } finally { srv.close(); }
});

test('a stalled connect ends at the connect budget, not the full timeout', async () => {
  // 192.0.2.1 (TEST-NET-1) is the blackholed route from the bug report: the SYN goes out and nothing
  // comes back. Where the route fails instantly this still passes — only waiting past the connect
  // budget is the failure.
  await assertEndsByDeadline('stalled connect', 'blackhole', 5000, CONNECT_BUDGET, '192.0.2.1', 81);
});
