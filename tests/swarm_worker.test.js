// Regressions in how the swarm runs one worker (mods/claude-mod/dist, real code; `claude` is a stub on PATH):
//  - "[claude-code:unrecognized_model]" (harmless CLI notice for every 9router model) sat in the live log next to
//    the real error and was read as the cause
//  - a worker exiting non-zero failed the task without trying the next model in the pool
//  - an existing .worktrees/task_<id> was reused as-is → the worker ran on a stale commit
//  - `git worktree add` failing silently ran the worker in the main checkout; worktrees were never removed
//  - a worker that exits 0 completes its task even when its report never says "JOB DONE" (owner decision
//    2026-10-17: the completion-marker gate is gone; the boss reads the report to judge partial work)
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const util = require('util');
const { execFileSync } = require('child_process');
const { stripInheritedEnv } = require('./helpers/env');

const tmp = p => fs.mkdtempSync(path.join(os.tmpdir(), p));
const home = tmp('sw-home-');
const root = tmp('sw-root-');
const bin = tmp('sw-bin-');
const argsDir = tmp('sw-args-');
fs.mkdirSync(path.join(root, 'config'));
const rot = ['auth', 'bad', 'good'].map(model => ({ provider: 'a', model, weight: 1 }));
fs.writeFileSync(path.join(root, 'config', 'santaclaude.json'), JSON.stringify({
  mode_routes: { fast: { rotation: rot } }, shared_pool: { rotation: rot }, engine_policy: { step_timeout_seconds: 60 },
}));
// stub CLI: argv is `--print --model <m> ...`; every argv is recorded so tests can assert the real flags.
// <m>.mcpls lists every file under the private MCP config dir at launch (proves an earlier attempt's file is gone).
// mcp-hold*: writes <m>.ready, then waits for $SW_MCP_RELEASE (max ~30 s) so a test can inspect its config file.
fs.writeFileSync(path.join(bin, 'claude'), `#!/bin/sh
printf '%s\\0' "$@" > "${argsDir}/$3.args"
cat > "${argsDir}/$3.prompt"
find "$HOME/.santaclaude/mcp-configs" -type f > "${argsDir}/$3.mcpls" 2>/dev/null
echo '[claude-code:unrecognized_model] {"model":"'$3'","query_source":"sdk"}' >&2
case "$3" in
  mcp-hold*) : > "${argsDir}/$3.ready"
        i=0; while [ ! -f "$SW_MCP_RELEASE" ] && [ $i -lt 600 ]; do sleep 0.05; i=$((i+1)); done
        echo '{"type":"result","subtype":"success","is_error":false,"result":"done"}'; exit 0 ;;
  mcp-fail) echo 'mcp worker failed' >&2; exit 1 ;;
  bad)  echo 'upstream exploded' >&2; exit 1 ;;
  hang) echo '{"type":"stream_event","event":{"type":"message_start"}}'; sleep 60 ;;
  auth) echo 'Not logged in · Please run /login'; exit 1 ;;
  envdump) echo "$SANTA_WORKER_MEMORY_TOKEN|$SANTA_RUN_ID" > "$SW_ENVDUMP"
        echo '{"type":"result","subtype":"success","is_error":false,"result":"done\\\\n**JOB DONE**"}'; exit 0 ;;
  linger-child) echo '{"type":"result","subtype":"success","is_error":false,"result":"done\\\\n**JOB DONE**"}'
        sleep 300 &
        echo $! > "$SW_LINGER_PID"
        exit 0 ;;
  linger-self) echo "$$" > "$SW_LINGER_PID"
        echo '{"type":"result","subtype":"success","is_error":false,"result":"done\\\\n**JOB DONE**"}'
        exec sleep 300 ;;
  stopped|marked)
        case "$3" in
          stopped) echo '{"type":"result","subtype":"success","is_error":false,"result":"Stopped: port busy, see report"}' ;;
          marked) echo '{"type":"result","subtype":"success","is_error":false,"result":"Installed and verified\\\\n**JOB DONE**  \\\\n  "}' ;;
        esac
        exit 0 ;;
  *)    echo '{"type":"stream_event","event":{"type":"content_block_delta"}}'
        echo '{"type":"assistant","message":{"content":[{"type":"text","text":"done by '$3'"},{"type":"tool_use","name":"Bash","input":{"command":"ls"}}]}}'
        echo '{"type":"result","subtype":"success","is_error":false,"result":"done\\\\n**JOB DONE**"}'; exit 0 ;;
esac
`, { mode: 0o755 });
// User-scope MCP servers the runner may resolve (claudeMcpServers reads $CLAUDE_CONFIG_DIR/.claude.json).
// Explicit types keep the resolved entry byte-identical to the fixture; ${VAR} must stay unexpanded and the
// literal header must pass through untouched. Assertions on these are Boolean so a failure never prints them.
const claudeCfgDir = tmp('sw-claudecfg-');
const MCP_FIXTURE = {
  alpha: { type: 'http', url: 'https://alpha.invalid/mcp',
           headers: { Authorization: 'Bearer ${SW_FIXTURE_ALPHA_TOKEN}', 'X-Fixture-Header': 'fixture-literal-header' } },
  beta: { type: 'stdio', command: 'beta-mcp-fixture', args: ['--serve'], env: { BETA_FIXTURE_KEY: '${SW_FIXTURE_BETA_KEY}' } },
  gamma: { type: 'stdio', command: 'gamma-mcp-fixture', args: [] },
};
fs.writeFileSync(path.join(claudeCfgDir, '.claude.json'), JSON.stringify({ mcpServers: MCP_FIXTURE }));

