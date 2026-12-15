// 9router need regressions through the real compiled DAG runner and a local fake gateway.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const { execFileSync } = require('node:child_process');
const { stripInheritedEnv } = require('./helpers/env');

const tmp = prefix => fs.mkdtempSync(path.join(os.tmpdir(), prefix));
const home = tmp('nr-home-');
const root = tmp('nr-root-');
const bin = tmp('nr-bin-');
const probe = path.join(tmp('nr-probe-'), 'probe.jsonl');
const promptProbe = path.join(tmp('nr-prompt-'), 'prompt.txt');
const secret = 'ninerouter-test-key-not-for-logs';
fs.mkdirSync(path.join(root, 'config'));
fs.writeFileSync(path.join(root, 'config', 'santaclaude.json'), JSON.stringify({
  mode_routes: { fast: { rotation: [{ provider: 'a', model: 'stub', weight: 1 }] } },
  shared_pool: { rotation: [{ provider: 'a', model: 'stub', weight: 1 }] }, engine_policy: { step_timeout_seconds: 60 },
}));
fs.writeFileSync(path.join(bin, 'claude'), `#!/usr/bin/env node
const fs = require('fs');
const path = require('path');
const http = require('http');
const out = process.env.NR_PROBE;
const prompt = fs.readFileSync(0, 'utf8');
if (process.env.NR_PROMPT_PROBE) fs.appendFileSync(process.env.NR_PROMPT_PROBE, JSON.stringify({ id: process.env.SANTA_TASK_ID, prompt }) + '\\n');
const env = { id: process.env.SANTA_TASK_ID, url: process.env.NINEROUTER_URL, keyLength: (process.env.NINEROUTER_KEY || '').length };
if (out) fs.appendFileSync(out, JSON.stringify(env) + '\\n');
if (process.env.NINEROUTER_URL) {
  fs.writeFileSync(path.join(process.cwd(), 'worker.txt'), 'worker ran');
  const u = new URL(process.env.NINEROUTER_URL + '/probe');
  const req = http.request(u, { headers: { Authorization: 'Bearer ' + process.env.NINEROUTER_KEY } }, res => {
    res.resume(); res.on('end', () => console.log(JSON.stringify({ type: 'result', subtype: 'success', is_error: false, result: '**JOB DONE**' })));
  });
  req.on('error', err => { console.error(err.message); process.exit(1); }); req.end();
} else console.log(JSON.stringify({ type: 'result', subtype: 'success', is_error: false, result: '**JOB DONE**' }));
`, { mode: 0o755 });
stripInheritedEnv();
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = root;
process.env.PATH = `${bin}:${process.env.PATH}`;
process.env.NR_PROBE = probe;
process.env.NR_PROMPT_PROBE = promptProbe;
process.env.NINEROUTER_URL = 'http://inherited.invalid';
process.env.NINEROUTER_KEY = 'inherited-9router-key';
process.env.SANTA_NINEROUTER_SECURITY = path.join(bin, 'missing-security');
const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { SupervisorBridge } = require(path.join(DIST, 'supervisor', 'supervisorBridge.js'));
const { DAGPipelineRunner } = require(path.join(DIST, 'supervisor', 'dagRunner.js'));

const git = (cwd, ...args) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...args], { cwd, encoding: 'utf8' }).trim();
const repo = () => { const dir = tmp('nr-repo-'); git(dir, 'init', '-q'); fs.writeFileSync(path.join(dir, '.gitignore'), '.worktrees/\n'); git(dir, 'add', '.gitignore'); git(dir, 'commit', '-q', '-m', 'initial'); return dir; };
const worker = (id, extra = {}) => ({ id, title: id, type: 'llm_worker', prompt: 'generate art', scope: [], dependsOn: [], status: 'pending', liveLog: [], ...extra });
const pipeline = tasks => ({ pipelineId: `pipe_nr_${Math.random().toString(36).slice(2)}`, name: '9router', status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks });
const skill = id => ({ skill_md: `---\nname: ${id}\ndescription: ${id} fixture\n---\nUse this.\n` });
const skills = () => ({
  resolveSkills: async () => ({ shortlist: [] }),
  exportSkill: async id => ['9router', '9router-image', '9router-tts'].includes(id) ? skill(id) : null,
  proposeTaskSkill: async () => { throw Error('not expected'); },
});
const run = async (tasks, resolver) => {
  const bridge = new SupervisorBridge(); bridge.sendMacNotification = () => {};
  const p = pipeline(tasks);
  const ok = await new DAGPipelineRunner(
    bridge, 1, { mintRunToken: async () => null }, undefined, skills(), undefined, resolver
  ).executePipeline(p, repo());
  return { ok, p };
};
const writeSettings = url => {
  fs.mkdirSync(path.join(home, '.claude'), { recursive: true });
  fs.writeFileSync(path.join(home, '.claude', 'settings.json'), JSON.stringify({ env: { ANTHROPIC_BASE_URL: url, ANTHROPIC_AUTH_TOKEN: secret } }));
};
const treeContains = (dir, value) => {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const item = path.join(dir, entry.name);
    if (entry.isDirectory()) { if (treeContains(item, value)) return true; }
    else if (entry.isFile() && fs.readFileSync(item).includes(value)) return true;
  }
  return false;
};

