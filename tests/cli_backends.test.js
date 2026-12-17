// agy / muse as swarm backends (mods/claude-mod/dist, real dagRunner; `agy` and `muse` are stubs on PATH that print the
// stream-json event shapes checked on agy 1.2.16/1.3.0 and Muse 1.4.2/1.4.3; prompts use stdin/private files):
//  - both CLIs exit 0 even when the turn failed or a permission was denied → the task must fail and relay anyway
//  - a pool may mix CLIs: a login failure skips only that CLI's models, it does not end the relay
//  - workers run in the task worktree with the flags that let them work unattended
//  - agy offers claude-* model ids; the claude-CLI deny-list must not drop them from the pool
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync, spawnSync } = require('child_process');
const { cleanEnv, stripInheritedEnv } = require('./helpers/env');

const tmp = p => fs.mkdtempSync(path.join(os.tmpdir(), p));
const home = tmp('cb-home-');
const root = tmp('cb-root-');
const bin = tmp('cb-bin-');
const argsDir = tmp('cb-args-');
fs.mkdirSync(path.join(root, 'config'));
const entry = (provider, model) => ({ provider, model, weight: 1 });
const rot = [entry('agy', 'gem-denied'), entry('muse', 'spark-ok'), entry('muse', 'spark-auth'), entry('agy', 'gem-noresult'),
             entry('agy', 'gem-ok'), entry('agy', 'claude-opus-5-5-high'), entry('muse', 'spark-fail')];
fs.writeFileSync(path.join(root, 'config', 'santawork.json'), JSON.stringify({
  mode_routes: { fast: { rotation: rot } }, shared_pool: { rotation: rot }, engine_policy: { step_timeout_seconds: 60 },
}));

// argv: `models` OR `--print= --input-format stream-json --output-format stream-json --model <m> …`
fs.writeFileSync(path.join(bin, 'agy'), `#!/bin/sh
if [ "$1" = "models" ]; then
  echo "Fetching available models..."
  printf 'gem-denied-low\\tGem Denied (Low)\\n'
  printf 'gem-noresult-low\\tGem NoResult (Low)\\n'
  printf 'gem-stopped-low\\tGem Stopped (Low)\\n'
  printf 'gem-ok-low\\tGem OK (Low)\\ngem-ok-medium\\tGem OK (Medium)\\n'
  printf 'claude-opus-5-5-low\\tClaude Opus 5.5 (Low)\\n'
  printf 'claude-opus-5-5-high\\tClaude Opus 5.5 (High)\\n'
  printf 'gemini-4-argon-low\\tGemini 4 Argon (Low)\\n'
  printf 'gemini-4-argon-medium\\tGemini 4 Argon (Medium)\\n'
  exit 0
fi
m="$7"
b="\${m%-*}"
"${process.execPath}" -e 'const fs=require("fs"); fs.writeFileSync(process.argv[1], JSON.parse(fs.readFileSync(0,"utf8")).message.content)' "${argsDir}/agy-$b.prompt"
printf '%s\\0' "$@" > "${argsDir}/agy-$m.args"
printf '%s\\0' "$@" > "${argsDir}/agy-$b.args"
pwd -P > "${argsDir}/agy-$m.cwd"
pwd -P > "${argsDir}/agy-$b.cwd"
c='"conversation_id":"dcbeab7e-87b4"'
printf '%s\\n' '{"event":"init",'"$c"',"init":{"model":"'$m'","cwd":"'"$(pwd)"'","permission_mode":"request-review"}}'
case "$b" in
  gem-noresult) exit 0 ;;
  gem-stopped) printf '%s\\n' '{"event":"step_update","step_update":{"step_type":"agent_response","state":"DONE","text_delta":"**JOB DONE**"}}'
    printf '%s\\n' '{"event":"result","result":{"status":"SUCCESS","response":"Stopped before installation"}}' ;;
  gem-denied)
    printf '%s\\n' '{"event":"step_update","step_update":{'"$c"',"step_index":4,"state":"ERROR","step_type":"tool","tool_name":"run_command","tool_info":{"name":"run_command","parameters":{"CommandLine":"ls"},"error":{"type":"TOOL_ERROR","message":"permission check failed for unsandboxed command"}}}}'
    printf '%s\\n' '{"event":"result","result":{'"$c"',"status":"SUCCESS","response":"","denied_actions":[{"action":"command","display_name":"RunCommand"}]}}' ;;
  *)
    printf '%s\\n' '{"event":"step_update","step_update":{'"$c"',"step_index":2,"state":"ACTIVE","step_type":"tool","tool_name":"run_command","tool_info":{"name":"run_command","parameters":{"CommandLine":"ls"}}}}'
    printf '%s\\n' '{"event":"step_update","step_update":{'"$c"',"step_index":2,"state":"DONE","step_type":"tool","tool_name":"run_command","tool_info":{"name":"run_command","parameters":{"CommandLine":"ls"}}}}'
    printf '%s\\n' '{"event":"step_update","step_update":{'"$c"',"step_index":3,"state":"ACTIVE","step_type":"agent_response","text_delta":"PO"}}'
    printf '%s\\n' '{"event":"step_update","step_update":{'"$c"',"step_index":3,"state":"DONE","step_type":"agent_response","text_delta":"NG by '$b'\\n"}}'
    printf '%s\\n' '{"event":"result","result":{'"$c"',"status":"SUCCESS","response":"PONG\\n**JOB DONE**","num_turns":1}}' ;;
esac
exit 0
`, { mode: 0o755 });

