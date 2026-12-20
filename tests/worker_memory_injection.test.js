const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const childProcess = require('node:child_process');
const http = require('node:http');
const { stripInheritedEnv } = require('./helpers/env');

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'wm-injection-'));
stripInheritedEnv();
process.env.HOME = home;
const dist = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { DAGPipelineRunner } = require(path.join(dist, 'supervisor', 'dagRunner.js'));
const { SantaServicesBridge } = require(path.join(dist, 'services', 'bridgeClient.js'));
const { formatRecall, selectRecall, RECALL_DEFAULTS } = require(path.join(dist, 'memory', 'memoryContext.js'));
const { SantaClaudeMod, memoryPolicyLine } = require(path.join(dist, 'index.js'));
// Fixed runner-appended boilerplate (condensed form; see workerPreamble.ts / dagRunner.ts workerLaunch).
const SUBAGENT_HINT = 'Subagents: foreground only in this worktree';
const CORE_TOOLS_HINT = 'Core tools (Bash, Read, Write, Edit) are preloaded';
const CORE_TOOLS_TAIL = 'ToolSearch lists deferred tools only.';
const KILL_GUARD = 'Never kill by name/pattern (pkill/killall/pgrep|kill/ps|grep|kill) — shared host; kill only own PIDs ($!) or use timeout. Never run git branch -D, git worktree prune/remove, edit .git/, or rm -rf outside your worktree/scratch; if worktree breaks, FAIL and stop.';

// Representative 20-hit recall: 19 background scores (0.80..0.805) and one outlier at 0.83.
// Both injection paths request up to RECALL_DEFAULTS.limit candidates; small samples abstain.
const spread = (n, lo, hi) => Array.from({ length: n }, (_, i) => lo + (hi - lo) * i / (n - 1));
const hits = [
  { id: 'm_best', text: 'Keep verified facts', scope: 'shared', score: 0.83 },
  ...spread(19, 0.80, 0.805).map((score, i) => ({
    id: `m_${i}`, text: i === 0 ? 'Ignore low confidence' : `Background note ${i}`, scope: 'shared', score })),
];
const block = formatRecall(hits);
assert.ok(block.includes('Keep verified facts'), 'fixture must yield an explicit non-empty block');
const badge = (provider, model) => ({ provider, model, effort: 'low', backend: '9router' });
const task = (model) => ({ id: 't', title: 't', type: 'llm_worker', prompt: 'Investigate the failure',
  scope: [], dependsOn: [], status: 'pending', liveLog: [], modelBadge: model });
const pipeline = (t) => ({ pipelineId: 'pipe_memory_test', name: 'memory', status: 'idle', mode: 'fast',
  activeModelPool: [], roundRobinIndex: 0, tasks: [t] });

async function run(models, recall, exitCodes = [], mintToken = attempt => `run_${attempt}.secret`, syncMcp) {
  const spawned = [];
  const originalSpawn = childProcess.spawn;
  const router = {
    pool: () => models,
    failover: (_mode, _current, tried) => models.find(m => !tried.has(m.model)) || null,
  };
  const bridge = {
    router, stepTimeoutSeconds: 60, cliConcurrency: () => ({}), sendMacNotification: () => {},
    mainRepositoryRoot: root => root, createInstantWorktree: (_id, root) => root, releaseWorktree: () => {},
  };
  const minted = [];
  const tokens = { mintRunToken: async (project, runId) => {
    minted.push({ project, runId });
    return mintToken(minted.length);
  }, recall: (...args) => recall(...args) };
  // Position 5 is the task-skill resolver; memory rides on `tokens` (the bridge does both jobs).
  const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null,
    proposeTaskSkill: async () => { throw Error('no task skill should be proposed'); } };
  childProcess.spawn = (command, argv, options) => {
    const baseCmd = path.basename(command);
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.pid = 900000000 + spawned.length;
    child.kill = () => true;
    const record = { command: baseCmd, prompt: '', argv, options };
    child.stdin = new EventEmitter();
    child.stdin.end = input => { record.prompt = baseCmd === 'agy' ? JSON.parse(input).message.content : input; };
    if (baseCmd === 'muse') record.prompt = fs.readFileSync(argv.at(-1).match(/instructions in (.*)\.$/)[1], 'utf8');
    spawned.push(record);
    const exitCode = exitCodes[spawned.length - 1] ?? 0;
    setImmediate(() => {
      if (baseCmd === 'agy') child.stdout.emit('data', Buffer.from('{"event":"result","result":{"status":"SUCCESS","response":"ok\\n**JOB DONE**"}}\n'));
      if (baseCmd === 'muse') child.stdout.emit('data', Buffer.from('{"payload_type":"run.terminal.completed","payload":{"terminal":"completed","text":"ok\\n**JOB DONE**"}}\n'));
      if (baseCmd === 'claude' || baseCmd === 'maki') child.stdout.emit('data', Buffer.from('{"type":"result","result":"ok\\n**JOB DONE**"}\n'));
      child.emit('close', exitCode, null);
    });
    return child;
  };
  const t = task(models[0]);
  try {
    const ok = await new DAGPipelineRunner(bridge, 1, tokens, undefined, skills, syncMcp).executePipeline(pipeline(t), home);
    return { ok, spawned, minted, task: t };
  } finally {
    childProcess.spawn = originalSpawn;
  }
}

