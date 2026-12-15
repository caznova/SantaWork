// Agent-mail CLI and local-only hooks exercise the compiled entry points against a local fake dashboard.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');
const { spawn } = require('child_process');

const ROOT = path.join(__dirname, '..');
const INDEX = path.join(ROOT, 'mods/claude-mod', 'dist', 'index.js');

function run(args, opts = {}) {
  const home = opts.home || fs.mkdtempSync(path.join(os.tmpdir(), 'agent-mail-home-'));
  return new Promise(resolve => {
    const started = process.hrtime.bigint();
    const child = spawn(process.execPath, [INDEX, ...args], {
      cwd: ROOT,
      env: { PATH: process.env.PATH, HOME: home, SANTA_NO_DELEGATE: '1', ...(opts.env || {}) },
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    let stdout = '', stderr = '';
    child.stdout.on('data', chunk => { stdout += chunk; });
    child.stderr.on('data', chunk => { stderr += chunk; });
    child.stdin.end(opts.stdin === undefined ? '' : JSON.stringify(opts.stdin));
    child.on('close', code => resolve({ code, stdout, stderr, elapsedMs: Number(process.hrtime.bigint() - started) / 1e6, home }));
  });
}

function configBus(home) {
  const dir = path.join(home, '.santaclaude', 'agent-bus');
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, 'client.json'), JSON.stringify({ enabled: true }));
  return dir;
}

