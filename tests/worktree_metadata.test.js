const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync, fork } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const { cycles, nativeCycles } = require('./helpers/worktree_metadata_worker.cjs');
const N = 24; // Fixed before RED; same schedule and count on GREEN.

function fixture(t) {
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'wt-metadata-')));
  const repo = path.join(root, 'repo'), home = path.join(root, 'home'), bin = path.join(root, 'bin');
  for (const dir of [repo, home, bin, path.join(root, 'config')]) fs.mkdirSync(dir);
  fs.writeFileSync(path.join(root, 'config/santaclaude.json'), '{}');
  const realGit = spawnSync('/usr/bin/which', ['git'], { encoding: 'utf8' }).stdout.trim();
  const env = cleanEnv({ HOME: home, CLAUDE_CONFIG_DIR: home, XDG_DATA_HOME: home,
    SANTACLAUDE_ROOT: root, PATH: `${bin}:${process.env.PATH}` });
  const git = (...args) => {
    const r = spawnSync(realGit, ['-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', ...args],
      { cwd: repo, env, encoding: 'utf8' });
    assert.equal(r.status, 0, r.stderr); return r.stdout.trim();
  };
  git('init', '-q', '-b', 'main'); git('commit', '--allow-empty', '-qm', 'fixture');
  // Fault-injection at the real command boundary: model an unreadable commondir while
  // removal is in flight. A directory forces real Git's read-error path deterministically;
  // native Git does not replace commondir with a directory. The native cases below omit
  // this shim entirely. No synthetic Git errors or copied bridge/lock implementation.
  fs.writeFileSync(path.join(bin, 'git'), `#!${process.execPath}
const fs=require('fs'),path=require('path'),{spawnSync}=require('child_process');
const args=process.argv.slice(2), real=${JSON.stringify(realGit)};
if(args[0]==='worktree' && args[1]==='remove' && /task_remove_\\d+$/.test(args.at(-1))) {
  const id=path.basename(args.at(-1)), i=id.split('_').at(-1);
  const common=spawnSync(real,['rev-parse','--path-format=absolute','--git-common-dir'],{encoding:'utf8'}).stdout.trim();
  const file=path.join(common,'worktrees',id,'commondir');
  const contents=fs.readFileSync(file); fs.unlinkSync(file); fs.mkdirSync(file);
  fs.writeFileSync(path.join(process.cwd(),'.window-'+i),'open');
  // On old code, add races in and fails; locked code waits until real remove is complete.
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)),0,0,1200);
  fs.rmdirSync(file); fs.writeFileSync(file,contents);
}
const r=spawnSync(real,args,{stdio:'inherit'}); process.exit(r.status??1);
`, { mode: 0o755 });
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return { root, repo, home, env, git };
}

for (const native of [false, true]) for (const processes of [1, 2]) {
  test(`worktree metadata: ${native ? 'native' : 'torn-read'} ${N} create/release cycles in ${processes} Node process(es)`, { timeout: 180000 }, async t => {
    const f = fixture(t);
    if (native) fs.unlinkSync(path.join(f.root, 'bin/git'));
    const runCycles = native ? nativeCycles : cycles;
    let failures;
    if (processes === 1) {
      const saved = { ...process.env };
      for (const key of Object.keys(process.env)) delete process.env[key];
      Object.assign(process.env, f.env);
      try { failures = (await Promise.all(['remove', 'add'].map(role => runCycles(f.repo, role, N)))).flat(); }
      finally { for (const key of Object.keys(process.env)) delete process.env[key]; Object.assign(process.env, saved); }
    } else {
      failures = (await Promise.all(['remove', 'add'].map(role => new Promise((resolve, reject) => {
        const child = fork(path.join(__dirname, 'helpers/worktree_metadata_worker.cjs'), [f.repo, role, String(N), native ? 'native' : 'torn-read'],
          { env: f.env, stdio: ['ignore', 'pipe', 'pipe', 'ipc'] });
        let result, stderr = '';
        child.stderr.on('data', d => stderr += d);
        child.on('message', data => result = data);
        child.on('error', reject);
        child.on('close', code => code === 0 && result ? resolve(result) : reject(new Error(stderr || `child exit ${code}`)));
      })))).flat();
    }
    console.log('WT_CYCLES', JSON.stringify({ native, processes, n: N, failures: failures.length, details: failures }));
    assert.deepEqual(failures, []);
    assert.equal(f.git('worktree', 'list', '--porcelain').split('\n').filter(line => line.startsWith('worktree ')).length, 1);
  });
}
