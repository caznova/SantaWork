#!/usr/bin/env node
'use strict';

/**
 * Automated Verification Suite for SantaClaude Antigravity Harness Adapter (`mods/antigravity-mod/`).
 *
 * Exercises every Hook (`SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `Stop`),
 * `SANTA_SWARM=1` worker mode, all 13 `santa-*` skills, and the `mission_control` Sidecar UI
 * against isolated ephemeral mock servers and temporary directories — never touching SantaClaude
 * Core files or real `~/.santawork` / `~/.gemini` state.
 */

const assert = require('node:assert/strict');
const { execFileSync, spawn, spawnSync } = require('node:child_process');
const crypto = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { pathToFileURL } = require('node:url');

const AGY_MOD_ROOT = path.resolve(__dirname, '..');
const SANTA_ROOT = path.resolve(AGY_MOD_ROOT, '../..');
const ADAPTER_PATH = path.join(AGY_MOD_ROOT, 'hooks', 'adapter.cjs');
const SIDECAR_MAIN = path.join(AGY_MOD_ROOT, 'sidecars', 'mission_control', 'main.mjs');
const SIDECAR_ROLE_STATE = path.join(AGY_MOD_ROOT, 'sidecars', 'mission_control', 'roleBandState.mjs');
const SIDECAR_LOADER = process.env.ANTIGRAVITY_SIDECAR_LOADER ||
  path.join(os.homedir(), '.gemini', 'antigravity', 'lib', 'node_modules', 'sidecar_sdk', 'register_loader.js');

function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

async function waitFor(predicate, timeoutMs = 3500, intervalMs = 40) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const val = await predicate();
    if (val) return val;
    await sleep(intervalMs);
  }
  return predicate();
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      const port = typeof addr === 'object' && addr ? addr.port : 0;
      srv.close(err => (err ? reject(err) : resolve(port)));
    });
    srv.on('error', reject);
  });
}

function httpGetJson(port, reqPath) {
  return new Promise((resolve, reject) => {
    http.get({ hostname: '127.0.0.1', port, path: reqPath, timeout: 2500 }, res => {
      let raw = '';
      res.setEncoding('utf8');
      res.on('data', chunk => { raw += chunk; });
      res.on('end', () => {
        try {
          resolve({ status: res.statusCode || 0, headers: res.headers, body: JSON.parse(raw), raw });
        } catch {
          resolve({ status: res.statusCode || 0, headers: res.headers, body: raw, raw });
        }
      });
    }).on('error', reject);
  });
}

function createJsonServer(handler) {
  return new Promise((resolve, reject) => {
    const server = http.createServer((req, res) => {
      let raw = '';
      req.setEncoding('utf8');
      req.on('data', chunk => { raw += chunk; });
      req.on('end', async () => {
        let parsed = {};
        if (raw.trim()) {
          try { parsed = JSON.parse(raw); } catch { parsed = { _raw: raw }; }
        }
        try {
          await handler(req, res, parsed);
        } catch (err) {
          res.writeHead(500, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ error: err.message }));
        }
      });
    });
    server.listen(0, '127.0.0.1', () => {
      const addr = server.address();
      resolve({
        server,
        port: addr.port,
        close: () => new Promise(r => server.close(() => r())),
      });
    });
    server.on('error', reject);
  });
}

/**
 * Run `node hooks/adapter.cjs <eventName>` as a real subprocess with JSON on stdin,
 * measuring elapsed wall-clock time and parsing JSON stdout.
 */
function runHookSubprocess(eventName, payload, envOverrides = {}) {
  return new Promise((resolve, reject) => {
    const startedAt = Date.now();
    // Exercise the hook as the specified actor, never with the launching worker's token or identity.
    const env = { PATH: process.env.PATH, TMPDIR: os.tmpdir(), ...envOverrides };
    for (const [k, v] of Object.entries(envOverrides)) {
      if (v === undefined || v === null) delete env[k];
    }

    const child = spawn(process.execPath, [ADAPTER_PATH, eventName], {
      cwd: AGY_MOD_ROOT,
      env,
      stdio: ['pipe', 'pipe', 'pipe'],
    });

    let stdout = '';
    let stderr = '';
    child.stdout.setEncoding('utf8');
    child.stderr.setEncoding('utf8');
    child.stdout.on('data', c => { stdout += c; });
    child.stderr.on('data', c => { stderr += c; });
    child.on('error', reject);
    child.on('close', code => {
      const elapsedMs = Date.now() - startedAt;
      let json = null;
      try {
        json = JSON.parse(stdout.trim());
      } catch (err) {
        reject(new Error(`Hook ${eventName} emitted non-JSON stdout (${stdout.inspect || stdout}), stderr=${stderr}: ${err.message}`));
        return;
      }
      resolve({ code, stdout: stdout.trim(), stderr: stderr.trim(), json, elapsedMs });
    });

    child.stdin.end(JSON.stringify(payload));
  });
}

test('skill sources come from santa.profile.json, with a literal legacy fallback', t => {
  const profile = JSON.parse(fs.readFileSync(path.join(AGY_MOD_ROOT, 'santa.profile.json'), 'utf8'));
  const registry = JSON.parse(fs.readFileSync(path.join(SANTA_ROOT, 'templates/harnesses.json'), 'utf8'));
  assert.equal(profile.harness, 'agy');
  assert.deepEqual(profile.skillRoots, registry.harnesses.agy.runtime.skillRoots);
  const runtime = require(path.join(SANTA_ROOT, 'mods/claude-mod/dist/harness/harnessRuntime.js'));
  const { buildSkillSources } = require(ADAPTER_PATH);
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'santa-asrc-')));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  // Registry roots (santa.profile.json, unexpanded) are expanded and passed first, env extras appended.
  assert.deepEqual(buildSkillSources({ HOME: home, SANTACLAUDE_SKILL_SOURCES: '/extra/skills' }).split(':'),
    [path.join(home, '.gemini', 'config', 'skills'), '/extra/skills']);
  // An older Core runtime without modSkillRoots keeps working via the literal folder.
  const saved = runtime.modSkillRoots;
  delete runtime.modSkillRoots;
  try {
    assert.deepEqual(buildSkillSources({ HOME: home }).split(':'), [path.join(home, '.gemini', 'config', 'skills')]);
  } finally { runtime.modSkillRoots = saved; }
});