async function fakeDashboard(handler) {
  const seen = [];
  const server = http.createServer((req, res) => {
    let raw = '';
    req.on('data', chunk => { raw += chunk; });
    req.on('end', () => {
      const body = raw ? JSON.parse(raw) : undefined;
      seen.push({ method: req.method, path: req.url, body });
      handler(req, res, body);
    });
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  return { server, seen, url: `http://127.0.0.1:${server.address().port}` };
}

function json(res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify(body));
}

test('plain msg status requires authenticated mail and never dumps key material', async t => {
  let status;
  const dashboard = await fakeDashboard((req, res) => json(res, 200, { host: 'peer', enabled: true, po_reachable: true,
    key: 'private-bearer', mail_key: 'private-signing', ...status }));
  t.after(() => dashboard.server.close());
  for (status of [{ authenticated_mail: true, delivery_ready: true }, { authenticated_mail: true },
    { authenticated_mail: false, mail_error: 'po_capability_missing:handoff' },
    { authenticated_mail: false, mail_error: 'migration_incomplete' }, { authenticated_mail: false, mail_error: 'Missing or invalid independent mail key' },
    { authenticated_mail: false, mail_error: 'Missing or mismatched PO mail key' },
    { authenticated_mail: false, mail_error: 'mismatched mail key private-signing' }, {}]) {
    const { stdout, stderr, code } = await run(['msg', 'status'], { env: { SANTA_DASHBOARD_URL: dashboard.url } });
    assert.equal(code, 0);
    assert.doesNotMatch(stdout + stderr, /private-/);
    if (status.delivery_ready) assert.match(stdout, /authenticated_mail: true.*delivery_ready: true/);
    else {
      assert.match(stdout, /authenticated_mail: false.*delivery_ready: false.*mail_error: /);
      if (status.mail_error && !status.mail_error.includes('private-')) assert.ok(stdout.includes(status.mail_error));
    }
  }
});

test('msg CLI sends contract payload, derives identity, renders revisions, and surfaces errors', async () => {
  const dashboard = await fakeDashboard((req, res, body) => {
    if (req.url === '/api/agents/messages') return json(res, 200, { id: 'm-1', thread: 'letter:t-1', queued: true });
    if (req.url.startsWith('/api/agents/threads')) return json(res, 200, { threads: [{ from: 'master/s', to: 'peer/m', kind: 'progress', state: 'accepted', revision: 14, updated_at: 1_700_000_000 }] });
    if (req.url === '/api/agents/status') return json(res, 503, { configured: false });
    json(res, 404, { error: 'unknown' });
  });
  try {
    const sent = await run(['msg', 'send', '--to', 'host:master', '--project', 'SantaClaude', '--subject', 'Bus work', 'please', 'implement'], {
      env: { SANTA_DASHBOARD_URL: dashboard.url, CLAUDE_SESSION_ID: 'session-a' },
    });
    assert.strictEqual(sent.code, 0, sent.stderr);
    assert.match(sent.stdout, /thread letter:t-1/);
    assert.deepStrictEqual(dashboard.seen[0], { method: 'POST', path: '/api/agents/messages', body: {
      from_session_id: 'session-a', to: 'host:master', kind: 'request', project: 'SantaClaude', subject: 'Bus work', text: 'please implement',
    } });

    for (const to of ['Daisy', 'master', 'peer/s1']) {
      const result = await run(['msg', 'send', '--to', to, '--project', 'SantaClaude', 'work'], { env: { SANTA_DASHBOARD_URL: dashboard.url } });
      assert.equal(result.code, 0, result.stderr);
      assert.equal(dashboard.seen.at(-1).body.to, to);
    }
    assert.match((await run(['msg', '--help'])).stdout, /host:<host>.*host\/session[\s\S]*--in-reply-to <letter-id>/);
    const threads = await run(['msg', 'threads'], { env: { SANTA_DASHBOARD_URL: dashboard.url } });
    assert.strictEqual(threads.code, 0, threads.stderr);
    assert.match(threads.stdout, /updated 14x, last/);

    const off = await run(['msg', 'status'], { env: { SANTA_DASHBOARD_URL: dashboard.url } });
    assert.strictEqual(off.code, 3);
    assert.match(off.stderr, /agent bus is off/);
  } finally { await new Promise(resolve => dashboard.server.close(resolve)); }
});

test('delivery warnings survive CLI rendering without changing the latest receipt state', async () => {
  const thread = { thread: 'letter:t', status: 'started', from: 'peer/me', to: 'master/worker', receipt_state: 'read',
    delivery_attention: { id: 'earlier', code: 'confirmation_overdue', count: 1, since: 123 } };
  const dashboard = await fakeDashboard((req, res) => {
    if (req.url.startsWith('/api/agents/threads')) return json(res, 200, { threads: [thread], stale: true });
    if (req.url.startsWith('/api/agents/thread?')) return json(res, 200, { thread, messages: [
      { id: 'earlier', kind: 'request', to: 'master/worker', receipt: { state: 'accepted',
        delivery_warning: { code: 'confirmation_overdue', since: 123, threshold_s: 5 } } },
    ] });
    if (req.url === '/api/agents/status') return json(res, 200, { enabled: true, host: 'peer', watcher: { unconfirmed_letters: 2 } });
    return json(res, 200, {});
  });
  const env = { SANTA_DASHBOARD_URL: dashboard.url };
  try {
    const list = await run(['msg', 'threads'], { env });
    assert.match(list.stdout, /read.*1 need delivery attention: earlier \(confirmation_overdue\)/);
    assert.match(list.stdout, /stale cached threads/);
    const view = await run(['msg', 'read', 'letter:t'], { env });
    assert.match(view.stdout, /accepted \(delivery unconfirmed for at least 5s; letter earlier\)/);
    assert.match((await run(['msg', 'status'], { env })).stdout, /local unconfirmed letters 2/);
  } finally { await new Promise(resolve => dashboard.server.close(resolve)); }
});

test('msg reply resolves other party, serializes refs, and reports 409 conflict', async () => {
  let post;
  const dashboard = await fakeDashboard((req, res, body) => {
    if (req.url === '/api/agents/status') return json(res, 200, { configured: true, enabled: true, host: 'peer' });
    if (req.url === '/api/agents/thread?thread=letter%3At-1') return json(res, 200, { thread: { thread: 'letter:t-1', from: 'peer/me', to: 'master/them', project: 'SantaClaude' }, messages: [{id: 'direct', from: 'master/other', to: 'peer/me'}, {id: 'foreign', from: 'master/b', to: 'peer/b'}] });
    if (req.url === '/api/agents/messages') { post = body; return json(res, 200, { id: 'm-2', thread: 'letter:t-1', queued: false }); }
    if (req.url.startsWith('/api/agents/sessions')) return json(res, 409, { error: 'ambiguous_target', candidates: [{ address: 'peer/a' }, { address: 'peer/b' }] });
    json(res, 404, { error: 'unknown' });
  });
  try {
    for (const value of ['tag=one', 'tag=two']) {
      const invalid = await run(['msg', 'reply', 'letter:t-1', '--ref', value, 'done'], { env: { SANTA_DASHBOARD_URL: dashboard.url } });
      assert.notEqual(invalid.code, 0);
      assert.match(invalid.stderr, /invalid_ref_key/);
      assert.equal(post, undefined);
    }
    const reply = await run(['msg', 'reply', 'letter:t-1', '--kind', 'done', '--ref', 'branch=feat/bus', '--ref', 'paths=a.ts,b.ts', 'finished'], {
      env: { SANTA_DASHBOARD_URL: dashboard.url, CLAUDE_SESSION_ID: 'peer/me' },
    });
    assert.strictEqual(reply.code, 0, reply.stderr);
    // A full-address identity is normalized against the dashboard's host; the dashboard takes the bare session id.
    assert.deepStrictEqual(post, { from_session_id: 'me', to: 'master/them', kind: 'done', thread: 'letter:t-1', text: 'finished', refs: { branch: 'feat/bus', paths: ['a.ts', 'b.ts'] }, project: 'SantaClaude' });
    const note = await run(['msg', 'reply', 'letter:t-1', '--as', 'me', '--kind', 'note', 'verified'], {
      env: { SANTA_DASHBOARD_URL: dashboard.url },
    });
    assert.notEqual(note.code, 0);
    assert.strictEqual(post.kind, 'done');
    const env = { SANTA_DASHBOARD_URL: dashboard.url, SANTA_MAIL_TOKEN: 'fixture-only' };
    const command = ['msg', 'reply', 'letter:t-1', '--as', 'me', '--kind', 'answer', '--in-reply-to'];
    assert.strictEqual((await run([...command, 'direct', 'answer'], { env })).code, 0);
    assert.strictEqual(post.to, 'master/other');
    // SANTA_MAIL_TOKEN is retired on the private tailnet and must not be required or sent.
    assert.strictEqual(post.session_token, undefined);
    assert.notEqual((await run([...command, 'foreign', 'wrong'], { env })).code, 0);
    assert.strictEqual(post.text, 'answer');
    const conflict = await run(['msg', 'sessions'], { env: { SANTA_DASHBOARD_URL: dashboard.url } });
    assert.strictEqual(conflict.code, 1);
    assert.match(conflict.stderr, /ambiguous_target.*peer\/a, peer\/b/);
  } finally { await new Promise(resolve => dashboard.server.close(resolve)); }
});

test('msg reopen posts threads/reopen with optional text and prints the new letter id and thread status', async () => {
  const posts = [];
  const dashboard = await fakeDashboard((req, res, body) => {
    if (req.url !== '/api/agents/threads/reopen') return json(res, 404, { error: 'unknown' });
    posts.push(body);
    if (body.thread === 'letter:live') return json(res, 409, { ok: false, error: 'recipient_live', queued: false });
    if (body.thread === 'letter:offline') return json(res, 202, { queued: true, ok: true, thread: {} });
    json(res, 200, { ok: true, queued: false, id: 'm-9', letter: { id: 'm-9', kind: 'request' },
      thread: { thread: body.thread, status: 'requested' } });
  });
  try {
    const env = { SANTA_DASHBOARD_URL: dashboard.url, CLAUDE_SESSION_ID: 'ignored-sid' };
    const withText = await run(['msg', 'reopen', 'letter:t-1', 'pick', 'up', 'from', 'tests'], { env });
    assert.strictEqual(withText.code, 0, withText.stderr);
    assert.strictEqual(withText.stdout.trim(), 'reopened · thread letter:t-1 · requested · receipt m-9');
    assert.deepStrictEqual(posts[0], { by: 'dashboard-human', confirmed_action: 'reopen', thread: 'letter:t-1', text: 'pick up from tests' });

    const digest = await run(['msg', 'reopen', 'letter:t-2'], { env });
    assert.strictEqual(digest.code, 0, digest.stderr);
    assert.deepStrictEqual(posts[1], { by: 'dashboard-human', confirmed_action: 'reopen', thread: 'letter:t-2' }, 'no text lets the PO write the digest');

    const asJson = await run(['msg', 'reopen', 'letter:t-3', '--json'], { env });
    assert.strictEqual(asJson.code, 0, asJson.stderr);
    assert.strictEqual(JSON.parse(asJson.stdout).id, 'm-9');

    const queued = await run(['msg', 'reopen', 'letter:offline'], { env });
    assert.strictEqual(queued.code, 0, queued.stderr);
    assert.strictEqual(queued.stdout.trim(), 'reopened · thread letter:offline · queued');

    const live = await run(['msg', 'reopen', 'letter:live'], { env });
    assert.strictEqual(live.code, 1);
    assert.match(live.stderr, /request conflicted \(recipient_live\)/);

    const missing = await run(['msg', 'reopen'], { env });
    assert.strictEqual(missing.code, 1);
    assert.match(missing.stderr, /reopen requires a thread/);
    assert.strictEqual(posts.length, 5);
    const note = 'Resume authorized work\nPreserve the PO digest';
    const withNote = await run(['msg', 'reopen', 'letter:t-4', '--json', '--note', note], { env });
    assert.strictEqual(withNote.code, 0, withNote.stderr);
    assert.strictEqual(JSON.parse(withNote.stdout).id, 'm-9');
    assert.deepStrictEqual(posts[5], { by: 'dashboard-human', confirmed_action: 'reopen', thread: 'letter:t-4', note });
    const both = await run(['msg', 'reopen', 'letter:t-5', '--note', note, 'custom task'], { env });
    assert.strictEqual(both.code, 0, both.stderr);
    assert.deepStrictEqual(posts[6], { by: 'dashboard-human', confirmed_action: 'reopen', thread: 'letter:t-5', note, text: 'custom task' });
    const long = await run(['msg', 'reopen', 'letter:t-6', '--note', 'x'.repeat(4001)], { env });
    assert.strictEqual(long.code, 1);
    assert.match(long.stderr, /note exceeds 4000 characters/);
    assert.strictEqual(posts.length, 7);
    const swarm = { ...env, SANTA_SWARM: '1', SANTA_PARENT_SESSION: 'parent' };
    await run(['msg', 'reopen', 'letter:t-7'], { env: swarm });
    await run(['msg', 'reopen', 'letter:t-8', '--as', 'override'], { env: swarm });
    assert.deepStrictEqual(posts.slice(7), [
      { by: 'dashboard-human', confirmed_action: 'reopen', thread: 'letter:t-7' },
      { by: 'dashboard-human', confirmed_action: 'reopen', thread: 'letter:t-8' },
    ]);
  } finally { await new Promise(resolve => dashboard.server.close(resolve)); }
});

test('msg purge posts threads/purge for explicit threads or --stale, validates flags, and renders the result', async () => {
  const posts = [];
  const dashboard = await fakeDashboard((req, res, body) => {
    if (req.url !== '/api/agents/threads/purge') return json(res, 404, { error: 'unknown' });
    posts.push(body);
    if (body.threads && body.threads[0] === 'letter:foreign') return json(res, 403, { error: 'not_party' });
    json(res, 200, {
      purged: [{ thread: 'letter:a', status: 'done' }], dry_run: !!body.dry_run,
      skipped: [{ thread: 'letter:b', reason: 'young' }], export_path: body.dry_run ? null : '/hub/purged/x-threads.json',
    });
  });
  try {
    const env = { SANTA_DASHBOARD_URL: dashboard.url };
    // Trusted agent sessions on the private tailnet can preview/purge directly without human-only CLI block
    const agent = await run(['msg', 'purge', 'letter:a'], { env: { ...env, CLAUDE_SESSION_ID: 'checker' } });
    assert.strictEqual(agent.code, 0, agent.stderr);
    assert.strictEqual(posts.length, 1);
    posts.length = 0;
    const explicit = await run(['msg', 'purge', '--confirm', 'letter:a', 'letter:a', '--protect', 'letter:p', '--protect', 'letter:q', '--min-age-hours', '0.5'], { env });
    assert.strictEqual(explicit.code, 0, explicit.stderr);
    assert.deepStrictEqual(posts[0], { by: 'dashboard-human', dry_run: false, confirmed_action: 'purge', threads: ['letter:a'], protect: ['letter:p', 'letter:q'], min_age_hours: 0.5 });
    assert.strictEqual(explicit.stdout.trim().split('\n')[0], 'purged 1 · skipped 1 · export /hub/purged/x-threads.json');
    assert.match(explicit.stdout, /- letter:a · done/);
    assert.match(explicit.stdout, /! letter:b · young/);

    const dry = await run(['msg', 'purge', '--stale'], { env });
    assert.strictEqual(dry.code, 0, dry.stderr);
    assert.deepStrictEqual(posts[1], { by: 'dashboard-human', stale: true, dry_run: true });
    assert.strictEqual(dry.stdout.trim().split('\n')[0], 'would purge 1 · skipped 1');

    const asJson = await run(['msg', 'purge', '--confirm', '--stale', '--json'], { env });
    assert.strictEqual(asJson.code, 0, asJson.stderr);
    assert.strictEqual(JSON.parse(asJson.stdout).export_path, '/hub/purged/x-threads.json');
    assert.strictEqual(posts.length, 3);

    for (const bad of [['purge'], ['purge', '--stale', 'letter:a'], ['purge', '--stale', '--min-age-hours', '-1'],
      ['purge', '--stale', '--min-age-hours', 'abc'], ['purge', '--stale', '--min-age-hours']]) {
      const r = await run(['msg', ...bad], { env });
      assert.strictEqual(r.code, 1, bad.join(' '));
      assert.match(r.stderr, /purge needs either|invalid --min-age-hours|--min-age-hours needs a value/);
    }
    assert.strictEqual(posts.length, 3, 'invalid invocations never reach the dashboard');

    const refused = await run(['msg', 'purge', '--confirm', 'letter:foreign'], { env });
    assert.strictEqual(refused.code, 1);
    assert.match(refused.stderr, /HTTP 403: not_party/);
  } finally { await new Promise(resolve => dashboard.server.close(resolve)); }
});

test('msg purge reports an unknown outcome (not a plain failure) when the dashboard answer is lost or 504', async () => {
  const hung = await fakeDashboard(() => { /* never answers */ });
  const unknown = await fakeDashboard((req, res) => json(res, 504, { ok: false, error: 'purge_outcome_unknown', outcome: 'unknown' }));
  const down = await fakeDashboard((req, res) => json(res, 502, { ok: false, error: 'po_unreachable' }));
  const refusedUrl = await (async () => {
    const probe = await fakeDashboard(() => {});
    const url = probe.url;
    await new Promise(resolve => probe.server.close(resolve));
    return url;
  })();
  const env = url => ({ SANTA_DASHBOARD_URL: url, SANTA_AGENT_MAIL_PURGE_TIMEOUT_MS: '400' });
  try {
    // The CLI timed out after the request was sent: a purge may have happened.
    const timedOut = await run(['msg', 'purge', '--confirm', 'letter:a'], { env: env(hung.url) });
    assert.strictEqual(timedOut.code, 1);
    assert.strictEqual(hung.seen.length, 1, 'the request was sent');
    assert.match(timedOut.stderr, /purge outcome UNKNOWN/);
    assert.match(timedOut.stderr, /may already be purged/);
    assert.match(timedOut.stderr, /timed out/);

    const gateway = await run(['msg', 'purge', '--confirm', '--stale'], { env: env(unknown.url) });
    assert.strictEqual(gateway.code, 1);
    assert.match(gateway.stderr, /purge outcome UNKNOWN/);

    // A dry run changes nothing: a timeout is an ordinary failure.
    const dry = await run(['msg', 'purge', '--stale', '--dry-run'], { env: env(hung.url) });
    assert.strictEqual(dry.code, 1);
    assert.doesNotMatch(dry.stderr, /UNKNOWN/);

    // Definite answers and a refused connection never reached the purge, so they keep the plain error.
    const plain = await run(['msg', 'purge', '--confirm', 'letter:a'], { env: env(down.url) });
    assert.match(plain.stderr, /HTTP 502/);
    assert.doesNotMatch(plain.stderr, /UNKNOWN/);
    const refused = await run(['msg', 'purge', '--confirm', 'letter:a'], { env: env(refusedUrl) });
    assert.strictEqual(refused.code, 1);
    assert.match(refused.stderr, /dashboard unavailable/);
    assert.doesNotMatch(refused.stderr, /UNKNOWN/);
  } finally {
    hung.server.closeAllConnections();
    for (const d of [hung, unknown, down]) await new Promise(resolve => d.server.close(resolve));
  }
});

test('managed reply footer requires a fresh lifetime and installed credential; authored bytes stay opaque', t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'mail-footer-'));
  const root = configBus(home), dir = path.join(root, 'deliver'), sessions = path.join(root, 'sessions');
  const env = process.env;
  process.env = { ...env, HOME: home, SANTA_BUS: '1' };
  t.after(() => { process.env = env; fs.rmSync(home, { recursive: true }); });
  const { claimPendingMail } = require('../mods/claude-mod/dist/hooks/agentMailHook');
  const text = '  body\r\nReply: literal body\nงาน  \n';
  const footer = { lifetime: 'live', authenticated: '\nReply: \nnode cli msg reply t', receive_only: '\nReceive-only' };
  fs.mkdirSync(dir);
  const claim = lifetime => {
    fs.writeFileSync(path.join(dir, 's.lifetime'), JSON.stringify(lifetime));
    fs.writeFileSync(path.join(dir, 's.json'), JSON.stringify({ v: 1, managed: true, session_id: 's',
      items: [{ id: 'm', text }], reply_token: 'a'.repeat(64), reply_footer: footer }));
    return claimPendingMail({ session_id: 's' }).additionalContext;
  };
  fs.writeFileSync(sessions, 'not a directory');
  assert.equal(claim('live'), text + footer.receive_only);
  fs.unlinkSync(sessions);
  assert.equal(claim('expired'), text + footer.receive_only);
  assert.ok(!fs.existsSync(sessions));
  assert.equal(claim('live'), text + footer.authenticated);
  // Key-generation fencing: mismatch or pending_rotation.json falls back to receive_only with opaque text preserved.
  const { createHash } = require('node:crypto');
  const key1 = '1'.repeat(64), key2 = '2'.repeat(64);
  const gen1 = createHash('sha256').update(`mail-key-gen:peer:${key1}`).digest('hex').slice(0, 32);
  const gen2 = createHash('sha256').update(`mail-key-gen:peer:${key2}`).digest('hex').slice(0, 32);
  fs.writeFileSync(path.join(root, 'client.json'), JSON.stringify({ enabled: true, host: 'peer', mail_key: key2 }));
  fs.writeFileSync(path.join(dir, '.key_gen'), JSON.stringify(gen2));
  const claimGen = key_gen => {
    fs.writeFileSync(path.join(dir, 's.lifetime'), JSON.stringify('live'));
    fs.writeFileSync(path.join(dir, 's.json'), JSON.stringify({ v: 1, managed: true, session_id: 's',
      items: [{ id: 'm', text }], reply_token: 'b'.repeat(64), reply_footer: { ...footer, key_gen } }));
    return claimPendingMail({ session_id: 's' });
  };
  assert.equal(claimGen(gen1).additionalContext, text + footer.receive_only);
  fs.writeFileSync(path.join(root, 'pending_rotation.json'), '{}');
  assert.equal(claimGen(gen2).additionalContext, text + footer.receive_only);
  fs.unlinkSync(path.join(root, 'pending_rotation.json'));
  const okClaim = claimGen(gen2);
  assert.equal(okClaim.additionalContext, text + footer.authenticated);
  const { acknowledgeMailClaim } = require('../mods/claude-mod/dist/hooks/agentMailHook');
  acknowledgeMailClaim(okClaim);
  const spoolRec = JSON.parse(fs.readFileSync(path.join(root, 'spool.jsonl'), 'utf8').trim().split('\n').pop());
  assert.equal(spoolRec.type, 'delivered');
  assert.equal(spoolRec.session_id, 's');
  assert.equal(spoolRec.file, okClaim.file);
  assert.equal(spoolRec.ids, undefined);
});

