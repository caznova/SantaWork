// Build-cache sharing across task worktrees (mods/claude-mod/dist, real code):
//  - every task gets a fresh `git worktree add`, so git-ignored build caches (node_modules, .venv, Unity
//    Library, cargo target/) are missing there and every worker rebuilt them from scratch
//    (DemoApp 2026-10-17: 33 GB Rust target + 4.9 GB Unity Library per worktree; tasks took 1.4-4.1 h mostly building)
//  - prepareBuildCache symlinks read-mostly caches, copy-on-write clones single-writer ones, and points
//    CARGO_TARGET_DIR at the main checkout's single cargo root; best-effort: logged, never fatal
//  - git matches trailing-slash ignore patterns (`node_modules/`) against real dirs only, never against
//    a symlink, so the ignore is verified in the WORKTREE after placement and a link that cannot match
//    falls back to a private clone — that keeps `git status --porcelain` empty and the worktree releasable
//  - every scenario here runs through DAGPipelineRunner.executePipeline with script_only tasks so the real
//    call site is exercised; only the two cases a fresh worktree can never produce (pre-existing dir in the
//    worktree, llm_worker env merge) call the module/workerLaunch directly
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');
const { stripInheritedEnv } = require('./helpers/env');

const tmp = p => fs.mkdtempSync(path.join(os.tmpdir(), p));
const home = tmp('bc-home-');
const root = tmp('bc-root-');
fs.mkdirSync(path.join(root, 'config'));
fs.writeFileSync(path.join(root, 'config', 'santaclaude.json'), JSON.stringify({ engine_policy: { step_timeout_seconds: 60 } }));
stripInheritedEnv();
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = root;

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'supervisor');
const { SupervisorBridge } = require(path.join(DIST, 'supervisorBridge.js'));
const { DAGPipelineRunner, workerLaunch } = require(path.join(DIST, 'dagRunner.js'));
const { prepareBuildCache } = require(path.join(DIST, 'buildCache.js'));

const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' }).trim();
const bridge = () => { const b = new SupervisorBridge(); b.sendMacNotification = () => {}; return b; };
const runner = () => new DAGPipelineRunner(bridge(), 4);
// These scenarios exercise Unity cache sharing explicitly; scripts now opt in to Library.
const script = (id, command) => ({ id, title: id, type: 'script_only', needs: ['unity'], command, scope: [], dependsOn: [], status: 'pending', liveLog: [] });
const pipeline = tasks => ({ pipelineId: `pipe_bc_${Math.random().toString(36).slice(2)}`, name: 'bc', status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks });
const worktreeOf = (repoDir, taskId) => path.join(repoDir, '.worktrees', `task_${taskId}`);

// Fixture repos: tracked sources (claude-mod/, vendor/), an untracked-but-NOT-ignored cache/,
// and git-ignored caches (node_modules, claude-mod/node_modules, .venv, Library). The slashless
// fixture keeps symlinks working; the trailing-slash one (the style this repo's own .gitignore
// uses) forces the clone fallback, because git matches `node_modules/` against real directories
// only — never against a symlink — so a naive link leaves `?? node_modules` in the worktree.
const repoWith = ignorePatterns => {
  const d = tmp('bc-repo-');
  git(d, 'init', '-q');
  fs.writeFileSync(path.join(d, '.gitignore'), ignorePatterns);
  fs.mkdirSync(path.join(d, 'claude-mod'));
  fs.writeFileSync(path.join(d, 'claude-mod', 'index.js'), 'source');
  fs.mkdirSync(path.join(d, 'vendor'));
  fs.writeFileSync(path.join(d, 'vendor', 'tracked.txt'), 'tracked');
  fs.mkdirSync(path.join(d, 'node_modules', 'pkg'), { recursive: true });
  fs.writeFileSync(path.join(d, 'node_modules', 'pkg', 'index.js'), 'nm');
  fs.mkdirSync(path.join(d, 'claude-mod', 'node_modules', 'pkg'), { recursive: true });
  fs.writeFileSync(path.join(d, 'claude-mod', 'node_modules', 'pkg', 'index.js'), 'cnm');
  fs.mkdirSync(path.join(d, '.venv'));
  fs.writeFileSync(path.join(d, '.venv', 'pyvenv.cfg'), 'venv');
  fs.mkdirSync(path.join(d, 'Library'));
  fs.writeFileSync(path.join(d, 'Library', 'config.dat'), 'libdata');
  git(d, 'add', '.');
  git(d, 'commit', '-q', '-m', 'one');
  return d;
};

