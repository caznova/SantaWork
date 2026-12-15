// Regression: a swarm task worktree must never resolve a code-index target. Its id would
// reach the index server, whose resolve() auto-registers any unseen project_id (real code:
// mods/claude-mod/src/services/codeIndex.ts codeIndexTarget, run through dist).
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execSync } = require('child_process');
const { codeIndexTarget, codeIndexWorkerNote } = require('../mods/claude-mod/dist/services/codeIndex.js');

const git = (cwd, ...args) =>
  execSync(`git ${args.map(a => `"${a}"`).join(' ')}`, { cwd, stdio: 'ignore' });

// A linked worktree of a normal repo resolves to the MAIN repo's watcher config.
test('linked worktree uses the main checkout project', () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'cit-'));
  const repo = path.join(home, 'regularrepo');
  fs.mkdirSync(repo);
  git(repo, 'init');
  fs.writeFileSync(path.join(repo, 'f.txt'), 'x\n');
  git(repo, 'add', '.');
  git(repo, '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-m', 'init');
  const wt = path.join(home, 'wt', 'task_some-task');
  fs.mkdirSync(path.dirname(wt), { recursive: true });
  git(repo, 'worktree', 'add', '--detach', wt, 'HEAD');
  const cfgDir = path.join(home, '.santaclaude', 'code-index');
  fs.mkdirSync(cfgDir, { recursive: true });
  fs.writeFileSync(path.join(cfgDir, 'regularrepo.json'), JSON.stringify({
    server_url: 'http://remote:19631', project_id: 'regularrepo', worktree_id: 'main',
  }));
  const target = codeIndexTarget(wt, home);
  assert.deepStrictEqual(target,
    { serverUrl: 'http://remote:19631', projectId: 'regularrepo', worktreeId: 'main' });
});

// A repo actually named task_* gets no target even when a config file exists: the id
// must never reach the server (its resolve() would register it).
test('task_-prefixed project id is refused', () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'cit-'));
  const repo = path.join(home, 'task_named-repo');
  fs.mkdirSync(repo);
  git(repo, 'init');
  fs.writeFileSync(path.join(repo, 'f.txt'), 'x\n');
  git(repo, 'add', '.');
  git(repo, '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-m', 'init');
  const cfgDir = path.join(home, '.santaclaude', 'code-index');
  fs.mkdirSync(cfgDir, { recursive: true });
  fs.writeFileSync(path.join(cfgDir, 'task_named-repo.json'), JSON.stringify({
    server_url: 'http://remote:19631', project_id: 'task_named-repo', worktree_id: 'main',
  }));
  assert.strictEqual(codeIndexTarget(repo, home), null);
});

test('no repo gives no target (unchanged)', () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'cit-'));
  assert.strictEqual(codeIndexTarget(home, home), null);
});

// The worker note is fixed per-attempt boilerplate: the command prefix is declared once and the
// whole block stays small, while every subcommand and safety caveat survives.
test('worker note declares the CLI once and stays within its token budget', () => {
  const cmd = '"/usr/local/bin/node" "/repo/mods/claude-mod/dist/index.js" code-index';
  const note = codeIndexWorkerNote({ serverUrl: 'http://remote:19631', projectId: 'santaclaude', worktreeId: 'main' }, cmd);
  assert.ok(note.startsWith('\n--- [SantaClaude Code Index: santaclaude] ---\n'), 'header names the project');
  assert.ok(note.endsWith('\n---'), 'closes with the --- footer');
  assert.strictEqual(note.split(cmd).length - 1, 1, 'command prefix appears exactly once');
  assert.match(note, new RegExp(`^\\n--- \\[SantaClaude Code Index: santaclaude\\] ---\\nCLI: ${cmd.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\nSubcommands: `));
  for (const sub of ['search "<query>" [--mode structural|semantic|hybrid] [--limit N]', 'symbols <name> [--fuzzy]', 'refs <symbol>',
    'deps <path>', 'read <path> <start> <end>', 'status', 'def|lsp-refs|hover <path> <1-based-line> <0-based-col>', 'lsp-status']) {
    assert.ok(note.includes(` ${sub} |`) || note.includes(` | ${sub}\n`), `subcommand documented: ${sub}`);
  }
  assert.match(note, /Use --project <id> \[--worktree <id>\] for another indexed project\./);
  assert.match(note, /Index mirrors synced MAIN, not local edits; verify local files before editing\./);
  // Budget: ~450-550 chars for a representative command (~125 tokens), down from ~1.8k.
  assert.ok(note.length >= 450 && note.length <= 560, `note length ${note.length} outside 450..560`);
});