test('mail claim is immutable, single-use and never overwrites newer mail on release', t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'mail-claim-'));
  const root = configBus(home), dir = path.join(root, 'deliver'), slot = path.join(dir, 's.json');
  const env = process.env;
  process.env = { ...env, HOME: home, SANTA_BUS: '1' };
  t.after(() => { process.env = env; fs.rmSync(home, { recursive: true }); });
  const { claimPendingMail, acknowledgeMailClaim, releaseMailClaim } = require('../mods/claude-mod/dist/hooks/agentMailHook');
  const put = text => fs.writeFileSync(slot, JSON.stringify({ v: 1, session_id: 's', items: [{ id: text, text }] }));
  fs.mkdirSync(dir);
  put('first');
  const claim = claimPendingMail({ session_id: 's' });
  assert.ok(Object.isFrozen(claim));
  assert.ok(fs.existsSync(path.join(dir, claim.file)));
  put('second');
  releaseMailClaim(claim);
  acknowledgeMailClaim(claim);
  assert.ok(!fs.existsSync(path.join(root, 'spool.jsonl')));
  assert.strictEqual(JSON.parse(fs.readFileSync(slot)).items[0].text, 'second');
  assert.strictEqual(JSON.parse(fs.readFileSync(path.join(dir, claim.file + '.released'))).items[0].text, 'first');
});