const repo = () => {
  const d = repoWith('node_modules\n.venv\nLibrary\ntarget\n');
  fs.mkdirSync(path.join(d, 'cache')); // untracked and NOT ignored: never a cache candidate
  fs.writeFileSync(path.join(d, 'cache', 'loose.txt'), 'loose');
  return d;
};

const repoTrailSlash = () => repoWith('node_modules/\n.venv/\nLibrary/\n');

test('ignored node_modules, claude-mod/node_modules and .venv become symlinks; tracked vendor and loose cache do not', async () => {
  const d = repo();
  const p = pipeline([script('sym',
    'test -L node_modules && test -L claude-mod/node_modules && test -L .venv && echo LINKS_OK > out.txt; ' +
    'test ! -L vendor && echo VENDOR_PLAIN >> out.txt; test ! -L cache && echo CACHE_PLAIN >> out.txt; ' +
    'cat node_modules/pkg/index.js >> out.txt')]);
  assert.strictEqual(await runner().executePipeline(p, d), true);
  const wt = worktreeOf(d, 'sym');
  const out = fs.readFileSync(path.join(wt, 'out.txt'), 'utf8');
  assert.match(out, /LINKS_OK/);
  assert.match(out, /VENDOR_PLAIN/);
  assert.match(out, /CACHE_PLAIN/);
  assert.match(out, /nm/, 'the symlink must resolve to the main checkout\'s node_modules content');
  // and they are symlinks pointing into the main checkout, seen from the test side too
  assert.strictEqual(fs.lstatSync(path.join(wt, 'node_modules')).isSymbolicLink(), true);
  assert.strictEqual(fs.lstatSync(path.join(wt, 'claude-mod', 'node_modules')).isSymbolicLink(), true);
  assert.strictEqual(fs.lstatSync(path.join(wt, '.venv')).isSymbolicLink(), true);
  assert.strictEqual(fs.realpathSync(path.join(wt, 'node_modules')), fs.realpathSync(path.join(d, 'node_modules')),
    'the link resolves to the main checkout\'s node_modules');
});

test('Library becomes a real directory (copy-on-write clone); writes stay inside the worktree', async () => {
  const d = repo();
  const p = pipeline([script('lib', 'test ! -L Library && echo REAL_DIR > Library/mine.txt && cat Library/config.dat > out.txt')]);
  assert.strictEqual(await runner().executePipeline(p, d), true);
  const wt = worktreeOf(d, 'lib');
  const st = fs.lstatSync(path.join(wt, 'Library'));
  assert.strictEqual(st.isDirectory(), true, 'Library must be a real directory, not a symlink');
  assert.strictEqual(fs.readFileSync(path.join(wt, 'Library', 'config.dat'), 'utf8'), 'libdata', 'clone carries the original content');
  assert.strictEqual(fs.readFileSync(path.join(wt, 'Library', 'mine.txt'), 'utf8'), 'REAL_DIR\n');
  assert.strictEqual(fs.existsSync(path.join(d, 'Library', 'mine.txt')), false, 'a write inside the worktree clone must not reach the main checkout');
});

test('a single [workspace] cargo root sets CARGO_TARGET_DIR for script tasks', async () => {
  const d = repo();
  fs.mkdirSync(path.join(d, 'Server', 'services'), { recursive: true });
  fs.writeFileSync(path.join(d, 'Server', 'services', 'Cargo.toml'), '[workspace]\nmembers = []\n');
  git(d, 'add', '.');
  git(d, 'commit', '-q', '-m', 'cargo');
  const p = pipeline([script('cargo1', 'echo "CTD=$CARGO_TARGET_DIR" > out.txt')]);
  assert.strictEqual(await runner().executePipeline(p, d), true);
  const out = fs.readFileSync(path.join(worktreeOf(d, 'cargo1'), 'out.txt'), 'utf8').trim();
  // git resolves /var → /private/var in the repo root it reports, so compare resolved paths
  assert.strictEqual(out, `CTD=${fs.realpathSync(path.join(d, 'Server', 'services', 'target'))}`, 'absolute target dir in the MAIN checkout');
  assert.ok(fs.existsSync(path.join(d, 'Server', 'services', 'target')), 'target dir is created in the main checkout if missing');
  assert.match(p.tasks[0].liveLog.join('\n'), /CARGO_TARGET_DIR=/);
});