// argv ends with -- and a fixed private-file pointer; task text is read from that file.
fs.writeFileSync(path.join(bin, 'muse'), `#!/bin/sh
m="$4"; printf '%s\\0' "$@" > "${argsDir}/muse-$m.args"; pwd -P > "${argsDir}/muse-$m.cwd"
"${process.execPath}" -e 'const fs=require("fs"); const a=fs.readFileSync(process.argv[1],"utf8").split("\\0").filter(Boolean); fs.copyFileSync(a.at(-1).match(/instructions in (.*)\\.$/)[1],process.argv[2]);' "${argsDir}/muse-$m.args" "${argsDir}/muse-$m.prompt"
printf 'muse: workspace root: %s (explicit)\\nmuse: Agent delegation: auto unavailable: workspace is untrusted.\\n' "$(pwd)" >&2
rec() { printf '%s\\n' '{"schema_version":1,"stream":{"kind":"session","id":"01a1"},"record_type":"event","payload_type":"'"$1"'","payload":'"$2"'}'; }
rec run.model.configured '{"kind":"run_model_configured","provider_id":"meta","model_id":"'$m'"}'
rec task.lifecycle.started '{"kind":"task_lifecycle","event":{"kind":"started"}}'
case "$m" in
  spark-auth) rec run.terminal.failed '{"kind":"run_terminal","terminal":"failed","text":"","reason":"authRequired: no stored credentials"}' ;;
  spark-fail) rec run.terminal.failed '{"kind":"run_terminal","terminal":"failed","text":"","reason":"modelError"}' ;;
  spark-stopped) rec run.output.delta '{"text":"**JOB DONE**"}'
    rec run.terminal.completed '{"kind":"run_terminal","terminal":"completed","text":"Stopped before installation"}' ;;
  *)
    rec tool.result '{"kind":"tool_result","call_id":"c1","text":"wrote 3 bytes to c.txt","edit_facts":{"tool_name":"write_file","path":"c.txt","added":1},"correlation_facts":{"tool_name":"write_file","outcome":"success"}}'
    rec tool.result '{"kind":"tool_result","call_id":"c2","text":"{\\"command\\": \\"npm test\\", \\"exit_code\\": 0}","correlation_facts":{"tool_name":"bash","outcome":"success"}}'
    rec run.output.delta '{"kind":"run_output_delta","text":"DONE by "}'
    rec run.output.delta '{"kind":"run_output_delta","text":"'$m'"}'
    rec run.terminal.completed '{"kind":"run_terminal","terminal":"completed","text":"DONE by '$m'\\n**JOB DONE**","reason":null}' ;;
esac
exit 0
`, { mode: 0o755 });

// every pool entry here is agy/muse: spawning claude is the bug, and must never reach the real CLI
fs.writeFileSync(path.join(bin, 'claude'), '#!/bin/sh\necho "claude spawned for $3" >&2\nexit 1\n', { mode: 0o755 });

stripInheritedEnv();
process.env.HOME = home;
process.env.SANTAWORK_ROOT = root;
process.env.PATH = `${bin}:${process.env.PATH}`;

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'supervisor');
const { SupervisorBridge } = require(path.join(DIST, 'supervisorBridge.js'));
const { DAGPipelineRunner } = require(path.join(DIST, 'dagRunner.js'));
const { ModelRouter } = require(path.join(DIST, 'modelRouter.js'));
const { backendFor } = require(path.join(DIST, 'cliBackends.js'));

const badge = (provider, model) => ({ provider, model, effort: 'low', backend: '9router' });

test('Codex loads visible subscription models and treats only a terminal turn as complete', t => {
  const { getCodexSubscriptionModels, CodexStreamLog, hasCodexBinary } = require(path.join(DIST, 'cliBackends.js'));
  const codexHome = tmp('cb-codex-');
  t.after(() => fs.rmSync(codexHome, { recursive: true, force: true }));
  fs.writeFileSync(path.join(codexHome, 'models_cache.json'), JSON.stringify({ models: [
    { slug: 'visible', visibility: 'list' }, { slug: 'hidden', visibility: 'hide' }, { slug: 'visible', visibility: 'list' },
  ] }));
  assert.deepStrictEqual(getCodexSubscriptionModels({ CODEX_HOME: codexHome }), ['visible']);
  const fakeCodex = path.join(codexHome, 'codex');
  fs.writeFileSync(fakeCodex, '', { mode: 0o700 });
  assert.strictEqual(hasCodexBinary({ SANTA_CODEX_BIN: fakeCodex }), true);
  const log = new CodexStreamLog();
  const send = event => log.feed(`${JSON.stringify(event)}\n`);
  send({ type: 'thread.started', thread_id: 'codex-thread' });
  send({ type: 'item.completed', item: { type: 'agent_message', text: 'progress' } });
  assert.strictEqual(log.finalAnswer, undefined);
  assert.strictEqual(log.resultEvent, false);
  send({ type: 'item.completed', item: { type: 'agent_message', text: 'finished' } });
  send({ type: 'turn.completed' });
  assert.strictEqual(log.sessionId, 'codex-thread');
  assert.strictEqual(log.finalAnswer, 'finished');
  assert.strictEqual(log.verdict.ok, true);
  const failed = new CodexStreamLog();
  failed.feed('{"type":"turn.failed","error":{"message":"not logged in"}}\n');
  assert.deepStrictEqual(failed.verdict, { ok: false, auth: true, reason: 'not logged in' });
});

