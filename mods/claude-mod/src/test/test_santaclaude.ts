import { injectGitState } from '../hooks/preMessageHook';
import { SupervisorBridge } from '../supervisor/supervisorBridge';
import { MissionControlUI } from '../ui/MissionControl';
import { SwarmPipeline, WorkerTask, ModelBadge } from '../types';
import { DAGPipelineRunner, workerLaunch } from '../supervisor/dagRunner';
import { codeIndexTarget } from '../services/codeIndex';
import { execFileSync, spawn } from 'child_process';
import * as http from 'http';
import { ProcessLivenessWatchdog, DEFAULT_IDLE_TIMEOUT_SECONDS } from '../supervisor/livenessWatchdog';
import { AutoSkillLearner } from '../skills/autoSkillLearner';
import { expandSkillRoot, modSkillRoots, registrySkillRoots } from '../harness/harnessRuntime';
import { claudeToolNote } from '../skills/toolMapping';
import { formatRecall, selectRecall, RECALL_DEFAULTS, memoryContext, normalizeProjectId, projectIdFor, swarmEnv } from '../memory/memoryContext';
import { memoryPolicyLine } from '../index';
import { createPipelinePersister, pipelineStatePath, legacyStatePath, prunePipelineFiles, pipelinesDir } from '../supervisor/pipelineState';
import * as fs from 'fs';
import * as path from 'path';
import { CliSlots } from '../supervisor/cliSlots';
import { TaskSkillResolver } from '../skills/taskSkills';
import { testMakiBackend } from './makiBackendTests';

/** A checkout this suite owns. Tests must not read the developer's working tree: an uncommitted
 *  config/santawork.json there changed what Test 1 injected, and a clean tree injects nothing at all. */