test('two unrelated cargo roots leave CARGO_TARGET_DIR unset and the log says why', async () => {
  const d = repo();
  for (const dir of ['alpha', 'beta']) {
    fs.mkdirSync(path.join(d, dir));
    fs.writeFileSync(path.join(d, dir, 'Cargo.toml'), '[package]\nname = "x"\n');
  }
  git(d, 'add', '.');
  git(d, 'commit', '-q', '-m', 'two roots');
  const p = pipeline([script('cargo2', 'echo "CTD=$CARGO_TARGET_DIR" > out.txt')]);
  assert.strictEqual(await runner().executePipeline(p, d), true);
  const out = fs.readFileSync(path.join(worktreeOf(d, 'cargo2'), 'out.txt'), 'utf8').trim();
  assert.strictEqual(out, 'CTD=');
  assert.match(p.tasks[0].liveLog.join('\n'), /2 cargo roots/);
});

test('release removes the worktree but the main checkout\'s node_modules and Library survive with their content', async () => {
  const d = repo();
  const p = pipeline([script('noop', 'true')]); // leaves nothing → clean worktree must be released
  assert.strictEqual(await runner().executePipeline(p, d), true);
  assert.strictEqual(fs.existsSync(worktreeOf(d, 'noop')), false, 'worktree was released');
  assert.doesNotMatch(git(d, 'worktree', 'list'), /task_noop/);
  assert.strictEqual(fs.readFileSync(path.join(d, 'node_modules', 'pkg', 'index.js'), 'utf8'), 'nm', 'main node_modules content intact');
  assert.strictEqual(fs.lstatSync(path.join(d, 'node_modules')).isDirectory(), true, 'main node_modules still a real directory');
  assert.strictEqual(fs.readFileSync(path.join(d, 'Library', 'config.dat'), 'utf8'), 'libdata', 'main Library content intact');
});

test('preparation leaves the worktree clean: git status --porcelain is empty right after it', async () => {
  const d = repo();
  const cap = tmp('bc-cap-'); // capture outside the worktree: the redirect file itself must not pollute the reading
  const p = pipeline([script('clean', `git status --porcelain > ${cap}/porcelain.txt`)]);
  assert.strictEqual(await runner().executePipeline(p, d), true);
  assert.strictEqual(fs.readFileSync(path.join(cap, 'porcelain.txt'), 'utf8'), '',
    'symlinks and the clone must be git-ignored: nothing to commit');
  assert.strictEqual(fs.existsSync(worktreeOf(d, 'clean')), false, 'a clean worktree is released');
});

test('trailing-slash patterns: preparation leaves the worktree clean and it IS released (regression)', async () => {
  const d = repoTrailSlash();
  const cap = tmp('bc-cap2-');
  const p = pipeline([script('trailrel', `git status --porcelain > ${cap}/porcelain.txt`)]);
  assert.strictEqual(await runner().executePipeline(p, d), true);
  assert.strictEqual(fs.readFileSync(path.join(cap, 'porcelain.txt'), 'utf8'), '',
    'trailing-slash patterns cannot ignore symlinks, so the links must have fallen back to real clones');
  assert.strictEqual(fs.existsSync(worktreeOf(d, 'trailrel')), false,
    'the user-visible regression: a prepared worktree must be releasable, not stuck as unmerged work');
});

test('trailing-slash patterns: node_modules is a private real dir with the main copy\'s content, and the summary line names the fallback', async () => {
  const d = repoTrailSlash();
  const p = pipeline([script('trailclone',
    'test ! -L node_modules && echo CLONED > node_modules/probe.txt; cat node_modules/pkg/index.js > out.txt; cat node_modules/probe.txt >> out.txt')]);
  assert.strictEqual(await runner().executePipeline(p, d), true);
  const wt = worktreeOf(d, 'trailclone');
  const st = fs.lstatSync(path.join(wt, 'node_modules'));
  assert.strictEqual(st.isDirectory(), true, 'a real directory, not a symlink');
  assert.strictEqual(st.isSymbolicLink(), false);
  const out = fs.readFileSync(path.join(wt, 'out.txt'), 'utf8');
  assert.match(out, /nm/, 'same file content as the main checkout\'s copy');
  assert.match(out, /CLONED/, 'writable inside the worktree');
  assert.strictEqual(fs.existsSync(path.join(d, 'node_modules', 'probe.txt')), false,
    'a write inside the worktree clone must not reach the main checkout');
  const log = p.tasks[0].liveLog.join('\n');
  assert.match(log, /node_modules \(ignore pattern needs a real dir\)/);
  assert.match(log, /claude-mod\/node_modules \(ignore pattern needs a real dir\)/);
  assert.match(log, /\.venv \(ignore pattern needs a real dir\)/);
  assert.match(log, /, Library,/, 'Library keeps its plain clone entry (sorted after .venv, no annotation)');
});

