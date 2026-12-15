// The remember/review CLI against a stub gate (mods/claude-mod/dist, real code; only the HTTP service is a stub).
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');
const { spawn } = require('child_process');
const { folderDigest } = require('../mods/claude-mod/dist/skills/skillFolder.js');

const INDEX = path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'index.js');

function stub(routes) {
  return new Promise((resolve, reject) => {
    const seen = [];
    const srv = http.createServer((req, res) => {
      let body = '';
      req.on('data', c => { body += c; });
      req.on('end', () => {
        seen.push({ method: req.method, url: req.url, body: body ? JSON.parse(body) : null });
        const [status, out] = routes(req.method, req.url.split('?')[0], body ? JSON.parse(body) : null);
        res.writeHead(status, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify(out));
      });
    });
    srv.once('error', reject);
    srv.listen(19652, '127.0.0.1', () => resolve({ srv, seen }));
  });
}

function cliWithHome(home, ...args) {
  return new Promise(resolve => {
    let out = '', err = '';
    const child = spawn(process.execPath, [INDEX, ...args], {
      env: { PATH: process.env.PATH, HOME: home, SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '19652', SANTA_WORKER_MEMORY_TOKEN: 'adm_t.k',
             SANTA_NO_DELEGATE: '1' } });
    child.stdout.on('data', d => { out += d; });
    child.stderr.on('data', d => { err += d; });
    child.on('close', code => resolve({ code, out, err }));
  });
}
const cli = (...args) => cliWithHome(fs.mkdtempSync(path.join(os.tmpdir(), 'rv-')), ...args);

test('remember prints the gate decision; review lists and decides', async (t) => {
  let s;
  try {
    s = await stub((method, url, body) => {
      if (url === '/v1/santa/remember') {
        if (body.text.startsWith('dup')) return [200, { mem_id: null, status: 'rejected', reason: 'R022a-exact-duplicate at S1: auto_reject' }];
        if (body.text.startsWith('held')) return [200, { mem_id: 'mem_0123456789abcdef', status: 'pending', scope: 'project', project: 'p',
                                                         gate_shadow: { proposal_id: 'kp_0123456789abcdef', decision: 'R031 held' } }];
        return [200, { mem_id: null, status: 'merged', merged_into: 'kp_aaaaaaaaaaaaaaaa' }];
      }
      if (url === '/v1/knowledge/queue') return [200, { items: [{ proposal_id: 'kp_0123456789abcdef', op: 'new', target: 'memory',
        kind: 'fact', actor: 'swarm', scope: 'project', project: 'demo-app', text: 'tests need REDIS_URL', why: 'R020', tags: ['task_bound'],
        corroborations: 2 }], count: 1 }];
      if (url === '/v1/knowledge/review') return [200, { proposal_id: body.proposal_id, verdict: body.verdict, status: 'approved', mem_id: 'mem_1' }];
      return [404, {}];
    });
  } catch { t.skip('port 19652 busy'); return; }
  try {
    const dup = await cli('remember', 'dup text');
    assert.strictEqual(dup.code, 0);
    assert.match(dup.out, /not saved \(Knowledge Gate\): R022a/);
    const held = await cli('remember', 'held text');
    assert.match(held.out, /saved mem_0123456789abcdef .*held for review .*review approve kp_0123456789abcdef/);
    const merged = await cli('remember', 'other');
    assert.match(merged.out, /merged into kp_aaaaaaaaaaaaaaaa/);
    const list = await cli('review');
    assert.match(list.out, /kp_0123456789abcdef {2}new memory\/fact · swarm/);
    assert.match(list.out, /\+2 corroborations/);
    const ok = await cli('review', 'approve', 'kp_0123456789abcdef', 'looks', 'right');
    assert.match(ok.out, /approved kp_0123456789abcdef: approved \(mem_1\)/);
    assert.deepStrictEqual(s.seen.at(-1).body, { proposal_id: 'kp_0123456789abcdef', verdict: 'approve', note: 'looks right' });
    const bad = await cli('review', 'approve', 'not-an-id');
    assert.strictEqual(bad.code, 2);
  } finally {
    s.srv.close();
  }
});