// Exercise the real launch builder against Muse's on-disk public catalog shape.
test('Muse launch chooses catalog-supported ids and rejects unavailable models', t => {
  const oldDataHome = process.env.XDG_DATA_HOME;
  const dataHome = tmp('muse-catalog-');
  process.env.XDG_DATA_HOME = dataHome;
  const dir = path.join(dataHome, 'muse', 'model-catalog');
  fs.mkdirSync(dir, { recursive: true });
  const file = path.join(dir, '6d657461__p746268.json');
  const write = ids => fs.writeFileSync(file, JSON.stringify({ provider_id: 'meta', rows: ids.map(model_id => ({ model_id })) }));
  const { workerLaunch } = require(path.join(DIST, 'dagRunner.js'));
  const launch = (model, effort = 'medium') => {
    const result = workerLaunch({ id: 'probe', prompt: 'reply OK' }, 'probe', root,
      { ...badge('muse', model), effort }, '', '', null, 'probe');
    t.after(() => fs.rmSync(result.promptFile, { force: true }));
    return result;
  };
  try {
    write(['muse-wonder-full-1.0-medium']);
    const suffixed = launch('muse-wonder-full-1.0-low');
    assert.strictEqual(suffixed.args[3], 'muse-wonder-full-1.0-medium');
    assert.ok(!suffixed.args.includes('--disable-sandbox'));
    assert.ok(!suffixed.args.includes('--trust-workspace'));
    assert.throws(() => launch('muse-wonder-full-1.0', 'high'), /muse has no muse-wonder-full-1.0-high/);
    write(['muse-wonder-1.0']);
    assert.strictEqual(launch('muse-wonder-1.0').args[3], 'muse-wonder-1.0');
    assert.throws(() => launch('muse-wonder-full-1.0'), /muse has no/);
    fs.writeFileSync(file, '{invalid');
    assert.strictEqual(launch('muse-wonder-1.0').args[3], 'muse-wonder-1.0');
  } finally {
    if (oldDataHome === undefined) delete process.env.XDG_DATA_HOME;
    else process.env.XDG_DATA_HOME = oldDataHome;
    fs.rmSync(dataHome, { recursive: true, force: true });
  }
});
// Remote host has no permissions.defaultMode; the launch must not depend on the local user's bypass default.
test('Claude worker explicitly selects unattended permissions with a remote-like HOME', () => {
  const { workerLaunch } = require(path.join(DIST, 'dagRunner.js'));
  const fixture = tmp('remote-worker-');
  const remoteHome = path.join(fixture, 'Users', 'alice');
  const worktree = path.join(remoteHome, 'projects', 'DemoApp', '.worktrees', 'task_write-probe');
  const plans = path.join(remoteHome, 'work', 'demoapp-work', 'plans');
  fs.mkdirSync(path.join(remoteHome, '.claude'), { recursive: true });
  fs.mkdirSync(worktree, { recursive: true });
  fs.mkdirSync(plans, { recursive: true });
  fs.writeFileSync(path.join(remoteHome, '.claude', 'settings.json'), '{}');
  const previous = { HOME: process.env.HOME, SANTACLAUDE_PLANS_DIR: process.env.SANTACLAUDE_PLANS_DIR };
  process.env.HOME = remoteHome;
  process.env.SANTACLAUDE_PLANS_DIR = plans;
  try {
    const launch = workerLaunch({ id: 'write-probe', prompt: 'Create Docs/server/probe.md. Do not commit.' },
      'pipe_probe', worktree, badge('claude', 'claude-sonnet-4-6'), '', '', null, 'run_probe');
    assert.strictEqual(path.basename(launch.command), 'claude');
    assert.ok(launch.args.includes('--print'));
    const mode = launch.args.indexOf('--permission-mode');
    assert.notStrictEqual(mode, -1, 'headless workers must explicitly choose their permission mode');
    assert.strictEqual(launch.args[mode + 1], 'bypassPermissions');
    assert.strictEqual(launch.env.HOME, remoteHome);
    assert.strictEqual(launch.env.SANTA_SWARM, '1');
    assert.strictEqual(launch.env.SANTA_ROLE, 'worker');
    assert.strictEqual(launch.env.SANTA_TASK_ID, 'write-probe');
    assert.ok(!launch.args.includes('--bare'), 'user and plugin safety hooks must remain enabled');
    assert.strictEqual(fs.readFileSync(path.join(remoteHome, '.claude', 'settings.json'), 'utf8'), '{}');
  } finally {
    for (const [key, value] of Object.entries(previous)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    fs.rmSync(fixture, { recursive: true, force: true });
  }
});

test('Claude workers receive the core-tool hint, while agy and muse do not', () => {
  const { workerLaunch } = require(path.join(DIST, 'dagRunner.js'));
  const hint = 'Core tools (Bash, Read, Write, Edit) are preloaded — call directly; ToolSearch lists deferred tools only.';
  const fixture = tmp('core-tool-hint-');
  const previous = process.env.XDG_DATA_HOME;
  process.env.XDG_DATA_HOME = fixture;
  try {
    const catalog = path.join(fixture, 'muse', 'model-catalog');
    fs.mkdirSync(catalog, { recursive: true });
    fs.writeFileSync(path.join(catalog, '6d657461__p746268.json'), JSON.stringify({
      provider_id: 'meta', rows: [{ model_id: 'muse-wonder-1.0-low' }],
    }));
    const task = { id: 'hint', prompt: 'Create a file.', scope: [], dependsOn: [], status: 'pending', liveLog: [] };
    const promptFor = model => {
      const launch = workerLaunch(task, 'pipe_hint', fixture, model, '', '', null, 'run_hint');
      if (launch.promptFile) {
        try { return fs.readFileSync(launch.promptFile, 'utf8'); }
        finally { fs.unlinkSync(launch.promptFile); }
      }
      return launch.command === 'agy' ? JSON.parse(launch.stdin).message.content : launch.stdin;
    };
    assert.ok(promptFor(badge('claude', 'claude-sonnet-4-6')).includes(hint), 'claude CLI prompt contains core-tool guidance');
    assert.ok(!promptFor(badge('agy', 'gemini-4-argon')).includes(hint), 'agy prompt omits claude-specific tool guidance');
    assert.ok(!promptFor(badge('muse', 'muse-wonder-1.0')).includes(hint), 'muse prompt omits claude-specific tool guidance');
  } finally {
    if (previous === undefined) delete process.env.XDG_DATA_HOME;
    else process.env.XDG_DATA_HOME = previous;
    fs.rmSync(fixture, { recursive: true, force: true });
  }
});

test('worker CLI args suppress native skills only where a supported switch exists', () => {
  const prompt = 'task prompt';
  const worktree = '/tmp/task-worktree';
  assert.deepStrictEqual(backendFor(badge('claude', 'claude-sonnet-4-6')).args(badge('claude', 'claude-sonnet-4-6'), prompt, worktree), [
    '--print', '--model', 'claude-sonnet-4-6', '--output-format', 'stream-json', '--verbose',
    '--permission-mode', 'bypassPermissions',
    '--settings', JSON.stringify({
      env: { ANTHROPIC_BASE_URL: '', ANTHROPIC_AUTH_TOKEN: '', ANTHROPIC_API_KEY: '' },
      hooks: { PreToolUse: [{ matcher: 'Agent|Task', hooks: [{
        type: 'command', command: `"${process.execPath}" "${path.join(DIST, 'workerSubagents.js')}"`,
        timeout: 5, onFailure: 'block',
      }] }] },
    }),
    '--disallowedTools', 'EnterWorktree,ExitWorktree,Workflow',
    '--include-partial-messages', '--disable-slash-commands',
    '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
    '--effort', 'low',
  ]);
  const capped = backendFor(badge('claude', 'claude-sonnet-4-6')).args(badge('claude', 'claude-sonnet-4-6'), prompt, worktree, 17);
  assert.deepStrictEqual(capped.slice(capped.indexOf('--max-turns'), capped.indexOf('--max-turns') + 2), ['--max-turns', '17']);
  // the pool entry's effort is what the claude worker runs at; an effort claude does not know is left off
  const astra = { provider: 'claude', model: 'claude-opus-4-7', effort: 'high', backend: 'direct' };
  assert.deepStrictEqual(backendFor(astra).args(astra, prompt, worktree).slice(-2), ['--effort', 'high']);
  const minimal = { ...astra, effort: 'minimal' };
  assert.ok(!backendFor(minimal).args(minimal, prompt, worktree).includes('--effort'));
  assert.deepStrictEqual(backendFor(badge('claude', 'claude-sonnet-4-6')).env(badge('claude', 'claude-sonnet-4-6')),
    { ANTHROPIC_MODEL: 'claude-sonnet-4-6', ANTHROPIC_BASE_URL: '', ANTHROPIC_AUTH_TOKEN: '', ANTHROPIC_API_KEY: '' });
  assert.deepStrictEqual(backendFor(badge('agy', 'gemini-3.8-flash-low')).args(badge('agy', 'gemini-3.8-flash-low'), prompt, worktree), [
    '--print=', '--input-format', 'stream-json', '--output-format', 'stream-json', '--model', 'gemini-3.8-flash-low',
    '--dangerously-skip-permissions', '--disable-slash-commands',
  ]);
  assert.deepStrictEqual(backendFor(badge('agy', 'gemini-3.8-flash-low')).env(badge('agy', 'gemini-3.8-flash-low')), {});
  assert.deepStrictEqual(backendFor(badge('muse', 'muse-spark-1.3-low')).args(badge('muse', 'muse-spark-1.3-low'), prompt, worktree, undefined, { promptFilePath: '/private/prompt.txt' }), [
    'exec', '--json', '--model', 'muse-spark-1.3', '--reasoning-effort', 'low',
    '--workspace', worktree, '--approval-mode', 'never', '--no-foreign-personal-context', '--',
    'Read and follow the instructions in /private/prompt.txt.',
  ]);
  assert.deepStrictEqual(backendFor(badge('muse', 'muse-spark-1.3-low')).env(badge('muse', 'muse-spark-1.3-low')), {});
});

// Task MCP opt-in. Old behaviour (pre-fix): args() took four parameters and always emitted the inline literal
// '{"mcpServers":{}}', so a fifth { mcpConfigPath } was ignored and the asserted path never appeared in argv.
test('claude backend points a strict --mcp-config at an explicit config file; agy and muse argv ignore it', () => {
  const prompt = 'task prompt';
  const worktree = '/tmp/task-worktree';
  const cfg = path.join(tmp('cb-mcpcfg-'), 'worker.json');
  const m = badge('claude', 'claude-sonnet-4-6');
  const plain = backendFor(m).args(m, prompt, worktree);
  const withCfg = backendFor(m).args(m, prompt, worktree, undefined, { mcpConfigPath: cfg });
  const i = withCfg.indexOf('--mcp-config');
  assert.notStrictEqual(i, -1);
  assert.strictEqual(withCfg[i + 1], cfg, 'the explicit config file replaces the inline empty literal'); // OLD CODE FAILS HERE
  assert.strictEqual(withCfg[i - 1], '--strict-mcp-config', 'still strict: ~/.claude.json servers stay out');
  assert.strictEqual(withCfg.filter(a => a === '--mcp-config').length, 1, 'exactly one --mcp-config');
  assert.ok(!withCfg.includes('{"mcpServers":{}}'));
  assert.ok(!withCfg.includes('--max-turns'), 'maxTurns undefined stays unlimited');
  // everything else is byte-identical to the default launch
  assert.deepStrictEqual(withCfg.map((a, k) => k === i + 1 ? '<cfg>' : a), plain.map((a, k) => k === i + 1 ? '<cfg>' : a));
  // an empty options object keeps the default literal
  assert.deepStrictEqual(backendFor(m).args(m, prompt, worktree, undefined, {}), plain);
  const capped = backendFor(m).args(m, prompt, worktree, 9, { mcpConfigPath: cfg });
  assert.strictEqual(capped[capped.indexOf('--max-turns') + 1], '9');
  assert.strictEqual(capped[capped.indexOf('--mcp-config') + 1], cfg);
  for (const other of [badge('agy', 'gemini-3.8-flash-low'), badge('muse', 'muse-spark-1.3-low')]) {
    assert.deepStrictEqual(backendFor(other).args(other, prompt, worktree, undefined, { mcpConfigPath: cfg, promptFilePath: '/private/prompt.txt' }),
      backendFor(other).args(other, prompt, worktree, undefined, { promptFilePath: '/private/prompt.txt' }), `${other.provider} argv must not change`);
  }
});

test('workerLaunch forwards opts.mcpConfigPath to the claude argv only', () => {
  const { workerLaunch } = require(path.join(DIST, 'dagRunner.js'));
  const cfg = path.join(tmp('cb-mcpcfg-'), 'worker.json');
  const task = { id: 'mcp', prompt: 'do it', scope: [], dependsOn: [], status: 'pending', liveLog: [] };
  const launch = workerLaunch(task, 'pipe_mcp', root, badge('claude', 'claude-sonnet-4-6'), '', '', null, 'run_mcp', { mcpConfigPath: cfg });
  assert.ok(launch.args.includes('--strict-mcp-config'));
  assert.strictEqual(launch.args[launch.args.indexOf('--mcp-config') + 1], cfg);
  const plain = workerLaunch(task, 'pipe_mcp', root, badge('claude', 'claude-sonnet-4-6'), '', '', null, 'run_mcp');
  assert.strictEqual(plain.args[plain.args.indexOf('--mcp-config') + 1], '{"mcpServers":{}}');
  const agy = workerLaunch(task, 'pipe_mcp', root, badge('agy', 'gemini-3.8-flash'), '', '', null, 'run_mcp', { mcpConfigPath: cfg });
  assert.ok(!agy.args.includes(cfg) && !agy.args.includes('--mcp-config'), 'agy has no per-task MCP flag');
});

const llm = (id, provider, model) => ({ id, title: id, type: 'llm_worker', prompt: '-do it', scope: [], dependsOn: [], status: 'pending',
                                        liveLog: [], modelBadge: { provider, model, effort: 'low', backend: '9router' } });
const pipeline = tasks => ({ pipelineId: `pipe_cb_${Math.random().toString(36).slice(2)}`, name: 't', status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks });
const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null,
  proposeTaskSkill: async () => { throw Error('no task skill should be proposed'); } };