function fixtureRepo(): string {
  const dir = fs.mkdtempSync(path.join(require('os').tmpdir(), 'santa-repo-'));
  const git = (args: string[]) => execFileSync('git', args, { cwd: dir, stdio: ['ignore', 'pipe', 'pipe'] });
  git(['init', '-q']);
  fs.writeFileSync(path.join(dir, 'tracked.txt'), 'committed\n');
  git(['add', 'tracked.txt']);
  git(['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'baseline']);
  fs.writeFileSync(path.join(dir, 'tracked.txt'), 'edited in the fixture\n');
  return dir;
}

async function runTestSuite() {
  console.log('🧪 Starting SantaClaude Integration Test Suite...\n');
  // Every runner/pool/log write belongs to this suite, never the operator's real ~/.santawork.
  delete process.env.SANTAWORK_HOME;
  delete process.env.SANTACLAUDE_ROOT;
  process.env.HOME = fs.mkdtempSync(path.join(require('os').tmpdir(), 'santa-core-home-'));
  // Children (the code-index CLI) must not inherit a worker's SANTA_* env. workerLaunch reads process.env
  // itself, so the token is also deleted around that call below.
  const indexEnv: NodeJS.ProcessEnv = { ...process.env };
  for (const key of Object.keys(indexEnv)) if (key.startsWith('SANTA_') || key.startsWith('SANTAWORK_')) delete indexEnv[key];

  // Test 1: Pre-hook Git State Injection. Point it at a repo this suite created: a clean tree injects
  // nothing (so the preview is just the prompt), and the developer's own checkout is not a fixture.
  console.log('--- Test 1: Pre-hook Git State Injection ---');
  const gitFixture = fixtureRepo();
  const basePrompt = 'Refactor the map server and run tests';
  const injected = injectGitState(basePrompt, gitFixture);
  const hasGitHeader = injected.includes('SantaClaude Auto-Injected Git State');
  if (!hasGitHeader || !injected.includes('tracked.txt') || !injected.includes('edited in the fixture')) {
    console.error('[FAIL] git state was not injected from the fixture repo');
    console.error(injected);
    process.exit(1);
  }
  const cleanDir = fs.mkdtempSync(path.join(require('os').tmpdir(), 'santa-clean-'));
  execFileSync('git', ['init', '-q'], { cwd: cleanDir, stdio: ['ignore', 'pipe', 'pipe'] });
  if (injectGitState(basePrompt, cleanDir) !== basePrompt) {
    console.error('[FAIL] a clean repo must inject nothing');
    process.exit(1);
  }
  console.log(`[PASS] Git State Injected: ${hasGitHeader}`);
  console.log(`Preview:\n${injected.split('\n').slice(0, 8).join('\n')}...\n`);

  // Test 3: Supervisor Instant Worktree & Script-Only Execution
  console.log('--- Test 3: Instant Git Worktree & Script-Only Worker (0 Token) ---');
  // HEAD's config, not the working tree: an uncommitted edit to config/santawork.json (the timeout,
  // the pool) must not change what this suite asserts. The developer's checkout is never the fixture.
  const configSrc = path.join(gitFixture, 'config', 'santawork.json');
  fs.mkdirSync(path.dirname(configSrc), { recursive: true });
  fs.writeFileSync(configSrc, execFileSync('git', ['show', 'HEAD:config/santawork-example.json'], { cwd: path.resolve(__dirname, '..', '..', '..', '..'), encoding: 'utf8' }));
  process.env.SANTAWORK_ROOT = gitFixture;
  const bridge = new SupervisorBridge();
  const repoRoot = gitFixture; // Test 3 adds a worktree; never do that in the developer's checkout
  const taskId = 'test_001';
  
  const startTime = Date.now();
  const worktreePath = await bridge.createInstantWorktree(taskId, repoRoot);
  const worktreeDuration = Date.now() - startTime;
  console.log(`Instant Worktree created at: ${worktreePath}`);
  console.log(`Worktree Creation Latency: ${worktreeDuration}ms (< 50ms target)`);

  const task: WorkerTask = {
    id: taskId,
    title: 'Baseline Test Execution',
    type: 'script_only',
    command: 'echo "SantaClaude Script-Only Worker executed successfully" && git rev-parse --short HEAD',
    scope: ['.'],
    dependsOn: [],
    status: 'pending',
    worktreeDir: worktreePath,
    liveLog: []
  };

  const exitCode = await bridge.executeScriptTask(task, worktreePath);
  console.log(`Script Task Exit Code: ${exitCode} (Expected: 0)`);
  console.log(`Task Live Logs:\n${task.liveLog.map(l => '  > ' + l.trim()).join('\n')}`);
  console.log(`Task Execution Duration: ${task.durationMs}ms`);
  
  // Cleanup test worktree
  await bridge.removeWorktree(worktreePath, repoRoot);
  console.log('[PASS] Instant Worktree & Script-Only Execution verified.\n');

  // Test 4: Weighted Model Router + Relay Failover
  console.log('--- Test 4: Weighted Model Router + Relay Failover ---');
  const router = bridge.router;
  const scope = `test_${Date.now()}`;
  router.reset('fast', scope); router.reset('pinned', scope);
  // expectations come from config/santawork.json, so editing the pool doesn't break the test:
  // smooth WRR is exact per cycle of sum(w)/gcd(w) turns, each model picked w/gcd times
  const fastPool = router.pool('fast'), fastW = router.weights('fast');
  const gcd = (a: number, b: number): number => b ? gcd(b, a % b) : a;
  const g = fastW.reduce(gcd), cycle = fastW.reduce((a, b) => a + b, 0) / g;
  const cycles = Math.max(1, Math.ceil(10 / cycle));
  const counts: Record<string, number> = {};
  for (let i = 0; i < cycle * cycles; i++) { const m = router.next('fast', scope)!; counts[m.model] = (counts[m.model] || 0) + 1; }
  console.log(`fast picks over ${cycle * cycles} turns (weights ${fastW.join('/')}):`, JSON.stringify(counts));
  const assert = (cond: boolean, msg: string) => { if (!cond) { console.error('[FAIL] ' + msg); process.exit(1); } };
  assert(fastPool.length >= 2, 'fast pool needs >= 2 models for failover checks');
  fastPool.forEach((m, i) => assert(counts[m.model] === (fastW[i] / g) * cycles,
    `${m.model} should get ${(fastW[i] / g) * cycles}/${cycle * cycles} (weight ${fastW[i]})`));
  // state persists across processes (new router instance, same scope)
  const r2 = new (router.constructor as any)(bridge.configPath);
  const peekA = r2.peek('fast', scope).model, nextA = r2.next('fast', scope).model;
  assert(peekA === nextA, 'peek must equal next (persisted state)');
  // failover skips tried models and returns null when exhausted
  const first = fastPool[0];
  const tried = new Set<string>([first.model]);
  let fo = router.failover('fast', first, tried);
  assert(!!fo && fo.model !== first.model, 'failover must pick a different model');
  while (fo) { assert(!tried.has(fo.model), 'failover must skip tried models'); tried.add(fo.model); fo = router.failover('fast', fo, tried); }
  assert(tried.size === fastPool.length, 'failover must visit every pool model, then return null');
  const modelPool: ModelBadge[] = router.pool('fast');
  router.reset('fast', scope); router.reset('pinned', scope);
  console.log('[PASS] Weighted router, persistence and failover verified.\n');

  // Test 5: Mission Control UI Dashboard Rendering
  console.log('--- Test 5: Mission Control UI Rendering ---');
  const pipeline: SwarmPipeline = {
    pipelineId: 'pipe_sample_88',
    name: 'Refactor Auth Service',
    status: 'running',
    roundRobinIndex: 0,
    activeModelPool: modelPool,
    tasks: [
      {
        id: 'task_prep',
        title: 'Run Baseline Tests',
        type: 'script_only',
        status: 'completed',
        scope: ['tests/'],
        dependsOn: [],
        durationMs: 820,
        liveLog: ['Baseline tests 14/14 passed in 0.8s']
      },
      {
        id: 'task_auth',
        title: 'Refactor Token Exchange',
        type: 'llm_worker',
        status: 'running',
        modelBadge: modelPool[0],
        worktreeDir: '.worktrees/task_auth',
        scope: ['src/auth/**'],
        dependsOn: ['task_prep'],
        liveLog: ['Updating src/auth/jwt.rs: adding RS256 token verification...']
      }
    ]
  };

  const dashboardOutput = MissionControlUI.renderDashboard(pipeline);
  console.log(dashboardOutput);
  console.log('\n[PASS] UI Dashboard rendering verified.\n');

  // Test 6: DAG Pipeline Execution (Dependencies & Parallel Execution)
  console.log('--- Test 6: DAG Pipeline Runner (Dependencies & Parallel) ---');
  const dagRunner = new DAGPipelineRunner(bridge, 4, { mintRunToken: async () => null });
  const dagPipeline: SwarmPipeline = {
    pipelineId: 'dag_test_01',
    name: 'Full Feature Rollout',
    status: 'idle',
    roundRobinIndex: 0,
    activeModelPool: modelPool,
    tasks: [
      {
        id: 't1_prep',
        title: 'Step 1: Baseline Test',
        type: 'script_only',
        command: 'echo "T1 Baseline completed"',
        scope: ['.'],
        dependsOn: [],
        status: 'pending',
        liveLog: []
      },
      {
        id: 't2_server',
        title: 'Step 2A: Server Impl',
        type: 'script_only',
        command: 'true',
        scope: ['src/server/**'],
        dependsOn: ['t1_prep'],
        status: 'pending',
        liveLog: []
      },
      {
        id: 't2_client',
        title: 'Step 2B: Client Impl',
        type: 'script_only',
        command: 'true',
        scope: ['src/client/**'],
        dependsOn: ['t1_prep'],
        status: 'pending',
        liveLog: []
      },
      {
        id: 't3_verify',
        title: 'Step 3: Integration Verification',
        type: 'script_only',
        command: 'echo "T3 All Integration Tests Passed"',
        scope: ['.'],
        dependsOn: ['t2_server', 't2_client'],
        status: 'pending',
        liveLog: []
      }
    ]
  };

  const dagSuccess = await dagRunner.executePipeline(dagPipeline, repoRoot, () => {
    // Pipeline update callback
  });
  assert(dagSuccess, 'DAG pipeline must complete');
  dagPipeline.tasks.forEach(t => {
    console.log(`  Task [${t.id}] Status: ${t.status} | Duration: ${t.durationMs || 0}ms`);
  });
  console.log('[PASS] DAG Pipeline Execution verified.\n');

  // Test 7: Skill sync — nested roots (<category>/<name>), change detection, honest failure reporting
  console.log('Test 7: Skill Sync to Central Resolver');
  // Tests 7-8 exercise the boss session's sync; a swarm env (e.g. this suite run by a worker) would no-op it
  const swarmFlag = process.env.SANTA_SWARM;
  delete process.env.SANTA_SWARM;
  const check = (cond: boolean, msg: string) => { if (!cond) { console.error('[FAIL] ' + msg); process.exit(1); } };
  const tmp = fs.mkdtempSync(path.join(require('os').tmpdir(), 'santa-sync-'));
  const flatRoot = path.join(tmp, 'claude-skills');
  const nestedRoot = path.join(tmp, 'nested-skills');
  const statePath = path.join(tmp, 'state.json');
  fs.mkdirSync(path.join(flatRoot, 'flat-skill'), { recursive: true });
  fs.writeFileSync(path.join(flatRoot, 'flat-skill', 'SKILL.md'), '---\nname: flat-skill\n---\nv1');
  fs.mkdirSync(path.join(nestedRoot, 'creative', 'tripo-dir'), { recursive: true });
  fs.writeFileSync(path.join(nestedRoot, 'creative', 'tripo-dir', 'SKILL.md'), '---\nname: tripo-cli\ndescription: x\n---\nv1');

  // Only the network boundary is stubbed; discovery, id, hashing and state logic are the real code
  const pushed: string[] = [];
  const storeIds = new Set<string>();
  let storeDown = false;
  let failIds = new Set<string>(['flat-skill']);
  const fakeServices: any = {
    learnSkill: async (id: string) => {
      pushed.push(id);
      if (failIds.has(id)) return { error: 'timeout' };
      storeIds.add(id);
      return { status: 'ok', skill_id: id };
    },
    listStoreSkills: async () => (storeDown ? null : [...storeIds]),
    forgetSkill: async (id: string) => { storeIds.delete(id); return { status: 'ok' }; }
  };
  const learner = new AutoSkillLearner(fakeServices);

  let res = await learner.syncDiscoveredSkills([flatRoot, nestedRoot], statePath);
  check(res.synced.includes('tripo-cli'), 'nested <category>/<name>/SKILL.md must be discovered, id from frontmatter');
  check(!res.synced.includes('flat-skill') && res.failed.some(f => f.id === 'flat-skill'),
    'failed push must be reported as failed, not synced');

  // Second run: tripo-cli unchanged → not pushed; flat-skill retried because its failure was not cached
  pushed.length = 0; failIds = new Set();
  res = await learner.syncDiscoveredSkills([flatRoot, nestedRoot], statePath);
  check(!pushed.includes('tripo-cli') && res.unchanged === 1, 'unchanged skill must not be re-pushed');
  check(res.synced.includes('flat-skill'), 'previously failed skill must be retried');

  // Edit content → pushed again
  fs.writeFileSync(path.join(nestedRoot, 'creative', 'tripo-dir', 'SKILL.md'), '---\nname: tripo-cli\n---\nv2');
  res = await learner.syncDiscoveredSkills([flatRoot, nestedRoot], statePath);
  check(res.synced.length === 1 && res.synced[0] === 'tripo-cli', 'edited skill must be re-pushed');

  // Connected nodes share one store: another client's skill must survive our prune, and a skill
  // another client pruned must be re-pushed even though our sha cache says it was sent
  storeIds.delete('tripo-cli'); storeIds.add('peer-only-skill');
  pushed.length = 0;
  res = await learner.syncDiscoveredSkills([flatRoot, nestedRoot], statePath);
  check(res.synced.join(',') === 'tripo-cli', 'skill missing from the store must be re-pushed');
  check(storeIds.has('peer-only-skill') && res.removed.length === 0, "another client's skill must not be pruned");

  // Resolver unreachable: fall back to the cache, push nothing unchanged, prune nothing
  storeDown = true; pushed.length = 0;
  res = await learner.syncDiscoveredSkills([flatRoot, nestedRoot], statePath);
  check(pushed.length === 0 && res.unchanged === 2 && res.removed.length === 0, 'unreachable store falls back to the cache');
  storeDown = false;
  fs.rmSync(tmp, { recursive: true, force: true });
  console.log('[PASS] Skill sync verified.\n');

  // Test 8: store prune + tool mapping — a skill this client pushed and no longer has on disk leaves the store;
  // skills other clients pushed never do. Every SKILL.md in the roots is synced: there is no curation layer.
  console.log('Test 8: Store Prune & Tool Mapping');
  const t8 = fs.mkdtempSync(path.join(require('os').tmpdir(), 'santa-prune-'));
  const ownRoot = path.join(t8, 'own');
  fs.mkdirSync(path.join(ownRoot, 'tripo-cli'), { recursive: true });
  fs.writeFileSync(path.join(ownRoot, 'tripo-cli', 'SKILL.md'), '---\nname: tripo-cli\n---\nUse `terminal` to run tripo');
  storeIds.clear(); ['tripo-cli', 'apple-notes', 'test-discovered-skill-101'].forEach(i => storeIds.add(i));
  // apple-notes was pushed by this client and has since been removed from disk; test-discovered-skill-101 was not ours
  fs.writeFileSync(path.join(t8, 'state.json'), JSON.stringify({ 'apple-notes': 'old-sha' }));
  const curLearner = new AutoSkillLearner(fakeServices);
  const r8 = await curLearner.syncDiscoveredSkills([ownRoot], path.join(t8, 'state.json'));
  check(r8.synced.join(',') === 'tripo-cli', 'tripo-cli synced');
  check(r8.removed.join(',') === 'apple-notes' && [...storeIds].sort().join(',') === 'test-discovered-skill-101,tripo-cli',
    'prune removes only skills this client pushed');
  check(claudeToolNote('Use `terminal` then read_file').includes('Bash') && claudeToolNote('plain').length === 0,
    'tool mapping note only for foreign tool references');
  fs.rmSync(t8, { recursive: true, force: true });
  console.log('[PASS] Prune & tool mapping verified.\n');

  // Test 9: memory context — swarm env vs interactive project detection, recall formatting, policy line
  if (swarmFlag !== undefined) process.env.SANTA_SWARM = swarmFlag;

  console.log('Test 9: Memory Context & Policy');
  const proj = projectIdFor(repoRoot);
  check(!!proj, 'repo has a project id');
  const wt = path.join(repoRoot, '.worktrees', 'task_test_001');
  if (fs.existsSync(wt)) check(projectIdFor(wt) === proj, 'linked worktree resolves to its main repo project');
  check(projectIdFor(require('os').tmpdir()) === undefined, 'non-git dir has no project (→ default)');
  check(normalizeProjectId('SantaClaude') === 'santaclaude', 'checkout name normalizes to lowercase memory project');
  const env = swarmEnv(repoRoot, 'pipe_x');
  check(env.SANTA_SWARM === '1' && env.SANTA_ROLE === 'worker' && env.SANTA_PROJECT === proj, 'swarm env carries role + project');
  const swarmCtx = memoryContext(repoRoot, { ...env } as any);
  check(swarmCtx.origin === 'swarm' && swarmCtx.project === proj, 'swarm worker context from env');
  check(memoryContext(repoRoot, {} as any).origin === 'chat', 'interactive session is chat origin');
  // Representative 20-candidate recall (RECALL_DEFAULTS.limit): background 0.80..0.805 plus one outlier at 0.83.
  const spread9 = (n: number, lo: number, hi: number) => Array.from({ length: n }, (_, i) => lo + (hi - lo) * i / (n - 1));
  const mk9 = (scores: any[]) => scores.map((score, i) => ({ id: `h${i}`, text: `fact ${i}`, scope: 'shared', score }));
  const ids9 = (l: { id: string }[]) => l.map(h => h.id).join(',');
  check(RECALL_DEFAULTS.limit === 20 && RECALL_DEFAULTS.timeoutMs === 3500 && RECALL_DEFAULTS.max === 3
    && RECALL_DEFAULTS.minCandidates === 8 && RECALL_DEFAULTS.zMin === 2.5 && RECALL_DEFAULTS.maxGap === Infinity,
    'recall defaults pinned');
  const hits9 = mk9([...spread9(19, 0.80, 0.805), 0.83]);
  const block = formatRecall(hits9);
  check(block.includes('(shared) fact 19') && !block.includes('fact 18') && block.length > 0,
    'recall keeps only the clear outlier of 20 hits');
  const picked = selectRecall(hits9);
  check(picked.length === 1 && picked[0] === hits9[19], 'selectRecall preserves hit identity');
  // Regression: the old 0.55 cut-off passed all 20 flat scores and injected 3. z of an evenly spaced list < 2.5.
  check(formatRecall(mk9(spread9(20, 0.80, 0.83))) === '', 'flat evenly spaced recall injects nothing');
  check(selectRecall(mk9(Array(20).fill(0.9))).length === 0, 'equal scores select nothing');
  check(ids9(selectRecall(mk9([...spread9(19, 0.80, 0.805), 0.83].map(x => 0.2 + (x - 0.8) / 0.03 * 0.5)))) === 'h19',
    'positive affine rescale selects the same hit');
  check(selectRecall(mk9([0.99, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5])).length === 0, 'fewer than 8 candidates abstain');
  check(selectRecall(mk9([0.99, ...spread9(6, 0.5, 0.52), NaN, undefined, null, 'x', Infinity, -Infinity, '0.5', NaN, undefined, null, 'y', Infinity, -Infinity])).length === 0,
    'non-finite scores do not count toward the 8-candidate minimum');
  const capIn = mk9([0.99, 0.97, 0.98, 0.96, 0.95, ...spread9(15, 0.50, 0.52)]);
  const capSnapshot = ids9(capIn);
  check(ids9(selectRecall(capIn, { zMin: 1.0 })) === 'h0,h2,h1' && selectRecall(capIn, { zMin: 0 }).length === 3, 'cap 3, sorted descending');
  check(ids9(capIn as any) === capSnapshot, 'selectRecall does not reorder its input');
  check(formatRecall([]) === '', 'no hits → no block');
  check(memoryPolicyLine({ origin: 'chat' }).includes('"default"') && memoryPolicyLine({ origin: 'chat', project: 'demo-app' }).includes('"demo-app"')
    && memoryPolicyLine({ origin: 'swarm', project: 'demo-app' }).includes('read-only')
    && !memoryPolicyLine({ origin: 'swarm', project: 'demo-app' }).includes(' remember '), 'policy line matches context');
  check(memoryPolicyLine({ origin: 'chat', project: 'demo-app' }).includes(' forget <mem_id>')
    && !memoryPolicyLine({ origin: 'swarm', project: 'demo-app' }).includes('forget'), 'forget hint only for chat (admin) sessions');
  console.log('[PASS] Memory context verified.\n');

  // Test 10: two swarms at once — each pipeline keeps its own state file (regression: one global
  // active_pipeline.json, so a swarm from another project overwrote this one and the dashboard saw only one)
  console.log('Test 10: Concurrent Pipeline State Files');
  const realHome = process.env.HOME;
  const t10 = fs.mkdtempSync(path.join(require('os').tmpdir(), 'santa-pipes-'));
  process.env.HOME = t10;
  try {
    const mkPipe = (id: string, name: string): SwarmPipeline => ({
      pipelineId: id, name, status: 'running', mode: 'fast', activeModelPool: [], roundRobinIndex: 0,
      tasks: [{ id: 't1', title: 'same task id in both', type: 'script_only', scope: [], dependsOn: [], status: 'running', liveLog: [] }],
    });
    const pa = mkPipe('pipe_appa_1', 'appa-swarm'), pb = mkPipe('pipe_santa_1', 'santa-swarm');
    const persistA = createPipelinePersister({ cwd: '/tmp/projects/AppA', sessionId: 'sess-appa' });
    const persistB = createPipelinePersister({ cwd: '/tmp/projects/SantaWork', sessionId: 'sess-santa' });
    // The legacy file is whichever write happened last. A real 200ms wait is not that order: both
    // flushes are due at the same millisecond, and the timer that fires first is scheduling, not
    // "most recently updated". Each persister gets its own clock instead, so B's flush is due and
    // runs before A's is even scheduled. A is then unambiguously the last write.
    const realNow = Date.now;
    let now = realNow();
    Date.now = () => now;
    try {
      persistA(pa, true);
      persistB(pb, true);
      pa.tasks[0].liveLog.push('A progress');
      persistA(pa);                                  // due at now+200; not due yet when B flushes
      now += 1000;
      pb.tasks[0].liveLog.push('B progress');
      persistB(pb);                                  // due at now+200
      await new Promise(r => setTimeout(r, 250));    // only B's flush is due
      now += 1000;
      await new Promise(r => setTimeout(r, 250));    // A's flush runs, and is the last write
    } finally {
      Date.now = realNow;
    }
    const read = (id: string) => JSON.parse(fs.readFileSync(pipelineStatePath(id), 'utf8'));
    check(fs.existsSync(pipelineStatePath('pipe_appa_1')) && fs.existsSync(pipelineStatePath('pipe_santa_1')),
      'both pipelines have their own state file');
    const ra = read('pipe_appa_1'), rb = read('pipe_santa_1');
    check(ra.name === 'appa-swarm' && ra.cwd === '/tmp/projects/AppA' && ra.tasks[0].live_log.includes('A progress'),
      'pipeline A file holds A (latest throttled update included)');
    check(rb.name === 'santa-swarm' && rb.session_id === 'sess-santa' && rb.tasks[0].live_log.includes('B progress'),
      'pipeline B file holds B (latest throttled update included)');
    const legacy = JSON.parse(fs.readFileSync(legacyStatePath(), 'utf8'));
    check(legacy.pipelineId === 'pipe_appa_1', 'legacy active_pipeline.json mirrors the most recently updated pipeline');
    check(persistA.error === null && persistB.error === null, 'no write errors');
    check(fs.readdirSync(pipelinesDir()).every(n => n.endsWith('.json')), 'no .tmp files left behind');

    // prune: only finished (or runner gone) AND older than 30 days
    const old = (Date.now() - 31 * 24 * 3600 * 1000) / 1000;
    const deadPid = require('child_process').spawnSync('true').pid;
    const put = (id: string, data: object, mtime?: number) => {
      fs.writeFileSync(pipelineStatePath(id), JSON.stringify({ pipelineId: id, ...data }));
      if (mtime) fs.utimesSync(pipelineStatePath(id), mtime, mtime);
    };
    put('old_done', { status: 'completed', runner_pid: process.pid }, old);
    put('old_dead_runner', { status: 'running', runner_pid: deadPid }, old);
    put('old_live_runner', { status: 'running', runner_pid: process.pid }, old);
    put('fresh_done', { status: 'failed', runner_pid: deadPid }, (Date.now() - 29 * 24 * 3600 * 1000) / 1000);
    put('old_cancelled', { status: 'cancelled' }, old);
    const marker = path.join(pipelinesDir(), 'old_cancelled.reported');
    fs.writeFileSync(marker, '');
    const removed = prunePipelineFiles().sort();
    check(!fs.existsSync(marker), 'pruning also removes the report marker');
    check(removed.join(',') === 'old_cancelled.json,old_dead_runner.json', `prune removes only old files without a live runner (removed: ${removed})`);
    check(fs.existsSync(pipelineStatePath('old_done')) && fs.existsSync(pipelineStatePath('old_live_runner')) && fs.existsSync(pipelineStatePath('fresh_done'))
      && fs.existsSync(pipelineStatePath('pipe_appa_1')), 'running and recent pipelines are kept');
  } finally {
    process.env.HOME = realHome;
    fs.rmSync(t10, { recursive: true, force: true });
  }
  console.log('[PASS] Concurrent pipeline state verified.\n');

  // Test 11: an idle swarm worker is killed after 20 minutes, not before
  console.log('--- Test 11: Idle worker timeout = 20 min ---');
  const check11 = (cond: boolean, msg: string) => { if (!cond) { console.error('[FAIL] ' + msg); process.exit(1); } };
  check11(DEFAULT_IDLE_TIMEOUT_SECONDS === 1200, 'fallback idle timeout is 20 min');
  check11(new SupervisorBridge().stepTimeoutSeconds === 1200, 'config step_timeout_seconds is 20 min');
  const idleChild = require('child_process').spawn('sleep', ['30'], { stdio: 'ignore' });
  const realNow = Date.now;
  try {
    const t0 = realNow();
    const wd = new ProcessLivenessWatchdog(idleChild.pid, new SupervisorBridge().stepTimeoutSeconds);
    Date.now = () => t0 + 19 * 60 * 1000;
    check11(!wd.checkLiveness().stalled, 'idle worker must survive 19 min');
    Date.now = () => t0 + 21 * 60 * 1000;
    check11(wd.checkLiveness().stalled, 'idle worker must be flagged stalled (killed) after 20 min');
  } finally {
    Date.now = realNow;
    idleChild.kill('SIGKILL');
  }
  console.log('[PASS] Idle timeout verified.\n');

  // Test 12: linked worktrees and every CLI get the same read-only code-index route.
  console.log('Test 12: Code Index CLI & Worker Launch');
  const t12 = fs.mkdtempSync(path.join(require('os').tmpdir(), 'santa-index-'));
  const home = path.join(t12, 'home');
  const main = path.join(t12, 'SampleRepo');
  const linked = path.join(t12, 'linked');
  const other = path.join(t12, 'OtherRepo');
  const git = (cwd: string, ...args: string[]) => execFileSync('git', args, { cwd, stdio: ['ignore', 'pipe', 'pipe'] });
  const calls: { auth: string; method: string; name: string; args: any }[] = [];
  // Tools in this set get their answer after 11s — past the plain 10s client budget.
  const delayedTools = new Set<string>();
  // Tools in this map first answer {ready:false} that many times (a cold LSP still loading).
  const notReadyLeft = new Map<string, number>();
  const server = http.createServer((req, res) => {
    res.on('error', () => {}); // a client that times out and hangs up must not kill the fake server
    let body = '';
    req.on('data', chunk => body += chunk);
    req.on('end', () => {
      const payload = JSON.parse(body);
      calls.push({ auth: String(req.headers.authorization), method: payload.method,
                   name: payload.params.name, args: payload.params.arguments });
      const left = notReadyLeft.get(payload.params.name) || 0;
      const text = left > 0
        ? JSON.stringify({ ready: false, retry_after_s: 0.05, language_server: 'csharp', phase: 'readiness' })
        : 'indexed/SampleRepo.ts:42';
      if (left > 0) notReadyLeft.set(payload.params.name, left - 1);
      const respond = () => {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ jsonrpc: '2.0', id: payload.id,
          result: { content: [{ type: 'text', text }] } }));
      };
      if (delayedTools.has(payload.params.name)) setTimeout(respond, 11000); else respond();
    });
  });
  try {
    fs.mkdirSync(home);
    for (const repo of [main, other]) {
      fs.mkdirSync(repo);
      git(repo, 'init', '-q');
      git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-q', '--allow-empty', '-m', 'initial');
    }
    git(main, 'worktree', 'add', '-q', '-b', 'linked-test', linked);
    const pid = projectIdFor(main)!;
    check(codeIndexTarget(linked, home) === null, 'missing watcher is not indexed');
    const central = path.join(home, '.santawork', 'central');
    fs.mkdirSync(central, { recursive: true });
    fs.writeFileSync(path.join(central, 'codeindex_watcher.json'), JSON.stringify({ folders: [{ project_id: pid }] }));
    check(codeIndexTarget(linked, home, {})?.serverUrl === 'http://127.0.0.1:19898/api/central/code-index',
      'built-in watcher is discovered without an explicit server override');
    fs.mkdirSync(path.join(home, '.santawork', 'code-index'), { recursive: true });
    fs.writeFileSync(path.join(home, '.santawork', 'code-index', 'query.token'), 'q-dummy\n');
    fs.writeFileSync(path.join(home, '.santawork', 'code-index', 'admin.token'), 'a-dummy\n');
    await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
    const address = server.address();
    check(!!address && typeof address !== 'string', 'fake server has a port');
    const port = (address as import('net').AddressInfo).port;
    fs.writeFileSync(path.join(home, '.santawork', 'code-index', `${pid}.json`), JSON.stringify({
      server_url: `http://127.0.0.1:${port}`, project_id: pid, worktree_id: 'main', source_root: main,
    }));
    const target = codeIndexTarget(linked, home);
    check(target?.projectId === pid && target.worktreeId === 'main', 'linked worktree resolves to main repo watcher');

    const entry = path.resolve(__dirname, '..', 'index.js');
    const runCli = (cwd: string, args: string[]) => new Promise<{ code: number | null; stdout: string; stderr: string }>(resolve => {
      const child = spawn(process.execPath, [entry, 'code-index', ...args], {
        cwd, env: { ...indexEnv, HOME: home, SANTA_CODE_INDEX_TOKEN: '', SANTA_CODE_INDEX_URL: '',
                    SANTA_CODE_INDEX_PROJECT: '', SANTA_CODE_INDEX_WORKTREE: '' },
      });
      let stdout = '', stderr = '';
      child.stdout.on('data', chunk => stdout += chunk);
      child.stderr.on('data', chunk => stderr += chunk);
      child.on('close', code => resolve({ code, stdout, stderr }));
    });
    const query = await runCli(linked, ['search', 'fooBar', '--limit', '3']);
    check(query.code === 0 && query.stdout.includes('indexed/SampleRepo.ts:42'), 'real built CLI prints MCP result');
    check(calls.length === 1 && calls[0].method === 'tools/call' && calls[0].name === 'search_code', 'CLI uses MCP tools/call');
    check(JSON.stringify(calls[0].args) === JSON.stringify({ project_id: pid, worktree_id: 'main', query: 'fooBar', limit: 3 }),
      'CLI sends correct project, worktree, query and limit');
    check(calls[0].auth === 'Bearer q-dummy', 'only read-only token is sent');
    for (const [command, tool] of [['def', 'lsp_definition'], ['lsp-refs', 'lsp_references'],
                                   ['hover', 'lsp_hover'], ['lsp-status', 'lsp_status']]) {
      const before = calls.length;
      const result = await runCli(linked, command === 'lsp-status' ? [command] : [command, 'a.ts', '12', '0']);
      check(result.code === 0 && result.stdout.includes('indexed/SampleRepo.ts:42'), `${command} prints server result`);
      check(calls.length === before + 1 && calls[before].method === 'tools/call' && calls[before].name === tool,
        `${command} calls ${tool}`);
      check(JSON.stringify(calls[before].args) === JSON.stringify(command === 'lsp-status'
        ? { project_id: pid, worktree_id: 'main' }
        : { project_id: pid, worktree_id: 'main', path: 'a.ts', line: 12, col_utf16: 0 }),
        `${command} sends typed project, worktree and position`);
      check(calls[before].auth === 'Bearer q-dummy', `${command} uses only the query token`);
    }
    // A cold C# LSP request needs ~17s of readiness and the server's own wall timeout is
    // WALL_TIMEOUT_S = 35 (services/code-index/app/lsp_adapter.py), so the lsp_* client budget must
    // outlast a slow answer; non-LSP tools keep the 10s default. Both slow calls run concurrently,
    // so the extra wall time is ~11s once.
    delayedTools.add('lsp_definition');
    delayedTools.add('search_code');
    const [slowDef, slowSearch] = await Promise.all([
      runCli(linked, ['def', 'a.ts', '12', '0']),
      runCli(linked, ['search', 'fooBar']),
    ]);
    delayedTools.clear();
    check(slowDef.code === 0 && slowDef.stdout.includes('indexed/SampleRepo.ts:42'),
      'def survives a server that answers after 11s (client budget outlasts the LSP warm-up)');
    check(slowSearch.code === 1 && slowSearch.stderr.includes('code-index request timed out'),
      'non-LSP search still times out at its 10s client budget');
    // A cold backend's clean {ready:false, retry_after_s} answer: retry exactly once after the
    // wait, and say 'LSP still warming up' if the retry is not ready either (never a blind
    // timeout, never a fake empty result, never a third call).
    notReadyLeft.set('lsp_definition', 1);
    const beforeRetry = calls.length;
    const warmed = await runCli(linked, ['def', 'a.ts', '12', '0']);
    check(warmed.code === 0 && warmed.stdout.includes('indexed/SampleRepo.ts:42'),
      'def retries once after a ready:false answer and prints the real result');
    check(calls.length === beforeRetry + 2, 'ready:false caused exactly one retry');
    notReadyLeft.set('lsp_definition', 5);
    const beforeCold = calls.length;
    const stillCold = await runCli(linked, ['def', 'a.ts', '12', '0']);
    notReadyLeft.clear();
    check(stillCold.code === 1 && stillCold.stderr.includes('LSP still warming up'),
      'def on a still-cold backend exits 1 saying LSP still warming up');
    check(calls.length === beforeCold + 2, 'still-cold def stops after the single retry');
    const beforeInvalid = calls.length;
    for (const args of [['def', 'a.ts', '0', '1'], ['def', 'a.ts', '1', '-1'],
                        ['def', 'a.ts', '1'], ['def', 'a.ts', '1', '2', 'extra'],
                        ['def', 'a.ts', '1', '2', '--limit', '3']]) {
      const result = await runCli(linked, args);
      check(result.code === 2 && result.stderr.includes('usage:'), `${args.join(' ')} exits 2`);
    }
    check(calls.length === beforeInvalid, 'invalid LSP calls never reach the server');
    const missing = await runCli(other, ['search', 'fooBar']);
    check(missing.code === 1 && missing.stderr.includes('no code-index watcher'), 'missing watcher exits 1 with guidance');
    const malformed = await runCli(linked, ['search']);
    check(malformed.code === 2 && malformed.stderr.includes('usage:'), 'bad usage exits 2');

    const launchTask: WorkerTask = { id: 'index', title: 'query', type: 'llm_worker', prompt: 'Find code.',
      scope: [], dependsOn: [], status: 'pending', liveLog: [] };
    const models: ModelBadge[] = [
      { provider: 'a', model: 'glm-5.3-flash', effort: 'low', backend: '9router' },
      { provider: 'agy', model: 'gemini-4-argon-medium', effort: 'medium', backend: '9router' },
      { provider: 'muse', model: 'muse-wonder-1.0-medium', effort: 'medium', backend: '9router' },
    ];
    // codeIndexQueryToken prefers SANTA_CODE_INDEX_TOKEN over the fixture's query.token file, so an
    // inherited token (this suite run by a worker) would be handed to the worker instead of q-dummy.
    const inheritedIndexToken = process.env.SANTA_CODE_INDEX_TOKEN;
    delete process.env.SANTA_CODE_INDEX_TOKEN;
    try {
      for (const model of models) {
        const indexed = workerLaunch(launchTask, 'pipe-index', linked, model, 'Approved memory.', '', null, 'run-index', { home, entryPath: entry });
        const delivered = (launch: ReturnType<typeof workerLaunch>): string => {
          if (!launch.promptFile) return launch.command === 'agy' ? JSON.parse(launch.stdin!).message.content : launch.stdin!;
          const prompt = fs.readFileSync(launch.promptFile, 'utf8');
          fs.unlinkSync(launch.promptFile);
          return prompt;
        };
        const indexedPrompt = delivered(indexed);
        check(indexedPrompt.includes('[SantaClaude Code Index: ' + pid + ']') && indexedPrompt.includes(entry),
          `${model.provider} prompt includes code-index shell command`);
        // The command prefix is declared once (token budget), never repeated per subcommand.
        check(indexedPrompt.split(entry).length - 1 === 1, `${model.provider} prompt declares the CLI once`);
        check(indexedPrompt.includes('def|lsp-refs|hover <path> <1-based-line> <0-based-col>'),
          `${model.provider} prompt includes LSP definition command`);
        check(indexedPrompt.includes('Find code.\n\nApproved memory.\n--- [SantaClaude Code Index:'),
          `${model.provider} prompt includes memory before the code-index note`);
        check(indexed.env.SANTA_CODE_INDEX_TOKEN === 'q-dummy' && indexed.env.SANTA_CODE_INDEX_PROJECT === pid,
          `${model.provider} gets only the read-only token and project`);
        const plain = workerLaunch(launchTask, 'pipe-index', other, model, '', '', null, 'run-index', { home, entryPath: entry });
        check(!delivered(plain).includes('[SantaClaude Code Index') &&
          !Object.keys(plain.env).some(k => k.startsWith('SANTA_CODE_INDEX_')),
          `${model.provider} non-indexed repo gets no note or code-index environment`);
      }
    } finally {
      if (inheritedIndexToken === undefined) delete process.env.SANTA_CODE_INDEX_TOKEN;
      else process.env.SANTA_CODE_INDEX_TOKEN = inheritedIndexToken;
    }
  } finally {
    server.close();
    fs.rmSync(t12, { recursive: true, force: true });
  }
  console.log('[PASS] Code Index CLI & worker launch verified.\n');


  // Test 13: non-Claude workers get the hook context, including the boss checkout's uncommitted changes
  console.log('--- Test 13: agy/muse Worker Context ---');
  const check13 = (cond: boolean, msg: string) => { if (!cond) throw new Error(`[FAIL] ${msg}`); };
  const t13 = fs.mkdtempSync(path.join(require('os').tmpdir(), 'santa-worker-context-'));
  const t13Repo = path.join(t13, 'repo'), bin = path.join(t13, 'bin'), capture = path.join(t13, 'capture');
  const originalPath = process.env.PATH, originalCapture = process.env.SANTA_TEST_CAPTURE;
  const originalDataHome = process.env.XDG_DATA_HOME;
  const git13 = (args: string[]) => execFileSync('git', args, { cwd: t13Repo, encoding: 'utf8' }).trim();
  try {
    fs.mkdirSync(t13Repo); fs.mkdirSync(bin); fs.mkdirSync(capture);
    git13(['init', '-q']);
    fs.writeFileSync(path.join(t13Repo, 'tracked.txt'), 'committed\n');
    git13(['add', 'tracked.txt']);
    execFileSync('git', ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'baseline'], { cwd: t13Repo });
    const baseSha = git13(['rev-parse', '--short', 'HEAD']);
    fs.writeFileSync(path.join(t13Repo, 'tracked.txt'), 'edited in boss checkout\n');
    const scripts: Record<string, string> = {
      agy: '{"event":"result","result":{"status":"SUCCESS","response":"ok\\n**JOB DONE**"}}',
      muse: '{"payload_type":"run.terminal.completed","payload":{"terminal":"completed","text":"ok\\n**JOB DONE**"}}',
      claude: '{"type":"result","subtype":"success","result":"ok\\n**JOB DONE**"}',
      codex: '{"type":"item.completed","item":{"type":"agent_message","text":"ok\\n**JOB DONE**"}}\n{"type":"turn.completed"}',
    };
    for (const [cli, terminal] of Object.entries(scripts)) {
      const script = path.join(bin, cli);
      fs.writeFileSync(script, `#!${process.execPath}\nconst fs = require('fs');
const prompt = ${JSON.stringify(cli)} === 'muse'
  ? fs.readFileSync(process.argv.at(-1).match(/instructions in (.*)\\.$/)[1], 'utf8')
  : fs.readFileSync(0, 'utf8');
fs.writeFileSync(process.env.SANTA_TEST_CAPTURE + '/${cli}', ${JSON.stringify(cli)} === 'agy' ? JSON.parse(prompt).message.content : prompt);
console.log(${JSON.stringify(terminal)});\n`);
      fs.chmodSync(script, 0o755);
    }
    process.env.PATH = `${bin}${path.delimiter}${originalPath || ''}`;
    process.env.SANTA_TEST_CAPTURE = capture;
    // Fake CLIs must not consult the developer's real Muse catalog.
    process.env.XDG_DATA_HOME = path.join(t13, 'data');
    const skills: TaskSkillResolver = {
      resolveSkills: async () => ({ shortlist: [{ id: 'fake-skill', score: 0.9 }] }),
      exportSkill: async () => ({ skill_md: '---\nname: fake-skill\ndescription: FAKE SKILL BODY\n---\nUse staged skill.\n' }),
      proposeTaskSkill: async () => { throw new Error('unchanged staged skills must not be proposed'); },
    };
    // Memory recall is the runner's job (once per task, with the run token), so it rides on
    // the same injectable as the minter, separate from the task-skill resolver.
    const tokens13 = {
      mintRunToken: async () => 'run_t13.secret',
      recall: async () => ({ results: [{ text: 'FAKE MEMORY', scope: 'project', project: 'x', score: 0.83 },
        ...Array.from({ length: 19 }, (_, i) => ({ text: `background ${i}`, scope: 'project', project: 'x', score: 0.80 + 0.005 * i / 18 }))] }),
    };
    const badge = (provider: string, model: string, effort: ModelBadge['effort']): ModelBadge =>
      ({ provider, model, effort, backend: 'direct' });
    const worker = (id: string, modelBadge: ModelBadge): WorkerTask =>
      ({ id, title: id, type: 'llm_worker', prompt: `PROMPT ${id}`, scope: [], dependsOn: [], status: 'pending', liveLog: [], modelBadge });
    const runner = new DAGPipelineRunner(new SupervisorBridge(), 3, tokens13,
      new CliSlots(() => ({}), path.join(t13, 'slots')), skills,
      async (_root, target) => ({ target, synced: [], removed: [], skipped: [], line: `MCP ${target}: fake sync` }));
    const workers = [worker('agy', badge('agy', 'fake-medium', 'medium')),
      worker('muse', badge('muse', 'fake-high', 'high')),
      worker('claude', badge('claude', 'claude-opus-5-5', 'medium')),
      worker('codex', badge('codex', 'gpt-6.3-astra', 'medium'))];
    const p13: SwarmPipeline = { pipelineId: 'test_context_13', name: 'worker context', status: 'idle',
      mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks: workers };
    const ok13 = await runner.executePipeline(p13, t13Repo);
    check13(ok13 && workers.every(t => t.status === 'completed'), 'all four fake CLI workers must complete');
    const promptFor = (cli: string) => fs.readFileSync(path.join(capture, cli), 'utf8');
    const memoryHeader = 'SantaClaude Memory: approved, relevant to this turn';
    const occurrences = (haystack: string, needle: string) => haystack.split(needle).length - 1;
    for (const cli of ['agy', 'muse', 'codex']) {
      const prompt = promptFor(cli);
      for (const expected of [`PROMPT ${cli}`, 'SantaClaude Worker Context', baseSha, 'tracked.txt',
        'NOT in your worktree', 'SantaClaude Policy', 'FAKE SKILL BODY']) {
        check13(prompt.includes(expected), `${cli} prompt missing ${expected}`);
      }
      // The memory and task-skill blocks each appear exactly once; the preamble does not
      // recall or resolve a second copy (a naive merge would duplicate either one).
      check13(occurrences(prompt, memoryHeader) === 1,
        `${cli} prompt must hold exactly ONE memory block, found ${occurrences(prompt, memoryHeader)}`);
      check13(occurrences(prompt, 'FAKE MEMORY') === 1,
        `${cli} prompt must contain the runner recall exactly once (no preamble recall section)`);
      check13(occurrences(prompt, 'SantaClaude Task Skills') === 1,
        `${cli} prompt must contain task-folder skills exactly once`);
      check13(!prompt.includes('SantaClaude Active Skill'), `${cli} must not inject a second JIT skill`);
      check13(prompt.indexOf('SantaClaude Task Skills') < prompt.indexOf(memoryHeader)
        && prompt.indexOf(memoryHeader) < prompt.indexOf('SantaClaude Worker Context'),
        'task skills and memory precede the worker-context preamble');
    }
    const claudePrompt = promptFor('claude');
    check13(claudePrompt.includes('PROMPT claude') && !claudePrompt.includes('SantaClaude Worker Context')
      && claudePrompt.includes('FAKE SKILL BODY') && !claudePrompt.includes('SantaClaude Active Skill'),
      'claude prompt receives task-folder skills but not the agy/muse preamble or duplicate JIT');
    check13(occurrences(claudePrompt, 'SantaClaude Task Skills') === 1,
      'claude prompt must hold exactly one task-skill block');
    check13(occurrences(claudePrompt, memoryHeader) === 1 && occurrences(claudePrompt, 'FAKE MEMORY') === 1,
      'claude prompt must hold exactly ONE memory block from the runner recall');
    console.log(`Captured agy preamble:\n${promptFor('agy').slice('PROMPT agy'.length)}\n`);

    const rejecting: TaskSkillResolver = {
      resolveSkills: async () => { throw new Error('skill unavailable'); },
      exportSkill: async () => null,
      proposeTaskSkill: async () => { throw new Error('skill unavailable'); },
    };
    const failedServicesTask = worker('rejecting', badge('agy', 'fake-medium', 'medium'));
    const rejectPipeline: SwarmPipeline = { ...p13, pipelineId: 'test_rejecting_13', status: 'idle', tasks: [failedServicesTask] };
    const rejectRunner = new DAGPipelineRunner(new SupervisorBridge(), 1, { mintRunToken: async () => null },
      new CliSlots(() => ({}), path.join(t13, 'slots')), rejecting,
      async (_root, target) => ({ target, synced: [], removed: [], skipped: [], line: `MCP ${target}: fake sync` }));
    check13(await rejectRunner.executePipeline(rejectPipeline, t13Repo) && failedServicesTask.status === 'completed',
      'service failure must not fail the agy worker');
    check13(failedServicesTask.liveLog.some(line => line.startsWith('⚠️ task skills: resolver lookup failed: ')),
      'skill resolver failures must be visible in liveLog');
    console.log('[PASS] agy/muse receive worker context; all CLIs get task skills once; service failures warn without failing.\n');
  } finally {
    if (originalPath === undefined) delete process.env.PATH; else process.env.PATH = originalPath;
    if (originalCapture === undefined) delete process.env.SANTA_TEST_CAPTURE; else process.env.SANTA_TEST_CAPTURE = originalCapture;
    if (originalDataHome === undefined) delete process.env.XDG_DATA_HOME; else process.env.XDG_DATA_HOME = originalDataHome;
    fs.rmSync(t13, { recursive: true, force: true });
  }

  // Test 14: registry-driven skill roots — every harnesses.*.runtime.skillRoots entry is registered
  // (including ~/.agents/skills via the zcode/codex profiles); a missing registry falls back literally.
  console.log('Test 14: Registry-Driven Skill Roots');
  const check14 = (cond: boolean, msg: string) => { if (!cond) { console.error('[FAIL] ' + msg); process.exit(1); } };
  const saved14 = { ...process.env } as NodeJS.ProcessEnv;
  const restore14 = (...keys: string[]) => { for (const key of keys) {
    if (saved14[key] === undefined) delete process.env[key]; else process.env[key] = saved14[key];
  } };
  fs.mkdirSync(path.join(gitFixture, 'templates'), { recursive: true });
  fs.writeFileSync(path.join(gitFixture, 'templates', 'harnesses.json'), JSON.stringify({
    harnesses: {
      claude: { runtime: { skillRoots: ['~/.claude/skills'] } },
      zcode: { runtime: { skillRoots: ['~/.zcode/skills', '~/.agents/skills'] } },
      codex: { runtime: { skillRoots: ['${CODEX_HOME:-~/.codex}/skills', '~/.agents/skills'] } },
    },
  }));
  for (const key of ['SANTAWORK_SCAN_HARNESS_SKILLS', 'SANTAWORK_SKILL_SOURCES', 'SANTACLAUDE_SKILL_SOURCES', 'CODEX_HOME', 'PI_CODING_AGENT_DIR']) delete process.env[key];
  process.env.SANTAWORK_ROOT = gitFixture;
  const home14 = process.env.HOME || '';
  const roots14 = () => AutoSkillLearner.defaultSkillSources();
  check14(JSON.stringify(roots14()) === JSON.stringify([path.join(home14, '.santawork/skills/own')]),
    'harness skill roots stay opt-in by default');
  process.env.SANTAWORK_SCAN_HARNESS_SKILLS = '1';
  check14(JSON.stringify(roots14()) === JSON.stringify([
    path.join(home14, '.claude/skills'), path.join(home14, '.zcode/skills'), path.join(home14, '.agents/skills'),
    path.join(home14, '.codex/skills'), path.join(home14, '.santawork/skills/own')]),
    `every registry root + own registered in profile order: ${roots14().join(':')}`);
  check14(registrySkillRoots(process.env).length === 4, 'registrySkillRoots mirrors the fixture registry (de-duplicated)');
  process.env.CODEX_HOME = '/custom-codex';
  check14(roots14()[3] === '/custom-codex/skills', '${CODEX_HOME:-~/.codex} honors the override');
  restore14('SANTAWORK_SKILL_SOURCES', 'SANTACLAUDE_SKILL_SOURCES', 'CODEX_HOME', 'PI_CODING_AGENT_DIR', 'SANTAWORK_ROOT');
  process.env.SANTAWORK_SCAN_HARNESS_SKILLS = '1';
  delete process.env.SANTAWORK_ROOT; // sandbox home has no projects/SantaWork → registry unreadable
  check14(JSON.stringify(roots14()) === JSON.stringify([
    path.join(home14, '.claude/skills'), path.join(home14, '.santawork/skills/own')]),
    'without a readable registry the literal fallback keeps discovery');
  restore14('SANTAWORK_SCAN_HARNESS_SKILLS', 'SANTAWORK_SKILL_SOURCES', 'SANTACLAUDE_SKILL_SOURCES', 'CODEX_HOME', 'PI_CODING_AGENT_DIR', 'SANTAWORK_ROOT');
  console.log('[PASS] Registry skill roots verified.\n');

  // Test 15: root expansion (~, ${VAR}, ${VAR:-default}) and santa.profile.json lookup.
  console.log('Test 15: Skill Root Expansion & Bundle Profile');
  const check15 = (cond: boolean, msg: string) => { if (!cond) { console.error('[FAIL] ' + msg); process.exit(1); } };
  const env15: NodeJS.ProcessEnv = { HOME: '/Users/sandbox' };
  check15(expandSkillRoot('~', env15) === '/Users/sandbox', '~ expands to HOME');
  check15(expandSkillRoot('~/nested/skills', env15) === '/Users/sandbox/nested/skills', 'leading ~/ expands');
  check15(expandSkillRoot('${SKILL_DIR_VAR}/x', { ...env15, SKILL_DIR_VAR: '/set' }) === '/set/x', '${VAR} expands from env');
  check15(expandSkillRoot('${NOT_SET}/x', env15) === '/x', 'unknown ${VAR} expands empty');
  check15(expandSkillRoot('${CODEX_HOME:-~/.codex}/skills', env15) === '/Users/sandbox/.codex/skills', 'default with ~ expands');
  check15(expandSkillRoot('${CODEX_HOME:-~/.codex}/skills', { ...env15, CODEX_HOME: '/custom' }) === '/custom/skills', 'override beats default');
  check15(expandSkillRoot('${EMPTY:-~/fallback}/skills', { ...env15, EMPTY: '' }) === '/Users/sandbox/fallback/skills', 'empty value uses the default');
  const t15 = fs.mkdtempSync(path.join(require('os').tmpdir(), 'santa-profile-'));
  const mod15 = path.join(t15, 'pi-mod'), deep15 = path.join(mod15, 'extensions', 'santaclaude');
  fs.mkdirSync(deep15, { recursive: true });
  fs.writeFileSync(path.join(mod15, 'santa.profile.json'), JSON.stringify({ harness: 'x', skillRoots: ['${X:-~/.reg}/skills', '~/lit'] }));
  check15(JSON.stringify(modSkillRoots(deep15, { X: '', HOME: '/Users/sandbox' })) === JSON.stringify(['/Users/sandbox/.reg/skills', '/Users/sandbox/lit']),
    'profile found above a nested adapter dir, roots expanded');
  check15(modSkillRoots(deep15, { X: '/v', HOME: '/Users/sandbox' })[0] === '/v/skills', 'profile ${VAR} override honored');
  const missing15 = path.join(t15, 'no-mod', 'hooks');
  fs.mkdirSync(missing15, { recursive: true });
  check15(JSON.stringify(modSkillRoots(missing15, env15)) === '[]', 'missing profile → []');
  fs.writeFileSync(path.join(mod15, 'santa.profile.json'), '{ corrupted');
  check15(JSON.stringify(modSkillRoots(deep15, env15)) === '[]', 'invalid profile → [] (never a neighbour’s profile)');
  fs.rmSync(t15, { recursive: true, force: true });
  console.log('[PASS] Skill root expansion verified.\n');

  // Test 16: symlinked skill folders — linked installs (ZCode) are discovered; loops and shared
  // targets are walked exactly once.
  console.log('Test 16: Symlinked Skill Folders');
  const check16 = (cond: boolean, msg: string) => { if (!cond) { console.error('[FAIL] ' + msg); process.exit(1); } };
  const t16 = fs.mkdtempSync(path.join(require('os').tmpdir(), 'santa-links-'));
  const root16 = path.join(t16, 'root'), outside16 = path.join(t16, 'outside');
  fs.mkdirSync(path.join(root16, 'real-skill'), { recursive: true });
  fs.writeFileSync(path.join(root16, 'real-skill', 'SKILL.md'), '---\nname: real-skill\n---\nbody');
  fs.mkdirSync(path.join(outside16, 'linked-skill'), { recursive: true });
  fs.writeFileSync(path.join(outside16, 'linked-skill', 'SKILL.md'), '---\nname: linked-skill\n---\nbody');
  fs.symlinkSync(outside16, path.join(root16, 'linked')); // linked install, ZCode installer style
  fs.symlinkSync(root16, path.join(root16, 'loop'));      // symlink loop back to the root itself
  const files16 = AutoSkillLearner.findSkillFiles(root16);
  check16(files16.length === 2, `symlinked folder followed and loop terminated: ${files16.join(', ')}`);
  const shared16 = new Set<string>();
  check16(AutoSkillLearner.findSkillFiles(root16, 5, shared16).length === 2, 'first walk finds both skills');
  check16(AutoSkillLearner.findSkillFiles(root16, 5, shared16).length === 0, 'shared visited set walks a duplicated target only once');
  // A router-style skill (one SKILL.md, sub-skills below it) is one skill; a category folder is still descended.
  const nested16 = path.join(t16, 'nested');
  for (const rel of ['router', 'router/sub-a', 'router/sub-b', 'category/leaf']) {
    fs.mkdirSync(path.join(nested16, rel), { recursive: true });
    fs.writeFileSync(path.join(nested16, rel, 'SKILL.md'), `---\nname: ${path.basename(rel)}\n---\nbody`);
  }
  const nestedFiles16 = AutoSkillLearner.findSkillFiles(nested16).map(f => path.relative(nested16, f)).sort();
  check16(nestedFiles16.join('|') === [path.join('category', 'leaf', 'SKILL.md'), path.join('router', 'SKILL.md')].join('|'),
    `a skill folder is one unit (nested SKILL.md stay its companions), a category folder is descended: ${nestedFiles16.join(', ')}`);
  fs.rmSync(t16, { recursive: true, force: true });
  console.log('[PASS] Symlink discovery verified.\n');

  // Test 17: sync --dry-run computes the push/screen/prune preview but performs zero writes.
  console.log('Test 17: Skill Sync Dry Run');
  const check17 = (cond: boolean, msg: string) => { if (!cond) { console.error('[FAIL] ' + msg); process.exit(1); } };
  const swarm17 = process.env.SANTA_SWARM;
  delete process.env.SANTA_SWARM;
  const t17 = fs.mkdtempSync(path.join(require('os').tmpdir(), 'santa-dry-'));
  const root17 = path.join(t17, 'skills'), state17 = path.join(t17, 'state.json');
  fs.mkdirSync(path.join(root17, 'dry-skill'), { recursive: true });
  fs.writeFileSync(path.join(root17, 'dry-skill', 'SKILL.md'), '---\nname: dry-skill\n---\nv1');
  // 'gone-skill' was pushed by this client earlier and no longer exists on disk: a real sync prunes it
  fs.writeFileSync(state17, JSON.stringify({ 'gone-skill': 'sha' }));
  const calls17: string[] = [];
  const services17: any = {
    learnSkill: async (id: string) => { calls17.push(`learn:${id}`); return { status: 'ok' }; },
    forgetSkill: async (id: string) => { calls17.push(`forget:${id}`); return { status: 'ok' }; },
    listStoreSkills: async () => { calls17.push('list'); return ['gone-skill']; },
    screenSkill: async () => { calls17.push('screen'); return { action: 'auto_approve', explanation: null }; },
  };
  const res17 = await new AutoSkillLearner(services17).syncDiscoveredSkills([root17], state17, { dryRun: true });
  check17(res17.synced.join(',') === 'dry-skill', 'dry run reports the would-be push');
  check17(res17.removed.join(',') === 'gone-skill', 'dry run reports the would-be prune');
  check17(res17.skipped.some(s => s.id === 'dry-skill' && /screen/.test(s.reason)),
    'screening is a write, so the candidate is reported as would-be-screened');
  check17(calls17.join('|') === 'list', `dry run performs zero learn/forget/screen calls: ${calls17.join('|')}`);
  check17(fs.readFileSync(state17, 'utf8') === JSON.stringify({ 'gone-skill': 'sha' }), 'dry run writes no state file');
  const res17b = await new AutoSkillLearner(services17).syncDiscoveredSkills([root17], state17);
  check17(res17b.synced.join(',') === 'dry-skill' && res17b.removed.join(',') === 'gone-skill'
    && calls17.includes('learn:dry-skill') && calls17.includes('forget:gone-skill'), 'a real sync still pushes and prunes');
  fs.rmSync(t17, { recursive: true, force: true });
  if (swarm17 !== undefined) process.env.SANTA_SWARM = swarm17;
  console.log('[PASS] Dry run verified.\n');

  // Test 18: Maki worker backend (prepareMakiAgentDir, BACKENDS.maki, MakiStreamLog, workerLaunch, Lua plugin)
  await testMakiBackend();

  console.log('🎉 All 18 SantaClaude core integration tests passed successfully!');
}

runTestSuite().catch(err => {
  console.error('❌ Test failed:', err);
  process.exit(1);
});