const skillId = 'kp_1111111111111111';
function heldSkill(home) {
  const root = path.join(home, '.santaclaude', 'skill-proposals', 'pipe_1', 'task_2');
  const md = '---\nname: review-skill\n---\nRun scripts/run.sh\n';
  const content = Buffer.from('#!/bin/sh\nrun\n');
  const digest = folderDigest(md, [{ rel_path: 'scripts/run.sh', content }]);
  const folder = path.join(root, `review-skill-${digest.slice(0, 12)}`);
  fs.mkdirSync(path.join(folder, 'scripts'), { recursive: true });
  fs.writeFileSync(path.join(folder, 'SKILL.md'), md);
  fs.writeFileSync(path.join(folder, 'scripts', 'run.sh'), content);
  const item = { proposal_id: skillId, op: 'new', target: 'skill', kind: 'skill', actor: 'swarm', skill_id: 'review-skill',
    change: 'new', folder_digest: digest, source_path: folder, companions: [{ rel_path: 'scripts/run.sh' }], reason: 'boss review' };
  return { folder, item, md, content };
}

function skillServers(item, options = {}) {
  const calls = [];
  const gate = http.createServer((req, res) => {
    let raw = ''; req.on('data', c => { raw += c; }); req.on('end', () => {
      const body = raw ? JSON.parse(raw) : null;
      calls.push({ service: 'gate', url: req.url, body });
      let status = 404, answer = {};
      if (req.url.startsWith('/v1/knowledge/queue')) { status = 200; answer = { items: [item] }; }
      else if (req.url === '/v1/knowledge/review') {
        status = options.reviewFails ? 500 : 200;
        answer = status === 200 ? { status: body.verdict === 'approve' ? 'approved' : 'rejected', target: 'skill', proposal_id: skillId,
          skill_id: item.skill_id, change: item.change, folder_digest: item.folder_digest, source_path: item.source_path,
          skill_md: 'md', companions: item.companions } : { detail: 'review failed' };
      }
      res.writeHead(status, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(answer));
    });
  });
  const resolver = http.createServer((req, res) => {
    let raw = ''; req.on('data', c => { raw += c; }); req.on('end', () => {
      const body = JSON.parse(raw);
      if (body.action === 'learn_skill') calls.push({ service: 'resolver', url: req.url, body });
      const answer = options.uploadFails ? { status: 'error', error: 'upload failed' }
        : { status: 'ok', companion_count: options.shortCount ? 0 : (body.payload.companion_files?.length || 0) };
      res.writeHead(200, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(answer));
    });
  });
  return new Promise((resolve, reject) => {
    gate.once('error', reject);
    gate.listen(19652, '127.0.0.1', () => {
      resolver.once('error', e => { gate.close(); reject(e); });
      resolver.listen(19753, '127.0.0.1', () => resolve({ calls, close: async () => {
        await Promise.all([new Promise(r => gate.close(r)), new Promise(r => resolver.close(r))]);
      } }));
    });
  });
}

test('skill review lists held details, uploads the whole folder, then records approval and cleans up', async t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'rv-skill-'));
  const { folder, item, md, content } = heldSkill(home);
  let servers;
  try { servers = await skillServers(item); } catch { t.skip('review ports busy'); return; }
  try {
    const list = await cliWithHome(home, 'review');
    assert.match(list.out, /review-skill \(new\)/);
    assert.match(list.out, /1 companion\(s\) · held: /);
    assert.match(list.out, /why: boss review/);
    const result = await cliWithHome(home, 'review', 'approve', skillId);
    assert.strictEqual(result.code, 0, result.err);
    assert.match(result.out, /approved kp_1111111111111111: approved \(review-skill\)/);
    assert.deepStrictEqual(servers.calls.map(c => [c.service, c.url.split('?')[0]]), [
      ['gate', '/v1/knowledge/queue'], ['gate', '/v1/knowledge/queue'],
      ['resolver', '/rpc'], ['gate', '/v1/knowledge/review'],
    ]);
    const upload = servers.calls[2].body;
    assert.strictEqual(upload.action, 'learn_skill');
    assert.deepStrictEqual(upload.payload, { skill_id: 'review-skill', skill_name: 'review-skill', skill_md: md,
      companion_files: [{ rel_path: 'scripts/run.sh', content_base64: content.toString('base64') }] });
    assert.deepStrictEqual(servers.calls[3].body, { proposal_id: skillId, verdict: 'approve' });
    assert.strictEqual(fs.existsSync(folder), false);
  } finally { await servers.close(); }
});