stripInheritedEnv();
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = root;
process.env.PATH = `${bin}:${process.env.PATH}`;
process.env.CLAUDE_CONFIG_DIR = claudeCfgDir; // never the real ~/.claude.json
const mcpDir = path.join(home, '.santaclaude', 'mcp-configs');

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'supervisor');
const { SupervisorBridge } = require(path.join(DIST, 'supervisorBridge.js'));
const { DAGPipelineRunner } = require(path.join(DIST, 'dagRunner.js'));
const { StreamJsonLog, stderrLines, appendLog } = require(path.join(DIST, 'workerOutput.js'));

const badge = model => ({ provider: 'a', model, effort: 'low', backend: '9router' });
const llm = (id, model) => ({ id, title: id, type: 'llm_worker', prompt: 'do it', scope: [], dependsOn: [], status: 'pending', liveLog: [], modelBadge: badge(model) });
const pipeline = tasks => ({ pipelineId: `pipe_w_${Math.random().toString(36).slice(2)}`, name: 't', status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks });
const dependent = id => ({ ...llm(id, 'good'), dependsOn: ['first'] });
const bridge = () => { const b = new SupervisorBridge(); b.sendMacNotification = () => {}; return b; };
const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null,
  proposeTaskSkill: async () => { throw Error('no task skill should be proposed'); } };
const runner = (tokens = { mintRunToken: async () => null }) => new DAGPipelineRunner(bridge(), 4, tokens, undefined, skills);
const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' }).trim();
const repo = () => { const d = tmp('sw-repo-'); git(d, 'init', '-q'); git(d, 'commit', '-q', '--allow-empty', '-m', 'one'); return d; };