const runner = () => {
  const b = new SupervisorBridge(); b.sendMacNotification = () => {};
  return new DAGPipelineRunner(b, 4, { mintRunToken: async () => null }, undefined, skills);
};
const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' }).trim();
const repo = () => { const d = tmp('cb-repo-'); git(d, 'init', '-q'); git(d, 'commit', '-q', '--allow-empty', '-m', 'one'); return d; };
const argv = (cli, model) => fs.readFileSync(path.join(argsDir, `${cli}-${model}.args`), 'utf8').split('\0').slice(0, -1);

test('explicit gateway Claude model routes to Maki/Pi without CLI restriction', () => {
  const router = new ModelRouter(path.join(root, 'config', 'santawork.json'), tmp('cb-gateway-claude-'));
  assert.strictEqual(router.cliUsable('cc/claude-opus-5-5', 'a', 'maki'), true);
  assert.strictEqual(router.cliUsable('cc/claude-opus-5-5', 'a', 'pi'), true);
  assert.strictEqual(backendFor(badge('a', 'cc/claude-opus-5-5')).cli, 'maki');
  assert.strictEqual(backendFor(badge('claude', 'claude-sonnet-4-6')).cli, 'claude');
  assert.strictEqual(backendFor(badge('codex', 'gpt-5.4')).cli, 'codex');
});