test('a failed clone leaves nothing behind: the worktree stays clean (direct call: needs an unreadable source)', async () => {
  const d = repo();
  fs.mkdirSync(path.join(d, 'node_modules', 'locked'), { recursive: true });
  fs.writeFileSync(path.join(d, 'node_modules', 'locked', 'secret.txt'), 'x');
  fs.chmodSync(path.join(d, 'node_modules', 'locked'), 0o000);
  const wt = await bridge().createInstantWorktree('failclone', d);
  const res = await prepareBuildCache(wt, d, { symlink: [], clone: ['node_modules'] }); // force the clone path
  fs.chmodSync(path.join(d, 'node_modules', 'locked'), 0o755); // restore regardless of outcome
  assert.strictEqual(fs.existsSync(path.join(wt, 'node_modules')), false, 'no partial copy is left behind');
  assert.strictEqual(git(wt, 'status', '--porcelain'), '', 'the worktree stays clean');
  assert.ok(res.warnings.some(w => /could not clone node_modules/.test(w)), 'the failure is reported');
});

test('the live log carries the 📦 build cache summary line', async () => {
  const d = repo();
  const p = pipeline([script('logline', 'true')]);
  assert.strictEqual(await runner().executePipeline(p, d), true);
  const log = p.tasks[0].liveLog.join('\n');
  assert.match(log, /📦 build cache: linked .*(node_modules, )?node_modules/);
  assert.match(log, /claude-mod\/node_modules/);
  assert.match(log, /\.venv/);
  assert.match(log, /· cloned Library/);
});

test('a pre-existing node_modules in the worktree is left alone (direct call: a fresh worktree can never have one)', async () => {
  const d = repo();
  const wt = await bridge().createInstantWorktree('pre', d);
  fs.mkdirSync(path.join(wt, 'node_modules'));
  fs.writeFileSync(path.join(wt, 'node_modules', 'local.txt'), 'mine');
  const res = await prepareBuildCache(wt, d);
  assert.strictEqual(fs.lstatSync(path.join(wt, 'node_modules')).isSymbolicLink(), false, 'pre-existing dir untouched');
  assert.strictEqual(fs.readFileSync(path.join(wt, 'node_modules', 'local.txt'), 'utf8'), 'mine');
  assert.ok(res.warnings.some(w => /already exists/.test(w)), 'the skip is reported as a warning');
});

test('workerLaunch merges the build cache env so llm workers see it too', () => {
  const badge = { provider: 'a', model: 'stub', effort: 'low', backend: 'direct' };
  const t = { id: 'w', title: 'w', type: 'llm_worker', prompt: 'p', scope: [], dependsOn: [], status: 'pending', liveLog: [], modelBadge: badge };
  const launch = workerLaunch(t, 'pipe_bc_x', tmp('bc-wt-'), badge, '', '', null, 'pipe_bc_x/w/1',
    { buildCacheEnv: { CARGO_TARGET_DIR: '/main/Server/services/target' } });
  assert.strictEqual(launch.env.CARGO_TARGET_DIR, '/main/Server/services/target');
});

test('engine_policy.build_cache overrides the code defaults through the bridge', async () => {
  const root2 = tmp('bc-root2-');
  fs.mkdirSync(path.join(root2, 'config'), { recursive: true });
  fs.writeFileSync(path.join(root2, 'config', 'santaclaude.json'),
    JSON.stringify({ engine_policy: { step_timeout_seconds: 60, build_cache: { symlink: ['node_modules'], cargo_target: false } } }));
  const saved = process.env.SANTACLAUDE_ROOT;
  process.env.SANTACLAUDE_ROOT = root2;
  try {
    const d = repo();
    const p = pipeline([script('pol', 'test ! -e .venv && echo OVERRIDDEN > out.txt; test -L node_modules && echo NM_LINKED >> out.txt')]);
    assert.strictEqual(await runner().executePipeline(p, d), true);
    const out = fs.readFileSync(path.join(worktreeOf(d, 'pol'), 'out.txt'), 'utf8');
    assert.match(out, /OVERRIDDEN/, 'a symlink list without .venv must not link .venv');
    assert.match(out, /NM_LINKED/, 'node_modules stays in the overridden list');
    assert.strictEqual(fs.existsSync(path.join(worktreeOf(d, 'pol'), 'Library')), true, 'keys absent from the override keep their defaults: Library is still cloned');
  } finally {
    process.env.SANTACLAUDE_ROOT = saved;
  }
});

test('no build cache preparation without worktree isolation (non-git base dir)', async () => {
  const d = tmp('bc-nogit-');
  const p = pipeline([script('nogit', 'true')]);
  assert.strictEqual(await runner().executePipeline(p, d), true);
  assert.doesNotMatch(p.tasks[0].liveLog.join('\n'), /📦 build cache/);
});