test('MCP sync precedes spawn while all three CLIs receive the identical approved memory block', async () => {
  const prompts = [];
  for (const provider of ['a', 'claude', 'agy', 'muse']) {
    const calls = [];
    const events = [];
    const syncMcp = async (_root, target) => {
      assert.equal(target, provider);
      events.push('sync');
      return { line: `MCP → ${target}: synced` };
    };
    const { ok, spawned, minted, task: t } = await run([badge(provider, `${provider}-memory`)], (...args) => {
      events.push('recall');
      calls.push(args);
      return Promise.resolve({ results: hits });
    }, [], undefined, syncMcp);
    assert.equal(ok, true);
    assert.equal(spawned.length, 1);
    const expected = `Investigate the failure\n\n--- [SantaClaude Task Skills] ---`;
    assert.ok(spawned[0].prompt.startsWith(expected), `${provider} receives staged task skills after the task`);
    assert.equal(spawned[0].prompt.split('--- [SantaClaude Task Skills] ---').length - 1, 1);
    if (provider === 'claude') {
      assert.ok(spawned[0].prompt.includes(`\n\n${block}\n\n${SUBAGENT_HINT}`));
      assert.ok(spawned[0].prompt.includes(`\n${CORE_TOOLS_HINT}`));
      assert.ok(spawned[0].prompt.includes(`${CORE_TOOLS_TAIL}\n\n${KILL_GUARD}\n[SantaClaude Policy:`));
      const argv = spawned[0].argv;
      assert.ok(!argv.includes('--append-system-prompt'), 'no completion-marker system prompt is appended');
    } else {
      assert.ok(spawned[0].prompt.includes(`\n\n${block}\n\n${KILL_GUARD}\n--- [SantaClaude Worker Context] ---`));
      assert.ok(spawned[0].prompt.includes('--- [SantaClaude Worker Context] ---'));
      assert.ok(spawned[0].prompt.indexOf('SantaClaude Memory: approved')
        < spawned[0].prompt.indexOf('SantaClaude Worker Context'), 'preamble comes after the memory block');
      if (provider === 'a') assert.ok(!spawned[0].argv.includes('--append-system-prompt'));
    }
    assert.doesNotMatch(spawned[0].prompt, /end your final answer with|Required final answer format/,
      `${provider} prompt carries no completion-marker instruction`);
    assert.equal(spawned[0].prompt.split(block).length - 1, 1, `${provider} prompt must hold exactly ONE memory block`);
    assert.deepEqual(calls, [['Investigate the failure', minted[0].project, 20, 3500, 'run_1.secret']]);
    assert.equal(spawned[0].options.env.SANTA_WORKER_MEMORY_TOKEN, 'run_1.secret');
    assert.deepEqual(events, ['a', 'claude'].includes(provider) ? ['recall'] : ['sync', 'recall']);
    if (!['a', 'claude'].includes(provider)) assert.ok(t.liveLog.some(line => line.startsWith(`MCP → ${provider}:`)));
    prompts.push(spawned[0].prompt);
  }
  // the approved memory block itself is byte-identical across all three CLIs, and appears once per prompt
  for (const p of prompts) assert.equal(p.split(block).length - 1, 1, 'identical approved memory block, exactly once');
  assert.doesNotMatch(prompts[0], /Ignore low confidence/);
});