test('async Stop only spools and UserPromptSubmit claims pending letters once', async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-hook-home-'));
  const root = configBus(home);
  const deliver = path.join(root, 'deliver');
  fs.mkdirSync(deliver);
  fs.writeFileSync(path.join(deliver, 'sess-1.json'), JSON.stringify({ v: 1, session_id: 'sess-1', items: [{ id: 'letter:m-1', kind: 'letter', text: 'Tests passed.', letter_ids: ['m-1'], wake: true }] }));
  const hooks = JSON.parse(fs.readFileSync(path.join(ROOT, 'mods/claude-mod', 'hooks', 'hooks.json'), 'utf8'));
  const stopCommand = hooks.hooks.Stop[0].hooks.at(-1).command;
  const stopped = await new Promise(resolve => {
    const child = spawn('/bin/sh', ['-c', stopCommand], { env: { PATH: process.env.PATH, HOME: home,
      CLAUDE_PLUGIN_ROOT: path.join(ROOT, 'mods/claude-mod') }, stdio: ['pipe', 'pipe', 'pipe'] });
    let stdout = '', stderr = '';
    child.stdout.on('data', chunk => { stdout += chunk; }); child.stderr.on('data', chunk => { stderr += chunk; });
    child.on('close', code => resolve({ code, stdout, stderr }));
    child.stdin.end(JSON.stringify({ hook_event_name: 'Stop', session_id: 'sess-1' }));
  });
  assert.deepStrictEqual(stopped, { code: 0, stdout: '', stderr: '' });
  assert.ok(fs.existsSync(path.join(deliver, 'sess-1.json')), 'Stop must not claim pending mail');

  const prompt = await run(['prompt-submit'], { home, stdin: { session_id: 'sess-1', prompt: 'continue work', cwd: ROOT } });
  assert.strictEqual(prompt.code, 0, prompt.stderr);
  assert.match(prompt.stdout, /Tests passed/);
  assert.ok(!fs.existsSync(path.join(deliver, 'sess-1.json')));
  const spool = fs.readFileSync(path.join(root, 'spool.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
  assert.strictEqual(spool[0].hook_event_name, 'Stop');
  const delivered = spool.filter(line => line.type === 'delivered');
  assert.strictEqual(delivered.length, 1);
  assert.match(delivered[0].file, /\.taken$/);
  assert.ok(fs.existsSync(path.join(deliver, delivered[0].file)), 'watcher must own acknowledgement cleanup');
  assert.ok(JSON.parse(fs.readFileSync(path.join(deliver, delivered[0].file), 'utf8')).items.length);
});

test('hook registrations use POSIX spool commands for Stop, Notification, and SessionEnd', () => {
  const hooks = fs.readFileSync(path.join(ROOT, 'mods/claude-mod', 'hooks', 'hooks.json'), 'utf8');
  const shell = fs.readFileSync(path.join(ROOT, 'mods/claude-mod', 'hooks', 'hook-spool.sh'), 'utf8');
  for (const event of ['Stop', 'Notification', 'SessionEnd']) {
    const command = JSON.parse(hooks).hooks[event][0].hooks.at(-1).command;
    assert.match(command, new RegExp(`SANTA_HOOK_EVENT=${event}`), event);
    assert.match(command, /hook-spool\.sh/, event);
  }
  assert.match(shell, /client\.json/);
  assert.match(shell, /spool\.jsonl/);
  assert.doesNotMatch(shell, /agent-mail-hook|decision|deliver\//);
  assert.doesNotMatch(JSON.parse(hooks).hooks.Notification[0].hooks[0].command, /agent-mail-hook/);
  assert.doesNotMatch(JSON.parse(hooks).hooks.SessionEnd[0].hooks.at(-1).command, /agent-mail-hook/);
});

test('spool hooks are async lifecycle additions', () => {
  const current = JSON.parse(fs.readFileSync(path.join(ROOT, 'mods/claude-mod/hooks/hooks.json'), 'utf8'));
  for (const event of ['Stop', 'Notification', 'SessionEnd']) {
    const spool = current.hooks[event].flatMap(g => g.hooks).filter(h => /hook-spool\.sh/.test(h.command));
    assert.strictEqual(spool.length, 1, event);
    assert.strictEqual(spool[0].async, event === 'SessionEnd' ? undefined : true,
      `${event}: only SessionEnd must complete synchronously`);
    assert.match(spool[0].command, /SANTA_HOOK_V=2/);
  }
});

test('registered no-mail hooks use one shell and builtin stdin reads', async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-shell-spool-'));
  const root = configBus(home), bin = path.join(home, 'bin');
  fs.mkdirSync(bin);
  // The host already invokes a shell: starting another sh or cat is unnecessary cold-process work.
  for (const command of ['sh', 'cat']) {
    fs.writeFileSync(path.join(bin, command), '#!/bin/sh\nprintf "extra process\\n" >&2\nexit 97\n', { mode: 0o755 });
  }
  const hooks = JSON.parse(fs.readFileSync(path.join(ROOT, 'mods/claude-mod/hooks/hooks.json'), 'utf8'));
  for (const event of ['Stop', 'Notification', 'SessionEnd']) {
    const command = hooks.hooks[event][0].hooks.at(-1).command;
    const payload = JSON.stringify({ hook_event_name: event, session_id: 'builtin-reader' });
    const result = await new Promise(resolve => {
      const child = spawn('/bin/sh', ['-c', command], { env: { PATH: bin + ':' + process.env.PATH,
        HOME: home, CLAUDE_PLUGIN_ROOT: path.join(ROOT, 'mods/claude-mod') }, stdio: ['pipe', 'pipe', 'pipe'] });
      let out = '', err = '';
      child.stdout.on('data', b => out += b); child.stderr.on('data', b => err += b);
      child.on('close', code => resolve({ code, out, err })); child.stdin.end(payload);
    });
    assert.deepStrictEqual(result, { code: 0, out: '', err: '' });
    const lines = fs.readFileSync(path.join(root, 'spool.jsonl'), 'utf8').trim().split('\n');
    const { santa, ...original } = JSON.parse(lines.at(-1));
    assert.deepStrictEqual(original, JSON.parse(payload));
    if (event === 'SessionEnd') {
      assert.ok(Number.isSafeInteger(santa.ts) && Math.abs(Date.now() - santa.ts) < 5000);
      delete santa.ts;
    }
    assert.deepStrictEqual(santa, { v: 2, pid: santa.pid, ppid: process.pid, orphan: false });
    assert.ok(Number.isInteger(santa.pid) && santa.pid > 0);
  }
});

test('hooks make no network connection when bus is off or PO is unreachable and remain within budget', { concurrency: false }, async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-hook-off-'));
  let accepts = 0;
  const listener = http.createServer(() => { accepts++; });
  await new Promise(resolve => listener.listen(0, '127.0.0.1', resolve));
  try {
    const port = listener.address().port;
    const off = await run(['prompt-submit'], { home, stdin: { session_id: 'none', prompt: '/help' }, env: { SANTA_DASHBOARD_URL: `http://127.0.0.1:${port}` } });
    assert.strictEqual(off.code, 0);
    assert.strictEqual(off.stdout, '');
    // Process startup dominates the executable entry-point measurement. The hook implementation itself
    // has only one stat when disabled; allow scheduler contention in the full concurrent test suite.
    assert.ok(off.elapsedMs < 500, `hook entry point took ${off.elapsedMs}ms`);

    configBus(home);
    const unreachable = await run(['prompt-submit'], { home, stdin: { session_id: 'none', prompt: '/help' }, env: { SANTA_DASHBOARD_URL: `http://127.0.0.1:${port}` } });
    assert.strictEqual(unreachable.code, 0, unreachable.stderr);
    assert.strictEqual(unreachable.stdout, '');
    assert.ok(unreachable.elapsedMs < 500, `prompt-submit hook entry point took ${unreachable.elapsedMs}ms`);
    assert.strictEqual(accepts, 0);
  } finally { await new Promise(resolve => listener.close(resolve)); }
});

