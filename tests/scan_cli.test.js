const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');
const { spawn, execFileSync } = require('child_process');
const { cleanEnv } = require('./helpers/env');
const dist = process.env.SANTA_TEST_DIST || path.join(__dirname, '..', 'mods/claude-mod', 'dist');

async function fixture(opts, fn) {
  const seen = [];
  const server = http.createServer((req, res) => {
    let raw = '';
    req.on('data', c => { raw += c; });
    req.on('end', () => {
      const body = raw ? JSON.parse(raw) : {};
      seen.push({ method: req.method, url: req.url, body });
      const send = (status, data) => { res.writeHead(status, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(data)); };
      if (req.url === '/v1/santa/recall') return send(opts.error ? 503 : 200, opts.error ? { detail: 'backend unavailable' } : { results: opts.memories || [] });
      if (body.action === 'inventory_get') return send(200, opts.listError ? {} : { skills: [{ id: 'example' }] });
      if (body.action === 'export') return send(200, opts.exportError ? {} : { skill_md: opts.skill || '# Example', companion_files: opts.companions || [] });
      send(404, {});
    });
  });
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'scan-cli-'));
  const cwd = path.join(home, 'scanproj');
  fs.mkdirSync(cwd); execFileSync('git', ['init', '-q'], { cwd });
  const run = (...args) => new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [path.join(dist, 'index.js'), 'scan', ...args], { cwd,
      env: cleanEnv({ HOME: home, SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: String(server.address().port),
        SANTA_SKILL_RESOLVER_PORT: String(server.address().port), SANTA_NO_DELEGATE: '1' }) });
    let out = '', err = '';
    child.stdout.on('data', c => { out += c; }); child.stderr.on('data', c => { err += c; });
    child.on('error', reject); child.on('close', code => resolve({ code, out, err }));
  });
  try { await fn(run, seen); } finally { await new Promise(r => server.close(r)); }
  // Recall and resolver reads use POST RPCs; reject any mutation, not these read-only POSTs.
  assert.ok(seen.every(r => r.method === 'POST' && (r.url === '/v1/santa/recall' ||
    (r.url === '/rpc' && ['inventory_get', 'export'].includes(r.body.action)))), JSON.stringify(seen));
}
const args = ['--pattern', 'old', '--query', 'old fact'];
test('scan validates usage without requests', () => fixture({}, async (run, seen) => {
  for (const argv of [[], ['--pattern', '[', '--query', 'x'], [...args, '--limit', '0'], [...args, '--unknown', 'x']]) {
    const r = await run(...argv); assert.equal(r.code, 2); assert.match(r.err, /usage: scan/);
  }
  assert.equal(seen.length, 0);
}));
test('scan recalls each query with project, deduplicates hits, and never writes', () => fixture({ memories: [{ mem_id: 'mem_old', text: 'old fact' }] }, async (run, seen) => {
  const r = await run(...args, '--query', 'another wording', '--limit', '7');
  assert.equal(r.code, 1, r.err); assert.match(r.out, /MEMORY mem_old/); assert.match(r.out, /# 1 hit/);
  const recalls = seen.filter(r => r.url === '/v1/santa/recall');
  assert.equal(recalls.length, 2);
  for (const request of recalls) { assert.equal(request.body.project, 'scanproj'); assert.equal(request.body.limit, 7); }
}));
test('scan matches skill markdown and companion files', () => fixture({ skill: '# old fact', companions: [{ rel_path: 'helper.js', content_base64: Buffer.from('old helper').toString('base64') }] }, async run => {
  const r = await run(...args); assert.equal(r.code, 1, r.err);
  assert.match(r.out, /SKILL example\/SKILL.md:1/); assert.match(r.out, /SKILL example\/helper.js:1/);
}));
test('scan no matches exits zero', () => fixture({}, async run => {
  const r = await run(...args); assert.equal(r.code, 0, r.err); assert.match(r.out, /# no hits/);
}));
for (const error of ['error', 'listError', 'exportError']) test(`scan ${error} exits two`, () => fixture({ [error]: true }, async run => {
  const r = await run(...args); assert.equal(r.code, 2); assert.match(r.err, /scan error:/); assert.doesNotMatch(r.out, /# no hits/);
}));