test('9router need supplies credentials only to its worker, calls the fake gateway, stages skills, and persists no key', async () => {
  const seen = [];
  const server = http.createServer((req, res) => { seen.push(req.headers.authorization); res.end('ok'); });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  try {
    const url = `http://127.0.0.1:${server.address().port}`;
    writeSettings(url); fs.rmSync(probe, { force: true }); fs.rmSync(promptProbe, { force: true });
    const needed = worker('needed', { needs: ['9router'] });
    const ordinary = worker('ordinary');
    const { ok, p } = await run([needed, ordinary]);
    assert.strictEqual(ok, true, p.tasks.map(task => `${task.id}: ${task.liveLog.join(' | ')}`).join('\n'));
    const lines = fs.readFileSync(probe, 'utf8').trim().split('\n').map(JSON.parse);
    // Independent tasks need not acquire their worker permit in spec order.
    assert.deepStrictEqual(lines.sort((a, b) => a.id.localeCompare(b.id)), [
      { id: 'needed', url, keyLength: secret.length }, { id: 'ordinary', keyLength: 0 },
    ]);
    assert.deepStrictEqual(seen, [`Bearer ${secret}`]);
    const prompts = fs.readFileSync(promptProbe, 'utf8').trim().split('\n').map(JSON.parse);
    const neededPrompt = prompts.find(p => p.id === 'needed').prompt;
    assert.match(neededPrompt, /NINEROUTER_URL\/NINEROUTER_KEY are in env for 9router image\/TTS; pass via Authorization header only — never print\/echo\/write the key\./);
    assert.doesNotMatch(neededPrompt, new RegExp(secret));
    for (const id of ['9router', '9router-image', '9router-tts']) assert.ok(fs.existsSync(path.join(needed.worktreeDir, '.santa', 'skills', id, 'SKILL.md')));
    const state = path.join(home, '.santaclaude');
    assert.ok(!treeContains(state, secret), 'runner state must not contain the key');
    assert.ok(!treeContains(p.tasks[0].worktreeDir, secret), 'worktree must not contain the key');
  } finally { await new Promise(resolve => server.close(resolve)); }
});

test('9router need fails before spawning when no key resolves and never writes a secret', async () => {
  fs.writeFileSync(path.join(home, '.claude', 'settings.json'), JSON.stringify({ env: { ANTHROPIC_BASE_URL: 'http://127.0.0.1:1' } }));
  fs.rmSync(probe, { force: true });
  const t = worker('missing', { needs: ['9router'] });
  const { ok } = await run([t], async () => ({ error: 'key unavailable (settings/env/keychain)' }));
  assert.strictEqual(ok, false);
  assert.match(t.liveLog.join('\n'), /9router key unavailable: key unavailable \(settings\/env\/keychain\)/);
  assert.ok(!fs.existsSync(probe), 'worker must not spawn without credentials');
});

test('a failed 9router resolution is retried per task and success is cached after task two', async () => {
  fs.rmSync(probe, { force: true });
  const server = http.createServer((req, res) => res.end('ok'));
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const first = worker('first', { needs: ['9router'] });
  // The independent delay means task one exhausts its per-task retry before task two becomes ready.
  const delay = { id: 'delay', title: 'delay', type: 'script_only', command: 'sleep 3', scope: [], dependsOn: [], status: 'pending', liveLog: [] };
  const second = worker('second', { needs: ['9router'], dependsOn: ['delay'] });
  const third = worker('third', { needs: ['9router'], dependsOn: ['second'] });
  let calls = 0;
  const resolver = async () => {
    calls++;
    if (calls <= 2) return { error: 'fixture unavailable (settings/env/keychain)' };
    return { env: { NINEROUTER_URL: `http://127.0.0.1:${server.address().port}`, NINEROUTER_KEY: secret } };
  };
  let result;
  try { result = await run([first, delay, second, third], resolver); }
  finally { await new Promise(resolve => server.close(resolve)); }
  const { ok, p } = result;
  assert.strictEqual(ok, false, p.tasks.map(t => t.liveLog.join(' | ')).join('\n'));
  assert.strictEqual(first.status, 'failed');
  assert.strictEqual(second.status, 'completed', second.liveLog.join(' | '));
  assert.strictEqual(third.status, 'completed', third.liveLog.join(' | '));
  assert.strictEqual(calls, 3, 'task one retries once, task two resolves anew, then task three reuses success');
  assert.match(first.liveLog.join('\n'), /retrying in 2s/);
  assert.strictEqual(fs.readFileSync(probe, 'utf8').trim().split('\n').map(JSON.parse).filter(v => v.url).length, 2);
});

test('only an explicitly opted-in script receives the resolved task key', async () => {
  const value = 'dummy-approved-gateway';
  const { ok, p } = await run([
    worker('unapproved', { type: 'script_only', command: 'test -z "$NINEROUTER_KEY$SANTA_MAKI_GATEWAY_KEY"' }),
    worker('approved', { needs: ['9router'], command: `test "$NINEROUTER_KEY" = "${value}" && printf %s "$NINEROUTER_KEY"` }),
  ], async () => ({ env: { NINEROUTER_KEY: value, NINEROUTER_URL: 'http://127.0.0.1' } }));
  assert.ok(ok);
  assert.doesNotMatch(JSON.stringify(p.tasks.map(t => t.liveLog)), /dummy-approved-gateway/);
  assert.ok(!treeContains(path.join(home, '.santaclaude', 'runs', p.pipelineId), value));
});
