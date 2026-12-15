// `remember --supersedes MEM_IDS`: after a save the CLI recalls conflicting memories and prints them; the named
// memories are deleted only once the new one is approved AND published (immediately, or on `review approve`).
// Real CLI spawned against dist; only the gateway is a stub. SANTA_TEST_DIST (absolute) overrides mods/claude-mod/dist.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');
const { spawn, execFileSync } = require('child_process');
const { cleanEnv } = require('./helpers/env');

const DIST = process.env.SANTA_TEST_DIST || path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const INDEX = path.join(DIST, 'index.js');
const { parseRememberArgs, rememberFromPrompt } = require(path.join(DIST, 'memory', 'attest.js'));
const { memoryPolicyLine } = require(path.join(DIST, 'memory', 'memoryContext.js'));

const NEW = 'mem_new', KP = 'kp_0123456789abcdef';
const hit = (id, o = {}) => ({ mem_id: id, text: `old ${id}`, scope: 'project', project: 'supproj', score: 0.91, ...o });
// the new memory itself comes back first, then a shared hit, then six project hits (only 5 of the 7 others may be listed)
const RECALL = [hit(NEW), hit('mem_shared', { scope: 'shared', project: null, score: 0.8 }), ...[1, 2, 3, 4, 5, 6].map(n => hit(`mem_c${n}`))];
const SAVED = { mem_id: NEW, status: 'approved', published: true, scope: 'project', project: 'supproj' };
const HELD = { mem_id: NEW, status: 'pending', scope: 'project', project: 'supproj', gate_shadow: { proposal_id: KP, decision: 'R031 held' } };

// opts: remember (response), recall ([status, body] | 'destroy'), deleteStatus (id -> status), review ([status, body])
async function env(opts = {}) {
  const seen = [];
  const srv = http.createServer((req, res) => {
    let raw = ''; req.on('data', c => { raw += c; });
    req.on('end', () => {
      const url = req.url.split('?')[0];
      seen.push({ method: req.method, url, body: raw ? JSON.parse(raw) : null });
      const send = (code, body) => { res.writeHead(code, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(body)); };
      if (url === '/v1/santa/remember') return send(200, opts.remember || SAVED);
      if (url === '/v1/santa/recall') return opts.recall === 'destroy' ? req.socket.destroy() : send(...(opts.recall || [200, { results: RECALL }]));
      if (url === '/v1/knowledge/queue') return send(200, { items: [{ proposal_id: KP, op: 'new', target: 'memory', kind: 'fact', actor: 'boss_model', text: 't', why: 'w' }] });
      if (url === '/v1/knowledge/review') {
        return send(...(opts.review || [200, { status: raw.includes('"reject"') ? 'rejected' : 'approved', published: true, mem_id: NEW }]));
      }
      const m = req.method === 'DELETE' && url.match(/^\/v1\/admin\/memories\/(.+)$/);
      if (m) { const code = opts.deleteStatus?.(m[1]) || 200; return send(code, { mem_id: m[1], detail: 'boom' }); }
      send(404, {});
    });
  });
  await new Promise(r => srv.listen(0, '127.0.0.1', r));
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'sup-home-'));
  const cwd = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'sup-repo-')), 'supproj'); // project id = folder name
  fs.mkdirSync(cwd); execFileSync('git', ['init', '-q'], { cwd });
  const run = (...args) => new Promise(resolve => {
    const p = spawn(process.execPath, [INDEX, ...args], { cwd, env: cleanEnv({ HOME: home, SANTA_STUDIO_HOST: '127.0.0.1',
      SANTA_WORKER_MEMORY_PORT: String(srv.address().port), SANTA_WORKER_MEMORY_TOKEN: 'adm_t.k', SANTA_NO_DELEGATE: '1' }) });
    let out = '', err = '';
    p.stdout.on('data', d => { out += d; }); p.stderr.on('data', d => { err += d; });
    p.on('close', code => {
      if (process.env.SANTA_TEST_TRANSCRIPT) fs.appendFileSync(process.env.SANTA_TEST_TRANSCRIPT, JSON.stringify({ args, code, out, err }) + '\n');
      resolve({ code, out, err });
    });
  });
  const dir = path.join(home, '.santaclaude', 'pending-supersedes');
  return { run, seen, dir, state: path.join(dir, `${KP}.json`), close: () => new Promise(r => srv.close(() => {
    fs.rmSync(home, { recursive: true, force: true }); fs.rmSync(path.dirname(cwd), { recursive: true, force: true }); r();
  })),
           deletes: () => seen.filter(s => s.method === 'DELETE').map(s => s.url.split('/').pop()) };
}
async function withEnv(opts, fn) { const e = await env(opts); try { await fn(e); } finally { await e.close(); } }

