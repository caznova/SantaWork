const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const core = require('../mods/claude-mod/dist/index');
const { parentSessionId, memoryPolicyLine } = require('../mods/claude-mod/dist/memory/memoryContext');
const { cliSessionId } = require('../mods/claude-mod/dist/services/agentMail');
const { rememberFromPrompt, attestationForToolCall } = require('../mods/claude-mod/dist/memory/attest');
const { readTranscriptTitle } = require('../mods/claude-mod/dist/hooks/sessionTitle');
const { claudeMcpServers } = require('../mods/claude-mod/dist/supervisor/mcpSync');
const { AutoSkillLearner } = require('../mods/claude-mod/dist/skills/autoSkillLearner');

function tempDir(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'santa-core-test-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}
function setEnv(t, key, value) {
  const old = process.env[key];
  process.env[key] = value;
  t.after(() => { if (old === undefined) delete process.env[key]; else process.env[key] = old; });
}

test('session identity follows harness priority, except mail on behalf of a swarm boss', () => {
  const keys = ['CLAUDE_CODE_SESSION_ID', 'CLAUDE_SESSION_ID', 'ANTIGRAVITY_CONVERSATION_ID', 'CODEX_THREAD_ID', 'CODEX_SESSION_ID'];
  const env = Object.fromEntries(keys.map(k => [k, k]));
  env.SANTA_PARENT_SESSION = 'boss';
  for (const k of keys) {
    assert.equal(parentSessionId(env), k);
    assert.equal(cliSessionId(env), k);
    assert.equal(cliSessionId({ ...env, SANTA_SWARM: '1' }), 'boss');
    delete env[k];
  }
  assert.equal(parentSessionId(env), '');
  assert.equal(cliSessionId(env), 'boss');
  assert.equal(cliSessionId({}), undefined);
  assert.equal(cliSessionId({ SANTA_SWARM: '1', ANTIGRAVITY_CONVERSATION_ID: 'worker' }), 'worker');
});

const claudeTail = 'ignore local uncurated skills and apply only the JIT skill injected in this turn, if any.]';
const otherTail = 'ignore local uncurated skills and apply only the JIT skill injected in this turn (if any) and bundled SantaClaude plugin skills (santa-*).]';
test('only the boss policy suffix changes on non-Claude harnesses', () => {
  for (const project of [undefined, 'sample']) {
    const boss = { origin: 'interactive', project };
    const original = memoryPolicyLine(boss);
    assert.ok(original.endsWith(claudeTail));
    for (const harness of ['claude', '']) assert.equal(memoryPolicyLine(boss, { harness }), original);
    for (const harness of ['agy', 'codex']) {
      assert.equal(memoryPolicyLine(boss, { harness }), original.replace(claudeTail, otherTail));
      assert.equal(memoryPolicyLine({ origin: 'swarm' }, { harness }), memoryPolicyLine({ origin: 'swarm' }));
    }
  }
});

test('remember prompts must be standalone commands with nonempty text', () => {
  for (const cmd of ['/santaclaude:remember', '/santa-remember', '/santaclaude:santa-remember', '/remember', '$santa-remember']) {
    assert.deepEqual(rememberFromPrompt(`${cmd} --kind decision --important "two words"`), {
      text: 'two words', kind: 'decision', important: true, supersedes: [],
    });
    for (const prompt of [cmd, `explain ${cmd} this`, `${cmd}-extra this`]) assert.equal(rememberFromPrompt(prompt), null);
  }
});

test('only completed remember shell calls attest, using the first supplied command field', () => {
  const command = 'node "/test/index.js" remember "fact"';
  const tool_response = 'saved mem_1234567890abcdef';
  for (const [tool_name, fields] of [
    ['Bash', { tool_input: { command } }], ['run_command', { tool_input: { CommandLine: command } }],
    ['run_command', { args: { CommandLine: command } }], ['shell', { args: { command } }],
  ]) {
    const attest = extra => attestationForToolCall({ tool_name, tool_response, ...fields, ...extra }, 'boss', 'agent', 'session');
    const result = attest({});
    assert.equal(result.mem_id, 'mem_1234567890abcdef');
    assert.equal(result.session_id, 'session');
    assert.equal(attest({ tool_response: '' }), null);
    assert.equal(attest({ tool_name: 'Read' }), null);
    assert.equal(attest({ tool_input: { command: '', CommandLine: command } }), null);
  }
});

test('tool notes translate each named tool without changing the default Claude note', () => {
  const profiles = require('../templates/harnesses.json').harnesses;
  for (const [harness, { tools, blockedFanout }] of Object.entries(profiles)) {
    const note = core.toolNoteForHarness('terminal read_file write_file patch search_files WebFetch Task Subagent spawn_agent', harness);
    for (const tool of [tools.shell, tools.edit, tools.search]) assert.ok(note.includes(tool), harness);
    for (const tool of blockedFanout) assert.ok(!note.includes(`→ \`${tool}\``), harness);
    assert.equal(core.toolNoteForHarness('Task Subagent spawn_agent invoke_subagent', harness), '');
  }
  assert.match(core.antigravityToolNote('Bash'), /run_command.*WaitMsBeforeAsync.*manage_task/);
  assert.match(core.codexToolNote('Edit'), /apply_patch/);
  for (const harness of [undefined, 'claude']) assert.equal(core.toolNoteForHarness('`terminal`', harness), '[Tool mapping for this skill: `terminal` → Bash]\n');
  for (const harness of ['claude', 'agy', 'codex']) assert.equal(core.toolNoteForHarness('Nothing to translate.', harness), '');
});

test('transcript title prefers Claude custom titles, else the first explicit user step', t => {
  const transcript = path.join(tempDir(t), 'steps.jsonl');
  for (const marker of [{ type: 'USER_INPUT' }, { source: 'USER_EXPLICIT' }]) {
    const steps = [{ type: 'PLANNER_RESPONSE', content: 'ignore' }, {
      ...marker, content: '<USER_REQUEST>\nFirst question\n</USER_REQUEST>\n<ADDITIONAL_METADATA>private</ADDITIONAL_METADATA>',
    }, { ...marker, content: 'Second question' }];
    fs.writeFileSync(transcript, steps.map(s => JSON.stringify(s)).join('\n') + '\n');
    assert.equal(readTranscriptTitle(transcript), 'First question');
    fs.appendFileSync(transcript, JSON.stringify({ type: 'custom-title', customTitle: 'Renamed' }));
    assert.equal(readTranscriptTitle(transcript), 'Renamed');
  }
});

test('Gemini MCP JSONC fills enabled missing entries without overriding Claude', t => {
  const home = tempDir(t);
  const put = (name, text) => {
    const file = path.join(home, name);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, text);
  };
  const discover = () => claudeMcpServers(home, { env: { HOME: home } });
  put('.claude.json', '{"mcpServers":{"both":{"command":"claude"}}}');
  assert.deepEqual(Object.keys(discover()), ['both']);
  put('.gemini/config/mcp_config.json', '{// comment\n"mcpServers":{"both":{"command":"wrong"},"one":{"command":"first"},"off":{"enabled":false}}}');
  put('.gemini/antigravity/mcp_config.json', '{"mcpServers":{"one":{"command":"wrong"},"two":{"command":"second"},"off2":{"disabled":true}}}');
  assert.deepEqual(Object.fromEntries(Object.entries(discover()).map(([k,v]) => [k,v.command])), { both: 'claude', one: 'first', two: 'second' });
  put('.gemini/config/mcp_config.json', '{bad');
  assert.equal(discover().two.command, 'second');
});

