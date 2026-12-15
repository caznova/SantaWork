'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');

const ROOT = path.join(__dirname, '..');
const CLI = path.join(ROOT, 'mods', 'claude-mod', 'dist', 'index.js');

function startMockDashboard(handler) {
  return new Promise((resolve, reject) => {
    const srv = http.createServer((req, res) => {
      let raw = '';
      req.setEncoding('utf8');
      req.on('data', chunk => { raw += chunk; });
      req.on('end', () => {
        const body = raw ? JSON.parse(raw) : null;
        const url = new URL(req.url, 'http://127.0.0.1');
        const result = handler({ method: req.method, pathname: url.pathname, searchParams: url.searchParams, headers: req.headers, body });
        const payload = JSON.stringify(result.body);
        res.writeHead(result.status, { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(payload) });
        res.end(payload);
      });
    });
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      resolve({ url: `http://127.0.0.1:${addr.port}`, close: () => new Promise(r => srv.close(r)) });
    });
  });
}

function runCli(args, env = {}, cwd = ROOT) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [CLI, 'goal', ...args], {
      cwd,
      env: { ...process.env, SANTA_NO_DELEGATE: '1', ...env },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    child.stdout.setEncoding('utf8');
    child.stderr.setEncoding('utf8');
    child.stdout.on('data', d => { stdout += d; });
    child.stderr.on('data', d => { stderr += d; });
    child.on('error', reject);
    child.on('close', code => resolve({ status: code, stdout, stderr }));
  });
}