test('prompt-submit does not load or spool agent mail with bus off or without pending delivery', async () => {
  const marker = path.join(os.tmpdir(), `agent-mail-prompt-load-${process.pid}-${Date.now()}`);
  const preload = path.join(os.tmpdir(), `agent-mail-prompt-preload-${process.pid}-${Date.now()}.js`);
  fs.writeFileSync(preload, `const Module=require('module');const old=Module._load;Module._load=function(id,p,m){if(id.includes('agentMailHook'))require('fs').writeFileSync(${JSON.stringify(marker)},id);return old.apply(this,arguments)};`);
  try {
    const home = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-prompt-cold-'));
    for (const configured of [false, true]) {
      if (configured) configBus(home);
      const result = await run(['prompt-submit'], { home, stdin: { session_id: `cold-${configured}`, prompt: '/help' },
        env: { NODE_OPTIONS: `--require=${preload}` } });
      assert.strictEqual(result.code, 0, result.stderr);
    }
    assert.ok(!fs.existsSync(marker), fs.existsSync(marker) ? fs.readFileSync(marker, 'utf8') : '');
    assert.ok(!fs.existsSync(path.join(home, '.santaclaude', 'agent-bus', 'spool.jsonl')));
  } finally {
    try { fs.unlinkSync(preload); } catch {}
    try { fs.unlinkSync(marker); } catch {}
  }
});

