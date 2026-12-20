// Task skills use the real dist runner and task-folder code; only the resolver RPC boundary and worker CLI are faked.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { stripInheritedEnv } = require('./helpers/env');
const crypto = require('node:crypto');
const http = require('node:http');

const tmp = prefix => fs.mkdtempSync(path.join(os.tmpdir(), prefix));
const home = tmp('ts-home-');
const root = tmp('ts-root-');
const bin = tmp('ts-bin-');
fs.mkdirSync(path.join(root, 'config'));
fs.writeFileSync(path.join(root, 'config', 'santawork.json'), JSON.stringify({
  mode_routes: { fast: { rotation: [{ provider: 'a', model: 'stub', weight: 1 }, { provider: 'a', model: 'fallback', weight: 1 }] } },
  shared_pool: { rotation: [{ provider: 'a', model: 'stub', weight: 1 }, { provider: 'a', model: 'fallback', weight: 1 }] },
  engine_policy: { step_timeout_seconds: 60 },
}));
fs.writeFileSync(path.join(bin, 'maki'), `#!/usr/bin/env node
const fs = require('fs');
const path = require('path');
const prompt = fs.readFileSync(0, 'utf8');
const folder = path.join(process.cwd(), '.santa', 'skills');
if (process.env.TS_PROMPT_FILE) fs.appendFileSync(process.env.TS_PROMPT_FILE, JSON.stringify(prompt) + '\\n');
if (process.env.TS_ACTION === 'edit' || process.env.TS_ACTION === 'fail-edit' || process.env.TS_ACTION === 'relay') {
  fs.appendFileSync(path.join(folder, 'manual', 'SKILL.md'), 'Updated: ' + path.join(folder, 'manual', 'scripts', 'go.sh') + '\\n');
  fs.writeFileSync(path.join(folder, 'manual', 'scripts', 'go.sh'), '#!/bin/sh\\n# ' + path.join(folder, 'other', 'SKILL.md') + '\\n');
  const fresh = path.join(folder, 'fresh');
  fs.mkdirSync(path.join(fresh, 'scripts'), { recursive: true });
  fs.writeFileSync(path.join(fresh, 'SKILL.md'), '---\\nname: fresh\\ndescription: Newly written\\n---\\nSee ' + path.join(folder, 'manual', 'SKILL.md') + '\\n');
  fs.writeFileSync(path.join(fresh, 'scripts', 'start.sh'), '#!/bin/sh\\n# ' + path.join(fresh, 'SKILL.md') + '\\n');
}
if (process.env.TS_ACTION === 'gated' || process.env.TS_ACTION === 'rename') {
  const fresh = path.join(folder, 'held'); fs.mkdirSync(fresh, { recursive: true });
  fs.writeFileSync(path.join(fresh, 'SKILL.md'), '---\\nname: ' + (process.env.TS_ACTION === 'rename' ? 'renamed' : 'held') + '\\n---\\nno\\n');
}
if (process.env.TS_KEEP) fs.writeFileSync(path.join(process.cwd(), 'worker.txt'), 'keep worktree');
if (process.env.TS_ACTION === 'fail' || process.env.TS_ACTION === 'fail-edit') process.exit(1);
if (process.env.TS_ACTION === 'relay' && (process.argv[process.argv.indexOf('--model') + 1] || '').replace(/^(?:a|9router)\\//, '') === 'stub') process.exit(1);
console.log(JSON.stringify({ type: 'result', subtype: 'success', is_error: false, result: 'done\\n**JOB DONE**' }));
`, { mode: 0o755 });
stripInheritedEnv();
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = root;
process.env.PATH = `${bin}:${process.env.PATH}`;

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { SupervisorBridge } = require(path.join(DIST, 'supervisor', 'supervisorBridge.js'));
const { DAGPipelineRunner } = require(path.join(DIST, 'supervisor', 'dagRunner.js'));
const { SantaClaudeMod, memoryPolicyLine } = require(path.join(DIST, 'index.js'));
const { folderDigest, readSkillFolder } = require(path.join(DIST, 'skills', 'skillFolder.js'));
const { SantaServicesBridge } = require(path.join(DIST, 'services', 'bridgeClient.js'));
const { taskSkillPrompt } = require(path.join(DIST, 'skills', 'taskSkills.js'));
const git = (cwd, ...args) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...args], { cwd, encoding: 'utf8' }).trim();
const repo = () => { const dir = tmp('ts-repo-'); git(dir, 'init', '-q'); fs.writeFileSync(path.join(dir, '.gitignore'), '.worktrees/\n');
  git(dir, 'add', '.gitignore'); git(dir, 'commit', '-q', '-m', 'initial'); return dir; };
