// Knowledge Gate attestations from hooks (mods/claude-mod/dist, real code). The gate service is a local stub;
// everything else (hook entrypoint, arg parsing, hashing, bridge HTTP) is the shipped code path.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');
const { spawn } = require('child_process');

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { textSha, shellWords, rememberFromPrompt, attestationForToolCall } = require(path.join(DIST, 'memory', 'attest.js'));

test('textSha equals the gate normalize+sha256 (hashes computed with the Python gate code)', () => {
  const expected = {
    'Deploy uses  blue-green': 'bf4158cbf6e0a8701c8b70726b24083faa210d6957f3cf1c8a3542e83ec452f2',
    'ทดสอบ ภาษา ไทย\tตอนนี้': 'ca176a8fc3b095eb7b6bac220e89e6ddb099e9d32473df58d94b803eddf24f53',
    'ＡＢＣ　full-width': '1fface5fb9f2fd6be42cab7f35d2398510dcd69360ac1831cb02ea9df1ffa7d8',
    '  operator prefers X\n': '5c0738a5493a3e79ef03d3a6218d29691d117b4f232de18b3a278576acb234bf',
  };
  for (const [text, sha] of Object.entries(expected)) assert.strictEqual(textSha(text), sha, text);
});

test('prompt arguments are split the way the shell hands them to the CLI', () => {
  assert.deepStrictEqual(shellWords(`--kind decision "operator prefers X" it\\'s 'a b'`),
    ['--kind', 'decision', 'operator prefers X', "it's", 'a b']);
  assert.deepStrictEqual(rememberFromPrompt('/santaclaude:remember --important --kind decision "use UTC"'),
    { text: 'use UTC', kind: 'decision', important: true, supersedes: [] });
  assert.strictEqual(rememberFromPrompt('/santaclaude:remember'), null);
  assert.strictEqual(rememberFromPrompt('/santaclaude:forget mem_1'), null);
  assert.strictEqual(rememberFromPrompt('please remember this'), null);
});

test('only a Bash remember that saved a memory is attested, with the hook actor', () => {
  const hook = (cmd, stdout, extra) => ({ tool_name: 'Bash', tool_input: { command: cmd }, tool_response: { stdout }, ...extra });
  const cmd = 'node "/x/dist/index.js" remember --kind fact "gateway restarts via kickstart"';
  const saved = '🧠 saved mem_0123456789abcdef → santaclaude (approved)';
  assert.deepStrictEqual(attestationForToolCall(hook(cmd, saved), 'boss', 'a1b2c3d4', 'sess-1'),
    { kind: 'hook_attested', actor_kind: 'boss_model', session_id: 'sess-1', agent_id: 'a1b2c3d4',
      agent_type: undefined, mem_id: 'mem_0123456789abcdef' });
  assert.strictEqual(attestationForToolCall(hook(cmd, saved, { agent_type: 'Explore' }), 'Explore', 'a1:b2', 's').actor_kind, 'subagent');
  assert.strictEqual(attestationForToolCall(hook(cmd, saved), 'swarm', 'a1:w-t1', 's').actor_kind, 'swarm');
  assert.strictEqual(attestationForToolCall(hook(cmd, '❌ memory not saved'), 'boss', 'a', 's'), null);
  assert.strictEqual(attestationForToolCall(hook('echo saved mem_0123456789abcdef', saved), 'boss', 'a', 's'), null);
});

// ---------------------------------------------------------------- end to end through the hook entrypoint

function stubGate() {
  return new Promise((resolve, reject) => {
    const seen = [];
    const srv = http.createServer((req, res) => {
      let body = '';
      req.on('data', c => { body += c; });
      req.on('end', () => {
        seen.push({ path: req.url, auth: req.headers.authorization, body: JSON.parse(body || '{}') });
        res.writeHead(202, { 'Content-Type': 'application/json' });
        res.end('{"att_id":"ka_x","bound":null}');
      });
    });
    srv.once('error', reject);
    srv.listen(19651, '127.0.0.1', () => resolve({ srv, seen }));
  });
}

// The hooks also post to the Mission Control dashboard; without SANTA_DASHBOARD_PORT they hit the live one on :19888
// and the fixture session 'sess-1' shows up there as a boss that never ends.
function stubDashboard() {
  return new Promise((resolve, reject) => {
    const seen = [];
    const srv = http.createServer((req, res) => {
      let body = '';
      req.on('data', c => { body += c; });
      req.on('end', () => { seen.push({ path: req.url, body: JSON.parse(body || '{}') }); res.writeHead(200); res.end('{}'); });
    });
    srv.once('error', reject);
    srv.listen(0, '127.0.0.1', () => resolve({ srv, seen, port: srv.address().port }));
  });
}

function runHook(args, stdin, dashPort) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'att-home-'));
  return new Promise(resolve => {
    const child = spawn(process.execPath, [path.join(DIST, 'index.js'), ...args], {
      env: { PATH: process.env.PATH, HOME: home, SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '19651', SANTA_WORKER_MEMORY_TOKEN: 'tok_test',
             SANTA_NO_DELEGATE: '1', SANTA_DASHBOARD_PORT: String(dashPort) },
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    child.stdin.end(JSON.stringify(stdin));
    child.on('close', code => resolve(code));
  });
}

test('hooks post attestations: prompt-submit for typed remembers, tool-event post for Bash remembers', async (t) => {
  let gate;
  try { gate = await stubGate(); } catch { t.skip('port 19651 busy on this machine'); return; }
  const dash = await stubDashboard();
  try {
    await runHook(['prompt-submit'], { session_id: 'sess-1', prompt: '/santaclaude:remember --kind decision "Deploy uses  blue-green"' }, dash.port);
    await runHook(['tool-event', 'post'], {
      hook_event_name: 'PostToolUse', session_id: 'sess-1', tool_name: 'Bash', agent_id: 'abcdef1234', agent_type: 'Explore',
      tool_input: { command: 'node "/p/dist/index.js" remember "x y"' },
      tool_response: { stdout: '🧠 saved mem_0123456789abcdef → demo-app (approved)' },
    }, dash.port);
    await runHook(['prompt-submit'], { session_id: 'sess-1', prompt: '/santaclaude:status' }, dash.port);
    await runHook(['agent-end'], { hook_event_name: 'SessionEnd', session_id: 'sess-1', reason: 'other' }, dash.port);
    const atts = gate.seen.filter(s => s.path === '/v1/knowledge/attestations');
    assert.strictEqual(atts.length, 2);
    assert.strictEqual(atts[0].auth, 'Bearer tok_test');
    assert.deepStrictEqual(atts[0].body, { kind: 'human_typed', actor_kind: 'boss_human', session_id: 'sess-1',
      text_sha: 'bf4158cbf6e0a8701c8b70726b24083faa210d6957f3cf1c8a3542e83ec452f2' });
    assert.strictEqual(atts[1].body.actor_kind, 'subagent');
    assert.strictEqual(atts[1].body.mem_id, 'mem_0123456789abcdef');
    // the tool event and the session end went to the stub, not the live dashboard (slash prompts never register a title)
    assert.deepStrictEqual(dash.seen.map(s => s.path), ['/api/events', '/api/agent/end']);
    assert.ok(dash.seen.every(s => s.body.session_id === 'sess-1'));
  } finally {
    gate.srv.close();
    dash.srv.close();
  }
});