function shellHook(command, home, payload, prefix = '') {
  return new Promise(resolve => {
    const child = spawn('/bin/sh', ['-c', prefix + command], { env: { PATH: process.env.PATH,
      HOME: home, CLAUDE_PLUGIN_ROOT: path.join(ROOT, 'mods/claude-mod') }, stdio: ['pipe', 'pipe', 'pipe'] });
    let stdout = '', stderr = '';
    child.stdout.on('data', b => stdout += b); child.stderr.on('data', b => stderr += b);
    child.on('close', code => resolve({ code, stdout, stderr })); child.stdin.end(payload);
  });
}

function spoolCommand(event) {
  return JSON.parse(fs.readFileSync(path.join(ROOT, 'mods/claude-mod/hooks/hooks.json'), 'utf8'))
    .hooks[event][0].hooks.at(-1).command;
}

test('H1 old hook snapshots spool verbatim without SANTA_HOOK_V', async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-legacy-'));
  const root = configBus(home);
  const payload = '{"hook_event_name":"Stop", "session_id":"legacy"}';
  const result = await shellHook(spoolCommand('Stop').replace('SANTA_HOOK_V=2 ', ''), home, payload);
  assert.deepStrictEqual(result, { code: 0, stdout: '', stderr: '' });
  assert.strictEqual(fs.readFileSync(path.join(root, 'spool.jsonl'), 'utf8'), payload + '\n');
});