// Regression (owner decision 2026-10-17): the old contract is back — a successful exit completes the task,
// and no completion-marker instruction may be appended to the worker's argv.
test('claude worker argv has no JOB DONE instruction and no --append-system-prompt', async () => {
  const p = pipeline([llm('t', 'marked')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  const a = fs.readFileSync(path.join(argsDir, 'marked.args'), 'utf8').split('\0').slice(0, -1);
  assert.ok(!a.some(x => x.includes('JOB DONE')), `claude argv must not carry a JOB DONE instruction: ${JSON.stringify(a)}`);
  assert.ok(!a.includes('--append-system-prompt'), 'claude argv must not carry --append-system-prompt');
  assert.ok(a.includes('--print'), 'Claude still runs in print mode');
  assert.doesNotMatch(fs.readFileSync(path.join(argsDir, 'marked.prompt'), 'utf8'), /JOB DONE|end your final answer/);
});

// Regression (owner decision 2026-10-17): exit 0 with a report that never says "JOB DONE" completes the
// task and unblocks its dependent — no confirmation, no failure.
test('exit 0 without a final-answer marker completes and unblocks a dependent', async () => {
  const first = llm('first', 'stopped');
  const p = pipeline([first, dependent('after')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  assert.strictEqual(p.status, 'completed');
  assert.deepStrictEqual(p.tasks.map(t => t.status), ['completed', 'completed']);
  assert.strictEqual(first.exitCode, 0);
  assert.doesNotMatch(first.liveLog.join('\n'), /completion marker|Relay Failover|handing off|attempt 2/);
  assert.match(p.tasks[1].liveLog.join('\n'), /attempt 1/);
});

test('exit 0 whose report happens to contain the marker also completes and unblocks a dependent', async () => {
  const p = pipeline([llm('first', 'marked'), dependent('after')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  assert.strictEqual(p.status, 'completed');
  assert.deepStrictEqual(p.tasks.map(t => t.status), ['completed', 'completed']);
  assert.match(p.tasks[1].liveLog.join('\n'), /attempt 1/);
});

test('worker exiting non-zero relays to the next model; the harmless CLI notice never reaches the log', async () => {
  const p = pipeline([llm('t', 'bad')]);
  assert.strictEqual(await runner().executePipeline(p, tmp('sw-')), true);
  const log = p.tasks[0].liveLog.join('\n');
  assert.match(log, /bad exited 1 → handing off to good/);
  assert.match(log, /\[ERR\] upstream exploded/);
  assert.match(log, /done by good/);
  assert.match(log, /🔧 Bash: \{"command":"ls"\}/);
  assert.doesNotMatch(log, /unrecognized_model/);
  assert.doesNotMatch(log, /stream_event|"type":"result"/); // raw events are progress, not log lines
  assert.strictEqual(p.tasks[0].modelBadge.model, 'good');
});

test('a worker SIGKILLed from the dashboard (its recorded pid) is relayed to the next model', async () => {
  const p = pipeline([llm('t', 'hang')]);
  const done = runner().executePipeline(p, tmp('sw-'));
  while (!p.tasks[0].pid) await new Promise(r => setTimeout(r, 50));
  const pid = p.tasks[0].pid;
  process.kill(-pid, 'SIGKILL'); // what the dashboard does
  assert.strictEqual(await done, true);
  const log = p.tasks[0].liveLog.join('\n');
  assert.match(log, /⛔ killed by external SIGKILL \(not sent by the runner\)/);
  assert.match(log, /hang killed by external SIGKILL .* → handing off to/);
  assert.strictEqual(p.tasks[0].pid, undefined);
});

test('login/gateway failure is not relayed (every model would fail the same way)', async () => {
  const p = pipeline([llm('t', 'auth')]);
  assert.strictEqual(await runner().executePipeline(p, tmp('sw-')), false);
  const log = p.tasks[0].liveLog.join('\n');
  assert.match(log, /Not logged in/);
  assert.match(log, /Gateway\/login failure/);
  assert.doesNotMatch(log, /handing off/);
});

// Without this the worker inherits every user-scope MCP server from ~/.claude.json: 3 stdio servers spawned
// (uvx elevenlabs-mcp, npm exec @brave/brave-search-mcp-server, npm exec firecrawl-mcp) plus 5 HTTP servers
// handshaked (z.ai web-search-prime / web-reader / zread, fal, pixellab) — slow startup and dozens of unused
// tool schemas per worker, none of which a code task needs.
test('claude worker is launched with an empty strict MCP config', async () => {
  const p = pipeline([llm('mcpcheck', 'mcp-empty')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  const a = fs.readFileSync(path.join(argsDir, 'mcp-empty.args'), 'utf8').split('\0').slice(0, -1);
  assert.strictEqual(a[0], '--print', 'every other claude flag stays in place');
  assert.ok(a.includes('--strict-mcp-config'), 'the worker must ignore ~/.claude.json MCP servers');
  const i = a.indexOf('--mcp-config');
  assert.notStrictEqual(i, -1, '--mcp-config must be passed');
  // strengthened: a task without mcpServers keeps the exact inline literal; no file, no resolution, no MCP log line
  assert.strictEqual(a[i + 1], '{"mcpServers":{}}', 'default stays the inline empty literal');
  assert.doesNotMatch(p.tasks[0].liveLog.join('\n'), /🔌 MCP/);
  assert.deepStrictEqual(filesUnder(mcpDir), []);
});

test('an empty mcpServers array is the default: inline empty strict config, no MCP log line', async () => {
  const p = pipeline([{ ...llm('mcpe', 'mcp-emptyarr'), mcpServers: [] }]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  const a = fs.readFileSync(path.join(argsDir, 'mcp-emptyarr.args'), 'utf8').split('\0').slice(0, -1);
  assert.ok(a.includes('--strict-mcp-config'));
  assert.strictEqual(a[a.indexOf('--mcp-config') + 1], '{"mcpServers":{}}');
  assert.doesNotMatch(p.tasks[0].liveLog.join('\n'), /🔌 MCP/);
  assert.deepStrictEqual(filesUnder(mcpDir), []);
});

// ---- task-level MCP opt-in (task.mcpServers) ----
// Old behaviour (pre-fix): cliBackends hard-coded `--mcp-config '{"mcpServers":{}}'` for every claude worker and
// dagRunner never looked at task.mcpServers, so a task that asked for a server got none, no config file was ever
// written, and no "🔌 MCP → claude" line was logged. Every test below fails on that code at the marked assertion.
const argvOf = model => fs.readFileSync(path.join(argsDir, `${model}.args`), 'utf8').split('\0').slice(0, -1);
const mcpTask = (id, model, mcpServers) => ({ ...llm(id, model), mcpServers });
const filesUnder = dir => fs.existsSync(dir)
  ? fs.readdirSync(dir, { recursive: true }).filter(name => fs.statSync(path.join(dir, name)).isFile()).map(name => path.join(dir, name)) : [];
const waitForFile = async (file, ms = 20000) => {
  const end = Date.now() + ms;
  while (!fs.existsSync(file)) { if (Date.now() > end) throw Error(`timed out waiting for ${path.basename(file)}`); await new Promise(r => setTimeout(r, 25)); }
};
// The --mcp-config value of a launch: must be a private file path once a task opts in.
const mcpConfigPathOf = a => {
  assert.ok(a.includes('--strict-mcp-config'), 'the worker must stay on a strict MCP config');
  const i = a.indexOf('--mcp-config');
  assert.notStrictEqual(i, -1, '--mcp-config must be passed');
  const value = a[i + 1] || '';
  // OLD CODE FAILS HERE: the value was the inline literal {"mcpServers":{}}, never a file path
  assert.ok(path.isAbsolute(value), 'a task with mcpServers must get --mcp-config <absolute file path>, not inline JSON');
  assert.ok(value.startsWith(mcpDir + path.sep), 'the config file must live under $HOME/.santaclaude/mcp-configs');
  return value;
};
// Parse without letting a SyntaxError message echo file content into the test output.
const readConfig = file => {
  try { return JSON.parse(fs.readFileSync(file, 'utf8')); }
  catch { assert.fail('MCP config file is not valid JSON'); }
};
const configOrLiteral = value => value.trim().startsWith('{') ? (() => { try { return JSON.parse(value); } catch { assert.fail('inline MCP config is not valid JSON'); } })() : readConfig(value);
// Entry equality is a Boolean so a mismatch can never print an entry (headers/env) into the log.
const sameEntry = (actual, name) => util.isDeepStrictEqual(actual, MCP_FIXTURE[name]);

test('a task that requests a known MCP server gets a private strict config file holding only that entry, removed after exit', { timeout: 40000 }, async (t) => {
  const release = path.join(tmp('sw-mcp-rel-'), 'go');
  process.env.SW_MCP_RELEASE = release;
  // the ${VAR} reference must reach the file unexpanded even when the runner's env could expand it
  process.env.SW_FIXTURE_ALPHA_TOKEN = 'runner-env-value-must-not-be-substituted';
  t.after(() => { delete process.env.SW_MCP_RELEASE; delete process.env.SW_FIXTURE_ALPHA_TOKEN; });
  const p = pipeline([mcpTask('mcpk', 'mcp-hold-known', ['alpha'])]);
  const done = runner().executePipeline(p, repo());
  let cfgPath;
  try {
    await waitForFile(path.join(argsDir, 'mcp-hold-known.ready'));
    cfgPath = mcpConfigPathOf(argvOf('mcp-hold-known'));
    // while the worker runs: the file exists, 0600 in a 0700 dir
    assert.ok(fs.existsSync(cfgPath), 'the config file must exist while the worker is running');
    assert.strictEqual(fs.statSync(cfgPath).mode & 0o777, 0o600, 'config file mode');
    assert.strictEqual(fs.statSync(path.dirname(cfgPath)).mode & 0o777, 0o700, 'config dir mode');
    const cfg = readConfig(cfgPath);
    assert.deepStrictEqual(Object.keys(cfg), ['mcpServers'], 'top level is exactly { mcpServers }');
    assert.deepStrictEqual(Object.keys(cfg.mcpServers), ['alpha'], 'only the requested server, never beta/gamma');
    assert.ok(sameEntry(cfg.mcpServers.alpha, 'alpha'),
      'the entry must be serialized exactly as Claude resolved it (explicit type, ${VAR} reference, literal header)');
  } finally {
    fs.writeFileSync(release, '');
    await done;
  }
  assert.strictEqual(p.tasks[0].status, 'completed');
  assert.strictEqual(fs.existsSync(cfgPath), false, 'the config file must be removed after a normal exit');
  assert.deepStrictEqual(filesUnder(mcpDir), [], 'no MCP config file may outlive its worker');
  assert.match(p.tasks[0].liveLog.join('\n'), /🔌 MCP → claude: 1 enabled \(alpha\), 0 unknown/);
});

test('mixed known and unknown MCP servers: the log counts and names both, the config holds only the known ones', { timeout: 40000 }, async (t) => {
  const release = path.join(tmp('sw-mcp-rel-'), 'go');
  process.env.SW_MCP_RELEASE = release;
  t.after(() => { delete process.env.SW_MCP_RELEASE; });
  const p = pipeline([mcpTask('mcpm', 'mcp-hold-mixed', ['beta', 'nope', 'gamma', 'zzz'])]);
  const done = runner().executePipeline(p, repo());
  let cfgPath;
  try {
    await waitForFile(path.join(argsDir, 'mcp-hold-mixed.ready'));
    cfgPath = mcpConfigPathOf(argvOf('mcp-hold-mixed'));
    const cfg = readConfig(cfgPath);
    assert.deepStrictEqual(Object.keys(cfg.mcpServers).sort(), ['beta', 'gamma'], 'unknown names never reach the config');
    assert.ok(sameEntry(cfg.mcpServers.beta, 'beta') && sameEntry(cfg.mcpServers.gamma, 'gamma'),
      'known entries must be serialized unchanged');
  } finally {
    fs.writeFileSync(release, '');
    await done;
  }
  assert.strictEqual(fs.existsSync(cfgPath), false, 'config removed after exit');
  const log = p.tasks[0].liveLog.join('\n');
  assert.match(log, /🔌 MCP → claude: 2 enabled \(beta, gamma\), 2 unknown \(nope, zzz\)/);
  assert.doesNotMatch(log, /empty strict config/, 'two servers were enabled');
});

test('a task whose MCP servers are all unknown runs on an empty strict config and says so', async () => {
  const p = pipeline([mcpTask('mcpu', 'mcp-none', ['nope'])]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  const a = argvOf('mcp-none');
  assert.ok(a.includes('--strict-mcp-config'), 'still strict: never fall back to ~/.claude.json');
  const i = a.indexOf('--mcp-config');
  assert.notStrictEqual(i, -1, '--mcp-config must be passed');
  // file or inline literal are both acceptable here, but it must be empty (and a file must already be gone)
  if (!a[i + 1].trim().startsWith('{')) assert.strictEqual(fs.existsSync(a[i + 1]), false, 'config removed after exit');
  else assert.deepStrictEqual(configOrLiteral(a[i + 1]), { mcpServers: {} });
  // OLD CODE FAILS HERE: no MCP line at all
  assert.match(p.tasks[0].liveLog.join('\n'), /🔌 MCP → claude: 0 enabled, 1 unknown \(nope\); empty strict config/);
  assert.deepStrictEqual(filesUnder(mcpDir), []);
});

test('a failed MCP attempt removes its config before the relay launches the next model', { timeout: 40000 }, async () => {
  const p = pipeline([mcpTask('mcpf', 'mcp-fail', ['alpha'])]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  const log = p.tasks[0].liveLog.join('\n');
  assert.match(log, /mcp-fail exited 1 → handing off to bad/);
  assert.match(log, /bad exited 1 → handing off to good/);
  const failedCfg = mcpConfigPathOf(argvOf('mcp-fail'));
  const relayCfg = mcpConfigPathOf(argvOf('bad')); // every relay attempt of the task keeps its opt-in
  assert.notStrictEqual(relayCfg, failedCfg, 'each attempt gets its own config file');
  const seenByRelay = fs.readFileSync(path.join(argsDir, 'bad.mcpls'), 'utf8').split('\n').filter(Boolean);
  assert.ok(!seenByRelay.some(f => path.basename(f) === path.basename(failedCfg)),
    'the failed attempt\'s config file was still on disk when the relay launched');
  assert.ok(seenByRelay.some(f => path.basename(f) === path.basename(relayCfg)), 'the relay saw its own config at launch');
  assert.strictEqual(fs.existsSync(failedCfg), false);
  assert.deepStrictEqual(filesUnder(mcpDir), [], 'no MCP config file may outlive the task');
});

test('a claude spawn failure still removes the MCP config file', { timeout: 40000 }, async (t) => {
  // PATH without the stub dir and without any real `claude` (only /usr/bin, /bin: git, ps, sh live there)
  const savedPath = process.env.PATH;
  for (const dir of ['/usr/bin', '/bin']) assert.strictEqual(fs.existsSync(path.join(dir, 'claude')), false, `${dir}/claude would be a real CLI`);
  process.env.PATH = '/usr/bin:/bin';
  t.after(() => { process.env.PATH = savedPath; });
  const p = pipeline([mcpTask('mcps', 'mcp-nospawn', ['alpha'])]);
  assert.strictEqual(await runner().executePipeline(p, repo()), false);
  process.env.PATH = savedPath;
  const log = p.tasks[0].liveLog.join('\n');
  assert.match(log, /spawn failed/);
  // OLD CODE FAILS HERE: the opt-in was never resolved, so there was nothing to clean up
  assert.match(log, /🔌 MCP → claude: 1 enabled \(alpha\), 0 unknown/);
  assert.deepStrictEqual(filesUnder(mcpDir), [], 'a worker that never started must not leave its config behind');
});

test('private MCP filenames support long Unicode task ids without escaping the directory', () => {
  const { workerMcpConfig } = require(path.join(DIST, 'mcpSync.js'));
  const d = tmp('sw-mcp-long-');
  for (const id of ['งาน'.repeat(40), 'x'.repeat(200), '../nested/task']) {
    const config = workerMcpConfig(d, ['alpha'], `pipeline/${id}/1`, id);
    try {
      assert.strictEqual(path.dirname(config.path), mcpDir);
      assert.ok(path.basename(config.path).length <= 165);
      assert.ok(sameEntry(readConfig(config.path).mcpServers.alpha, 'alpha'), 'entry remains unchanged');
    } finally { fs.unlinkSync(config.path); }
  }
});

test('MCP resolver errors never echo source contents', async () => {
  const source = path.join(claudeCfgDir, '.claude.json');
  fs.writeFileSync(source, '{"mcpServers": fixture-malformed-private-value');
  try {
    const p = pipeline([mcpTask('mcperror', 'mcp-error', ['alpha'])]);
    assert.strictEqual(await runner().executePipeline(p, repo()), false);
    const log = p.tasks[0].liveLog.join('\n');
    assert.ok(log.includes('MCP opt-in config could not be prepared'), 'sanitized error is reported');
    assert.ok(!log.includes('fixture-malformed-private-value'), 'parse error must not expose source values');
    assert.deepStrictEqual(filesUnder(mcpDir), []);
  } finally { fs.writeFileSync(source, JSON.stringify({ mcpServers: MCP_FIXTURE })); }
});

test('stream parser survives chunk splits and keeps non-JSON output', () => {
  const s = new StreamJsonLog();
  const line = JSON.stringify({ type: 'assistant', message: { content: [{ type: 'text', text: 'hello' }] } });
  assert.deepStrictEqual(s.feed(line.slice(0, 20)), []);
  assert.deepStrictEqual(s.feed(line.slice(20) + '\nplain text\n{"type":"result","is_error":true,"result":"kaput"}'), ['hello', 'plain text']);
  assert.deepStrictEqual(s.flush(), ['❌ kaput']);
  assert.deepStrictEqual(stderrLines('[claude-code:unrecognized_model] {"model":"x"}\nreal error\n\n'), ['real error']);
});

test('live log is capped', () => {
  const t = { liveLog: [] };
  for (let i = 0; i < 5000; i++) appendLog(t, `l${i}`);
  assert.ok(t.liveLog.length <= 2000);
  assert.strictEqual(t.liveLog.at(-1), 'l4999');
});

test('leftover clean worktree is recreated at the current HEAD, not reused stale', async () => {
  const d = repo(); const b = bridge();
  const wt = await b.createInstantWorktree('a', d);
  git(d, 'commit', '-q', '--allow-empty', '-m', 'two');
  assert.notStrictEqual(git(wt, 'rev-parse', 'HEAD'), git(d, 'rev-parse', 'HEAD'));
  assert.strictEqual(await b.createInstantWorktree('a', d), wt);
  assert.strictEqual(git(wt, 'rev-parse', 'HEAD'), git(d, 'rev-parse', 'HEAD'));
});

test('leftover worktree holding unmerged work is refused, never overwritten', async () => {
  const d = repo(); const b = bridge();
  const wt = await b.createInstantWorktree('a', d);
  fs.writeFileSync(path.join(wt, 'work.txt'), 'unmerged');
  await assert.rejects(() => b.createInstantWorktree('a', d), /unmerged work/);
  assert.strictEqual(fs.readFileSync(path.join(wt, 'work.txt'), 'utf8'), 'unmerged');
  git(wt, 'add', '.'); git(wt, 'commit', '-q', '-m', 'worker commit'); // committed-but-unmerged counts too
  await assert.rejects(() => b.createInstantWorktree('a', d), /unmerged work/);
  // through the runner: the task fails with the reason instead of running anywhere
  const p = pipeline([{ id: 'a', title: 'a', type: 'script_only', command: 'true', scope: [], dependsOn: [], status: 'pending', liveLog: [] }]);
  assert.strictEqual(await runner().executePipeline(p, d), false);
  assert.match(p.tasks[0].liveLog.join('\n'), /unmerged work/);
});

test('a failing `git worktree add` fails the task instead of running in the main checkout', async () => {
  const d = repo(); const b = bridge();
  fs.mkdirSync(path.join(d, '.worktrees', 'task_a'), { recursive: true });
  fs.writeFileSync(path.join(d, '.worktrees', 'task_a', 'stray.txt'), 'x'); // not a worktree, not empty
  await assert.rejects(() => b.createInstantWorktree('a', d), /not a git worktree/);
  assert.strictEqual((await b.createInstantWorktree('a', tmp('sw-nogit-'))).includes('.worktrees'), false); // non-git: no isolation possible
});

test('worktree is removed after a task that left nothing behind, kept when the worker changed files', async () => {
  const d = repo();
  const t = (id, command) => ({ id, title: id, type: 'script_only', command, scope: [], dependsOn: [], status: 'pending', liveLog: [] });
  const p = pipeline([t('noop', 'true'), t('writer', 'echo hi > out.txt')]);
  assert.strictEqual(await runner().executePipeline(p, d), true);
  assert.strictEqual(fs.existsSync(path.join(d, '.worktrees', 'task_noop')), false);
  assert.strictEqual(fs.readFileSync(path.join(d, '.worktrees', 'task_writer', 'out.txt'), 'utf8'), 'hi\n');
  assert.doesNotMatch(git(d, 'worktree', 'list'), /task_noop/);
});

// Phase C4: a worker holds its own run token, never the boss's worker-memory key
test('each worker attempt gets its own run token and never inherits the boss key', async () => {
  const dump = path.join(tmp('sw-env-'), 'env');
  process.env.SW_ENVDUMP = dump;
  process.env.SANTA_WORKER_MEMORY_TOKEN = 'adm_boss.key';
  try {
    const calls = [];
    const minted = { mintRunToken: async (project, runId, ttl) => { calls.push({ project, runId, ttl }); return 'run_abc.secret'; } };
    const p = pipeline([llm('t1', 'envdump')]);
    assert.strictEqual(await runner(minted).executePipeline(p, repo()), true);
    assert.strictEqual(fs.readFileSync(dump, 'utf8').trim(), `run_abc.secret|${p.pipelineId}/t1/1`);
    assert.strictEqual(calls[0].runId, `${p.pipelineId}/t1/1`);
    assert.ok(calls[0].ttl >= 3600);

    const q = pipeline([llm('t2', 'envdump')]);
    assert.strictEqual(await runner().executePipeline(q, repo()), true);      // minting failed
    assert.strictEqual(fs.readFileSync(dump, 'utf8').trim(), `|${q.pipelineId}/t2/1`);
    assert.match(q.tasks[0].liveLog.join('\n'), /No run token for this worker/);
  } finally {
    delete process.env.SW_ENVDUMP;
    delete process.env.SANTA_WORKER_MEMORY_TOKEN;
  }
});

test('a swarm worker without a run token does not fall back to the boss key file', () => {
  const h = tmp('sw-keyhome-');
  fs.mkdirSync(path.join(h, '.santaclaude'));
  fs.writeFileSync(path.join(h, '.santaclaude', 'worker-memory.token'), 'adm_boss.key');
  const { SantaServicesBridge } = require(path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'services', 'bridgeClient.js'));
  const saved = { HOME: process.env.HOME, SANTA_SWARM: process.env.SANTA_SWARM };
  process.env.HOME = h;
  try {
    process.env.SANTA_SWARM = '1';
    assert.strictEqual(new SantaServicesBridge().workerMemoryToken, '');
    delete process.env.SANTA_SWARM;
    assert.strictEqual(new SantaServicesBridge().workerMemoryToken, 'adm_boss.key');   // the boss session still uses it
  } finally {
    process.env.HOME = saved.HOME;
    if (saved.SANTA_SWARM === undefined) delete process.env.SANTA_SWARM; else process.env.SANTA_SWARM = saved.SANTA_SWARM;
  }
});

test('linger-child: worker exiting 0 settles without waiting for background child holding stdout pipe and kills process group', { timeout: 6000 }, async (t) => {
  const pidFile = path.join(tmp('sw-linger-'), 'pid');
  process.env.SW_LINGER_PID = pidFile;
  let childPid = 0;
  t.after(() => {
    delete process.env.SW_LINGER_PID;
    try {
      if (!childPid && fs.existsSync(pidFile)) childPid = Number(fs.readFileSync(pidFile, 'utf8').trim());
      if (childPid) process.kill(-childPid, 'SIGKILL');
    } catch {}
    try { if (childPid) process.kill(childPid, 'SIGKILL'); } catch {}
  });
  const start = Date.now();
  const p = pipeline([llm('t', 'linger-child')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  const elapsed = Date.now() - start;
  assert.ok(elapsed < 10_000, `expected < 10s, took ${elapsed}ms`);
  assert.strictEqual(p.tasks[0].status, 'completed');
  assert.strictEqual(p.tasks[0].exitCode, 0);
  const log = p.tasks[0].liveLog.join('\n');
  assert.doesNotMatch(log, /stalled|Relay/i);
  childPid = Number(fs.readFileSync(pidFile, 'utf8').trim());
  assert.ok(childPid > 0);
  assert.throws(() => process.kill(childPid, 0));
});

test('linger-self: worker that does not exit after its final answer is terminated after ~10s grace with exit 0', { timeout: 18000 }, async (t) => {
  const pidFile = path.join(tmp('sw-linger-'), 'pid');
  process.env.SW_LINGER_PID = pidFile;
  let stubPid = 0;
  t.after(() => {
    delete process.env.SW_LINGER_PID;
    try {
      if (!stubPid && fs.existsSync(pidFile)) stubPid = Number(fs.readFileSync(pidFile, 'utf8').trim());
      if (stubPid) process.kill(-stubPid, 'SIGKILL');
    } catch {}
    try { if (stubPid) process.kill(stubPid, 'SIGKILL'); } catch {}
  });
  const start = Date.now();
  const p = pipeline([llm('t', 'linger-self')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  const elapsed = Date.now() - start;
  assert.ok(elapsed >= 8_000 && elapsed <= 25_000, `expected 8s..25s, took ${elapsed}ms`);
  assert.strictEqual(p.tasks[0].status, 'completed');
  assert.strictEqual(p.tasks[0].exitCode, 0);
  const log = p.tasks[0].liveLog.join('\n');
  assert.match(log, /did not exit after its final answer/);
  assert.doesNotMatch(log, /stalled|Relay/i);
  stubPid = Number(fs.readFileSync(pidFile, 'utf8').trim());
  assert.ok(stubPid > 0);
  assert.throws(() => process.kill(stubPid, 0));
});