test('missing Muse catalog id fails its attempt and relays without spawning it', async () => {
  const oldDataHome = process.env.XDG_DATA_HOME;
  const dataHome = tmp('muse-relay-catalog-');
  const dir = path.join(dataHome, 'muse', 'model-catalog');
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, '6d657461__p746268.json'), JSON.stringify({
    provider_id: 'meta', rows: [{ model_id: 'spark-ok' }],
  }));
  process.env.XDG_DATA_HOME = dataHome;
  try {
    const p = pipeline([llm('missing', 'muse', 'absent-model')]);
    assert.ok(await runner().executePipeline(p, repo()));
    assert.match(p.tasks[0].liveLog.join('\n'), /muse has no absent-model-low or absent-model/);
    assert.ok(!fs.existsSync(path.join(argsDir, 'muse-absent-model.args')));
    assert.strictEqual(p.tasks[0].status, 'completed');
  } finally {
    if (oldDataHome === undefined) delete process.env.XDG_DATA_HOME;
    else process.env.XDG_DATA_HOME = oldDataHome;
    fs.rmSync(dataHome, { recursive: true, force: true });
  }
});
const cwdOf = (cli, model) => fs.readFileSync(path.join(argsDir, `${cli}-${model}.cwd`), 'utf8').trim();
const attempts = log => [...log.matchAll(/attempt \d+\/\d+ → (\S+)/g)].map(m => m[1]);