test('goal CLI covers create/list/status/milestone/add-milestone/complete(409 & 200)/block/pause/resume and same-origin headers', async () => {
  const seen = [];
  const sampleGoal = (overrides = {}) => ({
    id: 'goal_1',
    title: 'Ship Goal Engine',
    project: 'SantaClaude',
    cwd: ROOT,
    owner_chat_sid: 'sess-boss-42',
    status: 'active',
    blocked_reason: null,
    auto_continue: true,
    grace_seconds: 90,
    max_nudges: 5,
    nudges_sent: 0,
    require_review: true,
    milestones: [
      { id: 'M1', seq: 1, title: 'Backend', kind: 'work', status: 'done', depends_on: [], acceptance: 'pytest', evidence: 'ok', pipeline_ids: ['pipe_1'] },
      { id: 'M2', seq: 2, title: 'Review', kind: 'review', status: 'pending', depends_on: ['M1'], acceptance: '0 issues', evidence: '', pipeline_ids: [] },
    ],
    progress: {
      total: 2, completed: 1, percent: 50, done: ['M1'], in_progress: [], blocked: [],
      remaining: ['M2'], unblocked: [{ id: 'M2', title: 'Review', kind: 'review', acceptance: '0 issues' }],
      unblocked_ids: ['M2'], require_review: true, review_satisfied: false, can_complete: false,
    },
    ...overrides,
  });

  let completeAllow = false;
  const mock = await startMockDashboard(req => {
    seen.push(req);
    if (req.method === 'POST') {
      assert.ok(req.headers.origin && req.headers.origin.startsWith('http://127.0.0.1:'), `POST must carry same-origin Origin header: ${req.headers.origin}`);
    }
    if (req.pathname === '/api/svc/goals/create') return { status: 201, body: { status: 'ok', goal: sampleGoal({ title: req.body.title, owner_chat_sid: req.body.owner_chat_sid }) } };
    if (req.pathname === '/api/svc/goals/update') return { status: 200, body: { status: 'ok', goal: sampleGoal({ title: req.body.title || 'Ship Goal Engine', description: req.body.description || '' }) } };
    if (req.pathname === '/api/svc/goals/list') return { status: 200, body: { status: 'ok', goals: [sampleGoal()] } };
    if (req.pathname === '/api/svc/goals/for-session') return { status: 200, body: { status: 'ok', goal: sampleGoal() } };
    if (req.pathname === '/api/svc/goals/get') return { status: 200, body: { status: 'ok', goal: sampleGoal(), events: [{ kind: 'created', actor: 'boss', detail: 'ok' }] } };
    if (req.pathname === '/api/svc/goals/milestone') return { status: 200, body: { status: 'ok', goal: sampleGoal(), ready_to_complete: true } };
    if (req.pathname === '/api/svc/goals/add-milestone') return { status: 200, body: { status: 'ok', goal: sampleGoal() } };
    if (req.pathname === '/api/svc/goals/delete-milestone') return { status: 200, body: { status: 'ok', goal: sampleGoal() } };
    if (req.pathname === '/api/svc/goals/delete') return { status: 200, body: { ok: true, goal_id: req.body.goal_id } };
    if (req.pathname === '/api/svc/goals/link-pipeline') return { status: 200, body: { status: 'ok', goal: sampleGoal() } };
    if (req.pathname === '/api/svc/goals/nudge') return { status: 200, body: { status: 'ok', goal: sampleGoal(), woken: true, session_id: 'sess-boss-42' } };
    if (req.pathname === '/api/svc/goals/status') {
      if (req.body.action === 'complete' && !completeAllow) {
        return { status: 409, body: { status: 'error', message: 'cannot complete goal (50%): incomplete milestones: M2' } };
      }
      const st = req.body.action === 'complete' ? 'done' : req.body.action === 'block' ? 'blocked' : req.body.action === 'pause' ? 'paused' : 'active';
      return { status: 200, body: { status: 'ok', goal: sampleGoal({ status: st, blocked_reason: req.body.reason || null }) } };
    }
    return { status: 404, body: { status: 'error', message: 'not found' } };
  });

  const env = { SANTA_DASHBOARD_URL: mock.url, CLAUDE_CODE_SESSION_ID: 'sess-boss-42' };
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'goal-cli-'));
  try {
    // 1. create via --file with --require-review
    const specPath = path.join(tmpDir, 'goal.json');
    fs.writeFileSync(specPath, JSON.stringify({
      title: 'From File Goal',
      milestones: [{ id: 'M1', title: 'Step 1' }],
    }));
    const rCreate = await runCli(['create', '--file', specPath, '--require-review'], env);
    assert.equal(rCreate.status, 0, rCreate.stderr);
    assert.match(rCreate.stdout, /From File Goal/);
    assert.equal(seen.at(-1).body.owner_chat_sid, 'sess-boss-42');
    assert.equal(seen.at(-1).body.require_review, true);

    // 2. list
    const rList = await runCli(['list', '--status', 'open'], env);
    assert.equal(rList.status, 0, rList.stderr);
    assert.match(rList.stdout, /goal_1.*50% \(1\/2\)/);

    // 3. status (implicit for-session) and explicit
    const rSt0 = await runCli(['status'], env);
    assert.equal(rSt0.status, 0, rSt0.stderr);
    assert.match(rSt0.stdout, /Ship Goal Engine/);
    assert.equal(seen.at(-1).searchParams.get('session_id'), 'sess-boss-42');

    const rSt1 = await runCli(['status', 'goal_1', '--json'], env);
    assert.equal(rSt1.status, 0, rSt1.stderr);
    assert.equal(JSON.parse(rSt1.stdout).goal.id, 'goal_1');

    // 4. milestone + add-milestone + link-pipeline
    const rMs = await runCli(['milestone', 'goal_1', 'M2', '--status', 'verified', '--evidence', 'Astra 0 issues', '--pipeline', 'pipe_2'], env);
    assert.equal(rMs.status, 0, rMs.stderr);
    assert.match(rMs.stdout, /goal complete goal_1/);
    assert.equal(seen.at(-1).body.pipeline_id, 'pipe_2');

    const rAdd = await runCli(['add-milestone', 'goal_1', '--id', 'M3', '--title', 'Deploy', '--kind', 'deploy', '--depends', 'M1,M2'], env);
    assert.equal(rAdd.status, 0, rAdd.stderr);
    assert.deepEqual(seen.at(-1).body.depends_on, ['M1', 'M2']);

    const rLink = await runCli(['link-pipeline', 'goal_1', 'pipe_9', '--milestone', 'M2'], env);
    assert.equal(rLink.status, 0, rLink.stderr);
    assert.equal(seen.at(-1).body.pipeline_id, 'pipe_9');

    // 5. complete fails closed on 409, succeeds on 200
    const rCompFail = await runCli(['complete', 'goal_1'], env);
    assert.equal(rCompFail.status, 1);
    assert.match(rCompFail.stderr, /HTTP 409.*incomplete milestones: M2/);

    completeAllow = true;
    const rCompOk = await runCli(['complete', 'goal_1'], env);
    assert.equal(rCompOk.status, 0, rCompOk.stderr);
    assert.match(rCompOk.stdout, /DONE/);

    // 6. block requires --reason, succeeds with --reason; pause/resume/nudge work
    const rBlockBad = await runCli(['block', 'goal_1'], env);
    assert.equal(rBlockBad.status, 2);

    const rBlockOk = await runCli(['block', 'goal_1', '--reason', 'waiting for Apple notarization'], env);
    assert.equal(rBlockOk.status, 0, rBlockOk.stderr);
    assert.match(rBlockOk.stdout, /waiting for Apple notarization/);

    assert.equal((await runCli(['pause', 'goal_1'], env)).status, 0);
    assert.equal((await runCli(['resume', 'goal_1'], env)).status, 0);
    const rUpd = await runCli(['update', 'goal_1', '--title', 'Renamed Goal', '--description', 'Detailed desc'], env);
    assert.equal(rUpd.status, 0, rUpd.stderr);
    assert.equal(seen.at(-1).pathname, '/api/svc/goals/update');
    assert.equal(seen.at(-1).body.description, 'Detailed desc');

    const rDelMs = await runCli(['delete-milestone', 'goal_1', 'M2'], env);
    assert.equal(rDelMs.status, 0, rDelMs.stderr);
    assert.equal(seen.at(-1).pathname, '/api/svc/goals/delete-milestone');

    const rReopen = await runCli(['reopen', 'goal_1'], env);
    assert.equal(rReopen.status, 0, rReopen.stderr);
    assert.equal(seen.at(-1).body.action, 'reopen');

    const rReassign = await runCli(['reassign', 'goal_1', '--session', 'sess-new-9'], env);
    assert.equal(rReassign.status, 0, rReassign.stderr);
    assert.equal(seen.at(-1).body.owner_chat_sid, 'sess-new-9');

    const rAuto = await runCli(['auto-continue', 'goal_1', 'off'], env);
    assert.equal(rAuto.status, 0, rAuto.stderr);
    assert.equal(seen.at(-1).body.auto_continue, false);

    const rDel = await runCli(['delete', 'goal_1'], env);
    assert.equal(rDel.status, 0, rDel.stderr);
    assert.equal(seen.at(-1).pathname, '/api/svc/goals/delete');

    const rHost = await runCli(['list', '--host', mock.url], { CLAUDE_CODE_SESSION_ID: 'sess-boss-42' });
    assert.equal(rHost.status, 0, rHost.stderr);

    const rNudge = await runCli(['nudge', 'goal_1'], env);
    assert.equal(rNudge.status, 0, rNudge.stderr);
    assert.match(rNudge.stdout, /Woke Boss session sess-boss-42/);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
    await mock.close();
  }
});

test('goal CLI surfaces clear error when dashboard is unreachable', async () => {
  const res = await runCli(['list'], { SANTA_DASHBOARD_URL: 'http://127.0.0.1:1' });
  assert.equal(res.status, 1);
  assert.match(res.stderr, /dashboard request failed/);
});