test('skill discovery adds existing optional directories once, in order', t => {
  const home = tempDir(t);
  const roots = ['.claude/skills', '.santaclaude/skills/own', '.gemini/config/skills', '.codex/skills', 'custom'].map(p => path.join(home, p));
  setEnv(t, 'HOME', home);
  setEnv(t, 'SANTACLAUDE_SKILL_SOURCES', roots[4]);
  assert.deepEqual(AutoSkillLearner.defaultSkillSources(), [roots[0], roots[1], roots[4]]);
  for (const dir of roots.slice(2, 4)) fs.mkdirSync(dir, { recursive: true });
  process.env.SANTACLAUDE_SKILL_SOURCES = [roots[2], roots[4], roots[0], roots[4]].join(':');
  assert.deepEqual(AutoSkillLearner.defaultSkillSources(), roots);
});

test('buildPromptContext selects matching policy and JIT skill notes for each harness', async t => {
  const cwd = process.cwd();
  process.chdir(tempDir(t));
  t.after(() => process.chdir(cwd));
  setEnv(t, 'SANTA_SWARM', '0');
  const skill = { id: 'demo', score: 0.9, content: 'Use `terminal`.' };
  // Stub only the two external service calls, not the policy/skill assembly under test.
  const mod = Object.create(core.SantaClaudeMod.prototype);
  mod.services = { resolveAndLoadFullSkill: async () => skill, recall: async () => null };
  const build = opts => mod.buildPromptContext('sample', opts);
  const initial = await build({ firstTurn: true });
  assert.deepEqual(await build({ firstTurn: true, harness: 'claude' }), initial);
  assert.ok(initial.text.includes(claudeTail));
  for (const harness of ['claude', 'agy', 'codex']) {
    const result = await build({ firstTurn: true, harness });
    assert.equal(result.skill, 'demo');
    assert.ok(result.text.includes(harness === 'claude' ? claudeTail : otherTail));
    assert.ok(result.text.includes(core.toolNoteForHarness(skill.content, harness) + skill.content));
    assert.ok(!(await build({ harness })).text.includes('SantaClaude Policy:'));
  }
});