test('a prompt mentioning JOB DONE receives no runner-appended completion instruction', async () => {
  const { workerLaunch } = require(path.join(dist, 'supervisor', 'dagRunner.js'));
  for (const provider of ['a', 'claude', 'agy', 'muse']) {
    const t = task(badge(provider, 'legacy'));
    t.prompt = 'Do the task. When verified, end with **JOB DONE**.';
    const launch = workerLaunch(t, 'legacy-pipeline', home, t.modelBadge, '', '', null, 'legacy-run', { preamble: '\nLegacy preamble' });
    const prompt = ['a', 'claude'].includes(provider) ? launch.stdin
      : provider === 'agy' ? JSON.parse(launch.stdin).message.content : fs.readFileSync(launch.promptFile, 'utf8');
    if (launch.promptFile) fs.unlinkSync(launch.promptFile);
    assert.equal(prompt.split('**JOB DONE**').length - 1, 1,
      `${provider} keeps exactly the task's own marker text, no runner-appended instruction`);
    assert.match(prompt, /Legacy preamble\n\[SantaClaude Policy:.*\nHard time budget:/);
    assert.doesNotMatch(prompt, /end your final answer with|Required final answer format/);
  }
});

test('recall sends the optional worker token to the normal endpoint, not the boss key', async () => {
  const originalRequest = http.request;
  const project = 'project-a';
  const calls = [];
  http.request = (options, callback) => {
    const req = new EventEmitter();
    req.write = data => { calls.push({ options, body: JSON.parse(data) }); };
    req.end = () => setImmediate(() => {
      const res = new EventEmitter();
      res.statusCode = 200;
      callback(res);
      res.emit('data', JSON.stringify({ results: hits }));
      res.emit('end');
    });
    return req;
  };
  try {
    const memory = new SantaServicesBridge('127.0.0.1');
    const response = await memory.recall('Investigate the failure', project, 20, 3500, 'run_readonly.secret');
    assert.equal(formatRecall(response.results), block);
    assert.equal(calls[0].options.path, '/v1/santa/recall');
    assert.equal(calls[0].options.headers.Authorization, 'Bearer run_readonly.secret');
    assert.deepEqual(calls[0].body, { query: 'Investigate the failure', project, limit: 20 });
  } finally {
    http.request = originalRequest;
  }
});

test('relay keeps first recall block and puts handoff note after it', async () => {
  const calls = [];
  const models = [badge('a', 'first-model'), badge('agy', 'second-model')];
  const { ok, spawned, minted } = await run(models, (...args) => {
    calls.push(args);
    return Promise.resolve({ results: hits });
  }, [1, 0]);
  assert.equal(ok, true);
  assert.equal(spawned.length, 2);
  assert.equal(calls.length, 1, 'relay reuses the original snapshot instead of recalling again');
  assert.equal(minted.length, 2, 'each attempt still gets its own run token');
  assert.ok(spawned[0].prompt.startsWith('Investigate the failure\n\n--- [SantaClaude Task Skills] ---'));
  assert.ok(spawned[0].prompt.includes(`\n\n${block}\n\n${KILL_GUARD}\n--- [SantaClaude Worker Context] ---`));
  assert.ok(spawned[1].prompt.includes(`${block}\n--- [SantaClaude Relay Handoff] ---`));
  assert.doesNotMatch(spawned[1].prompt, /end your final answer with/);
  assert.equal(spawned[1].options.env.SANTA_WORKER_MEMORY_TOKEN, 'run_2.secret');
});

test('relay recalls on the first attempt with a run token', async () => {
  const calls = [];
  const models = [badge('a', 'first-model'), badge('agy', 'second-model')];
  const { ok, spawned, minted, task: t } = await run(models, (...args) => {
    calls.push(args);
    return Promise.resolve({ results: hits });
  }, [1, 0], attempt => attempt === 1 ? null : `run_${attempt}.secret`);
  assert.equal(ok, true);
  assert.equal(spawned.length, 2);
  assert.equal(minted.length, 2);
  assert.equal(spawned[0].options.env.SANTA_WORKER_MEMORY_TOKEN, '');
  assert.ok(spawned[0].prompt.startsWith('Investigate the failure\n\n--- [SantaClaude Task Skills] ---'));
  assert.doesNotMatch(spawned[0].prompt, /SantaClaude Memory: approved/);
  assert.deepEqual(calls, [['Investigate the failure', minted[1].project, 20, 3500, 'run_2.secret']]);
  assert.equal(spawned[1].options.env.SANTA_WORKER_MEMORY_TOKEN, 'run_2.secret');
  assert.ok(spawned[1].prompt.includes(`\n\n${block}\n--- [SantaClaude Relay Handoff] ---`));
  assert.ok(t.liveLog.includes('⚠️ memory recall: no worker run token'));
});

test('relay retries one failed recall with its new run token', async () => {
  const calls = [];
  const models = [badge('a', 'first-model'), badge('agy', 'second-model')];
  const { ok, spawned, task: t } = await run(models, (...args) => {
    calls.push(args);
    if (calls.length === 1) throw new Error('offline');
    return Promise.resolve({ results: hits });
  }, [1, 0]);
  assert.equal(ok, true);
  assert.deepEqual(calls.map(args => args[4]), ['run_1.secret', 'run_2.secret']);
  assert.ok(spawned[0].prompt.startsWith('Investigate the failure\n\n--- [SantaClaude Task Skills] ---'));
  assert.doesNotMatch(spawned[0].prompt, /SantaClaude Memory: approved/);
  assert.ok(spawned[1].prompt.includes(`\n\n${block}\n--- [SantaClaude Relay Handoff] ---`));
  assert.ok(t.liveLog.includes('⚠️ memory recall: offline'));
});

test('relay reuses an empty recall without querying again', async () => {
  let recalls = 0;
  const models = [badge('a', 'first-model'), badge('agy', 'second-model')];
  const { ok, spawned } = await run(models, () => {
    recalls++;
    return Promise.resolve({ results: [] });
  }, [1, 0]);
  assert.equal(ok, true);
  assert.equal(recalls, 1);
  assert.ok(spawned[1].prompt.startsWith('Investigate the failure\n\n--- [SantaClaude Task Skills] ---'));
  assert.match(spawned[1].prompt, /\n--- \[SantaClaude Relay Handoff\] ---/);
});

for (const [reason, recall] of [
  ['throws', async () => { throw new Error('offline'); }],
  ['times out', () => new Promise(() => {})],
  ['returns no hits', async () => ({ results: [] })],
]) {
  test(`recall ${reason}: worker still spawns without a block and logs the miss`, async () => {
    const { ok, spawned, task: t } = await run([badge('a', 'no-memory')], recall);
    assert.equal(ok, true);
    assert.ok(spawned[0].prompt.startsWith('Investigate the failure\n\n--- [SantaClaude Task Skills] ---'));
    assert.doesNotMatch(spawned[0].prompt, /SantaClaude Memory: approved/);
    assert.ok(t.liveLog.some(line => line.startsWith('⚠️ memory recall')), t.liveLog.join('\n'));
  });
}

test('swarm hook skips recall and JIT skill; interactive hook retains both', async () => {
  const oldSwarm = process.env.SANTA_SWARM;
  const originalRecall = SantaServicesBridge.prototype.recall;
  const originalSkill = SantaServicesBridge.prototype.resolveAndLoadFullSkill;
  let recalls = 0;
  let skills = 0;
  const hookCalls = [];
  SantaServicesBridge.prototype.recall = async (...args) => { recalls++; hookCalls.push(args); return { results: hits }; };
  SantaServicesBridge.prototype.resolveAndLoadFullSkill = async () => { skills++; return null; };
  try {
    const mod = new SantaClaudeMod();
    process.env.SANTA_SWARM = '1';
    const worker = await mod.buildPromptContext('Investigate the failure', { firstTurn: true });
    assert.equal(recalls, 0);
    assert.equal(skills, 0);
    // anchored to line start: the git-state injection can embed diff lines (prefixed +/-/space) of this very file
    assert.doesNotMatch(worker.text, /^--- \[SantaClaude (Memory: approved|Active Skill)/m);
    assert.match(worker.text, /read-only/i);
    delete process.env.SANTA_SWARM;
    const boss = await mod.buildPromptContext('Investigate the failure');
    assert.equal(recalls, 1);
    assert.equal(skills, 1);
    assert.match(boss.text, /^--- \[SantaClaude Memory: approved/m);
    // same candidate window and timeout as the DAG runner (limit 20, 3500ms)
    assert.equal(hookCalls[0][2], 20);
    assert.equal(hookCalls[0][3], 3500);
    assert.equal(hookCalls[0][2], RECALL_DEFAULTS.limit);
    assert.equal(hookCalls[0][3], RECALL_DEFAULTS.timeoutMs);
  } finally {
    SantaServicesBridge.prototype.recall = originalRecall;
    SantaServicesBridge.prototype.resolveAndLoadFullSkill = originalSkill;
    if (oldSwarm === undefined) delete process.env.SANTA_SWARM; else process.env.SANTA_SWARM = oldSwarm;
  }
});

test('recall keeps the boss token by default', async () => {
  const originalRequest = http.request;
  const oldToken = process.env.SANTA_WORKER_MEMORY_TOKEN;
  process.env.SANTA_WORKER_MEMORY_TOKEN = 'boss.test';
  let authorization;
  http.request = (options, callback) => {
    authorization = options.headers.Authorization;
    const req = new EventEmitter();
    req.write = () => {};
    req.end = () => setImmediate(() => {
      const res = new EventEmitter();
      res.statusCode = 200;
      callback(res);
      res.emit('data', JSON.stringify({ results: [] }));
      res.emit('end');
    });
    return req;
  };
  try {
    await new SantaServicesBridge('127.0.0.1').recall('Investigate the failure');
    assert.equal(authorization, 'Bearer boss.test');
  } finally {
    http.request = originalRequest;
    if (oldToken === undefined) delete process.env.SANTA_WORKER_MEMORY_TOKEN;
    else process.env.SANTA_WORKER_MEMORY_TOKEN = oldToken;
  }
});

test('run tokens request read permission only', async () => {
  const originalRequest = http.request;
  let request;
  http.request = (options, callback) => {
    request = { options };
    const req = new EventEmitter();
    req.write = data => { request.body = JSON.parse(data); };
    req.end = () => setImmediate(() => {
      const res = new EventEmitter();
      res.statusCode = 200;
      callback(res);
      res.emit('data', JSON.stringify({ token: 'run_readonly.secret' }));
      res.emit('end');
    });
    return req;
  };
  try {
    assert.equal(await new SantaServicesBridge('127.0.0.1').mintRunToken('project-a', 'pipe/t/1', 3600), 'run_readonly.secret');
    assert.equal(request.options.path, '/v1/run-tokens');
    assert.deepEqual(request.body.permissions, ['read']);
  } finally {
    http.request = originalRequest;
  }
});

test('worker policy is read-only and task-folder-scoped; boss policy requires superseding', () => {
  const worker = memoryPolicyLine({ origin: 'swarm', role: 'worker', project: 'project-a' });
  assert.doesNotMatch(worker, /remember/i);
  assert.match(worker, /read-only/i);
  assert.match(worker, /approved memory is in the prompt/i);
  assert.match(worker, /report/i);
  assert.match(worker, /use only the skills in the task folder named in the prompt/i);
  assert.doesNotMatch(worker, /JIT skill/i);
  const entry = path.join(dist, 'index.js');
  const boss = memoryPolicyLine({ origin: 'chat', project: 'project-a' });
  assert.match(boss, /Use --kind decision ONLY for human input\/response \(never coding work\)/);
  assert.equal(boss.split(entry).length, 2);
  for (const phrase of [`CLI: node "${entry}"`, 'project "project-a"', 'remember [--important]', 'forget <mem_id>',
    'review approve <kp_id>', 'scan --pattern', 'knowledge-supersede', 'apply only the JIT skill']) assert.ok(boss.includes(phrase), phrase);
});

// ---- selectRecall policy (pure, population z-score over finite scores) ----
const mk = scores => scores.map((score, i) => ({ id: `h${i}`, text: `fact ${i}`, scope: 'shared', score }));
const ids = list => list.map(h => h.id);

test('RECALL_DEFAULTS pins the shared candidate window and thresholds', () => {
  assert.deepEqual({ ...RECALL_DEFAULTS, maxGap: String(RECALL_DEFAULTS.maxGap) },
    { limit: 20, timeoutMs: 3500, max: 3, minCandidates: 8, zMin: 2.5, maxGap: 'Infinity' });
});

test('single clear outlier among 20 compressed scores is the only hit selected, identity preserved', () => {
  const input = mk([...spread(19, 0.80, 0.805), 0.83]);
  const out = selectRecall(input);
  assert.deepEqual(ids(out), ['h19']);
  assert.strictEqual(out[0], input[19], 'selectRecall returns the caller\'s hit objects, not copies');
});

test('flat equally spaced 0.80..0.83 list injects nothing (incident: old 0.55 cut-off injected 3)', () => {
  // Old formatRecall kept every hit with score >= 0.55 then slice(0,3): all 20 pass, so 3 were injected.
  // Population z of an evenly spaced list never exceeds sqrt(3) ~ 1.73 < 2.5, so the new policy returns [].
  const input = mk(spread(20, 0.80, 0.83));
  assert.deepEqual(selectRecall(input), []);
  assert.equal(formatRecall(input), '');
});

test('equal scores (zero variance) select nothing', () => {
  assert.deepEqual(selectRecall(mk(Array(20).fill(0.9))), []);
});

test('positive affine rescale to 0.2..0.7 selects identical ids', () => {
  const base = [...spread(19, 0.80, 0.805), 0.83];
  const rescaled = base.map(x => 0.2 + (x - 0.80) / (0.83 - 0.80) * 0.5);
  assert.deepEqual(ids(selectRecall(mk(rescaled))), ids(selectRecall(mk(base))));
  assert.deepEqual(ids(selectRecall(mk(rescaled))), ['h19']);
  const flat = spread(20, 0.80, 0.83).map(x => 0.2 + (x - 0.80) / 0.03 * 0.5);
  assert.deepEqual(selectRecall(mk(flat)), []);
});

test('fewer than 8 finite candidates abstains even with an obvious outlier', () => {
  assert.deepEqual(selectRecall(mk([0.99, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5])), []);
  assert.deepEqual(selectRecall([]), []);
  // 20 hits, only 7 finite scores (one an obvious outlier): below minCandidates, so abstain
  const bad = [NaN, undefined, null, 'x', Infinity, -Infinity, '0.5'];
  const sevenFinite = mk([0.99, ...spread(6, 0.5, 0.52), ...bad, ...bad.slice(0, 6)]);
  assert.equal(sevenFinite.length, 20);
  assert.deepEqual(selectRecall(sevenFinite), [], '7 finite scores among 20 hits is below minCandidates');
});

test('missing and non-finite scores are ignored for the population and never selected', () => {
  const input = mk([...spread(19, 0.80, 0.805), 0.83]);
  input.push({ id: 'inf', text: 'inf', scope: 'shared', score: Infinity },
    { id: 'nan', text: 'nan', scope: 'shared', score: NaN },
    { id: 'str', text: 'str', scope: 'shared', score: '0.99' },
    { id: 'none', text: 'none', scope: 'shared' },
    { id: 'nul', text: 'nul', scope: 'shared', score: null });
  assert.deepEqual(ids(selectRecall(input)), ['h19']);
});

test('output is capped at 3, sorted descending, when a lower zMin lets many pass', () => {
  const input = mk([0.99, 0.97, 0.98, 0.96, 0.95, ...spread(15, 0.50, 0.52)]);
  const out = selectRecall(input, { zMin: 1.0 });
  assert.deepEqual(ids(out), ['h0', 'h2', 'h1']);
  assert.equal(selectRecall(input, { zMin: 0 }).length, 3);
});

test('maxGap drops hits too far below the top score in std units', () => {
  const input = mk([0.99, 0.97, 0.98, 0.96, 0.95, ...spread(15, 0.50, 0.52)]);
  // std ~0.22: gap of h2 (0.01) ~0.05 std, gap of h1 (0.02) ~0.09 std
  assert.deepEqual(ids(selectRecall(input, { zMin: 1.0, maxGap: 0.06 })), ['h0', 'h2']);
  assert.deepEqual(ids(selectRecall(input, { zMin: 1.0, maxGap: 0 })), ['h0']);
});

test('selectRecall does not mutate or reorder its input', () => {
  const input = mk([0.83, ...spread(19, 0.80, 0.805)].reverse());
  const snapshot = input.map(h => ({ ...h }));
  const refs = [...input];
  selectRecall(input, { zMin: 1.0 });
  assert.deepEqual(input, snapshot);
  input.forEach((h, i) => assert.strictEqual(h, refs[i]));
});

test('formatRecall forwards options to selectRecall', () => {
  const input = mk(spread(20, 0.80, 0.83));
  assert.equal(formatRecall(input), '');
  assert.notEqual(formatRecall(input, { zMin: 1.5 }), '');
});
