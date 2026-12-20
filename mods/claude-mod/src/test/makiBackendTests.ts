import * as childProcess from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import * as cb from '../supervisor/cliBackends';
import { redactWorkerSecrets } from '../supervisor/workerOutput';
import { workerLaunch } from '../supervisor/dagRunner';
import { ModelBadge, WorkerTask } from '../types';

const check = (cond: boolean, msg: string) => { if (!cond) { console.error('[FAIL] ' + msg); process.exit(1); } };
const badgeOf = (model: string, effort: string): ModelBadge => ({ provider: 'a', model, effort, backend: '9router' } as ModelBadge);

function allFiles(dir: string): string[] {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap(e => {
    const p = path.join(dir, e.name);
    return e.isSymbolicLink() ? [] : e.isDirectory() ? allFiles(p) : [p];
  });
}

function allDirs(dir: string): string[] {
  return [dir, ...fs.readdirSync(dir, { withFileTypes: true })
    .filter(e => e.isDirectory() && !e.isSymbolicLink()).flatMap(e => allDirs(path.join(dir, e.name)))];
}

const mode = (p: string) => fs.statSync(p).mode & 0o777;

/** Test 18: the maki swarm worker backend (cliBackends + workerLaunch + Pure Lua plugin). */
export async function testMakiBackend(): Promise<void> {
  console.log('Test 18: Maki Worker Backend');
  const t18 = fs.mkdtempSync(path.join(os.tmpdir(), 'santa-maki-'));
  const home = path.join(t18, 'home');
  fs.mkdirSync(path.join(home, '.claude'), { recursive: true });
  const secret = 'sk-maki-test-SECRET-0123456789';
  const pluginPath = path.join(__dirname, '..', 'supervisor', 'makiWorkerPlugin.lua');
  try {
    // --- default_cli parsing, cliFor/backendFor, binary resolution and fallback
    check(cb.parseDefaultSwarmCli('maki') === 'maki' && cb.parseDefaultSwarmCli('pi') === 'pi'
      && cb.parseDefaultSwarmCli('claude') === 'maki' && cb.parseDefaultSwarmCli('MAKI') === 'maki'
      && cb.parseDefaultSwarmCli(undefined) === 'maki' && cb.parseDefaultSwarmCli(42) === 'maki', 'parseDefaultSwarmCli');
    check(cb.cliFor({ provider: 'a' }, 'maki') === 'maki' && cb.cliFor({ provider: 'agy' }, 'maki') === 'agy'
      && cb.cliFor({ provider: 'muse' }, 'maki') === 'muse' && cb.cliFor({ provider: 'claude' }, 'maki') === 'claude'
      && cb.cliFor({ provider: 'codex' }, 'maki') === 'codex', 'cliFor maki keeps native CLIs');
    check(cb.backendFor({ provider: 'a' }, 'maki').cli === 'maki' && cb.backendFor({ provider: 'a' }, 'maki').command === 'maki', 'backendFor maki');
    const emptyPath = path.join(t18, 'empty-bin');
    fs.mkdirSync(emptyPath);
    const noMaki = { PATH: emptyPath, HOME: home } as NodeJS.ProcessEnv;
    check(!cb.hasMakiBinary(noMaki) && cb.resolveMakiBinary(noMaki) === 'maki', 'no maki binary detected');
    const fallback = cb.resolveEffectiveDefaultCli('maki', noMaki);
    check(fallback.cli === 'maki' && !fallback.fallbackWarning, 'no pi/maki binary: maki stays requested');
    const fakeBin = path.join(t18, 'bin');
    fs.mkdirSync(fakeBin);
    fs.writeFileSync(path.join(fakeBin, 'maki'), '#!/bin/sh\n', { mode: 0o755 });
    const withMaki = { PATH: fakeBin, HOME: home } as NodeJS.ProcessEnv;
    check(cb.hasMakiBinary(withMaki) && cb.resolveMakiBinary(withMaki) === path.join(fakeBin, 'maki'), 'maki on PATH');
    const selected = cb.resolveEffectiveDefaultCli('maki', withMaki);
    check(selected.cli === 'maki' && !selected.fallbackWarning, 'maki selected when installed');
    check(cb.resolveMakiBinary({ ...noMaki, SANTA_MAKI_BIN: path.join(fakeBin, 'maki') }) === path.join(fakeBin, 'maki'), 'SANTA_MAKI_BIN wins');
    const localBin = path.join(home, '.local', 'bin');
    fs.mkdirSync(localBin, { recursive: true });
    fs.writeFileSync(path.join(localBin, 'maki'), '#!/bin/sh\n', { mode: 0o755 });
    check(cb.resolveMakiBinary(noMaki) === path.join(localBin, 'maki'), '~/.local/bin/maki fallback');
    fs.rmSync(path.join(localBin, 'maki'));

    // --- prepareMakiAgentDir: layout, permissions, protocol routing, no key on disk
    const settingsPath = path.join(home, '.claude', 'settings.json');
    const gatewaySettings = JSON.stringify({ env: { ANTHROPIC_BASE_URL: 'http://10.1.2.3:20128/v1/', ANTHROPIC_AUTH_TOKEN: secret } });
    fs.writeFileSync(settingsPath, gatewaySettings);
    const env18 = { HOME: home, SANTAWORK_PORT: '19555' } as NodeJS.ProcessEnv;
    check(fs.existsSync(pluginPath), 'dist/supervisor/makiWorkerPlugin.lua is built');

    const cx = cb.prepareMakiAgentDir(badgeOf('cx/gpt-6-luna[1m]', 'xhigh'), { home, env: env18 });
    const cxCfg = path.join(cx.configHome, 'maki');
    check(cx.rootDir.startsWith(path.join(home, '.santawork', 'maki-workers') + path.sep), 'maki dir under ~/.santawork/maki-workers');
    check(cx.configHome === path.join(cx.rootDir, 'cfg') && cx.stateHome === path.join(cx.rootDir, 'state')
      && cx.dataHome === path.join(cx.rootDir, 'data') && fs.existsSync(path.join(cxCfg, 'lua')), 'XDG layout');
    check(cx.gatewayKey === secret && cx.allowedSkills.length === 0, 'gateway key returned in memory only; no skills');
    check(allDirs(cx.rootDir).every(d => mode(d) === 0o700), 'every maki dir is 0700');
    check(allFiles(cx.rootDir).every(f => mode(f) === 0o600), 'every maki file is 0600');
    check(allFiles(cx.rootDir).every(f => !fs.readFileSync(f, 'utf8').includes(secret)), 'no API key written on disk');
    const cxProviders = fs.readFileSync(path.join(cxCfg, 'providers.toml'), 'utf8');
    check(cxProviders === '[a]\nbase_url = "http://10.1.2.3:20128/v1"\n', `providers.toml declares the plain-HTTP origin: ${cxProviders}`);
    const cxPlugin = fs.readFileSync(path.join(cxCfg, 'plugin.toml'), 'utf8').split('\n');
    for (const line of ['[permissions]', 'env = true', 'fs_read = true', 'run = true', 'session_read = true', 'session_write = true',
      'net = true', 'net_hosts = ["10.1.2.3:20128", "127.0.0.1:19555"]']) {
      check(cxPlugin.includes(line), `plugin.toml has ${line}`);
    }
    const cxInit = fs.readFileSync(path.join(cxCfg, 'init.lua'), 'utf8');
    check(cxInit.includes('codec = "openai-responses"') && cxInit.includes('family = "gpt"'), 'cx/gpt → openai-responses');
    check(cxInit.includes('slug = "a"') && cxInit.includes('display_name = "a"') && cxInit.includes('accepts_arbitrary_models = true'),
      'provider registration');
    check(cxInit.includes('local model_id = "cx/gpt-6-luna[1m]"') && cxInit.includes('prefixes = { model_id }')
      && cxInit.includes('context_window = 1000000') && !cxInit.includes('context_window = 200000'), '[1m] → 1M context window');
    check(cxInit.includes('supports_vision = true') && cxInit.includes('supports_thinking = true') && cxInit.includes('max_output_tokens = 32000'),
      'model row capabilities');
    check(cxInit.includes("maki.uv.os_getenv('SANTA_MAKI_GATEWAY_KEY')") && cxInit.includes("authorization = 'Bearer ' .. token")
      && !cxInit.includes('x-api-key'), 'responses auth sends only bearer');
    check(cxInit.includes('always_thinking = "xhigh"') && cxInit.includes('always_yolo = true') && cxInit.includes('instructions = { files = {} }')
      && cxInit.includes('plugins = { skill = { plugin_dev = false } }'), 'maki.setup options');
    check(cxInit.includes('allowed_private_hosts = { "10.1.2.3:20128", "127.0.0.1:19555" }'), 'allowed_private_hosts');
    check(cxInit.trimEnd().endsWith("require('santa_worker')"), 'init.lua loads the worker plugin');
    check(fs.readFileSync(path.join(cxCfg, 'lua', 'santa_worker.lua'), 'utf8') === fs.readFileSync(pluginPath, 'utf8'), 'plugin copied');
    check(!fs.existsSync(path.join(cxCfg, 'mcp.toml')) && !fs.existsSync(path.join(cxCfg, 'skills')), 'no mcp/skills unless asked');

    for (const [id, effort] of [['cc/claude-sonnet-5-5', 'max'], ['glm/glm-5.2', 'bogus']]) {
      const d = cb.prepareMakiAgentDir(badgeOf(id, effort), { home, env: env18 });
      const cfg = path.join(d.configHome, 'maki'), init = fs.readFileSync(path.join(cfg, 'init.lua'), 'utf8');
      check(fs.readFileSync(path.join(cfg, 'providers.toml'), 'utf8') === '[a]\nbase_url = "http://10.1.2.3:20128"\n', `${id}: no /v1`);
      check(init.includes('codec = "anthropic"') && init.includes('family = "generic"') && init.includes("['x-api-key'] = token")
        && init.includes('context_window = 200000'), `${id}: anthropic codec + x-api-key`);
      check(effort === 'max' ? init.includes('always_thinking = "max"') : !init.includes('always_thinking'), `${id}: effort ${effort}`);
      fs.rmSync(d.rootDir, { recursive: true, force: true });
    }

    // openai-completions custom provider maps to Maki v0.7.4 codec "openai" (never "openai-chat") + mesh host allowlist
    const oai = cb.prepareMakiAgentDir({ ...badgeOf('qwen-coder', 'low'), provider: 'openrouter' }, {
      home,
      env: { ...env18, SANTAWORK_SERVICES_HOST: '192.0.2.10' } as NodeJS.ProcessEnv,
      customProvider: { id: 'openrouter', name: 'OpenRouter', base_url: 'http://127.0.0.1:21111/v1', api_format: 'openai-completions', models: ['qwen-coder'] } as any,
    });
    const oaiInit = fs.readFileSync(path.join(oai.configHome, 'maki', 'init.lua'), 'utf8');
    const oaiPlugin = fs.readFileSync(path.join(oai.configHome, 'maki', 'plugin.toml'), 'utf8');
    check(oaiInit.includes('codec = "openai"') && !oaiInit.includes('openai-chat'), 'openai-completions → codec = "openai"');
    check(oaiPlugin.includes('"192.0.2.10:19555"') && oaiInit.includes('"192.0.2.10:19555"'), 'mesh master host allowlisted');
    fs.rmSync(oai.rootDir, { recursive: true, force: true });

    // env-only gateway resolution: provider env, default SantaWork host
    fs.writeFileSync(settingsPath, '{}');
    const envOnly = cb.prepareMakiAgentDir(badgeOf('glm/glm-5.2', 'low'),
      { home, env: { HOME: home, ANTHROPIC_BASE_URL: 'http://127.0.0.1:20999', ANTHROPIC_AUTH_TOKEN: secret } as NodeJS.ProcessEnv });
    check(fs.readFileSync(path.join(envOnly.configHome, 'maki', 'providers.toml'), 'utf8').includes('"http://127.0.0.1:20999"')
      && envOnly.gatewayKey === secret, 'provider env fallback');
    check(fs.readFileSync(path.join(envOnly.configHome, 'maki', 'plugin.toml'), 'utf8')
      .includes('"127.0.0.1:20999", "127.0.0.1:19898"'), 'default SantaWork host');
    fs.rmSync(envOnly.rootDir, { recursive: true, force: true });
    fs.writeFileSync(settingsPath, gatewaySettings);

    // --- MCP JSON → mcp.toml, skills staging
    const mcpPath = path.join(t18, 'mcp.json');
    fs.writeFileSync(mcpPath, JSON.stringify({ mcpServers: {
      'code.index': { type: 'stdio', command: '/usr/bin/node', args: ['srv.js', '--flag'], env: { TOKEN_X: 'v"1' } },
      remote: { type: 'http', url: 'https://mcp.example.com/mcp', headers: { Authorization: 'Bearer abc' }, timeout: 5000 },
    } }));
    const skillsRoot = path.join(t18, 'task-skills');
    const skillDirs: [string, string | null][] = [['alpha', '---\nname: alpha-skill\ndescription: a\n---\nbody'], ['beta', 'no frontmatter body'], ['nomd', null]];
    for (const [dir, md] of skillDirs) {
      fs.mkdirSync(path.join(skillsRoot, dir), { recursive: true });
      if (md) fs.writeFileSync(path.join(skillsRoot, dir, 'SKILL.md'), md);
    }
    fs.writeFileSync(path.join(skillsRoot, 'README.md'), 'not a skill');
    const full = cb.prepareMakiAgentDir(badgeOf('glm/glm-5.2', 'low'), { home, env: env18, mcpConfigPath: mcpPath, skillFolderPath: skillsRoot });
    const fullCfg = path.join(full.configHome, 'maki');
    const mcpToml = fs.readFileSync(path.join(fullCfg, 'mcp.toml'), 'utf8');
    check(mcpToml === '[mcp.code-index]\ncommand = ["/usr/bin/node", "srv.js", "--flag"]\nenvironment = { TOKEN_X = "v\\"1" }\n\n'
      + '[mcp.remote]\nurl = "https://mcp.example.com/mcp"\nheaders = { Authorization = "Bearer abc" }\ntimeout = 5000\n', `mcp.toml: ${mcpToml}`);
    check(mode(path.join(fullCfg, 'mcp.toml')) === 0o600, 'mcp.toml is 0600');
    check([...full.allowedSkills].sort().join(',') === 'alpha-skill,beta', `allowedSkills: ${full.allowedSkills}`);
    check(fs.realpathSync(path.join(fullCfg, 'skills', 'alpha')) === fs.realpathSync(path.join(skillsRoot, 'alpha'))
      && !fs.existsSync(path.join(fullCfg, 'skills', 'nomd')) && !fs.existsSync(path.join(fullCfg, 'skills', 'README.md')), 'skills staged');
    fs.rmSync(full.rootDir, { recursive: true, force: true });

    // invalid MCP config: rejected, nothing left behind
    const parent = path.join(home, '.santawork', 'maki-workers');
    const before = fs.readdirSync(parent).length;
    for (const bad of ['{"mcpServers":[]}', '{}', 'not json', '{"mcpServers":{"x":{"type":"stdio"}}}']) {
      fs.writeFileSync(mcpPath, bad);
      let threw = false;
      try { cb.prepareMakiAgentDir(badgeOf('glm/glm-5.2', 'low'), { home, env: env18, mcpConfigPath: mcpPath }); } catch { threw = true; }
      check(threw, `invalid MCP config rejected: ${bad}`);
    }
    check(fs.readdirSync(parent).length === before, 'failed prepare cleans up its dir');

    // --- BACKENDS.maki.args
    const badge = badgeOf('cc/claude-sonnet-5-5', 'high');
    const backend = cb.backendFor(badge, 'maki');
    const base = ['--print', '--output-format', 'stream-json', '--verbose', '--include-partial-messages', '--yolo', '--no-commands',
      '--model', 'a/cc/claude-sonnet-5-5'];
    check(JSON.stringify(backend.args(badge, 'p', '/w')) === JSON.stringify([...base, '--disallowed-tools',
      'task,task_stop,task_message,question,memory,todo_write,skill']), 'maki args without maxTurns/skills');
    check(JSON.stringify(backend.args(badge, 'p', '/w', 7, { skillFolderPath: '/s' })) === JSON.stringify([...base, '--max-turns', '7',
      '--disallowed-tools', 'task,task_stop,task_message,question,memory,todo_write']), 'maki args with maxTurns + skills');
    check(!backend.args(badge, 'secret prompt', '/w').includes('secret prompt'), 'prompt never in argv');
    check(backend.loginHint === 'Check the gateway URL and credentials in ~/.claude/settings.json or the worker environment', 'maki loginHint');

    // --- MakiStreamLog
    const feed = (lines: any[]) => { const log = backend.log(); const out = log.feed(lines.map(l => JSON.stringify(l)).join('\n') + '\n'); return { log, out }; };
    check(backend.log() instanceof cb.MakiStreamLog, 'maki log is MakiStreamLog');
    const ok = feed([
      { type: 'system', subtype: 'init', session_id: 'S1', model: 'cc/x', tools: [] },
      { type: 'stream_event', event: { type: 'content_block_delta', delta: { type: 'text_delta', text: 'Hel' } }, session_id: 'S1' },
      { type: 'assistant', message: { content: [{ type: 'tool_use', name: 'bash', input: { command: 'ls' } }] }, session_id: 'S1' },
      { type: 'assistant', message: { content: [{ type: 'text', text: 'Hello done' }] }, session_id: 'S1' },
      { type: 'result', subtype: 'success', is_error: false, result: 'Hello done', session_id: 'S1', usage: { output_tokens: 9 } },
    ]);
    check(ok.log.resultEvent && !ok.log.verdict && ok.log.finalAnswer === 'Hello done' && ok.log.sessionId === 'S1'
      && ok.out.includes('Hello done') && ok.out.some(l => l.startsWith('🔧 bash')), 'maki success stream');
    const empty = feed([{ type: 'result', subtype: 'success', is_error: false, result: '', usage: { output_tokens: 0 } }]);
    check(empty.log.verdict?.ok === false && /empty result/.test(empty.log.verdict.reason), 'maki empty output rejected');
    const err = feed([{ type: 'result', subtype: 'error', is_error: true, result: 'could not connect, check the server is running' }]);
    check(err.log.verdict?.ok === false && !err.log.verdict.auth, 'maki plain error is not auth');
    const auth = feed([{ type: 'result', subtype: 'error', is_error: true,
      result: 'authentication failed, run `maki auth login` or check your API key', num_turns: 0 }]);
    check(auth.log.verdict?.ok === false && auth.log.verdict.auth === true, 'maki auth error verdict');
    const evAuth = feed([{ type: 'error', error: '401 Unauthorized' }, { type: 'result', subtype: 'error', is_error: true, result: 'request failed' }]);
    check(evAuth.log.verdict?.auth === true, 'maki error-event auth verdict');
    const perModel = feed([{ type: 'result', subtype: 'error', is_error: true, result: 'No active credentials for provider: openai' }]);
    check(perModel.log.verdict?.ok === false && !perModel.log.verdict.auth, 'per-model credential error is not auth');

    // --- redaction
    check(redactWorkerSecrets(`x SANTA_MAKI_GATEWAY_KEY=${secret} y santa_maki_gateway_key = abc`)
      === 'x SANTA_MAKI_GATEWAY_KEY=[REDACTED] y santa_maki_gateway_key=[REDACTED]', 'SANTA_MAKI_GATEWAY_KEY redacted');

    // --- workerLaunch env wiring
    const task: WorkerTask = { id: 'mk1', title: 'maki task', type: 'llm_worker', prompt: 'Do maki things.',
      scope: [], dependsOn: [], status: 'pending', liveLog: [] } as WorkerTask;
    const saved = { key: process.env.SANTA_MAKI_GATEWAY_KEY, skills: process.env.SANTA_MAKI_ALLOWED_SKILLS, bin: process.env.SANTA_MAKI_BIN };
    process.env.SANTA_MAKI_GATEWAY_KEY = 'stale-key';
    process.env.SANTA_MAKI_ALLOWED_SKILLS = 'stale-skill';
    process.env.SANTA_MAKI_BIN = path.join(fakeBin, 'maki');
    try {
      const md = { configHome: '/m/cfg', stateHome: '/m/state', dataHome: '/m/data', serverUrl: cx.serverUrl, gatewayKey: 'gw-key', allowedSkills: ['alpha-skill', 'beta'] };
      const launch = workerLaunch(task, 'pipe-maki', t18, badge, '', '', 'run-tok', 'run-maki',
        { home, defaultCli: 'maki', makiDir: md, skillFolderPath: '/s' });
      check(launch.command === path.join(fakeBin, 'maki'), `maki binary resolved: ${launch.command}`);
      check(launch.env.XDG_CONFIG_HOME === '/m/cfg' && launch.env.XDG_STATE_HOME === '/m/state' && launch.env.XDG_DATA_HOME === '/m/data', 'XDG dirs wired');
      check(launch.env.SANTA_MAKI_GATEWAY_KEY === 'gw-key' && launch.env.SANTA_MAKI_ALLOWED_SKILLS === 'alpha-skill,beta', 'key + skills wired');
      check(launch.env.SANTAWORK_SERVER_URL === cx.serverUrl, 'worker uses the allowlisted SantaWork URL');
      check(launch.env.SANTA_MAKI_MODEL === 'cc/claude-sonnet-5-5' && launch.env.SANTA_MAKI_MODEL_BADGE === 'a/cc/claude-sonnet-5-5', 'model env');
      check(launch.env.SANTA_WORKER_MEMORY_TOKEN === 'run-tok' && launch.env.SANTA_TASK_ID === 'mk1', 'worker identity env');
      check(!!launch.stdin?.startsWith('Do maki things.') && !launch.promptFile && !launch.args.some(a => a.includes('Do maki things')),
        'prompt via stdin');
      check(launch.args[launch.args.length - 1] === 'task,task_stop,task_message,question,memory,todo_write', 'skill tool kept when skills staged');
      const bare = workerLaunch(task, 'pipe-maki', t18, badge, '', '', null, 'run-maki',
        { home, defaultCli: 'maki', makiDir: { ...md, gatewayKey: undefined, allowedSkills: [] } });
      check(bare.env.SANTA_MAKI_GATEWAY_KEY === undefined && bare.env.SANTA_MAKI_ALLOWED_SKILLS === undefined, 'stale maki env removed');
      const claude = workerLaunch(task, 'pipe-maki', t18, { ...badge, provider: 'claude' }, '', '', null, 'run-maki', { home, defaultCli: 'maki' });
      check(path.basename(claude.command) === 'claude' && claude.env.SANTA_MAKI_GATEWAY_KEY === undefined && claude.env.SANTA_MAKI_ALLOWED_SKILLS === undefined
        && claude.env.XDG_CONFIG_HOME !== '/m/cfg', 'non-maki workers never get maki env');
    } finally {
      for (const [k, v] of [['SANTA_MAKI_GATEWAY_KEY', saved.key], ['SANTA_MAKI_ALLOWED_SKILLS', saved.skills], ['SANTA_MAKI_BIN', saved.bin]] as const) {
        if (v === undefined) delete process.env[k]; else process.env[k] = v;
      }
    }

    // --- edge case: MCP names that sanitize to the same base get unique deterministic sections
    const collision = cb.makiMcpToml({
      'foo.bar': { type: 'stdio', command: 'a.js' },
      'foo_bar': { type: 'stdio', command: 'b.js' },
    });
    check(collision === '[mcp.foo-bar]\ncommand = ["a.js"]\n\n[mcp.foo-bar-2]\ncommand = ["b.js"]\n', `mcp.toml name collision: ${collision}`);

    // --- edge case: a custom SantaWork server URL reaches plugin.toml net_hosts AND init.lua allowed_private_hosts
    // settingsPath is pinned so an earlier test's writes to ~/.claude/settings.json can't change the gateway resolution.
    const portedSettings = path.join(t18, 'ported-settings.json');
    fs.writeFileSync(portedSettings, gatewaySettings);
    const ported = cb.prepareMakiAgentDir(badgeOf('glm/glm-5.2', 'low'),
      { home, settingsPath: portedSettings, env: { HOME: home, NINEROUTER_URL: 'http://127.0.0.1:20999', SANTAWORK_SERVER_URL: 'https://peer.example:29999' } as NodeJS.ProcessEnv });
    const portedCfg = path.join(ported.configHome, 'maki');
    const portedPlugin = fs.readFileSync(path.join(portedCfg, 'plugin.toml'), 'utf8');
    const portedInit = fs.readFileSync(path.join(portedCfg, 'init.lua'), 'utf8');
    check(portedPlugin.includes('net_hosts = ["10.1.2.3:20128", "peer.example:29999"]'),
      `plugin.toml net_hosts with custom ports: ${portedPlugin}`);
    check(portedInit.includes('allowed_private_hosts = { "10.1.2.3:20128", "peer.example:29999" }'),
      'init.lua allowed_private_hosts with custom ports');
    fs.rmSync(ported.rootDir, { recursive: true, force: true });

    // --- edge case: mixed secrets in one string all redact cleanly
    check(redactWorkerSecrets('a Bearer tok1 b SANTA_MAKI_GATEWAY_KEY=sec2 c NINEROUTER_KEY=sec3 d')
      === 'a Bearer [REDACTED] b SANTA_MAKI_GATEWAY_KEY=[REDACTED] c NINEROUTER_KEY=[REDACTED] d',
      'mixed secrets in one string all redact');

    // --- Pure Lua plugin logic under a stub `maki` host, when a Lua interpreter is available
    const luaBin = ['/opt/homebrew/bin/lua', '/usr/local/bin/lua', '/usr/bin/lua'].find(f => fs.existsSync(f));
    if (luaBin) testLuaPlugin(luaBin, pluginPath, t18);
    else console.log('  (no lua interpreter: Lua plugin unit checks skipped)');

    // --- The real maki binary loads a generated config cleanly, when installed
    const realMaki = cb.resolveMakiBinary({ PATH: process.env.PATH, HOME: os.userInfo().homedir } as NodeJS.ProcessEnv);
    if (realMaki !== 'maki' && !realMaki.startsWith(t18)) {
      const d = cb.prepareMakiAgentDir(badgeOf('cc/claude-haiku-5-5', 'low'), { home, env: env18, skillFolderPath: skillsRoot });
      const res = childProcess.spawnSync(realMaki, ['models'], { cwd: t18, encoding: 'utf8', timeout: 30000,
        env: { PATH: process.env.PATH, HOME: home, XDG_CONFIG_HOME: d.configHome, XDG_STATE_HOME: d.stateHome, XDG_DATA_HOME: d.dataHome } });
      const outText = `${res.stdout}\n${res.stderr}`;
      check(res.status === 0 && outText.includes('a/cc/claude-haiku-5-5') && !/warning|error|lua/i.test(outText),
        `real maki models loads the generated config cleanly: ${outText}`);
      fs.rmSync(d.rootDir, { recursive: true, force: true });
    } else {
      console.log('  (maki not installed: real-binary config check skipped)');
    }
    fs.rmSync(cx.rootDir, { recursive: true, force: true });
  } finally {
    fs.rmSync(t18, { recursive: true, force: true });
  }
  console.log('[PASS] Maki worker backend verified.\n');
}