test('conflict list prints unnumbered ids with scope and score, skips the new memory, caps at five, deletes nothing', () => withEnv({}, async e => {
  const r = await e.run('remember', 'new fact');
  assert.strictEqual(r.code, 0, r.err);
  assert.match(r.out, /^\s*mem_shared \(shared, score 0\.80\)/m);
  assert.match(r.out, /^\s*mem_c1 \(project, score 0\.91\)/m);
  assert.match(r.out, /mem_c4 \(/); // 5th listed: shared, c1, c2, c3, c4
  assert.doesNotMatch(r.out, /mem_c5|mem_c6|\d\. mem_|\bmem_new \(/); // capped at five, unnumbered, new memory skipped
  assert.strictEqual(e.seen.find(s => s.url === '/v1/santa/recall').body.project, 'supproj');
  assert.deepStrictEqual(e.deletes(), []);
}));

test('recall 503 detail is printed and the save still succeeds; a socket failure is nonfatal too', async () => {
  await withEnv({ recall: [503, { detail: 'embedder down' }] }, async e => {
    const r = await e.run('remember', '--supersedes', 'mem_c1', 'new fact');
    assert.strictEqual(r.code, 0, r.err);
    assert.match(r.out, /saved mem_new/);
    assert.match(r.out + r.err, /conflict check unavailable \(embedder down\)/);
  });
  await withEnv({ recall: 'destroy' }, async e => {
    const r = await e.run('remember', '--supersedes', 'mem_c1', 'new fact');
    assert.strictEqual(r.code, 0, r.err);
    assert.match(r.out, /saved mem_new/);
    assert.match(r.out, /conflict check unavailable/);
  });
});

test('approved and published save deletes each named memory once across multiple and repeated comma ids', () => withEnv({}, async e => {
  const r = await e.run('remember', '--supersedes', 'mem_c1,mem_c3', '--supersedes', 'mem_c3,mem_shared', 'new fact');
  assert.strictEqual(r.code, 0, r.err);
  assert.match(r.out, /🗑️ superseded mem_c1 -> mem_new/);
  assert.strictEqual(e.seen.find(s => s.url === '/v1/santa/remember').body.text, 'new fact');
  assert.deepStrictEqual(e.deletes(), ['mem_c1', 'mem_c3', 'mem_shared']); // unnamed mem_c2 stays
  assert.strictEqual(fs.existsSync(e.dir), false);
}));

test('approved but unpublished save keeps the old memories', () => withEnv({ remember: { ...SAVED, published: false } }, async e => {
  const r = await e.run('remember', '--supersedes', 'mem_c1', 'new fact');
  assert.strictEqual(r.code, 0, r.err);
  assert.deepStrictEqual(e.deletes(), []);
  assert.match(r.out, /not indexed yet; old ids kept.*POST \/v1\/admin\/reconcile.*confirm recall returns mem_new.*forget mem_c1/);
}));

test('the new memory id in --supersedes is never deleted', () => withEnv({}, async e => {
  const r = await e.run('remember', '--supersedes', `${NEW},mem_c1`, 'new fact');
  assert.strictEqual(r.code, 1);
  assert.deepStrictEqual(e.deletes(), []);
}));

test('a delete failure exits 1 and reports the memory as not superseded', () => withEnv({ deleteStatus: id => (id === 'mem_c2' ? 500 : 200) }, async e => {
  const r = await e.run('remember', '--supersedes', 'mem_c1,mem_c2', 'new fact');
  assert.strictEqual(r.code, 1);
  assert.match(r.err + r.out, /mem_c2 not superseded/);
}));

test('invalid memory ids exit 2 before any request', async () => {
  for (const bad of [['--supersedes', '../admin/hosts'], ['--supersedes', 'a b'], ['--supersedes', 'mem_c1,,mem_c2'], ['--supersedes']]) {
    await withEnv({}, async e => {
      const r = await e.run('remember', ...bad, 'new fact');
      assert.strictEqual(r.code, 2, bad.join(' '));
      assert.strictEqual(e.seen.length, 0, bad.join(' '));
    });
  }
});

test('rejected and merged saves exit 0, missing-id and error saves exit 1, and none delete or record state', async () => {
  const cases = [[{ mem_id: null, status: 'rejected', reason: 'R022a dup' }, 0], [{ mem_id: null, status: 'merged', merged_into: 'kp_aaaaaaaaaaaaaaaa' }, 0],
    [{ mem_id: null, status: 'approved', published: true }, 1], [{ detail: 'internal error' }, 1]];
  for (const [remember, code] of cases) {
    await withEnv({ remember }, async e => {
      const r = await e.run('remember', '--supersedes', 'mem_c1', 'new fact');
      assert.strictEqual(r.code, code, JSON.stringify(remember) + r.err);
      assert.deepStrictEqual(e.deletes(), []);
      assert.match(r.out, /old ids NOT forgotten/);
      assert.strictEqual(fs.existsSync(e.dir), false);
    });
  }
});

test('a pending save without a proposal id cannot be tracked: nothing deleted, no state record', () => withEnv({ remember: { ...HELD, gate_shadow: undefined } }, async e => {
  const r = await e.run('remember', '--supersedes', 'mem_c1', 'new fact');
  assert.match(r.out, /old ids kept: approve.*then node .*forget mem_c1/);
  assert.deepStrictEqual(e.deletes(), []);
  assert.strictEqual(fs.existsSync(e.dir), false);
}));

test('a held save records its targets, then review approve deletes them and clears the record', () => withEnv({ remember: HELD }, async e => {
  const saved = await e.run('remember', '--supersedes', 'mem_c1,mem_c2', 'new fact');
  assert.strictEqual(saved.code, 0, saved.err);
  assert.deepStrictEqual(e.deletes(), []);
  const rec = JSON.parse(fs.readFileSync(e.state, 'utf8'));
  assert.deepStrictEqual({ ...rec, created_at: typeof rec.created_at }, { proposal_id: KP, new_mem_id: NEW, supersedes: ['mem_c1', 'mem_c2'], created_at: 'string' });
  const ok = await e.run('review', 'approve', KP);
  assert.strictEqual(ok.code, 0, ok.err);
  assert.deepStrictEqual(e.deletes(), ['mem_c1', 'mem_c2']);
  assert.strictEqual(fs.existsSync(e.state), false);
}));

test('review reject keeps the old memories and removes the record', () => withEnv({ remember: HELD }, async e => {
  await e.run('remember', '--supersedes', 'mem_c1', 'new fact');
  assert.strictEqual(fs.existsSync(e.state), true);
  const r = await e.run('review', 'reject', KP);
  assert.strictEqual(r.code, 0, r.err);
  assert.deepStrictEqual(e.deletes(), []);
  assert.strictEqual(fs.existsSync(e.state), false);
}));

test('review approve that is unpublished, for another memory, or failed deletes nothing', async () => {
  const cases = [[200, { status: 'approved', published: false, mem_id: NEW }, 0], [200, { status: 'approved', published: true, mem_id: 'mem_other' }, 1],
    [500, { detail: 'review failed' }, 1]];
  for (const [code, body, exit] of cases) {
    await withEnv({ remember: HELD, review: [code, body] }, async e => {
      await e.run('remember', '--supersedes', 'mem_c1', 'new fact');
      const r = await e.run('review', 'approve', KP);
      assert.strictEqual(r.code, exit, JSON.stringify(body) + r.err);
      assert.deepStrictEqual(e.deletes(), [], JSON.stringify(body));
      assert.strictEqual(fs.existsSync(e.state), true); // unpublished and failed reviews both retain the record
    });
  }
});

test('review approve whose delete fails exits 1, says not superseded and retains the record', () => withEnv({ remember: HELD, deleteStatus: () => 500 }, async e => {
  await e.run('remember', '--supersedes', 'mem_c1', 'new fact');
  const r = await e.run('review', 'approve', KP);
  assert.strictEqual(r.code, 1);
  assert.match(r.err + r.out, /mem_c1 not superseded/);
  assert.strictEqual(fs.existsSync(e.state), true);
}));

test('parser and typed-prompt attestation drop --supersedes so the saved text hash stays clean', () => {
  const a = parseRememberArgs(['--supersedes', 'mem_a,mem_b', '--kind', 'decision', 'use', 'UTC', '--supersedes', 'mem_b,mem_c']);
  assert.strictEqual(a.text, 'use UTC');
  assert.strictEqual(a.kind, 'decision');
  assert.deepStrictEqual(a.supersedes, ['mem_a', 'mem_b', 'mem_c']);
  assert.deepStrictEqual(parseRememberArgs(['plain']).supersedes, []);
  assert.strictEqual(rememberFromPrompt('/santaclaude:remember --supersedes mem_a "use UTC"').text, 'use UTC');
});

test('empty recall is explicit; malformed recall and HTTP errors cannot masquerade as success', async () => {
  for (const [recall, expected] of [[[200, { results: [] }], /✓ no similar existing memories/],
    [[200, {}], /conflict check unavailable \(missing results array\)/],
    [[503, { results: [] }], /conflict check unavailable \(HTTP 503\)/]]) {
    await withEnv({ recall }, async e => {
      const r = await e.run('remember', 'new fact');
      assert.strictEqual(r.code, 0); assert.match(r.out, expected);
    });
  }
});

test('missing pending records are quiet and never delete memories on approve or reject', async () => {
  for (const verb of ['approve', 'reject']) await withEnv({}, async e => {
    const r = await e.run('review', verb, KP);
    assert.strictEqual(r.code, 0, r.err);
    assert.match(r.out, /✅/);
    assert.doesNotMatch(r.out + r.err, /pending supersede record/);
    assert.deepStrictEqual(e.deletes(), []);
  });
});

test('corrupt or invalid pending records still warn and never delete memories', async () => {
  for (const content of ['{broken', '{}']) await withEnv({}, async e => {
    fs.mkdirSync(e.dir, { recursive: true }); fs.writeFileSync(e.state, content);
    const r = await e.run('review', 'approve', KP);
    assert.strictEqual(r.code, 0); assert.match(r.out, /record unavailable.*old ids kept/);
    assert.deepStrictEqual(e.deletes(), []);
  });
});

for (const body of [{ status: 'updated', mem_id: NEW, revision: 2, published: true }, { status: 'deleted', deleted: true }]) {
  test(`review approve accepts ${body.status} without superseding old memories`, async () => {
    for (const pending of [false, true]) await withEnv({ remember: HELD, review: [200, body] }, async e => {
      if (pending) await e.run('remember', '--supersedes', 'mem_c1', 'new fact');
      const r = await e.run('review', 'approve', KP);
      assert.strictEqual(r.code, 0, r.err);
      assert.match(r.out, /✅/);
      assert.deepStrictEqual(e.deletes(), []);
      assert.strictEqual(fs.existsSync(e.state), pending);
    });
  });
}

test('the chat policy line mentions knowledge-supersede', () => {
  assert.match(memoryPolicyLine({ origin: 'chat', project: 'supproj' }), /knowledge-supersede/);
});
