// Real workerLaunch settings and the actual stdin hook entrypoint, not a copied policy.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { workerLaunch, workerMaxTurns } = require('../mods/claude-mod/dist/supervisor/dagRunner');
const { cleanEnv } = require('./helpers/env');

test('Claude worker scopes foreground subagents without changing user settings or permissions', () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'subagent-launch-'));
  try {
    const launch = workerLaunch({ id: 'probe', prompt: 'Write a file' }, 'pipe_probe', home,
      { provider: 'claude', model: 'claude-sonnet-4-6', effort: 'low' }, '', '', null, 'run_probe', { home });
    const flag = name => launch.args[launch.args.indexOf(name) + 1];
    assert.ok(launch.args.includes('--settings'), 'worker must install its launch-local subagent guard');
    assert.equal(flag('--permission-mode'), 'bypassPermissions');
    assert.ok(!launch.args.includes('--max-turns'), 'worker has no default parent turn cap');
    assert.equal(flag('--disallowedTools'), 'EnterWorktree,ExitWorktree,Workflow');
    assert.match(launch.stdin, /Subagents: foreground only in this worktree; assign non-overlapping files/);
    assert.doesNotMatch(launch.stdin, /200-turn|report it once|no worktree creation/);
    assert.match(launch.stdin, /Core tools \(Bash, Read, Write, Edit\) are preloaded/);
    const settings = JSON.parse(flag('--settings'));
    assert.equal(settings.sandbox, undefined, 'do not disable sandbox or widen write access');
    assert.equal(settings.permissions, undefined, 'keep host deny rules');
    const [{ matcher, hooks: [hook] }] = settings.hooks.PreToolUse;
    assert.equal(matcher, 'Agent|Task');
    assert.equal(hook.onFailure, 'block');
    assert.equal(hook.timeout, 5);
    assert.equal(hook.async, undefined);
    const invoke = input => spawnSync('/bin/sh', ['-c', hook.command], {
      input: typeof input === 'string' ? input : JSON.stringify(input), encoding: 'utf8', env: cleanEnv(),
    });
    for (const tool_name of ['Agent', 'Task']) {
      const tool_input = { description: 'probe', prompt: 'Write proof.txt', subagent_type: 'general-purpose',
        model: 'haiku', effort: 'low', isolation: 'worktree', run_in_background: true };
      const result = invoke({ tool_name, tool_input });
      assert.equal(result.status, 0, result.stderr);
      const output = JSON.parse(result.stdout).hookSpecificOutput;
      assert.equal(output.hookEventName, 'PreToolUse');
      assert.equal(output.permissionDecision, undefined, 'never auto-approve past other hooks');
      const { isolation, ...expected } = tool_input;
      assert.deepEqual(output.updatedInput, { ...expected, run_in_background: false });
      assert.match(output.additionalContext, /report it once/);
    }
    assert.deepEqual(JSON.parse(invoke({ tool_name: 'Bash', tool_input: { command: 'pwd' } }).stdout), {});
    assert.equal(invoke('{broken').status, 2, 'invalid input must block, not silently delegate');
    assert.ok(!fs.existsSync(path.join(home, '.claude')), 'launch must not edit user settings');
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});

test('Claude worker applies an opt-in max-turns cap from task or environment', () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'worker-max-turns-'));
  const original = process.env.SANTA_WORKER_MAX_TURNS;
  const model = { provider: 'claude', model: 'claude-sonnet-4-6', effort: 'low' };
  const launch = task => workerLaunch(task, 'pipe_probe', home, model, '', '', null, 'run_probe', { home });
  try {
    delete process.env.SANTA_WORKER_MAX_TURNS;
    assert.equal(launch({ id: 'default', prompt: 'Write a file' }).args.includes('--max-turns'), false);

    process.env.SANTA_WORKER_MAX_TURNS = '75';
    const envCap = launch({ id: 'env', prompt: 'Write a file' }).args;
    assert.equal(envCap[envCap.indexOf('--max-turns') + 1], '75');

    const taskCap = launch({ id: 'task', prompt: 'Write a file', maxTurns: 25 }).args;
    assert.equal(taskCap[taskCap.indexOf('--max-turns') + 1], '25', 'task spec overrides environment');
    for (const value of [undefined, '', '0', '-1', '4.5', ' 4', '9007199254740992']) {
      assert.equal(workerMaxTurns(value), undefined, `invalid env value ${JSON.stringify(value)} is ignored`);
    }
  } finally {
    if (original === undefined) delete process.env.SANTA_WORKER_MAX_TURNS;
    else process.env.SANTA_WORKER_MAX_TURNS = original;
    fs.rmSync(home, { recursive: true, force: true });
  }
});