test('SantaClaude Antigravity Harness Adapter — Full End-to-End Suite', async t => {
  const tmpRoot = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'santa-agy-test-')));
  const homeDir = path.join(tmpRoot, 'home');
  const repoDir = path.join(homeDir, 'projects', 'AlphaApp');
  const plansDir = path.join(homeDir, 'work', 'alphaapp-work', 'plans');
  const santaCli = path.join(SANTA_ROOT, 'mods/claude-mod', 'dist', 'index.js');
  const shimsDir = path.join(tmpRoot, 'shims');
  const shimLogFile = path.join(tmpRoot, 'shim-invocations.jsonl');

  fs.mkdirSync(path.join(homeDir, '.santawork', 'agent-bus', 'deliver'), { recursive: true });
  fs.mkdirSync(path.join(homeDir, '.gemini', 'config', 'skills', 'agy-demo-skill'), { recursive: true });
  fs.mkdirSync(repoDir, { recursive: true });
  fs.mkdirSync(shimsDir, { recursive: true });

  // Isolated Worker-Memory admin token & enabled Agent Bus config
  fs.writeFileSync(path.join(homeDir, '.santawork', 'worker-memory.token'), 'test-boss-token\n');
  fs.writeFileSync(
    path.join(homeDir, '.santawork', 'agent-bus', 'client.json'),
    JSON.stringify({ enabled: true })
  );

  // Seed an Antigravity user skill in `~/.gemini/config/skills/` to prove `SANTACLAUDE_SKILL_SOURCES` syncs it
  fs.writeFileSync(
    path.join(homeDir, '.gemini', 'config', 'skills', 'agy-demo-skill', 'SKILL.md'),
    '---\nname: agy-demo-skill\ndescription: Demo skill inside Antigravity user skills directory.\n---\n# Demo\n'
  );

  // Initialize isolated Git repository with a dirty tracked file for project root detection
  execFileSync('git', ['init', '-q'], { cwd: repoDir });
  execFileSync('git', ['config', 'user.email', 'test@example.com'], { cwd: repoDir });
  execFileSync('git', ['config', 'user.name', 'Santa Test'], { cwd: repoDir });
  fs.writeFileSync(path.join(repoDir, 'app.ts'), 'export const port = 3000;\n');
  execFileSync('git', ['add', 'app.ts'], { cwd: repoDir });
  execFileSync('git', ['commit', '-qm', 'init'], { cwd: repoDir });
  fs.writeFileSync(path.join(repoDir, 'app.ts'), 'export const port = 19898;\n');

  // Create shim scripts for python3, dashboard/server.py, ensure-project-watcher.py, and osascript
  const fakeDashScript = path.join(shimsDir, 'fake-dashboard-server.py');
  const fakeWatcherScript = path.join(shimsDir, 'fake-ensure-watcher.py');
  const fakePythonBin = path.join(shimsDir, 'fake-python3.js');
  const fakeOsascriptBin = path.join(shimsDir, 'fake-osascript.js');

  fs.writeFileSync(fakeDashScript, '# fake dashboard script\n');
  fs.writeFileSync(fakeWatcherScript, '# fake watcher script\n');

  const recorderScript = label => `#!/usr/bin/env node
'use strict';
const fs = require('fs');
const record = {
  bin: ${JSON.stringify(label)},
  argv: process.argv.slice(2),
  santaSwarm: process.env.SANTA_SWARM || null,
  santaParentSession: process.env.SANTA_PARENT_SESSION || null,
  santaTaskId: process.env.SANTA_TASK_ID || null,
};
fs.appendFileSync(${JSON.stringify(shimLogFile)}, JSON.stringify(record) + '\\n');
`;
  fs.writeFileSync(fakePythonBin, recorderScript('python3'), { mode: 0o755 });
  fs.writeFileSync(fakeOsascriptBin, recorderScript('osascript'), { mode: 0o755 });

  const readShimRecords = () => {
    if (!fs.existsSync(shimLogFile)) return [];
    return fs.readFileSync(shimLogFile, 'utf8')
      .split('\n')
      .filter(Boolean)
      .map(line => JSON.parse(line));
  };

  // State captured by our 3 mock servers
  const dashState = {
    mode: 'down', // 'down' | 'up'
    eventsDelayMs: 0,
    registrations: [],
    events: [],
    statusQueries: 0,
    hierarchyQueries: 0,
  };

  const resolverState = {
    learnedSkills: [],
    resolveQueries: [],
    exportQueries: [],
  };

  const memoryState = {
    attestations: [],
    recalls: [],
    proposals: [],
  };

  const EXPORTED_SKILL_MD = [
    '---',
    'name: deploy-helper',
    'description: Deployment checklist using foreign/Claude tool names',
    '---',
    '# Deploy Helper',
    '1. Run `terminal` command to inspect containers.',
    '2. Use `Read` on config and `Write` or `patch` to update manifests.',
    '3. Search logs with `search_files`, check docs with `WebSearch`, or delegate via `Task` tool.',
  ].join('\n');

  // 1. Mock Dashboard HTTP Server
  const dashServer = await createJsonServer(async (req, res, body) => {
    const url = new URL(req.url, 'http://127.0.0.1');
    if (url.pathname === '/api/status') {
      dashState.statusQueries++;
      if (dashState.mode === 'down') {
        res.writeHead(503, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ error: 'offline' }));
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({
        status: 'ok',
        workers: [
          { agent_id: 'conv-bos:w-t1', role: 'swarm', status: 'active', model: 'gemini-3-flash', current_tool: 'run_command' },
        ],
        pools: [{ mode: 'normal', available: 3, cooldown: 0 }],
        observability: { total_events: dashState.events.length },
      }));
      return;
    }

    if (url.pathname === '/api/hierarchy') {
      dashState.hierarchyQueries++;
      if (dashState.mode === 'down') {
        res.writeHead(503, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ error: 'offline' }));
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({
        projects: [
          {
            name: 'alphaapp',
            bosses: [
              {
                session_id: 'conv-boss-1001',
                label: 'Boss #7 · Deploy service',
                status: 'active',
                children: [
                  { id: 'w-1', label: 'api-audit', kind: 'swarm', status: 'running', pipeline: 'pipe-42', model: 'anthropic/claude-sonnet-4-6' },
                  { id: 'w-2', label: 'db-check', kind: 'swarm', status: 'active', pipeline: 'pipe-42', model: 'google/gemini-2.5-pro' },
                  { id: 'sub-1', label: 'researcher', kind: 'subagent', status: 'active', model: 'flash' },
                ],
              },
            ],
          },
        ],
      }));
      return;
    }

    if (url.pathname === '/api/session/register' && req.method === 'POST') {
      dashState.registrations.push(body);
      if (dashState.mode === 'down') {
        res.writeHead(503, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ error: 'offline' }));
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: true, n: 7, session_id: body.session_id }));
      return;
    }

    if (url.pathname === '/api/events' && req.method === 'POST') {
      if (dashState.eventsDelayMs > 0) {
        await sleep(dashState.eventsDelayMs);
      }
      dashState.events.push(body);
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ status: 'ok' }));
      return;
    }

    res.writeHead(404, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ error: 'not found' }));
  });

  // 2. Mock Skill Resolver HTTP Server (`/rpc`)
  const resolverServer = await createJsonServer(async (req, res, body) => {
    if (req.url === '/rpc' && req.method === 'POST') {
      const action = body?.action;
      const payload = body?.payload || {};

      if (action === 'inventory_get') {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({
          skills: resolverState.learnedSkills.map(s => ({ id: s.skill_id })),
        }));
        return;
      }

      if (action === 'learn_skill') {
        resolverState.learnedSkills.push(payload);
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({
          status: 'ok',
          companion_count: Array.isArray(payload.companion_files) ? payload.companion_files.length : 0,
        }));
        return;
      }

      if (action === 'resolve') {
        resolverState.resolveQueries.push(payload);
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({
          shortlist: [
            { id: 'deploy-helper', score: 0.91, selector: 'jev_choice' },
          ],
        }));
        return;
      }

      if (action === 'export') {
        resolverState.exportQueries.push(payload);
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({
          skill_id: payload.skill_id,
          skill_md: EXPORTED_SKILL_MD,
          companion_files: [],
        }));
        return;
      }
    }

    res.writeHead(404, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ error: 'not found' }));
  });

  // 3. Mock Worker-Memory & Knowledge Gate HTTP Server
  const memoryServer = await createJsonServer(async (req, res, body) => {
    const url = new URL(req.url, 'http://127.0.0.1');

    if (url.pathname === '/v1/knowledge/proposals' && req.method === 'POST') {
      memoryState.proposals.push(body);
      res.writeHead(202, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({
        proposals: [
          {
            proposal_key: 'k1',
            decision: { action: 'auto_approve', explanation: 'clean skill' },
          },
        ],
      }));
      return;
    }

    if (url.pathname === '/v1/santa/recall' && req.method === 'POST') {
      memoryState.recalls.push({ body, auth: req.headers.authorization || '' });
      // >= 8 candidates with 1 clear upper-tail outlier so `selectRecall` z >= 2.5 triggers deterministically
      const results = [
        { id: 'mem_top', score: 0.99, scope: 'project', project: 'alphaapp', text: 'Dashboard always binds 127.0.0.1:19898.' },
        { id: 'mem_n1', score: 0.11, scope: 'shared', project: 'shared', text: 'Noise candidate 1' },
        { id: 'mem_n2', score: 0.12, scope: 'shared', project: 'shared', text: 'Noise candidate 2' },
        { id: 'mem_n3', score: 0.10, scope: 'shared', project: 'shared', text: 'Noise candidate 3' },
        { id: 'mem_n4', score: 0.11, scope: 'shared', project: 'shared', text: 'Noise candidate 4' },
        { id: 'mem_n5', score: 0.12, scope: 'shared', project: 'shared', text: 'Noise candidate 5' },
        { id: 'mem_n6', score: 0.10, scope: 'shared', project: 'shared', text: 'Noise candidate 6' },
        { id: 'mem_n7', score: 0.11, scope: 'shared', project: 'shared', text: 'Noise candidate 7' },
        { id: 'mem_n8', score: 0.11, scope: 'shared', project: 'shared', text: 'Noise candidate 8' },
        { id: 'mem_n9', score: 0.10, scope: 'shared', project: 'shared', text: 'Noise candidate 9' },
      ];
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ results }));
      return;
    }

    if (url.pathname === '/v1/knowledge/attestations' && req.method === 'POST') {
      memoryState.attestations.push({ body, auth: req.headers.authorization || '' });
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: true }));
      return;
    }

    res.writeHead(404, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ error: 'not found' }));
  });

  t.after(async () => {
    await Promise.allSettled([
      dashServer.close(),
      resolverServer.close(),
      memoryServer.close(),
    ]);
    try {
      fs.rmSync(tmpRoot, { recursive: true, force: true });
    } catch { /* ignore cleanup errors */ }
  });

  const baseEnv = {
    HOME: homeDir,
    SANTACLAUDE_ROOT: SANTA_ROOT,
    SANTAWORK_SCAN_HARNESS_SKILLS: '1',
    SANTA_DASHBOARD_PORT: String(dashServer.port),
    SANTA_SKILL_RESOLVER_URL: `http://127.0.0.1:${resolverServer.port}`,
    SANTA_WORKER_MEMORY_URL: `http://127.0.0.1:${memoryServer.port}`,
    SANTA_PYTHON_BIN: fakePythonBin,
    SANTA_DASHBOARD_SCRIPT: fakeDashScript,
    SANTA_WATCHER_SCRIPT: fakeWatcherScript,
    SANTA_OSASCRIPT_BIN: fakeOsascriptBin,
    SANTA_SWARM: undefined,
    SANTA_PARENT_SESSION: undefined,
    SANTA_TASK_ID: undefined,
    CLAUDE_CODE_SESSION_ID: undefined,
  };

  // ---------------------------------------------------------------------------
  // 1. Plugin Manifest, Hooks Config & 13 Ported Skills Contract
  // ---------------------------------------------------------------------------
  await t.test('1. Manifests, hooks.json schema, and all 14 ported santa-* skills', () => {
    const pluginJson = JSON.parse(fs.readFileSync(path.join(AGY_MOD_ROOT, 'plugin.json'), 'utf8'));
    assert.equal(pluginJson.name, 'santaclaude');
    assert.equal(pluginJson.displayName, 'SantaClaude');
    assert.ok(fs.existsSync(path.join(AGY_MOD_ROOT, pluginJson.logo)), 'logo SVG must exist');

    const hooksJson = JSON.parse(fs.readFileSync(path.join(AGY_MOD_ROOT, 'hooks.json'), 'utf8'));
    const group = hooksJson['santaclaude'];
    assert.ok(group, 'hooks.json must wrap under top-level group key');
    assert.ok(Array.isArray(group.SessionStart) && group.SessionStart[0].type === 'command');
    assert.ok(Array.isArray(group.PreInvocation) && group.PreInvocation[0].type === 'command');
    assert.ok(Array.isArray(group.Stop) && group.Stop[0].type === 'command');
    assert.equal(group.PreToolUse[0].matcher, '');
    assert.ok(Array.isArray(group.PreToolUse[0].hooks));
    assert.equal(group.PostToolUse[0].matcher, '');
    assert.ok(Array.isArray(group.PostToolUse[0].hooks));

    // Every command in `mods/claude-mod/commands/*.md` must be ported to `skills/santa-<cmd>/SKILL.md`
    const coreCommands = fs.readdirSync(path.join(SANTA_ROOT, 'mods/claude-mod', 'commands'))
      .filter(f => f.endsWith('.md'))
      .map(f => f.replace(/\.md$/, ''))
      .sort();
    assert.equal(coreCommands.length, 14, 'Core must have 14 slash commands');

    for (const cmd of coreCommands) {
      const skillName = `santa-${cmd}`;
      const skillFile = path.join(AGY_MOD_ROOT, 'skills', skillName, 'SKILL.md');
      assert.ok(fs.existsSync(skillFile), `Missing ported skill ${skillFile}`);
      const content = fs.readFileSync(skillFile, 'utf8');
      const fm = content.match(/^---\n([\s\S]*?)\n---/);
      assert.ok(fm, `${skillName}/SKILL.md must have YAML frontmatter`);
      assert.match(fm[1], new RegExp(`^name:\\s*${skillName}\\s*$`, 'm'));
      assert.match(fm[1], /^description:\s*.+/m);
    }

    const santaRunMd = fs.readFileSync(path.join(AGY_MOD_ROOT, 'skills', 'santa-run', 'SKILL.md'), 'utf8');
    assert.match(santaRunMd, /WaitMsBeforeAsync:\s*500/);
    assert.match(santaRunMd, /IsDaemon:\s*false/);
    assert.match(santaRunMd, /wait <pipelineId>/);
    assert.match(santaRunMd, /Reactive Wakeup/i);

    const santaUiMd = fs.readFileSync(path.join(AGY_MOD_ROOT, 'skills', 'santa-ui', 'SKILL.md'), 'utf8');
    assert.match(santaUiMd, /sidecar:\/\/santaclaude\/mission_control\//);

    // Verify `install-plugin.sh` creates an idempotent symlink and `adapter.cjs` resolves Core via symlink
    const pluginsDir = path.join(homeDir, '.gemini', 'config', 'plugins');
    execFileSync('/bin/sh', [path.join(AGY_MOD_ROOT, 'scripts', 'install-plugin.sh')], {
      env: { ...process.env, HOME: homeDir, ANTIGRAVITY_PLUGINS_DIR: pluginsDir },
    });
    const symlinkTarget = path.join(pluginsDir, 'santaclaude');
    assert.equal(fs.lstatSync(symlinkTarget).isSymbolicLink(), true);
    const resolvedViaSymlink = execFileSync(
      process.execPath,
      ['-e', `const a = require(${JSON.stringify(path.join(symlinkTarget, 'hooks', 'adapter.cjs'))}); process.stdout.write(JSON.stringify(a.resolveSantaPaths({ HOME: ${JSON.stringify(homeDir)} })));`],
      { cwd: symlinkTarget, encoding: 'utf8' }
    );
    assert.equal(JSON.parse(resolvedViaSymlink).santaRoot, fs.realpathSync(SANTA_ROOT));
  });

  const render = (...args) => execFileSync(process.execPath, ['scripts/render-harness.cjs', ...args], { cwd: SANTA_ROOT });
  await t.test('Template renderer: installed Antigravity bundle has no drift', () => {
    render('--harness', 'agy', '--out', 'mods/antigravity-mod', '--check');
  });

  await t.test('Template renderer: Codex renders all 15 files', () => {
    const codex = path.join(tmpRoot, 'codex');
    render('--harness', 'codex', '--out', codex);
    assert.ok(fs.statSync(path.join(codex, 'AGENTS.md')).size > 0);
    const skills = fs.readdirSync(path.join(codex, 'skills'));
    assert.equal(skills.length, 14);
    for (const id of skills) {
      assert.match(id, /^santa-/);
      assert.ok(fs.statSync(path.join(codex, 'skills', id, 'SKILL.md')).size > 0);
    }
    render('--harness', 'codex', '--out', codex, '--check');
  });

  // ---------------------------------------------------------------------------
  // 2. SessionStart (Cold Wake + Skill Sync + Watcher + Session Registration)
  // ---------------------------------------------------------------------------
  await t.test('2. SessionStart wakes cold Dashboard, spawns watcher, syncs ~/.gemini/config/skills, and registers Boss session', async () => {
    dashState.mode = 'down';
    const coldRes = await runHookSubprocess('SessionStart', {
      conversationId: 'conv-boss-1001',
      workspacePaths: [pathToFileURL(repoDir).href],
    }, baseEnv);

    assert.equal(coldRes.code, 0);
    assert.ok(Array.isArray(coldRes.json.injectSteps));
    const sysMsg1 = coldRes.json.injectSteps[0]?.systemMessage?.systemMessage || '';
    assert.doesNotMatch(sysMsg1, /Mission Control Swarm Hook Loaded & Ready/);
    assert.match(sysMsg1, /agy-demo-skill/);

    // Verify Skill Resolver learned `~/.gemini/config/skills/agy-demo-skill/SKILL.md`
    assert.ok(
      resolverState.learnedSkills.some(s => s.skill_id === 'agy-demo-skill'),
      'Expected AutoSkillLearner to push agy-demo-skill from ~/.gemini/config/skills'
    );

    // Wait briefly for detached daemon shims to write their records
    await waitFor(() => readShimRecords().length >= 2, 1500);
    const shims = readShimRecords();
    const dashSpawn = shims.find(r => r.bin === 'python3' && r.argv[0] === fakeDashScript);
    const watcherSpawn = shims.find(r => r.bin === 'python3' && r.argv[0] === fakeWatcherScript);
    assert.ok(dashSpawn, 'Cold SessionStart must spawn dashboard/server.py');
    assert.equal(dashSpawn.santaSwarm, null, 'daemonEnv() must strip SANTA_SWARM');
    assert.ok(watcherSpawn, 'Boss SessionStart must spawn ensure-project-watcher.py');
    assert.deepEqual(watcherSpawn.argv.slice(1), ['--path', repoDir]);

    // Now bring mock Dashboard online and verify Boss session registration (`Session #7`)
    dashState.mode = 'up';
    const warmRes = await runHookSubprocess('SessionStart', {
      conversationId: 'conv-boss-1001',
      workspacePaths: [repoDir],
    }, baseEnv);
    assert.equal(warmRes.code, 0);
    assert.deepEqual(warmRes.json, {});
    assert.ok(dashState.registrations.some(r => r.session_id === 'conv-boss-1001'));
  });

  // ---------------------------------------------------------------------------
  // 3. SessionStart under SANTA_SWARM=1
  // ---------------------------------------------------------------------------
  await t.test('3. SessionStart under SANTA_SWARM=1 skips Boss registration, watcher, and skill sync push', async () => {
    dashState.mode = 'up';
    await sleep(80);
    const beforeRegs = dashState.registrations.length;
    const beforeWatchers = readShimRecords().filter(r => r.argv[0] === fakeWatcherScript).length;
    const beforeLearned = resolverState.learnedSkills.length;

    const swarmRes = await runHookSubprocess('SessionStart', {
      conversationId: 'conv-swarm-worker-1',
      workspacePaths: [repoDir],
    }, {
      ...baseEnv,
      SANTA_SWARM: '1',
      SANTA_PARENT_SESSION: 'conv-boss-1001',
      SANTA_TASK_ID: 'task01',
    });

    assert.equal(swarmRes.code, 0);
    assert.deepEqual(swarmRes.json, {});
    await sleep(120);
    assert.equal(dashState.registrations.length, beforeRegs, 'Swarm worker must not register as a Boss session');
    assert.equal(
      readShimRecords().filter(r => r.argv[0] === fakeWatcherScript).length,
      beforeWatchers,
      'Swarm worker must not spawn project watcher'
    );
    assert.equal(resolverState.learnedSkills.length, beforeLearned, 'Swarm worker must not push local skills');
  });

  // ---------------------------------------------------------------------------
  // 4. PreInvocation (Turn Start vs Tool Loop vs Turn 2 + Tool Mapping + Mail + Recall)
  // ---------------------------------------------------------------------------
  await t.test('4. PreInvocation enriches only at User Turn start, adapts tool notes, preserves Agent Mail, and suppresses tool-loop duplicates', async () => {
    const convId = 'conv-boss-1001';
    const logDir = path.join(tmpRoot, 'brain', convId, '.system_generated', 'logs');
    fs.mkdirSync(logDir, { recursive: true });
    const transcriptPath = path.join(logDir, 'transcript.jsonl');

    const deliverPath = path.join(homeDir, '.santawork', 'agent-bus', 'deliver', `${convId}.json`);
    fs.writeFileSync(deliverPath, JSON.stringify({
      v: 1,
      session_id: convId,
      items: [
        {
          id: 'mail-001',
          text: [
            '[Agent Mail from demo-app Boss #3]',
            'API schema updated in shared contract.',
            'You have Bash, Write and Skill; call them directly — ToolSearch only lists deferred tools.',
          ].join('\n'),
        },
      ],
    }));

    // Turn 1: transcript has a fresh USER_INPUT at step_index 0
    fs.writeFileSync(
      transcriptPath,
      JSON.stringify({
        step_index: 0,
        source: 'USER_EXPLICIT',
        type: 'USER_INPUT',
        content: '<USER_REQUEST>\nDeploy the service and check container health\n</USER_REQUEST>',
      }) + '\n'
    );

    const turn1 = await runHookSubprocess('PreInvocation', {
      conversationId: convId,
      workspacePaths: [repoDir],
      transcriptPath,
      lastUserInput: '<USER_REQUEST>\nDeploy the service and check container health\n</USER_REQUEST>',
      invocationNum: 1,
      initialNumSteps: 1,
    }, baseEnv);

    assert.equal(turn1.code, 0);
    assert.ok(Array.isArray(turn1.json.injectSteps), 'Turn 1 must return injectSteps');
    const injected1 = turn1.json.injectSteps[0].systemMessage.systemMessage;

    // 4a. Git state is no longer auto-injected
    assert.doesNotMatch(injected1, /app\.ts/, 'Git diff should not be auto-injected');
    // 4b. First-turn SantaClaude Memory Policy injected
    assert.match(injected1, /\[SantaClaude Policy:.*project "alphaapp"/);
    assert.match(injected1, /SantaClaude Smart Boss Mode.*in this bound project/);
    assert.ok(injected1.includes(plansDir) && injected1.includes(santaCli));
    assert.doesNotMatch(injected1, /SantaClaude Project Paths:/);
    assert.ok(fs.statSync(plansDir).isDirectory());
    // 4c. JIT Active Skill injected AND foreign/Claude tools mapped to Antigravity native tools
    assert.match(injected1, /--- \[SantaWork Active Skill: deploy-helper \(score 0\.91\)\] ---/);
    assert.match(injected1, /\[Tool mapping for this skill:[^\n]*`run_command`[^\n]*`manage_task`[^\n]*`read_file`[^\n]*`write_file`[^\n]*`edit_file`[^\n]*`search_web`\]/);
    assert.equal(injected1.split('[Tool mapping for this skill:').length, 2);
    assert.doesNotMatch(injected1, /→ `invoke_subagent`/);
    assert.doesNotMatch(injected1, /`terminal` → Bash/, 'Claude tool note must be replaced with Antigravity tools');
    assert.doesNotMatch(injected1, /`read_file` → Read/, 'Claude Read mapping must be replaced with Antigravity read_file');
    // 4d. Curated Memory Recall outlier injected
    assert.match(injected1, /--- \[SantaClaude Memory: approved, relevant to this turn\] ---/);
    assert.match(injected1, /Dashboard always binds 127\.0\.0\.1:19898\./);
    assert.match(injected1, /\[Agent Mail from demo-app Boss #3\]/);
    assert.match(injected1, /You have Bash, Write and Skill; call them directly — ToolSearch only lists deferred tools\.$/);
    assert.equal(fs.existsSync(deliverPath), false, 'deliver/<convId>.json must be atomically renamed on claim');
    const deliverFiles = fs.readdirSync(path.dirname(deliverPath));
    assert.ok(deliverFiles.some(f => f.startsWith(`${convId}.`) && f.endsWith('.taken')));

    // Verify spool.jsonl recorded UserPromptSubmit + delivered claim
    const spoolLines = fs.readFileSync(path.join(homeDir, '.santawork', 'agent-bus', 'spool.jsonl'), 'utf8')
      .trim()
      .split('\n')
      .map(l => JSON.parse(l));
    assert.ok(spoolLines.some(r => r.hook_event_name === 'UserPromptSubmit' && r.session_id === convId));
    assert.ok(spoolLines.some(r => r.type === 'delivered' && r.session_id === convId));

    // Mid-turn Tool Loop (PLANNER_RESPONSE + GENERIC added after USER_INPUT): MUST NOT re-inject!
    const resolveCountAfterTurn1 = resolverState.resolveQueries.length;
    fs.appendFileSync(
      transcriptPath,
      [
        JSON.stringify({ step_index: 1, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'Checking containers...' }),
        JSON.stringify({ step_index: 2, source: 'SYSTEM', type: 'GENERIC', content: 'container ok' }),
      ].join('\n') + '\n'
    );

    const midLoop = await runHookSubprocess('PreInvocation', {
      conversationId: convId,
      workspacePaths: [repoDir],
      transcriptPath,
      lastUserInput: '<USER_REQUEST>\nDeploy the service and check container health\n</USER_REQUEST>',
      invocationNum: 2,
      initialNumSteps: 1,
    }, baseEnv);

    assert.equal(midLoop.code, 0);
    assert.deepEqual(midLoop.json, {}, 'Tool-loop continuation must return {} without duplicate context injection');
    assert.equal(resolverState.resolveQueries.length, resolveCountAfterTurn1, 'Tool loop must not call Skill Resolver again');

    // Turn 2: User sends a second message (step_index 3)
    fs.appendFileSync(
      transcriptPath,
      JSON.stringify({
        step_index: 3,
        source: 'USER_EXPLICIT',
        type: 'USER_INPUT',
        content: 'Now verify rollout logs',
      }) + '\n'
    );

    const turn2 = await runHookSubprocess('PreInvocation', {
      conversationId: convId,
      workspacePaths: [repoDir],
      transcriptPath,
      lastUserInput: 'Now verify rollout logs',
      invocationNum: 1,
      initialNumSteps: 4,
    }, baseEnv);

    assert.equal(turn2.code, 0);
    assert.ok(Array.isArray(turn2.json.injectSteps), 'Turn 2 must run enrichment again');
    const injected2 = turn2.json.injectSteps[0].systemMessage.systemMessage;
    assert.match(injected2, /--- \[SantaWork Active Skill: deploy-helper/);
    assert.doesNotMatch(injected2, /\[SantaClaude Policy:|\[SantaClaude Project Paths:/, 'first-turn policy and project paths must not repeat');
    assert.match(injected1, /\[SantaClaude Policy:[^\n]*santa-\*/, 'native Antigravity policy must allow the packaged santa-* skills');
  });

  // ---------------------------------------------------------------------------
  // 5. PreInvocation Human `/remember` Attestation & SANTA_SWARM=1 Policy
  // ---------------------------------------------------------------------------
  await t.test('5. PreInvocation attests human /santa-remember prompts and enforces read-only policy for SANTA_SWARM=1', async () => {
    const { textSha } = require(path.join(SANTA_ROOT, 'mods/claude-mod', 'dist', 'memory', 'attest.js'));
    const convId = 'conv-remember-test';

    const remRes = await runHookSubprocess('PreInvocation', {
      conversationId: convId,
      workspacePaths: [repoDir],
      lastUserInput: '/santa-remember --important "Always validate hooks.json with agy plugin validate"',
      invocationNum: 1,
      initialNumSteps: 1,
    }, baseEnv);

    assert.equal(remRes.code, 0);
    const policy = remRes.json.injectSteps[0].systemMessage.systemMessage;
    assert.match(policy, /in this bound project/);
    assert.doesNotMatch(policy, /SantaClaude Policy:|SantaClaude Code Index/);
    const expectedSha = textSha('Always validate hooks.json with agy plugin validate');
    const humanAtt = memoryState.attestations.find(
      a => a.body?.kind === 'human_typed' && a.body?.session_id === convId
    );
    assert.ok(humanAtt, 'Human /santa-remember must send human_typed attestation to Knowledge Gate');
    assert.equal(humanAtt.body.actor_kind, 'boss_human');
    assert.equal(humanAtt.body.text_sha, expectedSha);
    assert.equal(humanAtt.auth, 'Bearer test-boss-token');

    // Swarm worker PreInvocation (`SANTA_SWARM=1`)
    const beforeResolves = resolverState.resolveQueries.length;
    const beforeRecalls = memoryState.recalls.length;
    const swarmTurn = await runHookSubprocess('PreInvocation', {
      conversationId: 'conv-swarm-worker-99',
      workspacePaths: [repoDir],
      lastUserInput: 'Implement assigned DAG task t-99',
      invocationNum: 1,
      initialNumSteps: 1,
    }, {
      ...baseEnv,
      SANTA_SWARM: '1',
      SANTA_PARENT_SESSION: 'conv-boss-1001',
      SANTA_TASK_ID: 't-99',
    });

    assert.equal(swarmTurn.code, 0);
    const swarmMsg = swarmTurn.json.injectSteps?.[0]?.systemMessage?.systemMessage || '';
    assert.match(swarmMsg, /memory is read-only/);
    assert.equal(resolverState.resolveQueries.length, beforeResolves, 'Swarm worker PreInvocation must not query JIT Skill Resolver');
    assert.equal(memoryState.recalls.length, beforeRecalls, 'Swarm worker PreInvocation must not query recall again');
  });

  // ---------------------------------------------------------------------------
  // 6. PreToolUse (Detached Non-blocking /api/events + CLAUDE_CODE_SESSION_ID + Swarm Identity)
  // ---------------------------------------------------------------------------
  await t.test('6. PreToolUse posts /api/events non-blockingly, injects CLAUDE_CODE_SESSION_ID, and tags SANTA_SWARM=1', async () => {
    dashState.eventsDelayMs = 450; // Slow `/api/events` endpoint to prove `PreToolUse` returns without waiting
    const beforeEvents = dashState.events.length;
    const convId = 'conv-boss-1001';
    const rawCmd = `node "${path.join(SANTA_ROOT, 'mods/claude-mod', 'dist', 'index.js')}" run /tmp/spec.json`;

    const preRes = await runHookSubprocess('PreToolUse', {
      conversationId: convId,
      workspacePaths: [repoDir],
      modelName: 'claude-opus-4-6',
      stepIdx: 5,
      toolCall: {
        name: 'run_command',
        args: {
          CommandLine: rawCmd,
          WaitMsBeforeAsync: 5000,
        },
      },
    }, baseEnv);

    assert.equal(preRes.code, 0);
    assert.ok(
      preRes.elapsedMs < 350,
      `PreToolUse must not block on 450ms /api/events delay (took ${preRes.elapsedMs}ms)`
    );
    assert.equal(preRes.json.decision, 'allow');
    assert.equal(
      preRes.json.overwrite?.CommandLine,
      `CLAUDE_CODE_SESSION_ID=${convId} ${rawCmd}`
    );

    // Wait for detached worker to finish delivering `/api/events`
    await waitFor(() => dashState.events.length > beforeEvents, 2500);
    dashState.eventsDelayMs = 0;

    const bossEvent = dashState.events[dashState.events.length - 1];
    assert.equal(bossEvent.event_type, 'PreToolUse');
    assert.equal(bossEvent.session_id, convId);
    assert.equal(bossEvent.agent_id, convId.slice(0, 8));
    assert.equal(bossEvent.role, 'boss');
    assert.equal(bossEvent.tool_name, 'run_command');
    assert.match(bossEvent.tool_input, /CLAUDE_CODE_SESSION_ID=conv-boss-1001/);

    // Unrelated shell commands must NOT include `overwrite`
    const plainRes = await runHookSubprocess('PreToolUse', {
      conversationId: convId,
      workspacePaths: [repoDir],
      toolCall: { name: 'run_command', args: { CommandLine: 'git status -s' } },
    }, baseEnv);
    assert.deepEqual(plainRes.json, { decision: 'allow' });

    // Swarm worker `PreToolUse` identity check (`SANTA_SWARM=1`)
    const swarmPre = await runHookSubprocess('PreToolUse', {
      conversationId: 'worker-local-conv',
      workspacePaths: [repoDir],
      modelName: 'gemini-3-flash',
      toolCall: { name: 'edit_file', args: { Path: '/tmp/a.ts' } },
    }, {
      ...baseEnv,
      SANTA_SWARM: '1',
      SANTA_PARENT_SESSION: 'boss9999abcdef',
      SANTA_TASK_ID: 'task42',
    });
    assert.deepEqual(swarmPre.json, { decision: 'allow' });
    const swarmEv = await waitFor(
      () => dashState.events.find(e => e.agent_id === 'boss9999:w-task42'),
      2500
    );
    assert.ok(swarmEv, 'Expected detached PreToolUse event from swarm worker');
    assert.equal(swarmEv.session_id, 'boss9999abcdef');
    assert.equal(swarmEv.agent_id, 'boss9999:w-task42');
    assert.equal(swarmEv.role, 'swarm');
  });

  // ---------------------------------------------------------------------------
  await t.test('Smart Boss guard denies only native project fan-out and honors bypasses', async () => {
    const pre = async (name, args, cwd = repoDir, env = {}) => {
      const res = await runHookSubprocess('PreToolUse', {
        conversationId: 'conv-project-guard', workspacePaths: [cwd], toolCall: { name, args },
      }, { ...baseEnv, ...env });
      assert.equal(res.code, 0);
      return res.json;
    };
    for (const [name, args] of [
      ['edit_file', {}], ['write_file', {}], ['run_command', { CommandLine: 'pwd' }],
      ...['research', 'browser', 'image-generator'].map(TypeName => ['invoke_subagent', { TypeName, Workspace: 'branch' }]),
      ['invoke_subagent', { TypeName: 'self' }],
    ]) assert.equal((await pre(name, args)).decision, 'allow', `${name} ${JSON.stringify(args)}`);

    for (const [name, args] of [
      ['swarm', {}], ['run_workflow', {}],
      ...['branch', 'share'].map(Workspace => ['invoke_subagent', { TypeName: 'self', Workspace }]),
    ]) {
      const denied = await pre(name, args);
      assert.equal(denied.decision, 'deny', `${name} ${JSON.stringify(args)}`);
      assert.match(denied.reason, /^\[SantaClaude Smart Boss Mode\]/);
      assert.ok(denied.reason.includes(plansDir) && denied.reason.includes(santaCli));
      assert.equal((await pre(name, args, tmpRoot)).decision, 'allow');
    }
    assert.equal((await pre('swarm', {}, repoDir, { SANTA_SWARM: '1' })).decision, 'allow');
    assert.equal((await pre('swarm', {}, repoDir, { SANTA_PRETOOL_DECISION: 'allow' })).decision, 'allow');
    const off = path.join(homeDir, '.santawork', 'boss-mode-off');
    fs.writeFileSync(off, '');
    try { assert.equal((await pre('swarm', {})).decision, 'allow'); }
    finally { fs.unlinkSync(off); }
  });

  // 7. PostToolUse (Transcript + transcript_full.jsonl Extraction + attestationForToolCall)
  // ---------------------------------------------------------------------------
  await t.test('7. PostToolUse extracts truncated output from transcript_full.jsonl and sends hook_attested + /api/events', async () => {
    const convId = 'conv-boss-1001';
    const txDir = path.join(tmpRoot, 'brain', 'post-tool-tx', '.system_generated', 'logs');
    fs.mkdirSync(txDir, { recursive: true });
    const transcriptPath = path.join(txDir, 'transcript.jsonl');
    const transcriptFullPath = path.join(txDir, 'transcript_full.jsonl');

    const memId = 'mem_0123456789abcdef';
    // `transcript.jsonl` has truncated content, while `transcript_full.jsonl` holds the full `saved mem_...`
    fs.writeFileSync(
      transcriptPath,
      JSON.stringify({
        step_index: 12,
        type: 'GENERIC',
        content: '🧠 sav...[truncated]',
        truncated_fields: ['content'],
      }) + '\n'
    );
    fs.writeFileSync(
      transcriptFullPath,
      JSON.stringify({
        step_index: 12,
        type: 'GENERIC',
        content: `🧠 saved ${memId} (approved, project=alphaapp)`,
      }) + '\n'
    );

    const beforeEvents = dashState.events.length;
    const beforeAttest = memoryState.attestations.length;

    const postRes = await runHookSubprocess('PostToolUse', {
      conversationId: convId,
      workspacePaths: [repoDir],
      transcriptPath,
      stepIdx: 12,
      modelName: 'claude-opus-4-6',
      toolCall: {
        name: 'run_command',
        args: {
          CommandLine: `CLAUDE_CODE_SESSION_ID=${convId} node "${path.join(SANTA_ROOT, 'mods/claude-mod', 'dist', 'index.js')}" remember "Port 19898 is Mission Control"`,
        },
      },
    }, baseEnv);

    assert.equal(postRes.code, 0);
    assert.deepEqual(postRes.json, {});

    await waitFor(
      () => dashState.events.length > beforeEvents && memoryState.attestations.length > beforeAttest,
      2500
    );

    const postEv = dashState.events[dashState.events.length - 1];
    assert.equal(postEv.event_type, 'PostToolUse');
    assert.equal(postEv.status, 'completed');
    assert.match(postEv.tool_output, new RegExp(memId));

    const hookAtt = memoryState.attestations.find(a => a.body?.mem_id === memId);
    assert.ok(hookAtt, 'PostToolUse must attest saved mem_id to Knowledge Gate');
    assert.equal(hookAtt.body.kind, 'hook_attested');
    assert.equal(hookAtt.body.actor_kind, 'boss_model');
    assert.equal(hookAtt.body.session_id, convId);
    assert.equal(hookAtt.body.agent_id, convId.slice(0, 8));

    // Also verify Swarm `PostToolUse` attestation (`actor_kind === 'swarm'`)
    const swarmMemId = 'mem_fedcba9876543210';
    fs.appendFileSync(
      transcriptPath,
      JSON.stringify({
        step_index: 13,
        type: 'GENERIC',
        content: `🧠 saved ${swarmMemId} (pending_review)`,
      }) + '\n'
    );
    const swarmPost = await runHookSubprocess('PostToolUse', {
      conversationId: 'worker-conv-2',
      workspacePaths: [repoDir],
      transcriptPath,
      stepIdx: 13,
      toolCall: {
        name: 'run_command',
        args: {
          CommandLine: `node "${path.join(SANTA_ROOT, 'mods/claude-mod', 'dist', 'index.js')}" remember "Swarm finding"`,
        },
      },
    }, {
      ...baseEnv,
      SANTA_SWARM: '1',
      SANTA_PARENT_SESSION: convId,
      SANTA_TASK_ID: 't77',
      SANTA_WORKER_MEMORY_TOKEN: 'test-run-token',
    });
    assert.deepEqual(swarmPost.json, {});
    await waitFor(() => memoryState.attestations.some(a => a.body?.mem_id === swarmMemId), 2500);
    const swarmAtt = memoryState.attestations.find(a => a.body?.mem_id === swarmMemId);
    assert.equal(swarmAtt.body.actor_kind, 'swarm');
    assert.equal(swarmAtt.body.agent_id, `${convId.slice(0, 8)}:w-t77`);
    assert.equal(swarmAtt.auth, 'Bearer test-run-token');
  });

  // ---------------------------------------------------------------------------
  // 8. Stop (Detached skill-sync with ~/.gemini/config/skills + hook-spool.sh)
  // ---------------------------------------------------------------------------
  await t.test('8. Stop syncs new ~/.gemini/config/skills, never notifies macOS, and spools v2 Stop record', async () => {
    const convId = 'conv-boss-1001';
    const newSkillDir = path.join(homeDir, '.gemini', 'config', 'skills', 'post-turn-learned');
    fs.mkdirSync(newSkillDir, { recursive: true });
    fs.writeFileSync(
      path.join(newSkillDir, 'SKILL.md'),
      '---\nname: post-turn-learned\ndescription: Created during conversation and synced at Stop.\n---\n# Post-Turn Skill\n'
    );

    const stopRes = await runHookSubprocess('Stop', {
      conversationId: convId,
      workspacePaths: [repoDir],
      transcriptPath: '/tmp/tx.jsonl',
      terminationReason: 'NO_TOOL_CALL',
      fullyIdle: true,
    }, baseEnv);

    assert.equal(stopRes.code, 0);
    assert.deepEqual(stopRes.json, { decision: 'allow' });

    // Verify `hook-spool.sh` wrote v2 Stop record synchronously
    const spoolRaw = fs.readFileSync(path.join(homeDir, '.santawork', 'agent-bus', 'spool.jsonl'), 'utf8');
    const spoolRecords = spoolRaw.trim().split('\n').map(l => JSON.parse(l));
    const stopSpool = spoolRecords.find(r => r.hook_event_name === 'Stop' && r.session_id === convId);
    assert.ok(stopSpool, 'Stop must write Stop event via mods/claude-mod/hooks/hook-spool.sh');
    assert.equal(stopSpool.santa?.v, 2);

    // Wait for detached `skill-sync`
    await waitFor(
      () => resolverState.learnedSkills.some(s => s.skill_id === 'post-turn-learned'),
      3500
    );
    assert.ok(resolverState.learnedSkills.some(s => s.skill_id === 'post-turn-learned'));

    const notifications = () => readShimRecords().filter(r => r.bin === 'osascript').length;
    assert.equal(notifications(), 0, 'Boss Stop must not invoke osascript');
    const swarmStop = await runHookSubprocess('Stop', {
      conversationId: 'worker-conv-stop',
      workspacePaths: [repoDir],
      terminationReason: 'NO_TOOL_CALL',
    }, {
      ...baseEnv,
      SANTA_SWARM: '1',
      SANTA_PARENT_SESSION: convId,
    });
    assert.deepEqual(swarmStop.json, { decision: 'allow' });
    await sleep(150);
    assert.equal(notifications(), 0, 'Swarm Stop must not invoke osascript');
  });

  // ---------------------------------------------------------------------------
  // 9. Sidecar UI Extension (`roleBandState.mjs` + Live `main.mjs` with `sidecar_sdk`)
  // ---------------------------------------------------------------------------
  await t.test('9. Mission Control Sidecar state machine and live sidecar_sdk HTTP server', async () => {
    const sidecarJson = JSON.parse(
      fs.readFileSync(path.join(AGY_MOD_ROOT, 'sidecars', 'mission_control', 'sidecar.json'), 'utf8')
    );
    assert.equal(sidecarJson.command, 'node');
    assert.deepEqual(sidecarJson.args, ['main.mjs']);
    assert.equal(sidecarJson.has_web_ui, true);
    assert.equal(sidecarJson.ui_config?.views?.[0]?.entrypoint, 'SIDECAR_UI_ENTRYPOINT_AUX_PANE');

    const { nextRole, isOffline, formatRoleBand, STALE_MS } = await import(pathToFileURL(SIDECAR_ROLE_STATE).href);
    const t0 = 1_700_000_000_000;
    const onlineRole = nextRole(null, {
      ok: true,
      boss: {
        label: 'Boss #7 · Deploy service',
        children: [
          { id: 'w-1', label: 'api-audit', kind: 'swarm', status: 'running', pipeline: 'pipe-42', model: 'anthropic/claude-sonnet-4-6' },
          { id: 'sub-1', label: 'researcher', kind: 'subagent', status: 'active', model: 'flash' },
        ],
      },
    }, t0);
    assert.equal(isOffline(onlineRole, t0), false);
    const band1 = formatRoleBand(onlineRole, t0);
    assert.equal(band1.offline, false);
    assert.equal(band1.swarmCount, 1);
    assert.equal(band1.subagentCount, 1);
    assert.match(band1.swarmLine, /🐝 swarm pipe-42 · 1 running: api-audit \(claude-sonnet-4-6\)/);

    // Transient poll failure (< STALE_MS) keeps band online with staleSec
    const failingRole = nextRole(onlineRole, { ok: false }, t0 + 5000);
    const bandStale = formatRoleBand(failingRole, t0 + 5000);
    assert.equal(bandStale.offline, false);
    assert.equal(bandStale.staleSec, 5);

    // Failure >= STALE_MS flips band to offline
    const expiredRole = nextRole(onlineRole, { ok: false }, t0 + STALE_MS);
    assert.equal(isOffline(expiredRole, t0 + STALE_MS), true);

    // Spin up live `sidecars/mission_control/main.mjs` using Antigravity's `sidecar_sdk` loader
    if (fs.existsSync(SIDECAR_LOADER)) {
      dashState.mode = 'up';
      const sidecarPort = await getFreePort();
      const sidecarProc = spawn(
        process.execPath,
        ['--import', SIDECAR_LOADER, SIDECAR_MAIN],
        {
          cwd: path.dirname(SIDECAR_MAIN),
          env: {
            ...baseEnv,
            ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:1',
            ANTIGRAVITY_CSRF_TOKEN: 'test-csrf',
            ANTIGRAVITY_SIDECAR_WEB_PORT: String(sidecarPort),
            ANTIGRAVITY_SIDECAR_UI_TOKEN: crypto.randomBytes(16).toString('hex'),
            ANTIGRAVITY_CONVERSATION_ID: 'conv-boss-1001',
          },
          stdio: ['ignore', 'pipe', 'pipe'],
        }
      );

      try {
        const ready = await waitFor(async () => {
          try {
            const res = await httpGetJson(sidecarPort, '/');
            return res.status === 200 ? res : null;
          } catch {
            return null;
          }
        }, 3000);

        assert.ok(ready, 'Sidecar HTTP server should respond on /');
        assert.match(ready.raw, /SantaClaude Mission Control/);

        const roleRes = await httpGetJson(sidecarPort, '/api/role-state?conversationId=conv-boss-1001');
        assert.equal(roleRes.status, 200);
        assert.equal(roleRes.body.dashboardUrl, `http://127.0.0.1:${dashServer.port}`);
        assert.equal(roleRes.body.band.offline, false);
        assert.equal(roleRes.body.band.label, 'Boss #7 · Deploy service');
        assert.equal(roleRes.body.band.swarmCount, 2);
        assert.equal(roleRes.body.band.subagentCount, 1);
        assert.match(roleRes.body.band.swarmLine, /🐝 swarm pipe-42 · 2 running:/);
      } finally {
        sidecarProc.kill('SIGTERM');
      }
    }
  });
});