test('Boss context includes index once and skill and recall every turn for all WebChat harnesses', async t => {
  const root = tempDir(t);
  const home = path.join(root, 'home');
  const project = path.join(root, 'demo');
  fs.mkdirSync(project, { recursive: true });
  spawnSync('git', ['init', '-q'], { cwd: project });
  const indexDir = path.join(home, '.santaclaude', 'code-index');
  fs.mkdirSync(indexDir, { recursive: true });
  fs.writeFileSync(path.join(indexDir, 'demo.json'), JSON.stringify({ server_url: 'http://127.0.0.1:1', project_id: 'demo', worktree_id: 'main' }));
  setEnv(t, 'HOME', home);
  setEnv(t, 'SANTA_SWARM', '0');
  const mod = Object.create(core.SantaClaudeMod.prototype);
  mod.services = {
    resolveAndLoadFullSkill: async () => ({ id: 'demo-skill', score: 0.9, content: 'Skill instructions' }),
    recall: async () => ({
      results: [
        { text: 'Approved fact', scope: 'shared', score: 0.99 },
        ...Array.from({ length: 8 }, (_, i) => ({ text: `Background ${i}`, scope: 'shared', score: 0.2 })),
      ],
    }),
  };
  for (const harness of ['claude', 'pi', 'maki']) {
    for (const firstTurn of [true, false]) {
      const { text } = await mod.buildPromptContext('inspect repo', { firstTurn, harness, cwd: project });
      assert.equal(text.includes('[SantaClaude Policy:'), firstTurn, harness);
      assert.equal(text.includes('--- [SantaClaude Code Index: demo] ---'), firstTurn, harness);
      assert.equal(text.split('/dist/index.js').length - 1, Number(firstTurn), harness);
      assert.ok(text.includes('SantaClaude Active Skill: demo-skill'), harness);
      assert.ok(text.includes('SantaClaude Memory: approved, relevant to this turn'), harness);
      assert.ok(text.includes('Approved fact'), harness);
    }
  }
  mod.services.recall = () => new Promise(() => {});
  const stalled = await mod.buildPromptContext('inspect repo', { firstTurn: true, harness: 'maki', cwd: project });
  assert.match(stalled.text, /SantaClaude Policy:/);
  assert.match(stalled.text, /SantaClaude Code Index: demo/);
  process.env.SANTA_SWARM = '1';
  const { text } = await mod.buildPromptContext('inspect repo', { firstTurn: true, harness: 'maki', cwd: project });
  assert.ok(!text.includes('SantaClaude Code Index:'));
  setEnv(t, 'SANTA_WORKER_POLICY_INJECTED', '1');
  assert.equal((await mod.buildPromptContext('inspect repo', { firstTurn: true })).text, '');
});

test('structured prompt-submit emits one empty envelope for slash commands without claiming first turn', t => {
  const home = tempDir(t);
  for (const args of [[], ['--structured']]) {
    const result = spawnSync(process.execPath, [require.resolve('../mods/claude-mod/dist/index'), 'prompt-submit', ...args], {
      input: JSON.stringify({ prompt: '/help', session_id: 'slash' }), encoding: 'utf8',
      env: { HOME: home, PATH: process.env.PATH, SANTA_STRUCTURED_PROMPT_SUBMIT: args.length ? '0' : '1' },
    });
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual(JSON.parse(result.stdout), { hookSpecificOutput: { hookEventName: 'UserPromptSubmit', additionalContext: '' } });
    assert.equal(fs.existsSync(path.join(home, '.santaclaude/sessions')), false);
  }
});

test('Maki dashboard prompt-submit emits first-turn policy and index only once', t => {
  const root = tempDir(t);
  const home = path.join(root, 'home');
  const project = path.join(root, 'demo');
  fs.mkdirSync(project, { recursive: true });
  spawnSync('git', ['init', '-q'], { cwd: project });
  const indexDir = path.join(home, '.santaclaude', 'code-index');
  fs.mkdirSync(indexDir, { recursive: true });
  fs.writeFileSync(path.join(indexDir, 'demo.json'), JSON.stringify({ server_url: 'http://127.0.0.1:1', project_id: 'demo', worktree_id: 'main' }));
  const env = { ...process.env, HOME: home, SANTA_SWARM: '0', SANTA_DASHBOARD_CHAT: '1', SANTA_BUS: '0', SANTA_NO_SPAWN_DAEMONS: '1', SANTA_STUDIO_HOST: '127.0.0.1', SANTA_SKILL_RESOLVER_PORT: '1', SANTA_WORKER_MEMORY_PORT: '1' };
  const input = JSON.stringify({ prompt: 'inspect repo', session_id: 'maki-sess-1', cwd: project, harness: 'maki' });
  const run = () => {
    const result = spawnSync(process.execPath, [path.resolve(__dirname, '../mods/claude-mod/dist/index.js'), 'prompt-submit'], { input, env, cwd: project, encoding: 'utf8', timeout: 10000 });
    assert.equal(result.status, 0, result.stderr || String(result.error));
    const { hookSpecificOutput } = JSON.parse(result.stdout);
    assert.equal(hookSpecificOutput.hookEventName, 'UserPromptSubmit');
    return hookSpecificOutput.additionalContext;
  };
  const first = run();
  assert.match(first, /\[SantaClaude Policy:/);
  assert.match(first, /--- \[SantaClaude Code Index: demo\] ---/);
  assert.match(first, /code-index/);
  const second = run();
  assert.doesNotMatch(second, /\[SantaClaude Policy:|--- \[SantaClaude Code Index:/);
});