// Regression (owner decision 2026-10-17): agy/muse argv must not carry the old completion-marker instruction
// (claude's half of the same rule lives in tests/swarm_worker.test.js).
test('agy and muse worker argv carry no JOB DONE instruction', async () => {
  const p = pipeline([llm('a', 'agy', 'gem-ok'), llm('m', 'muse', 'spark-ok')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  for (const [cli, model] of [['agy', 'gem-ok'], ['muse', 'spark-ok']]) {
    const a = argv(cli, model);
    assert.ok(!a.some(x => x.includes('JOB DONE')),
      `${cli} argv must not carry a JOB DONE instruction: ${JSON.stringify(a)}`);
  }
});

// Regression (owner decision 2026-10-17): agy/muse success terminal events complete the task even when
// the report never says "JOB DONE"; the runner must not fail or re-interrogate the worker.
// agy/muse keep their synced MCP set; a task's mcpServers (even []) is reported as ignored, never acted on.
// Old behaviour: the field was silently dropped, so no "mcpServers ignored" line appeared.
test('agy and muse tasks ignore task mcpServers (even an empty array) and say so in the live log', async () => {
  const p = pipeline([{ ...llm('a', 'agy', 'gem-ok'), mcpServers: ['alpha'] }, { ...llm('m', 'muse', 'spark-ok'), mcpServers: [] }]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  for (const t of p.tasks) {
    const log = t.liveLog.join('\n');
    assert.match(log, /🔌 MCP → (agy|muse): /, `${t.id}: the synced-set line still appears`);
    assert.match(log, /mcpServers ignored/, `${t.id}: the task-level request must be reported as ignored`); // OLD CODE FAILS HERE
    assert.doesNotMatch(log, /🔌 MCP → claude/);
  }
  assert.ok(!argv('agy', 'gem-ok').includes('--mcp-config'));
  assert.ok(!fs.existsSync(path.join(home, '.santawork', 'mcp-configs')) ||
    fs.readdirSync(path.join(home, '.santawork', 'mcp-configs')).length === 0, 'no per-task claude config for agy/muse');
});

test('agy exit 0 without the marker completes without relaying to muse', async () => {
  const p = pipeline([llm('stop', 'agy', 'gem-stopped')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  assert.strictEqual(p.status, 'completed');
  assert.strictEqual(p.tasks[0].status, 'completed');
  assert.strictEqual(p.tasks[0].exitCode, 0);
  assert.doesNotMatch(p.tasks[0].liveLog.join('\n'), /completion marker|Relay Failover/);
  assert.deepStrictEqual(attempts(p.tasks[0].liveLog.join('\n')), ['agy/gem-stopped']);
});

test('muse exit 0 uses terminal final text, not earlier output deltas, and never relays', async () => {
  const p = pipeline([llm('stop', 'muse', 'spark-stopped')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  assert.strictEqual(p.tasks[0].status, 'completed');
  assert.strictEqual(p.tasks[0].exitCode, 0);
  assert.doesNotMatch(p.tasks[0].liveLog.join('\n'), /completion marker|Relay Failover/);
});

test('agy worker: runs headless in the task worktree, its tool calls and reply become log lines', async () => {
  const r = repo();
  const p = pipeline([llm('a', 'agy', 'gem-ok')]);
  assert.strictEqual(await runner().executePipeline(p, r), true);
  const t = p.tasks[0];
  const log = t.liveLog.join('\n');
  assert.strictEqual(t.status, 'completed');
  assert.match(log, /🤖 agy gem-ok-low · conversation dcbeab7e/);
  assert.match(log, /🔧 run_command: \{"CommandLine":"ls"\}/);
  assert.match(log, /^PONG by gem-ok$/m);
  assert.doesNotMatch(log, /"event"|step_update/); // raw events are progress, not log lines
  assert.strictEqual(log.match(/🔧 run_command/g).length, 1); // ACTIVE + DONE of one step = one line
  const a = argv('agy', 'gem-ok');
  assert.strictEqual(a[0], '--print=');
  assert.strictEqual(a[a.indexOf('--model') + 1], 'gem-ok-low');
  const prompt = fs.readFileSync(path.join(argsDir, 'agy-gem-ok.prompt'), 'utf8');
  assert.match(prompt, /^-do it\n\n--- \[SantaClaude Task Skills\] ---/);
  assert.match(prompt, /\n--- \[SantaClaude Worker Context\] ---/);
  assert.match(prompt, /\n-----------------------------------[\s\S]*\n\[SantaClaude Policy:.*\nHard time budget:/);
  assert.doesNotMatch(prompt, /JOB DONE|end your final answer/); // no completion-marker instruction appended
  assert.doesNotMatch(prompt, /SantaClaude Relay Handoff|SantaClaude Active Skill/);
  assert.strictEqual(prompt.split('--- [SantaClaude Task Skills] ---').length - 1, 1);
  assert.ok(a.includes('--dangerously-skip-permissions'), 'headless agy denies every shell command without it');
  assert.ok(a.includes('--disable-slash-commands'), 'agy slash expansion stays off; discovery has no supported switch');
  assert.strictEqual(cwdOf('agy', 'gem-ok'), path.join(fs.realpathSync(r), '.worktrees', 'task_a')); // released once clean
});

test('agy exiting 0 with a denied permission fails the attempt and relays (here: to muse)', async () => {
  const r = repo();
  const p = pipeline([llm('d', 'agy', 'gem-denied')]);
  assert.strictEqual(await runner().executePipeline(p, r), true);
  const t = p.tasks[0];
  const log = t.liveLog.join('\n');
  assert.match(log, /❌ run_command: permission check failed/);
  assert.match(log, /❌ agy turn ended: denied permission: command/);
  assert.match(log, /gem-denied exited 1 → handing off to spark-ok/);
  assert.match(log, /🤖 muse meta\/spark-ok/);
  assert.match(log, /🔧 write_file: c\.txt/);
  assert.match(log, /🔧 bash: npm test/);
  assert.match(log, /^DONE by spark-ok$/m);
  assert.doesNotMatch(log, /workspace root|Agent delegation/); // per-run muse notices, not errors
  assert.deepStrictEqual(t.modelBadge, { provider: 'muse', model: 'spark-ok', effort: 'low', backend: 'direct' });
  const a = argv('muse', 'spark-ok');
  const wt = path.join(fs.realpathSync(r), '.worktrees', 'task_d');
  assert.deepStrictEqual(a.slice(0, 4), ['exec', '--json', '--model', 'spark-ok']);
  assert.strictEqual(a[a.indexOf('--workspace') + 1].replace(/^\/var\//, '/private/var/'), wt);
  assert.strictEqual(a[a.indexOf('--approval-mode') + 1], 'never');
  assert.ok(a.includes('--no-foreign-personal-context'), 'hide foreign personal skills; Muse native user skills remain visible');
  assert.strictEqual(a[a.length - 2], '--', 'a prompt starting with "-" must not parse as a flag');
  const musePrompt = fs.readFileSync(path.join(argsDir, 'muse-spark-ok.prompt'), 'utf8');
  assert.match(musePrompt, /^-do it\n\n--- \[SantaClaude Task Skills\] ---/);
  assert.match(musePrompt, /--- \[SantaClaude Task Skills\] ---[\s\S]*---\n--- \[SantaClaude Relay Handoff\] ---/);
  assert.match(musePrompt, /\n--- \[SantaClaude Worker Context\] ---/);
  assert.match(musePrompt, /\n-----------------------------------[\s\S]*\n\[SantaClaude Policy:.*\nHard time budget:/);
  assert.doesNotMatch(musePrompt, /JOB DONE|end your final answer|Required final answer format/);
  assert.ok(musePrompt.indexOf('--- [SantaClaude Worker Context] ---') > musePrompt.indexOf('--- [SantaClaude Relay Handoff] ---'),
    'the preamble follows task skills and handoff');
  assert.doesNotMatch(musePrompt, /SantaClaude Active Skill/);
  assert.strictEqual(cwdOf('muse', 'spark-ok'), wt);
});

test('muse login failure skips every muse model but still relays to another CLI; a missing result event fails', async () => {
  const p = pipeline([llm('m', 'muse', 'spark-auth')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  const log = p.tasks[0].liveLog.join('\n');
  assert.match(log, /❌ muse run ended: failed: authRequired/);
  assert.match(log, /🔑 muse login failure: skipping every muse model in the pool/);
  assert.deepStrictEqual(attempts(log), ['muse/spark-auth', 'agy/gem-noresult', 'agy/gem-ok']); // never muse/spark-ok
  assert.match(log, /❌ agy exited without a result event/);
  assert.strictEqual(p.tasks[0].modelBadge.model, 'gem-ok');
});

test('a muse turn that ends "failed" (exit 0) is relayed, not reported as done', async () => {
  const p = pipeline([llm('f', 'muse', 'spark-fail')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  const log = p.tasks[0].liveLog.join('\n');
  assert.match(log, /❌ muse run ended: failed: modelError/);
  assert.match(log, /spark-fail exited 1 → handing off to gem-denied/);
  assert.strictEqual(p.tasks[0].modelBadge.model, 'spark-ok');
});

test('agy claude-* and gateway cc/claude-* models both stay usable without CLI restrictions', () => {
  const router = new ModelRouter(path.join(root, 'config', 'santawork.json'), tmp('cb-state-'));
  assert.ok(router.pool('fast').some(m => m.provider === 'agy' && m.model === 'claude-opus-5-5'));
  assert.ok(router.cliUsable('claude-opus-5-5', 'agy'));
  assert.ok(router.cliUsable('claude-opus-5-5', 'a'));
  assert.ok(router.cliUsable('cc/claude-opus-5-5'));
});

test('base model stripping on load + launch reconstruction per provider (claude --effort, agy <base>-<e>, muse <base> + --reasoning-effort)', async () => {
  const { launchModel } = require(path.join(DIST, 'cliBackends.js'));
  const cfg = path.join(tmp('cb-named-'), 'santawork.json');
  fs.writeFileSync(cfg, JSON.stringify({
    mode_routes: {
      fast: {
        rotation: [
          { provider: 'agy', model: 'gemini-4-argon-medium', weight: 1, effort: 'high' },
          { provider: 'muse', model: 'muse-wonder-1.0-xhigh', weight: 1 },
          { provider: 'muse', model: 'muse-spark-1.3', weight: 1, effort: 'high' },
          { provider: 'a', model: 'glm-5.3-flash-low', weight: 1, effort: 'medium' },
        ],
      },
    },
  }));
  const pool = new ModelRouter(cfg, tmp('cb-state-')).pool('fast');
  // agy/muse suffixes are stripped to base names on load; per-entry effort keys are ignored (fast is always low);
  // claude (`a`) model ids are kept untouched.
  assert.deepStrictEqual(pool.map(m => [m.model, m.effort]), [
    ['gemini-4-argon', 'low'],
    ['muse-wonder-1.0', 'low'],
    ['muse-spark-1.3', 'low'],
    ['glm-5.3-flash-low', 'low'],
  ]);

  assert.deepStrictEqual(launchModel({ provider: 'a', model: 'gpt-6-sol[1m]', effort: 'high' }),
    { cli: 'maki', base: 'gpt-6-sol[1m]', model: 'gpt-6-sol[1m]', effort: 'high' });
  assert.deepStrictEqual(launchModel({ provider: 'agy', model: 'gemini-4-argon', effort: 'high' }),
    { cli: 'agy', base: 'gemini-4-argon', model: 'gemini-4-argon-high', effort: 'high' });
  assert.deepStrictEqual(launchModel({ provider: 'muse', model: 'muse-wonder-1.0', effort: 'medium' }),
    { cli: 'muse', base: 'muse-wonder-1.0', model: 'muse-wonder-1.0', effort: 'medium' });

  const customRoot = tmp('cb-recon-root-');
  fs.mkdirSync(path.join(customRoot, 'config'));
  fs.writeFileSync(path.join(customRoot, 'config', 'santawork.json'), JSON.stringify({
    mode_routes: {
      enabled: ['fast', 'pinned'],
      fast: { rotation: rot },
      pinned: { default_job: 'general', cards: [{ title: 'general', names: [{ name: 'general' }], models: [{ provider: 'muse', model: 'spark-ok' }] }] },
    },
    engine_policy: { step_timeout_seconds: 60 },
  }));
  const prevRoot = process.env.SANTAWORK_ROOT;
  process.env.SANTAWORK_ROOT = customRoot;
  try {
    const r = repo();
    const pinnedTask = {
      id: 'n', title: 'n', type: 'llm_worker', prompt: '-do it', scope: [], dependsOn: [], status: 'pending',
      liveLog: [], mode: 'pinned', requestedMode: 'pinned', pinnedJob: 'general', pinnedCard: 'general',
      effort: 'high', modelBadge: { provider: 'muse', model: 'spark-ok-low', effort: 'low', backend: '9router' },
    };
    const p = { pipelineId: `pipe_cb_${Math.random().toString(36).slice(2)}`, name: 't', status: 'idle', mode: 'pinned', activeModelPool: [], roundRobinIndex: 0, tasks: [pinnedTask] };
    assert.strictEqual(await runner().executePipeline(p, r), true);
    const a = argv('muse', 'spark-ok');
    assert.strictEqual(a[a.indexOf('--model') + 1], 'spark-ok');
    assert.strictEqual(a[a.indexOf('--reasoning-effort') + 1], 'high');
    assert.strictEqual(p.tasks[0].modelBadge.effort, 'high');
    assert.ok(!argv('agy', 'gem-ok').includes('--effort'), 'agy takes its tier from the reconstructed <base>-<e> model id');
  } finally {
    process.env.SANTAWORK_ROOT = prevRoot;
  }
});

test('missing agy variant (stub listing lacks gemini-4-argon-high) fails that entry with log line and relays to next entry — never a different tier', async () => {
  const { setAgyModelsForTest } = require(path.join(DIST, 'cliBackends.js'));
  const customRoot = tmp('cb-missing-root-');
  fs.mkdirSync(path.join(customRoot, 'config'));
  fs.writeFileSync(path.join(customRoot, 'config', 'santawork.json'), JSON.stringify({
    mode_routes: {
      enabled: ['pinned'],
      pinned: {
        default_job: 'rca',
        cards: [{
          title: 'Root Cause',
          names: [{ name: 'rca' }],
          models: [
            { provider: 'agy', model: 'gemini-4-argon' },
            { provider: 'agy', model: 'claude-opus-5-5' },
          ],
        }],
      },
    },
    shared_pool: { rotation: [{ provider: 'muse', model: 'spark-ok', weight: 1 }] },
    engine_policy: { step_timeout_seconds: 60 },
  }));
  const prevRoot = process.env.SANTAWORK_ROOT;
  process.env.SANTAWORK_ROOT = customRoot;
  // Stub listing has low/medium for gemini-4-argon and high for claude-opus-5-5, but lacks gemini-4-argon-high
  setAgyModelsForTest(['gemini-4-argon-low', 'gemini-4-argon-medium', 'claude-opus-5-5-high']);
  try {
    const t = {
      id: 'miss', title: 'miss', type: 'llm_worker', prompt: '-do it', scope: [], dependsOn: [],
      status: 'pending', liveLog: [], mode: 'pinned', requestedMode: 'pinned', job: 'rca', effort: 'high',
    };
    const p = { pipelineId: `pipe_miss_${Math.random().toString(36).slice(2)}`, name: 'miss', status: 'idle', mode: 'pinned', activeModelPool: [], roundRobinIndex: 0, tasks: [t] };
    const seeded = runner();
    seeded.bridge.router.setRng(() => 0);
    assert.strictEqual(await seeded.executePipeline(p, repo()), true);
    const log = t.liveLog.join('\n');
    assert.match(log, /agy has no gemini-4-argon-high; skipping to the next model/);
    assert.match(log, /🔄 \[Relay Failover\] gemini-4-argon exited 1 → handing off to claude-opus-5-5/);
    assert.strictEqual(t.modelBadge.model, 'claude-opus-5-5');
    assert.strictEqual(t.modelBadge.effort, 'high');
    // gemini-4-argon was never spawned at any tier
    assert.ok(!fs.existsSync(path.join(argsDir, 'agy-gemini-4-argon-high.args')));
    assert.ok(!fs.existsSync(path.join(argsDir, 'agy-gemini-4-argon-medium.args')));
    assert.ok(!fs.existsSync(path.join(argsDir, 'agy-gemini-4-argon-low.args')));
    // claude-opus-5-5-high ran
    const opusArgs = argv('agy', 'claude-opus-5-5-high');
    assert.strictEqual(opusArgs[opusArgs.indexOf('--model') + 1], 'claude-opus-5-5-high');
  } finally {
    setAgyModelsForTest(null);
    process.env.SANTAWORK_ROOT = prevRoot;
  }
});

test('agy models failure launches <base>-<e> as-is and logs that the listing was unavailable', async () => {
  const { setAgyModelsForTest } = require(path.join(DIST, 'cliBackends.js'));
  setAgyModelsForTest(() => ({ ok: false, models: new Set(), reason: 'agy models exited 2' }));
  try {
    const t = {
      id: 'unavail', title: 'unavail', type: 'llm_worker', prompt: '-do it', scope: [], dependsOn: [],
      status: 'pending', liveLog: [], mode: 'pinned', requestedMode: 'pinned',
      modelBadge: { provider: 'agy', model: 'gemini-4-argon', effort: 'medium', backend: '9router' },
    };
    const p = { pipelineId: `pipe_unavail_${Math.random().toString(36).slice(2)}`, name: 'unavail', status: 'idle', mode: 'pinned', activeModelPool: [], roundRobinIndex: 0, tasks: [t] };
    assert.strictEqual(await runner().executePipeline(p, repo()), true);
    const log = t.liveLog.join('\n');
    assert.match(log, /⚠️ agy models listing unavailable \(agy models exited 2\); launching gemini-4-argon-medium as-is/);
    const a = argv('agy', 'gemini-4-argon-medium');
    assert.strictEqual(a[a.indexOf('--model') + 1], 'gemini-4-argon-medium');
  } finally {
    setAgyModelsForTest(null);
  }
});

test('/santa run spec: a task pinned to provider "agy" runs on agy and its state reaches the dashboard file', () => {
  const r = repo();
  const spec = path.join(tmp('cb-spec-'), 'spec.json');
  fs.writeFileSync(spec, JSON.stringify({ name: 'mixed', tasks: [
    { id: 'pinned', prompt: 'do it', provider: 'agy', model: 'gem-ok' },
    { id: 'after', prompt: 'then this', provider: 'muse', model: 'spark-ok', dependsOn: ['pinned'] },
  ] }));
  const out = spawnSync(process.execPath, [path.join(DIST, '..', 'index.js'), 'run', spec, '--foreground'], {
    cwd: r, encoding: 'utf8', env: cleanEnv({ HOME: home, SANTAWORK_ROOT: root, PATH: `${bin}:${process.env.PATH}`,
      SANTA_NO_DELEGATE: '1', SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1' }), timeout: 60000,
  });
  assert.match(out.stdout, /all tasks passed/, out.stdout + out.stderr);
  const dir = path.join(home, '.santawork', 'pipelines');
  const states = fs.readdirSync(dir).map(f => JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8'))).filter(s => s.name === 'mixed');
  assert.strictEqual(states.length, 1);
  const [pinned, after] = states[0].tasks;
  assert.strictEqual(states[0].status, 'completed');
  // the Kanban card fields the dashboard renders (pipelineState.ts)
  assert.deepStrictEqual([pinned.status, pinned.model, pinned.role], ['completed', 'agy/gem-ok', 'worker']);
  assert.deepStrictEqual([after.status, after.model], ['completed', 'muse/spark-ok']);
  assert.match(pinned.live_log.join('\n'), /PONG by gem-ok/);
  assert.match(after.live_log.join('\n'), /DONE by spark-ok/);
  assert.ok(argv('muse', 'spark-ok').includes('medium'), 'pinned default effort reaches muse --reasoning-effort');
});

test('full 9router provider/model ids route through the gateway verbatim; CLI-native models are untouched', () => {
  const { launchModel, stripEffortSuffix, cliFor, preparePiAgentDir } = require(path.join(DIST, 'cliBackends.js'));
  const read = file => JSON.parse(fs.readFileSync(file, 'utf8'));
  const ghome = tmp('cb-gateway-');
  const genv = { ANTHROPIC_BASE_URL: 'http://gw.test/' };
  const provider9 = model => {
    const { agentDir } = preparePiAgentDir(badge('a', model), { home: ghome, env: genv });
    const provider = read(path.join(agentDir, 'models.json')).providers['a'];
    return provider;
  };

  // Full 9router provider/model ids keep the exact id and speak anthropic-messages (no /v1).
  for (const model of ['glm/glm-5.4', 'xmtp/mimo-v2.6-pro', 'cc/claude-opus-5-5', 'oc/big-pickle', 'mp/qwen4-max',
                       'ucllm/Qwen3.8-27B-Uncensored-Cyber-MLX-8bit', 'or/orca/orcacyber-mimo-flash']) {
    const l = launchModel(badge('a', model));
    assert.strictEqual(l.model, model, `launchModel keeps ${model} verbatim`);
    assert.strictEqual(l.base, model, `launchModel base keeps ${model} verbatim`);
    assert.strictEqual(l.cli, 'maki');
    assert.strictEqual(stripEffortSuffix('a', model), model, `stripEffortSuffix leaves ${model} alone`);
    const provider = provider9(model);
    assert.strictEqual(provider.models[0].id, model, `gateway model id keeps ${model} verbatim`);
    assert.strictEqual(provider.api, 'anthropic-messages', `${model} uses anthropic-messages`);
    assert.strictEqual(provider.baseUrl, 'http://gw.test', `${model} has no /v1 on the anthropic baseUrl`);
    assert.strictEqual(provider.models[0].contextWindow, 200000);
  }

  // cx/gpt-* and openai/gpt-* (and bare gpt-*) use openai-responses on /v1, id kept verbatim.
  for (const [model, context] of [['cx/gpt-6.2-sol[1m]', 1000000], ['openai/gpt-5', 200000]]) {
    const l = launchModel(badge('a', model));
    assert.strictEqual(l.model, model, `launchModel keeps ${model} verbatim`);
    const provider = provider9(model);
    assert.strictEqual(provider.models[0].id, model, `gateway model id keeps ${model} verbatim`);
    assert.strictEqual(provider.api, 'openai-responses', `${model} uses openai-responses`);
    assert.strictEqual(provider.baseUrl, 'http://gw.test/v1', `${model} is served on /v1`);
    assert.strictEqual(provider.models[0].contextWindow, context);
  }

  // CLI-native models keep their exact effort strip/reconstruct behaviour (agy/muse), untouched by gateway routing.
  assert.strictEqual(cliFor(badge('agy', 'gemini-4-argon')), 'agy');
  assert.strictEqual(cliFor(badge('muse', 'muse-wonder-1.0')), 'muse');
  assert.deepStrictEqual(launchModel(badge('agy', 'gemini-4-argon')),
    { cli: 'agy', base: 'gemini-4-argon', model: 'gemini-4-argon-low', effort: 'low' });
  assert.deepStrictEqual(launchModel(badge('muse', 'muse-wonder-1.0')),
    { cli: 'muse', base: 'muse-wonder-1.0', model: 'muse-wonder-1.0', effort: 'low' });
  assert.strictEqual(stripEffortSuffix('agy', 'gemini-4-argon-high'), 'gemini-4-argon');
  assert.strictEqual(stripEffortSuffix('muse', 'muse-wonder-1.0-xhigh'), 'muse-wonder-1.0');
});