test('H2 SessionEnd detects an exited parent using the actual shell PPID', async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-orphan-'));
  const root = configBus(home);
  const payload = JSON.stringify({ hook_event_name: 'SessionEnd', session_id: 'orphan' });
  const ready = path.join(home, 'ready'), release = path.join(home, 'release');
  const script = path.join(home, 'child.sh');
  // Keep the shell alive until Node has reaped its original parent. No fake PPID or kill function.
  fs.writeFileSync(script, `printf ready > "${ready}"\nwhile [ ! -f "${release}" ]; do sleep 0.01; done\n${spoolCommand('SessionEnd')}\n`);
  const parent = spawn('/bin/sh', ['-c', '"$NODE" -e \'const {spawn}=require("child_process");const c=spawn("/bin/sh",[process.env.SCRIPT],{detached:true,stdio:["pipe","ignore","ignore"]});c.stdin.end(process.env.PAYLOAD);c.unref();\''], {
    env: { PATH: process.env.PATH, HOME: home, NODE: process.execPath, SCRIPT: script, PAYLOAD: payload,
      CLAUDE_PLUGIN_ROOT: path.join(ROOT, 'mods/claude-mod') }, stdio: 'ignore',
  });
  await new Promise(resolve => parent.on('close', resolve));
  const deadline = Date.now() + 5000;
  while (!fs.existsSync(ready) && Date.now() < deadline) await new Promise(r => setTimeout(r, 10));
  assert.ok(fs.existsSync(ready));
  fs.writeFileSync(release, 'go');
  const spool = path.join(root, 'spool.jsonl');
  while ((!fs.existsSync(spool) || !fs.readFileSync(spool, 'utf8').endsWith('\n')) && Date.now() < deadline) await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(JSON.parse(fs.readFileSync(spool, 'utf8')).santa.orphan, true);
});

test('H3 lifecycle prompt publishes exactly one private start before slash early exit', async () => {
  for (const prompt of ['PRIVATE_PROMPT_MARKER', '/PRIVATE_PROMPT_MARKER']) {
    const home = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-start-'));
    const root = configBus(home);
    const result = await run(['prompt-submit', 'lifecycle'], { home, stdin: { session_id: 'start-sid', prompt } });
    assert.strictEqual(result.code, 0, result.stderr);
    const raw = fs.readFileSync(path.join(root, 'spool.jsonl'), 'utf8');
    assert.doesNotMatch(raw, /PRIVATE_PROMPT_MARKER/);
    const rows = raw.trim().split('\n').map(JSON.parse);
    assert.strictEqual(rows.length, 1);
    assert.deepStrictEqual(rows[0], { hook_event_name: 'UserPromptSubmit', session_id: 'start-sid',
      santa: { v: 2, ts: rows[0].santa.ts } });
    assert.ok(Number.isInteger(rows[0].santa.ts));
  }
  for (const mode of ['absent', 'disabled', 'env-off', 'no-argument']) {
    const home = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-start-off-'));
    const root = path.join(home, '.santaclaude', 'agent-bus');
    if (mode !== 'absent') configBus(home);
    if (mode === 'disabled') fs.writeFileSync(path.join(root, 'client.json'), '{"enabled":false}');
    const args = mode === 'no-argument' ? ['prompt-submit'] : ['prompt-submit', 'lifecycle'];
    const result = await run(args, { home, stdin: { session_id: 'off', prompt: '/help' },
      env: mode === 'env-off' ? { SANTA_BUS: '0' } : {} });
    assert.strictEqual(result.code, 0, result.stderr);
    assert.ok(!fs.existsSync(path.join(root, 'spool.jsonl')));
  }
});