const task = (extra = {}) => ({ id: 'one', title: 'one', type: 'llm_worker', prompt: 'render a thing', skills: ['manual'],
  scope: [], dependsOn: [], status: 'pending', liveLog: [], modelBadge: { provider: 'a', model: 'stub', effort: 'low', backend: '9router' }, ...extra });
const pipeline = t => ({ pipelineId: `pipe_ts_${Math.random().toString(36).slice(2)}`, name: 'skills', status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks: [t] });
const b64 = s => Buffer.from(s).toString('base64');
const store = {
  manual: { source_dir: 'original-manual', skill_md: '---\nname: manual\ndescription: Hand-picked skill\n---\nRun ~/.claude/skills/original-manual/scripts/go.sh and see ~/.claude/skills/other/SKILL.md\n',
    companion_files: [{ rel_path: 'scripts/go.sh', content_base64: b64('#!/bin/sh\n# ~/.claude/skills/manual/SKILL.md\n') }] },
  other: { skill_md: '---\nname: other\ndescription: Linked skill\n---\nSee ~/.claude/skills/manual/SKILL.md; missing ~/.claude/skills/gone/SKILL.md\n',
    companion_files: [{ rel_path: 'notes.txt', content_base64: b64('own ~/.claude/skills/other/SKILL.md\n') }] },
  matched: { skill_md: '---\nname: matched\ndescription: Resolver match\n---\nUse this.\n' },
};
function resolver(options = {}) {
  const calls = { resolve: [], export: [], propose: [], learn: [] };
  return {
    calls,
    resolveSkills: async (query, limit) => { calls.resolve.push({ query, limit }); if (options.down) throw Error('resolver offline');
      return { shortlist: [{ id: 'matched', score: 0.8 }, { id: 'noise', score: 0.51 }] }; },
    exportSkill: async id => { calls.export.push(id); if (options.down) throw Error('resolver offline'); return store[id] || null; },
    proposeTaskSkill: async (...args) => { calls.propose.push(args); if (options.gate === 'down') throw Error('gate offline');
      if (options.gate === 'bad') return { status: 200, body: { status: 'ok' } };
      return { status: 202, body: { proposals: [{ proposal_id: 'kp_0123456789abcdef', decision: {
        action: options.gate === 'reject' ? 'auto_reject' : options.gate === 'auto_approve' ? 'auto_approve' : 'queue_for_boss',
        explanation: options.gate === 'reject' ? 'unsafe content' : null,
      } }] } }; },
    learnSkill: async (...args) => { calls.learn.push(args); throw Error('runner must never call learnSkill'); },
  };
}
function runner(skills, resolveNinerouter) {
  const bridge = new SupervisorBridge(); bridge.sendMacNotification = () => {};
  return new DAGPipelineRunner(bridge, 4, { mintRunToken: async () => null }, undefined, skills, undefined, resolveNinerouter);
}
async function run(skills, action = '', extra = {}, resolveNinerouter) {
  const dir = repo(); const t = task(extra); const p = pipeline(t);
  const promptFile = path.join(tmp('ts-prompt-'), 'prompt.txt');
  process.env.TS_ACTION = action; process.env.TS_PROMPT_FILE = promptFile; process.env.TS_KEEP = '1';
  try {
    const ok = await runner(skills, resolveNinerouter).executePipeline(p, dir);
    const prompts = fs.readFileSync(promptFile, 'utf8').trim().split('\n').map(line => JSON.parse(line));
    return { ok, t, dir, prompt: prompts.at(-1), prompts, folder: path.join(t.worktreeDir, '.santa', 'skills') };
  } finally { delete process.env.TS_ACTION; delete process.env.TS_PROMPT_FILE; delete process.env.TS_KEEP; }
}