test('skill review refuses a mismatched digest without recording or uploading', async t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'rv-skill-'));
  const { folder, item } = heldSkill(home);
  fs.appendFileSync(path.join(folder, 'scripts', 'run.sh'), 'changed');
  let servers;
  try { servers = await skillServers(item); } catch { t.skip('review ports busy'); return; }
  try {
    const result = await cliWithHome(home, 'review', 'approve', skillId);
    assert.strictEqual(result.code, 1);
    assert.match(result.err, /folder digest mismatch; nothing recorded/);
    assert.deepStrictEqual(servers.calls.map(c => c.service), ['gate']);
    assert.strictEqual(fs.existsSync(folder), true);
  } finally { await servers.close(); }
});

test('skill review refuses a missing folder without recording', async t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'rv-skill-'));
  const { folder, item } = heldSkill(home);
  fs.rmSync(folder, { recursive: true });
  let servers;
  try { servers = await skillServers(item); } catch { t.skip('review ports busy'); return; }
  try {
    const result = await cliWithHome(home, 'review', 'approve', skillId);
    assert.strictEqual(result.code, 1);
    assert.match(result.err, /invalid held folder/);
    assert.deepStrictEqual(servers.calls.map(c => c.service), ['gate']);
  } finally { await servers.close(); }
});

test('skill rejection records its verdict even when the held folder is missing', async t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'rv-skill-'));
  const { folder, item } = heldSkill(home);
  fs.rmSync(folder, { recursive: true });
  let servers;
  try { servers = await skillServers(item); } catch { t.skip('review ports busy'); return; }
  try {
    const result = await cliWithHome(home, 'review', 'reject', skillId);
    assert.strictEqual(result.code, 0, result.err);
    assert.deepStrictEqual(servers.calls.map(c => c.service), ['gate', 'gate']);
  } finally { await servers.close(); }
});

test('skill upload failure never records approval and retains the held folder', async t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'rv-skill-'));
  const { folder, item } = heldSkill(home);
  let servers;
  try { servers = await skillServers(item, { uploadFails: true }); } catch { t.skip('review ports busy'); return; }
  try {
    const result = await cliWithHome(home, 'review', 'approve', skillId);
    assert.strictEqual(result.code, 1);
    assert.match(result.err, /upload failed; nothing recorded/);
    assert.deepStrictEqual(servers.calls.map(c => c.service), ['gate', 'resolver']);
    assert.strictEqual(fs.existsSync(folder), true);
  } finally { await servers.close(); }
});

test('skill approval requires a complete companion count before recording', async t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'rv-skill-'));
  const { folder, item } = heldSkill(home);
  let servers;
  try { servers = await skillServers(item, { shortCount: true }); } catch { t.skip('review ports busy'); return; }
  try {
    const result = await cliWithHome(home, 'review', 'approve', skillId);
    assert.strictEqual(result.code, 1);
    assert.match(result.err, /resolver kept 0\/1 helper files; nothing recorded/);
    assert.deepStrictEqual(servers.calls.map(c => c.service), ['gate', 'resolver']);
    assert.strictEqual(fs.existsSync(folder), true);
  } finally { await servers.close(); }
});

test('skill review POST failure reports uploaded-but-not-recorded and retains the held copy', async t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'rv-skill-'));
  const { folder, item } = heldSkill(home);
  let servers;
  try { servers = await skillServers(item, { reviewFails: true }); } catch { t.skip('review ports busy'); return; }
  try {
    const result = await cliWithHome(home, 'review', 'approve', skillId);
    assert.strictEqual(result.code, 1);
    assert.match(result.err, /uploaded but not recorded; rerunning approve is safe/);
    assert.deepStrictEqual(servers.calls.map(c => c.service), ['gate', 'resolver', 'gate']);
    assert.strictEqual(fs.existsSync(folder), true);
  } finally { await servers.close(); }
});

test('skill rejection records first and deletes its held copy without uploading', async t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'rv-skill-'));
  const { folder, item } = heldSkill(home);
  let servers;
  try { servers = await skillServers(item); } catch { t.skip('review ports busy'); return; }
  try {
    const result = await cliWithHome(home, 'review', 'reject', skillId, 'not', 'needed');
    assert.strictEqual(result.code, 0, result.err);
    assert.deepStrictEqual(servers.calls.map(c => c.service), ['gate', 'gate']);
    assert.deepStrictEqual(servers.calls[1].body, { proposal_id: skillId, verdict: 'reject', note: 'not needed' });
    assert.strictEqual(fs.existsSync(folder), false);
  } finally { await servers.close(); }
});