test('H5 real prompt hook carries its shell parent, never the prompt text', async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-prompt-parent-'));
  const root = configBus(home);
  const command = spoolCommand('UserPromptSubmit');
  assert.match(command, /SANTA_HOOK_PPID=\$PPID/);
  assert.match(command, /prompt-submit lifecycle/);
  const result = await shellHook(command, home, JSON.stringify({ session_id: 'parent', prompt: '/PRIVATE_MARKER' }));
  assert.deepStrictEqual(result, { code: 0, stdout: '', stderr: '' });
  const raw = fs.readFileSync(path.join(root, 'spool.jsonl'), 'utf8');
  assert.doesNotMatch(raw, /PRIVATE_MARKER/);
  const row = JSON.parse(raw);
  assert.deepStrictEqual(row, { hook_event_name: 'UserPromptSubmit', session_id: 'parent',
    santa: { v: 2, ts: row.santa.ts, ppid: process.pid } });
  assert.ok(Number.isInteger(row.santa.ts));
});

test('H6 invalid prompt parent preserves the exact legacy tag shape', async () => {
  for (const value of ['', 'no-pid', '0', '1', '-2', '2.5', '1e3', ' 2 ', '9007199254740993']) {
    const home = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-invalid-parent-'));
    const root = configBus(home);
    const result = await run(['prompt-submit', 'lifecycle'], { home,
      env: { SANTA_HOOK_PPID: value }, stdin: { session_id: 'legacy-parent', prompt: '/PRIVATE_MARKER' } });
    assert.deepStrictEqual({ code: result.code, stdout: result.stdout, stderr: result.stderr },
      { code: 0, stdout: '', stderr: '' });
    const raw = fs.readFileSync(path.join(root, 'spool.jsonl'), 'utf8');
    const row = JSON.parse(raw);
    assert.strictEqual(raw, JSON.stringify({ hook_event_name: 'UserPromptSubmit', session_id: 'legacy-parent',
      santa: { v: 2, ts: row.santa.ts } }) + '\n', value);
  }
});

test('H4 large payload keeps session identity and causal tag, omitting unsafe transcript strings', async () => {
  for (const transcript of ['/tmp/plain-transcript.jsonl', '/tmp/quote"and\\escape']) {
    const home = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-large-'));
    const root = configBus(home);
    const payload = JSON.stringify({ hook_event_name: 'Stop', session_id: 'large-sid',
      transcript_path: transcript, last_assistant_message: 'x'.repeat(4096) });
    const result = await shellHook(spoolCommand('Stop'), home, payload);
    assert.deepStrictEqual(result, { code: 0, stdout: '', stderr: '' });
    const row = JSON.parse(fs.readFileSync(path.join(root, 'spool.jsonl'), 'utf8'));
    assert.strictEqual(row.session_id, 'large-sid');
    assert.strictEqual(row.hook_event_name, 'Stop');
    assert.strictEqual(row.truncated, true);
    assert.strictEqual(row.santa.v, 2);
    assert.strictEqual(row.santa.orphan, false);
    assert.strictEqual(row.transcript_path, transcript.includes('"') ? undefined : transcript);
    assert.ok(!('last_assistant_message' in row));
  }
});

test('run and wait do not load agentMail', async () => {
  const marker = path.join(os.tmpdir(), `agent-mail-load-${process.pid}-${Date.now()}`);
  const preload = path.join(os.tmpdir(), `agent-mail-preload-${process.pid}-${Date.now()}.js`);
  fs.writeFileSync(preload, `const Module=require('module');const old=Module._load;Module._load=function(id,p,m){if(id.includes('agentMail')){require('fs').writeFileSync(${JSON.stringify(marker)},id);throw new Error('agentMail loaded')}return old.apply(this,arguments)};`);
  try {
    const status = await run(['status'], { env: { NODE_OPTIONS: `--require=${preload}` } });
    assert.strictEqual(status.code, 0, status.stderr);
    assert.ok(!fs.existsSync(marker), fs.existsSync(marker) ? fs.readFileSync(marker, 'utf8') : '');
  } finally {
    try { fs.unlinkSync(preload); } catch {}
    try { fs.unlinkSync(marker); } catch {}
  }
});

test('msg read renders kind_class peer letters as quiet lines and keeps revision', async () => {
  const dashboard = await fakeDashboard((req, res) => {
    if (req.url === '/api/agents/thread?thread=letter%3At-1') return json(res, 200, { thread: { thread: 'letter:t-1', from: 'peer/me', to: 'master/them' }, messages: [
      { id: 'a', kind: 'progress', from: 'master/them', to: 'peer/me', state: 'accepted', text: 'normal status', revision: 14, updated_at: 1_700_000_000, read_at: 1 },
      { id: 'b', kind: 'turn_ended', kind_class: 'peer', from: 'master/them', to: 'peer/me', state: 'accepted', text: 'peer ping', revision: 2, updated_at: 1_700_000_000, read_at: 1 }] });
    json(res, 404, { error: 'unknown' });
  });
  try {
    const out = await run(['msg', 'read', 'letter:t-1'], { env: { SANTA_DASHBOARD_URL: dashboard.url } });
    assert.strictEqual(out.code, 0, out.stderr);
    assert.match(out.stdout, /\[progress\] master\/them → peer\/me · accepted.*updated 14x, last/);
    assert.match(out.stdout, /· peer turn_ended master\/them · updated 2x, last/);
    assert.doesNotMatch(out.stdout, /\[turn_ended\]/);
    assert.match(out.stdout, /peer ping/);
  } finally { await new Promise(resolve => dashboard.server.close(resolve)); }
});