function testLuaPlugin(luaBin: string, pluginPath: string, dir: string): void {
  const harness = path.join(dir, 'harness.lua');
  fs.writeFileSync(harness, `
local posts, slots, autocmds = {}, {}, {}
local envs = { SANTAWORK_SERVER_URL = arg[1], SANTAWORK_AUTH_TOKEN = 'app-tok', SANTA_PARENT_SESSION = 'sess12345678', SANTA_TASK_ID = 'task_abc', SANTA_MAKI_MODEL_BADGE = 'a/glm',
  SANTA_DASHBOARD_PORT = '99999', SANTA_WORKER_MEMORY_TOKEN = 'runtok', SANTA_MAKI_ALLOWED_SKILLS = ' alpha , beta ' }
local function enc(v)
  if type(v) == 'table' then
    local keys = {}
    for k in pairs(v) do keys[#keys + 1] = k end
    table.sort(keys)
    local parts = {}
    for _, k in ipairs(keys) do parts[#parts + 1] = string.format('%q:%s', k, enc(v[k])) end
    return '{' .. table.concat(parts, ',') .. '}'
  end
  return type(v) == 'string' and string.format('%q', v) or tostring(v)
end
maki = { uv = { os_getenv = function(k) return envs[k] end }, json = { encode = enc },
  async = { spawn = function(fn) fn() end },
  net = { request = function(url, opts) posts[#posts + 1] = { url = url, opts = opts } return { status = 200 } end },
  api = { create_autocmd = function(ev, o) autocmds[ev] = o.callback end, set_slot = function(n, f) slots[n] = f end } }
local M = dofile(${JSON.stringify(pluginPath)})
local function out(...) io.write(table.concat({ ... }, '\\t'), '\\n') end
out('redact', M.redact_secrets('a Bearer abc.def b NINEROUTER_KEY=x1 c santa_pi_gateway_key = y2 d SANTA_MAKI_GATEWAY_KEY=z3 e'))
out('trunc', tostring(#M.redact_secrets(string.rep('x', 5000))))
out('rem', tostring(M.is_remember_command('node dist/index.js remember "x"')), tostring(M.is_remember_command("node 'index.js' remember x")),
  tostring(M.is_remember_command('node index.js"  remember')), tostring(M.is_remember_command('node index.js rememberx')),
  tostring(M.is_remember_command('node index.js recall')))
out('saved', tostring(M.saved_mem_id('ok saved mem_0123456789abcdef.')), tostring(M.saved_mem_id('saved mem_0123456789abcdefa')),
  tostring(M.saved_mem_id('saved mem_0123456789ABCDEF')))
local pass = function(v) return v end
local _, reason = slots['tool.skill.input'](pass, { name = 'gamma' }, {})
out('skill', tostring(slots['tool.skill.input'](pass, { name = 'alpha' }, {}) ~= nil), tostring(reason))
slots['tool.bash.input'](pass, { command = 'node index.js remember x' }, { receipt = false })
local r = slots['tool.bash.output'](pass, { text = 'saved mem_0123456789abcdef' }, { receipt = false, input = { command = 'node index.js remember x' } })
out('ret', r.text)
slots['tool.bash.output'](pass, { text = 'saved mem_0123456789abcdef' }, { receipt = true, input = { command = 'node index.js remember x' } })
autocmds.ToolStart({ data = { tool = 'read' } })
autocmds.ToolStart({ data = { tool = 'bash' } })
autocmds.ToolDone({ data = { tool = 'read', bytes = 12, is_error = false, input = { path = '/x' } } })
autocmds.ToolDone({ data = { tool = 'bash', bytes = 1 } })
for _, p in ipairs(posts) do out('post', p.url, p.opts.headers.Authorization or '-', tostring(p.opts.timeout), p.opts.body, p.opts.headers['X-SantaWork-Token'] or '-') end
`);
  const run = (args: string[]) => {
    const res = childProcess.spawnSync(luaBin, [harness, ...args], { encoding: 'utf8' });
    check(res.status === 0, `lua harness ran: ${res.stderr}`);
    return res.stdout.trim().split('\n').map(l => l.split('\t'));
  };
  const lines = run([]);
  const row = (tag: string) => lines.find(l => l[0] === tag) || [];
  check(row('redact')[1] === '[REDACTED]',
    `lua redact_secrets: ${row('redact')[1]}`);
  check(row('trunc')[1] === '4000', 'lua redact truncates to 4000');
  check(row('rem').slice(1).join(',') === 'true,true,true,false,false', `lua remember regex: ${row('rem')}`);
  check(row('saved').slice(1).join(',') === 'mem_0123456789abcdef,nil,nil', `lua saved regex: ${row('saved')}`);
  check(row('skill')[1] === 'true' && row('skill')[2] === 'skill not allowed for this swarm task', `lua skill allowlist: ${row('skill')}`);
  check(row('ret')[1] === 'saved mem_0123456789abcdef', 'bash output passes through prev');
  const posts = lines.filter(l => l[0] === 'post');
  const events = posts.filter(p => p[1] === 'http://127.0.0.1:19898/api/events').map(p => JSON.parse(p[4]));
  const attests = posts.filter(p => p[1] === 'http://127.0.0.1:19898/api/central/worker-memory/v1/knowledge/attestations');
  check(events.map(e => `${e.event_type}:${e.tool_name}`).join(',') === 'PreToolUse:bash,PostToolUse:bash,PreToolUse:read,PostToolUse:read',
    `lua telemetry (no bash double-post, receipts skipped): ${events.map(e => e.event_type + ':' + e.tool_name)}`);
  check(events.every(e => e.agent_id === 'sess1234:w-task_a' && e.session_id === 'sess12345678' && e.worker_cli === 'maki'
    && e.role === 'swarm' && e.model === 'a/glm'), 'lua telemetry identity (invalid dashboard port → 19898)');
  check(events[3].tool_output === 'ok (12 bytes)' && events[3].tool_input === '{"path":"/x"}', 'lua ToolDone summary');
  const att = attests.length === 1 ? JSON.parse(attests[0][4]) : {};
  const remote = run(['https://peer.example:29999/base/']).filter(l => l[0] === 'post');
  check(remote.length === posts.length && remote.every(p => p[1].startsWith('https://peer.example:29999/base/api/')), 'Lua preserves configured server URL');
  check(attests.length === 1 && attests[0][5] === 'app-tok' && attests[0][2] === 'Bearer runtok' && attests[0][3] === '2' && att.mem_id === 'mem_0123456789abcdef'
    && att.kind === 'hook_attested' && att.actor_kind === 'swarm' && att.agent_id === 'sess1234:w-task_a', 'lua Knowledge Gate attestation');
}