test('stages explicit, resolver-matched, and linked whole folders with relative install paths', async () => {
  const skills = resolver(); const { ok, t, dir, folder, prompt } = await run(skills);
  assert.strictEqual(ok, true);
  assert.deepStrictEqual(skills.calls.resolve, [{ query: 'render a thing', limit: 2 }]);
  assert.deepStrictEqual(skills.calls.export, ['manual', 'matched', 'other', 'gone']);
  assert.strictEqual(fs.readFileSync(path.join(folder, 'manual', 'SKILL.md'), 'utf8').split('\n').at(-2),
    'Run ./scripts/go.sh and see ../other/SKILL.md');
  assert.match(fs.readFileSync(path.join(folder, 'other', 'SKILL.md'), 'utf8'), /See \.\.\/manual\/SKILL\.md; missing ~\/\.claude\/skills\/gone\/SKILL\.md/);
  assert.match(fs.readFileSync(path.join(folder, 'manual', 'scripts', 'go.sh'), 'utf8'), /# \.\/SKILL\.md/);
  assert.strictEqual(fs.statSync(path.join(folder, 'manual', 'scripts', 'go.sh')).mode & 0o111, 0o111);
  assert.strictEqual(fs.readFileSync(path.join(folder, 'other', 'notes.txt'), 'utf8'), 'own ./SKILL.md\n');
  assert.match(t.liveLog.join('\n'), /missing linked\/selected skills: gone/);
  assert.match(prompt, new RegExp(`Task skill folder: ${folder.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`));
  assert.match(prompt, /manual: Hand-picked skill/); assert.match(prompt, /matched: Resolver match/);
  assert.match(prompt, /other: Linked skill/); assert.match(prompt, /Paths in SKILL.md are relative to its folder; keep \{SKILL_DIR\}/);
  assert.doesNotMatch(prompt, /Ignore global skill dirs/);
  assert.equal(prompt.match(/use only the skills in the task folder/g)?.length, 1);
  assert.strictEqual(skills.calls.propose.length, 0, 'unchanged staged skills are not proposed');
  assert.strictEqual(skills.calls.learn.length, 0, 'runner never uploads skills');
  assert.match(prompt, /go to Knowledge Gate on success/);
  const common = git(dir, 'rev-parse', '--git-common-dir');
  const exclude = fs.readFileSync(path.resolve(dir, common, 'info', 'exclude'), 'utf8');
  assert.strictEqual(exclude.split('\n').filter(line => line === '/.santa/').length, 1);
  assert.strictEqual(git(t.worktreeDir, 'check-ignore', '.santa/skills/manual/SKILL.md'), '.santa/skills/manual/SKILL.md');
  assert.strictEqual(git(t.worktreeDir, 'status', '--porcelain'), '?? worker.txt');
  assert.strictEqual(git(dir, 'status', '--porcelain'), '');
  // Re-stage in the same repository: the shared exclude is idempotent.
  const again = pipeline(task({ id: 'two' }));
  const secondRunner = runner(resolver());
  assert.strictEqual(await secondRunner.executePipeline(again, dir), true);
  assert.strictEqual(git(dir, 'status', '--porcelain'), '');
  assert.strictEqual(fs.readFileSync(path.resolve(dir, common, 'info', 'exclude'), 'utf8').split('\n').filter(line => line === '/.santa/').length, 1);
});

test('changed and brand-new skills are held as whole portable folders and proposed after success', async () => {
  const skills = resolver(); const { ok, t, folder } = await run(skills, 'edit');
  assert.strictEqual(ok, true);
  assert.deepStrictEqual(skills.calls.propose.map(c => c[2]), ['fresh', 'manual']);
  assert.deepStrictEqual(skills.calls.propose.map(c => c[6]), ['new', 'update']);
  for (const [pipelineId, taskId, id, md, held, digest, change, companions] of skills.calls.propose) {
    assert.strictEqual(taskId, 'one');
    assert.match(held, new RegExp(`skill-proposals/${pipelineId}/${taskId}/${id}-${digest.slice(0, 12)}$`));
    assert.strictEqual(md, fs.readFileSync(path.join(held, 'SKILL.md'), 'utf8'));
    const fromHeld = readSkillFolder(held).companions;
    assert.strictEqual(folderDigest(md, fromHeld), digest);
    assert.deepStrictEqual(fromHeld, companions);
    assert.ok(!md.includes(folder));
  }
  const fresh = skills.calls.propose[0], changed = skills.calls.propose[1];
  assert.match(fresh[3], /See \.\.\/manual\/SKILL\.md/);
  assert.deepStrictEqual(fresh[7].map(c => c.rel_path), ['scripts/start.sh']);
  assert.match(fresh[7][0].content.toString(), /# \.\/SKILL\.md/);
  assert.match(changed[3], /Updated: \.\/scripts\/go\.sh/);
  assert.deepStrictEqual(changed[7].map(c => c.rel_path), ['scripts/go.sh']);
  assert.match(changed[7][0].content.toString(), /# \.\.\/other\/SKILL\.md/);
  assert.deepStrictEqual(skills.calls.learn, []);
  assert.match(t.liveLog.join('\n'), /📨 proposed fresh -> kp_0123456789abcdef \(queued for boss\)/);
  assert.match(t.liveLog.join('\n'), /📨 proposed manual -> kp_0123456789abcdef \(queued for boss\)/);
});

test('relay reuses the task-skills block and proposes only after the final successful attempt', async () => {
  const skills = resolver(); const { ok, prompts } = await run(skills, 'relay');
  assert.strictEqual(ok, true);
  assert.strictEqual(prompts.length, 2);
  for (const prompt of prompts) assert.match(prompt, /--- \[SantaClaude Task Skills\] ---[\s\S]*manual: Hand-picked skill/);
  assert.doesNotMatch(prompts[0], /SantaClaude Relay Handoff/);
  assert.ok(prompts[1].indexOf('SantaClaude Task Skills') < prompts[1].indexOf('SantaClaude Relay Handoff'));
  assert.deepStrictEqual(skills.calls.propose.map(c => c[2]), ['fresh', 'manual']);
  assert.deepStrictEqual(skills.calls.learn, []);
});

test('Knowledge Gate auto_reject deletes the held copy and explains the reason', async () => {
  const skills = resolver({ gate: 'reject' }); const { t } = await run(skills, 'gated');
  assert.deepStrictEqual(skills.calls.propose.map(c => c[2]), ['held']);
  assert.strictEqual(fs.existsSync(skills.calls.propose[0][4]), false);
  assert.deepStrictEqual(skills.calls.learn, []);
  assert.match(t.liveLog.join('\n'), /🚫 held gated: unsafe content/);
});

test('gate outage keeps the held copy, uploads nothing, and does not fail the task', async () => {
  const skills = resolver({ gate: 'down' }); const { ok, t } = await run(skills, 'gated');
  assert.strictEqual(ok, true);
  assert.strictEqual(fs.existsSync(skills.calls.propose[0][4]), true);
  assert.deepStrictEqual(skills.calls.learn, []);
  assert.match(t.liveLog.join('\n'), /❌ held not proposed: gate offline; held at /);
});

test('malformed gate answer keeps the held folder and fails closed', async () => {
  const skills = resolver({ gate: 'bad' }); const { ok, t } = await run(skills, 'gated');
  assert.strictEqual(ok, true);
  assert.ok(fs.existsSync(skills.calls.propose[0][4]));
  assert.deepStrictEqual(skills.calls.learn, []);
  assert.match(t.liveLog.join('\n'), /❌ held not proposed: Knowledge Gate response invalid \(HTTP 200\)/);
});

test('auto_approve decision is still queued, never uploaded by the runner', async () => {
  const skills = resolver({ gate: 'auto_approve' }); const { t } = await run(skills, 'gated');
  assert.deepStrictEqual(skills.calls.learn, []);
  assert.ok(fs.existsSync(skills.calls.propose[0][4]));
  assert.match(t.liveLog.join('\n'), /📨 proposed held -> kp_0123456789abcdef \(queued for boss\)/);
});

test('failed tasks propose nothing; an offline resolver does not fail the worker', async () => {
  const failed = resolver(); const first = await run(failed, 'fail-edit');
  assert.strictEqual(first.ok, false); assert.deepStrictEqual(failed.calls.propose, []);
  assert.deepStrictEqual(failed.calls.learn, []);
  assert.ok(fs.existsSync(path.join(first.folder, 'fresh', 'SKILL.md')), 'failed worker did create a skill locally');
  const offline = resolver({ down: true }); const second = await run(offline);
  assert.strictEqual(second.ok, true); assert.deepStrictEqual(offline.calls.propose, []);
  assert.deepStrictEqual(offline.calls.learn, []);
  assert.match(second.t.liveLog.join('\n'), /resolver lookup failed: resolver offline/);
  // The explicit skill could not be exported, so the prompt names it as missing rather than staged.
  assert.match(second.prompt, /Missing skills \(do not use their unresolved paths\): manual/);
  assert.doesNotMatch(second.prompt, /None staged/);
  assert.match(second.prompt, /<id>\/SKILL\.md/);
});

// The common case (nothing staged, nothing missing, no 9router) is a 3-line block; the header/footer
// are stable anchors for the prompt-ordering tests. Anything non-empty keeps every rule.
test('granted 9router retains the key warning when staging throws', async t => {
  t.mock.method(require(path.join(DIST, 'skills/taskSkills.js')), 'stageTaskSkills', async () => { throw Error('fixture'); });
  const { ok, prompt } = await run(resolver(), '', { needs: ['9router'] }, async () => ({
    env: { NINEROUTER_URL: 'http://localhost', NINEROUTER_KEY: 'fixture-only-key' },
  }));
  assert.equal(ok, true);
  assert.match(prompt, /NINEROUTER_KEY.*never print\/echo\/write the key/);
  assert.doesNotMatch(prompt, /fixture-only-key/);
});

test('taskSkillPrompt: empty case is a compact 3-line block; non-empty cases keep every rule', () => {
  const folder = '/tmp/task/.santa/skills';
  const empty = taskSkillPrompt(folder, []);
  assert.strictEqual(empty, `--- [SantaClaude Task Skills] ---\nNone staged (folder: ${folder}).\n---`);
  assert.ok(empty.length < 200, `empty block stays compact (${empty.length} chars)`);
  const cases = {
    staged: taskSkillPrompt(folder, [{ id: 'manual', description: 'Hand-picked' }]),
    missing: taskSkillPrompt(folder, [], ['gone']),
    ninerouter: taskSkillPrompt(folder, [], [], true),
  };
  for (const [name, prompt] of Object.entries(cases)) {
    assert.match(prompt, /^--- \[SantaClaude Task Skills\] ---\nTask skill folder: \/tmp\/task\/\.santa\/skills\n/, name);
    assert.match(prompt, /Paths in SKILL\.md are relative to its folder; keep \{SKILL_DIR\}\.\nNew\/edited skills under \/tmp\/task\/\.santa\/skills\/<id>\/SKILL\.md \(relative paths only\) go to Knowledge Gate on success\.\n---$/, name);
    assert.doesNotMatch(prompt, /None staged/, name);
  }
  assert.match(cases.staged, /\n- manual: Hand-picked\n/);
  assert.match(cases.missing, /\nMissing skills \(do not use their unresolved paths\): gone\n/);
  assert.match(cases.ninerouter, /\nNINEROUTER_URL\/NINEROUTER_KEY are in env for 9router image\/TTS; pass via Authorization header only — never print\/echo\/write the key\.\n/);
});

test('bridge honors the isolated skill resolver port in a test process', () => {
  const previous = process.env.SANTA_SKILL_RESOLVER_PORT;
  process.env.SANTA_SKILL_RESOLVER_PORT = '1';
  try {
    assert.strictEqual(new SantaServicesBridge('127.0.0.1').skillResolverBaseUrl, 'http://127.0.0.1:1');
  } finally {
    if (previous === undefined) delete process.env.SANTA_SKILL_RESOLVER_PORT;
    else process.env.SANTA_SKILL_RESOLVER_PORT = previous;
  }
});

test('bridge files exactly the swarm skill proposal envelope with the boss token', async () => {
  const server = http.createServer();
  const received = new Promise(resolve => server.on('request', (req, res) => {
    let body = ''; req.on('data', c => { body += c; }); req.on('end', () => {
      resolve({ req, body: JSON.parse(body) });
      res.writeHead(202, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ proposals: [{ proposal_id: 'kp_0123456789abcdef', decision: { action: 'queue_for_boss' } }] }));
    });
  }));
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const oldToken = process.env.SANTA_WORKER_MEMORY_TOKEN;
  process.env.SANTA_WORKER_MEMORY_TOKEN = 'test-boss-admin-key';
  try {
    const bytes = Buffer.from('#!/bin/sh\nrun\n');
    const bridge = new SantaServicesBridge('127.0.0.1', 19631, 19753, server.address().port);
    const response = await bridge.proposeTaskSkill('pipe_1', 'task_2', 'new-skill', 'markdown', '/tmp/held', 'a'.repeat(64), 'new',
      [{ rel_path: 'scripts/run.sh', content: bytes }]);
    const { req, body } = await received;
    assert.strictEqual(response.status, 202);
    assert.strictEqual(req.url, '/v1/knowledge/proposals');
    assert.strictEqual(req.headers.authorization, 'Bearer test-boss-admin-key');
    assert.deepStrictEqual(body, { envelope_version: 1,
      work_unit: { kind: 'swarm_task', ref: 'swarm:pipe_1/task_2/new-skill:' + 'a'.repeat(16), exit_code: 0, status: 'completed' },
      provenance: { actor_kind_claimed: 'swarm', collector: 'task-skills' },
      proposals: [{ proposal_key: 'k1', op: 'new', target: 'skill', kind: 'skill', payload: {
        skill_id: 'new-skill', skill_md: 'markdown', source_path: '/tmp/held', folder_digest: 'a'.repeat(64), change: 'new',
        companions: [{ rel_path: 'scripts/run.sh', sha256: crypto.createHash('sha256').update(bytes).digest('hex'), bytes: bytes.length }],
      } }],
    });
  } finally {
    await new Promise(resolve => server.close(resolve));
    if (oldToken === undefined) delete process.env.SANTA_WORKER_MEMORY_TOKEN; else process.env.SANTA_WORKER_MEMORY_TOKEN = oldToken;
  }
});

test('swarm prompt hook skips JIT while retaining the task-folder policy', async () => {
  const mod = new SantaClaudeMod(); let calls = 0;
  mod.services.resolveAndLoadFullSkill = async () => { calls++; throw Error('JIT should not run'); };
  mod.services.recall = async () => ({ results: [] });
  const previous = process.env.SANTA_SWARM; process.env.SANTA_SWARM = '1';
  try {
    const context = await mod.buildPromptContext('make a thing', { firstTurn: true });
    assert.strictEqual(calls, 0);
    assert.doesNotMatch(context.text, /SantaClaude Active Skill/);
    assert.match(context.text, /use only the skills in the task folder named in the prompt/);
    assert.doesNotMatch(memoryPolicyLine({ origin: 'swarm' }), /apply only the JIT skill/);
  } finally { if (previous === undefined) delete process.env.SANTA_SWARM; else process.env.SANTA_SWARM = previous; }
});

test('new skill frontmatter ID is used for proposal even when its folder name differs', async () => {
  const skills = resolver();
  const dir = repo();
  const t = task({ id: 'rename' });
  const p = pipeline(t);
  process.env.TS_ACTION = 'rename'; process.env.TS_KEEP = '1';
  try {
    assert.strictEqual(await runner(skills).executePipeline(p, dir), true);
    assert.deepStrictEqual(skills.calls.propose.map(c => c[2]), ['renamed']);
    assert.deepStrictEqual(skills.calls.learn, []);
  } finally { delete process.env.TS_ACTION; delete process.env.TS_KEEP; }
});

test('run spec rejects unsafe skill ids before dispatch', async () => {
  const dir = tmp('ts-spec-'); const file = path.join(dir, 'run.json');
  fs.writeFileSync(file, JSON.stringify({ tasks: [{ id: 'one', prompt: 'do', skills: ['../escape'] }] }));
  const response = await new SantaClaudeMod().handleSlashCommand('/santa', ['run', file]);
  assert.match(response, /invalid skill id "\.\.\/escape"/);
});
