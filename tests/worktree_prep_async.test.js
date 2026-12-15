// SF1: built CLI, real git/cp and real OS workers. Only the model CLI is stubbed.
const { test, retainFixture } = require('./helpers/retained_fixture');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn, spawnSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const entry = process.env.SF1_ENTRY || path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const quote = value => "'" + value.replaceAll("'", "'\\''") + "'";
async function until(check, ms = 60000) {
  const end = Date.now() + ms;
  while (!check()) { assert.ok(Date.now() < end, 'condition timed out'); await delay(20); }
}
function fixture(t, files = 0, staged = false) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'sf1-prep-')));
  const repo = path.join(dir, 'repo'), home = path.join(dir, 'home'), bin = path.join(dir, 'bin');
  for (const p of [repo, home, bin, path.join(dir, 'config')]) fs.mkdirSync(p);
  const env = cleanEnv({ HOME: home, CLAUDE_CONFIG_DIR: home, XDG_DATA_HOME: home,
    SANTACLAUDE_ROOT: dir, SANTA_NO_DELEGATE: '1', PATH: `${bin}:${process.env.PATH}`,
    SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1',
    GIT_TRACE2_EVENT: path.join(dir, 'git-trace.jsonl') });
  const git = (...args) => {
    const r = spawnSync('git', ['-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', ...args],
      { cwd: repo, env, encoding: 'utf8', timeout: 10000 });
    assert.equal(r.status, 0, r.stderr); return r.stdout.trim();
  };
  git('init', '-q', '-b', 'main');
  fs.writeFileSync(path.join(repo, '.gitignore'), '.worktrees/\n.santa/\nLibrary/\nnode_modules\n.venv\n');
  git('add', '.gitignore'); git('commit', '-qm', 'fixture');
  const library = staged ? path.join(dir, 'seed') : path.join(repo, 'Library');
  if (files) {
    fs.mkdirSync(library);
    for (let i = 0; i < files; i++) fs.writeFileSync(path.join(library, `f${i}`), 'cache');
  }
  const rotation = [{ provider: 'a', model: 'fixture', weight: 1 }];
  fs.writeFileSync(path.join(dir, 'config/santaclaude.json'), JSON.stringify({
    mode_routes: { fast: { rotation } }, shared_pool: { rotation }, engine_policy: { step_timeout_seconds: 30 },
  }));
  fs.writeFileSync(path.join(bin, 'claude'), `#!${process.execPath}
const fs=require('fs'), path=require('path');
fs.readFileSync(0,'utf8');
const id=process.env.SANTA_TASK_ID, file=path.join(process.env.HOME,id+'.json');
const record={pid:process.pid,at:Date.now(),cwd:process.cwd(),repo:process.env.SANTA_REPO,library:fs.existsSync('Library'),mode:fs.statSync('.').mode&511};
fs.writeFileSync(file,JSON.stringify(record));
if(id==='victim') {
  process.on('SIGTERM',()=>{record.termAt=Date.now();fs.writeFileSync(file,JSON.stringify(record));process.exit(0)});
  setInterval(()=>console.log(JSON.stringify({type:'assistant',message:{content:[{type:'text',text:'heartbeat'}]}})),100);
} else { console.log(JSON.stringify({type:'result',subtype:'success',is_error:false,result:'done'})); }
`, { mode: 0o755 });
  const children = [];
  const cleanup = retainFixture(t, dir);
  t.after(async () => {
    for (const { child, closed } of children) {
      if (child.exitCode === null && child.signalCode === null) child.kill('SIGTERM');
      await closed;
    }
    cleanup();
  });
  const capture = id => JSON.parse(fs.readFileSync(path.join(home, id + '.json'), 'utf8'));
  const launch = (tasks, args = []) => {
    const spec = path.join(dir, `spec-${children.length}.json`);
    fs.writeFileSync(spec, JSON.stringify({ name: 'sf1-fixture', mode: 'fast', tasks }));
    const id = `pipe_sf1_${children.length}`, start = Date.now();
    const child = spawn(process.execPath, [entry, 'run', spec, '--foreground', '--pipeline-id', id, ...args],
      { cwd: repo, env, stdio: ['ignore', 'pipe', 'pipe'] });
    let output = ''; child.stdout.on('data', d => output += d); child.stderr.on('data', d => output += d);
    const closed = new Promise(resolve => child.once('close', code => resolve(code)));
    children.push({ child, closed });
    return { start, id, child, output: () => output, finish: async () => {
      await until(() => child.exitCode !== null || child.signalCode !== null);
      return closed;
    }, state: () => JSON.parse(fs.readFileSync(path.join(home, '.santaclaude/pipelines', id + '.json'), 'utf8')) };
  };
  return { dir, repo, home, env, git, library, launch, capture };
}
const llm = (id, extra = {}) => ({ id, type: 'llm_worker', prompt: 'fixture', model: 'fixture', provider: 'a', ...extra });
const script = (id, command, extra = {}) => ({ id, type: 'script_only', command, ...extra });
function prepWindows(f) {
  const events = fs.readFileSync(path.join(f.dir, 'git-trace.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
  const windows = new Map();
  for (const e of events.filter(e => e.event === 'start')) {
    const args = e.argv, at = Date.parse(e.time);
    if (args.includes('add') && args.includes('--detach')) {
      const id = path.basename(args[args.indexOf('--detach') + 1]).replace(/^task_/, '');
      windows.set(id, { id, start: at });
    }
    if (args.includes('check-ignore') && args.at(-1) === 'Library') {
      const tree = args[args.indexOf('-C') + 1], id = path.basename(tree).replace(/^task_/, '');
      if (windows.has(id)) windows.get(id).end = at;
    }
  }
  return [...windows.values()].filter(w => w.end);
}

test('SF1 T1: heavy real Library preparation does not delay a sibling budget kill', { timeout: 180000 }, async t => {
  const runs = [];
  for (let i = 0; i < 3; i++) for (const heavy of [false, true]) {
    const f = fixture(t, heavy ? 24000 : 0, true);
    const gate = `while test ! -f "$HOME/victim.json"; do sleep 0.02; done; sleep 0.2; ` +
      (heavy ? `mv ${quote(f.library)} ${quote(path.join(f.repo, 'Library'))}` : 'true');
    const r = f.launch([llm('victim', { maxDurationMinutes: 0.025 }), script('gate', gate), llm('heavy', { dependsOn: ['gate'] })]);
    assert.equal(await r.finish(), 0, r.output());
    const victim = f.capture('victim');
    assert.ok(victim.termAt, 'real worker receives SIGTERM');
    const window = prepWindows(f).find(w => w.id === 'heavy');
    runs.push({ heavy, killMs: victim.termAt - victim.at, cloneMs: window && window.end - window.start });
    assert.equal(r.state().tasks[0].status, 'failed');
  }
  console.log('SF1_T1_TIMINGS', JSON.stringify(runs));
  const control = runs.filter(r => !r.heavy).map(r => r.killMs);
  const loaded = runs.filter(r => r.heavy).map(r => r.killMs);
  // Three paired controls absorb startup/watchdog jitter; 700ms is well below the measured serial clone delay.
  assert.ok(Math.max(...loaded) <= Math.max(...control) + 700,
    `heavy kill ${loaded} exceeds control ${control} plus 700ms`);
});

test('SF1 T2: ready task preparation overlaps and is bounded at four', { timeout: 180000 }, async t => {
  const f = fixture(t, 24000);
  const r = f.launch(Array.from({ length: 5 }, (_, i) => llm('fan' + i)), ['--parallel', '8']);
  assert.equal(await r.finish(), 0, r.output());
  const windows = prepWindows(f);
  assert.equal(windows.length, 5, r.output());
  const points = windows.flatMap(w => [[w.start, 1], [w.end, -1]]).sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  let active = 0, peak = 0;
  for (const [, change] of points) { active += change; peak = Math.max(peak, active); }
  console.log('SF1_T2_WINDOWS', JSON.stringify({ windows, peak }));
  assert.ok(peak > 1, 'real git-add → post-clone ignore-check windows must overlap');
  assert.ok(peak <= 4, 'preparation is bounded independently of worker concurrency');
});

test('SF1 shutdown: a preparation child must not outlive its runner', { timeout: 60000 }, async t => {
  const f = fixture(t, 24000), r = f.launch([llm('preparing')]);
  let copyPid;
  await until(() => {
    const rows = spawnSync('ps', ['-axo', 'pid=,ppid=,comm='], { encoding: 'utf8' }).stdout.trim().split('\n');
    const row = rows.map(line => line.trim().split(/\s+/)).find(([pid, parent, command]) => Number(parent) === r.child.pid && path.basename(command) === 'cp');
    copyPid = row && Number(row[0]); return !!copyPid;
  });
  const alive = () => { try { process.kill(copyPid, 0); return true; } catch { return false; } };
  t.after(async () => { if (alive()) process.kill(copyPid, 'SIGKILL'); await until(() => !alive()); });
  r.child.kill('SIGTERM'); await r.finish();
  assert.ok(!alive(), 'owned cache-copy child survives runner shutdown');
});

test('SF1 T3: scripts opt into Library; LLM default and package links stay unchanged', { timeout: 60000 }, async t => {
  const f = fixture(t, 1);
  for (const name of ['node_modules', '.venv']) fs.mkdirSync(path.join(f.repo, name));
  const command = `${quote(process.execPath)} -e ${quote(`const fs=require('fs');fs.writeFileSync(process.env.HOME+'/'+process.env.SANTA_TASK_ID+'.json',JSON.stringify({library:fs.existsSync('Library'),node:fs.lstatSync('node_modules').isSymbolicLink(),venv:fs.lstatSync('.venv').isSymbolicLink()}))`)}`;
  const r = f.launch([script('plain', command), script('unity', command, { needs: ['unity'] }), llm('model')]);
  await r.finish();
  assert.doesNotMatch(r.output(), /invalid needs/);
  assert.equal(r.state().status, 'completed', r.output());
  assert.equal(f.capture('plain').library, false);
  assert.equal(f.capture('unity').library, true);
  assert.equal(f.capture('model').library, true);
  for (const id of ['plain', 'unity']) assert.ok(f.capture(id).node && f.capture(id).venv);
});

test('SF1 T4: no-worktree scripts get private scratch and SANTA_REPO, with safe cleanup', { timeout: 60000 }, async t => {
  const f = fixture(t, 1);
  const command = `${quote(process.execPath)} -e ${quote(`const fs=require('fs');fs.writeFileSync(process.env.HOME+'/'+process.env.SANTA_TASK_ID+'.json',JSON.stringify({cwd:process.cwd(),repo:process.env.SANTA_REPO,mode:fs.statSync('.').mode&511,library:fs.existsSync('Library')}))`)}`;
  const r = f.launch([script('empty', command, { worktree: 'none' }), script('keep', command + '; echo kept > output', { worktree: 'none' })]);
  await r.finish();
  assert.equal(r.state().status, 'completed', r.output());
  for (const id of ['empty', 'keep']) {
    const record = f.capture(id);
    assert.equal(record.cwd, path.join(f.home, '.santaclaude/scratch', r.id, id));
    assert.equal(record.repo, f.repo); assert.equal(record.mode, 0o700); assert.equal(record.library, false);
    assert.ok(!fs.existsSync(path.join(f.repo, '.worktrees', 'task_' + id)));
  }
  assert.ok(!fs.existsSync(f.capture('empty').cwd));
  assert.ok(fs.existsSync(path.join(f.capture('keep').cwd, 'output')));
  assert.ok(r.state().tasks[1].live_log.some(line => line.includes(f.capture('keep').cwd) && /kept/.test(line)));
});

for (const level of ['root', 'pipeline']) {
  test(`SF1 R2: reject symlinked scratch ${level} before spawn`, { timeout: 60000 }, async t => {
    const f = fixture(t), root = path.join(f.home, '.santaclaude/scratch');
    const offending = level === 'root' ? root : path.join(root, 'pipe_sf1_0');
    fs.mkdirSync(path.dirname(offending), { recursive: true });
    fs.symlinkSync(f.repo, offending, 'dir');
    const r = f.launch([script('escape', 'printf spawned > "$HOME/spawned"; printf redirected > relative-output', { worktree: 'none' })]);
    assert.equal(await r.finish(), 0, r.output());
    const state = r.state(), task = state.tasks[0];
    const escaped = path.join(f.repo, ...(level === 'root' ? [r.id] : []), 'escape/relative-output');
    console.log('SF1_R2_SYMLINK', JSON.stringify({ level, status: task.status,
      spawned: fs.existsSync(path.join(f.home, 'spawned')), checkoutWrite: fs.existsSync(escaped), reason: task.live_log }));
    assert.equal(task.status, 'failed', 'symlink must fail the task before spawn');
    assert.equal(state.status, 'failed', 'pipeline must settle');
    assert.ok(task.live_log.some(line => line.includes(offending) && /symlink|real directory/i.test(line)), task.live_log.join('\n'));
    assert.ok(!fs.existsSync(path.join(f.home, 'spawned')));
    assert.ok(!fs.existsSync(escaped));
    assert.ok(!fs.existsSync(path.join(f.repo, '.worktrees')));
    assert.equal(fs.readlinkSync(offending), f.repo, 'never delete or alter the symlink target');
    assert.equal(f.git('status', '--porcelain'), '', 'checkout untouched');
  });
}

test('SF1 R2: HOME through a symlinked parent uses the physical scratch cwd', { timeout: 60000 }, async t => {
  const f = fixture(t), alias = path.join(f.dir, 'alias');
  fs.symlinkSync(f.dir, alias, 'dir');
  f.env.HOME = path.join(alias, 'home');
  const r = f.launch([script('physical', 'pwd > "$HOME/cwd"; printf kept > output', { worktree: 'none' })]);
  assert.equal(await r.finish(), 0, r.output());
  assert.equal(r.state().status, 'completed', r.output());
  const expected = path.join(f.home, '.santaclaude/scratch', r.id, 'physical');
  assert.equal(r.state().tasks[0].worktree, expected);
  assert.equal(fs.readFileSync(path.join(f.home, 'cwd'), 'utf8').trim(), expected);
  for (const dir of [path.dirname(path.dirname(expected)), path.dirname(expected), expected]) {
    assert.ok(fs.lstatSync(dir).isDirectory());
    assert.equal(fs.statSync(dir).mode & 0o777, 0o700);
    assert.equal(fs.statSync(dir).uid, process.getuid());
  }
  assert.ok(!fs.existsSync(path.join(f.repo, '.worktrees')));
});

test('SF1 R2: a symlinked task directory fails only that task, without touching its sibling', { timeout: 60000 }, async t => {
  const f = fixture(t), parent = path.join(f.home, '.santaclaude/scratch/pipe_sf1_0');
  fs.mkdirSync(parent, { recursive: true, mode: 0o700 });
  const offending = path.join(parent, 'bad');
  fs.symlinkSync(f.repo, offending, 'dir');
  const r = f.launch([script('bad', 'printf bad > relative-output', { worktree: 'none' }),
    script('good', 'printf good > "$HOME/good"', { worktree: 'none' })]);
  assert.equal(await r.finish(), 0, r.output());
  assert.equal(r.state().status, 'failed');
  assert.equal(r.state().tasks[0].status, 'failed');
  assert.ok(r.state().tasks[0].live_log.some(line => line.includes(offending) && /symlink/.test(line)));
  assert.equal(r.state().tasks[1].status, 'completed');
  assert.equal(fs.readFileSync(path.join(f.home, 'good'), 'utf8'), 'good');
  assert.equal(fs.readlinkSync(offending), f.repo);
  assert.equal(f.git('status', '--porcelain'), '');
  assert.ok(!fs.existsSync(path.join(f.repo, '.worktrees')));
});

for (const target of ['main', 'linked']) {
  test(`SF1 R2: real scratch directories inside the ${target} checkout are refused`, { timeout: 60000 }, async t => {
    const f = fixture(t);
    const checkout = target === 'main' ? f.repo : path.join(f.dir, 'external-worktree');
    if (target === 'linked') f.git('worktree', 'add', '--detach', checkout, 'HEAD');
    const storage = path.join(checkout, 'storage');
    fs.mkdirSync(storage);
    fs.symlinkSync(storage, path.join(f.home, '.santaclaude'), 'dir');
    const r = f.launch([script('escape', 'printf spawned > "$HOME/spawned"', { worktree: 'none' })]);
    assert.equal(await r.finish(), 0, r.output());
    assert.equal(r.state().tasks[0].status, 'failed');
    assert.ok(r.state().tasks[0].live_log.some(line => line.includes(path.join(storage, 'scratch')) && /inside repository\/worktree/.test(line)));
    assert.ok(!fs.existsSync(path.join(f.home, 'spawned')));
    assert.ok(!fs.existsSync(path.join(storage, 'scratch')), 'reject before creating any scratch in a checkout');
  });
}

test('SF1 R2: a symlinked Santa storage ancestor outside checkouts remains supported', { timeout: 60000 }, async t => {
  const f = fixture(t), storage = path.join(f.dir, 'storage');
  fs.mkdirSync(storage);
  fs.symlinkSync(storage, path.join(f.home, '.santaclaude'), 'dir');
  const r = f.launch([script('normal', 'pwd > "$HOME/cwd"', { worktree: 'none' })]);
  assert.equal(await r.finish(), 0, r.output());
  assert.equal(r.state().status, 'completed', r.output());
  assert.equal(fs.readFileSync(path.join(f.home, 'cwd'), 'utf8').trim(), path.join(storage, 'scratch', r.id, 'normal'));
});

function scratchWaitingForSlot(r, dir, kind) {
  const target = r.state().tasks.find(task => task.id === 'target');
  // Scratch worktreeDir is assigned after preparation's final verification; a
  // script then reaches running.acquire without another await. For this Claude
  // fixture (no run token), the last pre-slot update is the memory-recall line,
  // likewise with no further await before running.acquire. Neither means mkdir.
  return target.status === 'queued' && target.worktree === dir && (kind === 'script'
    || target.live_log.some(line => line === '⚠️ memory recall: no worker run token'));
}

for (const kind of ['script', 'llm']) {
  test(`SF1 R2: reverify ${kind} scratch after a running-slot wait`, { timeout: 60000 }, async t => {
    const f = fixture(t);
    // Pause after the real mkdir, before the real preparation lstat. Existence alone
    // used to let this test replace scratch while preparation was still inspecting it.
    const held = path.join(f.home, 'prep-held'), resume = path.join(f.home, 'prep-resume');
    const observer = path.join(f.dir, 'hold-mkdir.cjs');
    fs.writeFileSync(observer, `const fs=require('node:fs'),cp=require('node:child_process'),mkdir=fs.mkdirSync;
fs.mkdirSync=function(dir,...args){
  const result=mkdir.call(this,dir,...args);
  if(String(dir).endsWith('/scratch/pipe_sf1_0/target')) {
    fs.writeFileSync(${JSON.stringify(held)},'held');
    const gate=cp.spawnSync(process.execPath,['-e',
      "const fs=require('node:fs');const timer=setInterval(()=>{if(fs.existsSync(process.argv[1]))clearInterval(timer)},10);setTimeout(()=>process.exit(2),15000).unref();",
      ${JSON.stringify(resume)}],{env:{...process.env,NODE_OPTIONS:''},timeout:20000});
    if(gate.status!==0)throw new Error('preparation gate was not released');
  }
  return result;
};`);
    f.env.NODE_OPTIONS = `--require=${observer}`;
    const target = kind === 'script' ? script('target', 'printf spawned > "$HOME/target.json"; printf bad > relative-output', { worktree: 'none' })
      : llm('target', { worktree: 'none' });
    const r = f.launch([
      // Output drives the existing state persister while the blocker holds the
      // slot: a quiet script waiter does not itself emit an onUpdate notification.
      script('blocker', 'printf ready > "$HOME/ready"; while test ! -f "$HOME/release"; do printf "holding slot\\n"; sleep 0.02; done', { worktree: 'none' }),
      target,
    ], ['--parallel', '1']);
    const dir = path.join(f.home, '.santaclaude/scratch', r.id, 'target');
    try {
      await until(() => fs.existsSync(held));
      assert.ok(fs.existsSync(dir), 'real mkdir has finished');
      assert.ok(!scratchWaitingForSlot(r, dir, kind), 'directory existence is not slot-wait readiness');
    } finally { fs.writeFileSync(resume, 'release'); }
    await until(() => fs.existsSync(path.join(f.home, 'ready')) && scratchWaitingForSlot(r, dir, kind));
    assert.ok(!fs.existsSync(path.join(f.home, 'target.json')), 'target waits for blocker');
    fs.renameSync(dir, path.join(f.dir, 'original-target'));
    fs.symlinkSync(f.repo, dir, 'dir');
    fs.writeFileSync(path.join(f.home, 'release'), 'release');
    assert.equal(await r.finish(), 0, r.output());
    assert.equal(r.state().tasks[0].status, 'completed');
    assert.equal(r.state().tasks[1].status, 'failed');
    assert.ok(r.state().tasks[1].live_log.some(line => line.includes(dir) && /symlink/.test(line)));
    assert.ok(!fs.existsSync(path.join(f.home, 'target.json')), 'no worker spawned after replacement');
    assert.ok(!fs.existsSync(path.join(f.repo, 'relative-output')));
    assert.equal(fs.readlinkSync(dir), f.repo, 'cleanup must not follow the replaced directory');
  });
}

// Gate the real pre-spawn Git query, not validation or runner cancellation logic.
for (const kind of ['script', 'llm']) for (const stop of ['cancel', 'shutdown']) {
  test(`SF1 R3: ${stop} during ${kind} scratch verification never spawns`, { timeout: 30000 }, async t => {
    const f = fixture(t), realGit = spawnSync('which', ['git'], { encoding: 'utf8' }).stdout.trim();
    const waiting = path.join(f.home, 'verify-waiting'), release = path.join(f.home, 'verify-release');
    fs.writeFileSync(path.join(f.dir, 'bin/git'), `#!${process.execPath}
const fs=require('fs'),path=require('path'),{spawn}=require('child_process');
const args=process.argv.slice(2),h=process.env.HOME;
const go=()=>{const c=spawn(${JSON.stringify(realGit)},args,{stdio:'inherit'});c.on('close',code=>process.exit(code??1));};
if(args.join(' ')==='worktree list --porcelain -z') {
  const file=path.join(h,'list-count');let n=fs.existsSync(file)?Number(fs.readFileSync(file,'utf8')):0;
  fs.writeFileSync(file,String(++n));
  if(n===2){
    // Keep the owned verification child alive until release even during the shutdown sweep.
    process.on('SIGTERM',()=>{});
    fs.writeFileSync(path.join(h,'verify-waiting'),'1');
    const timer=setInterval(()=>{if(fs.existsSync(path.join(h,'verify-release'))){clearInterval(timer);go();}},10);
  } else go();
} else go();
`, { mode: 0o755 });
    // Observe actual spawn calls as well as worker side effects: shutdown can kill a wrongly
    // spawned process before its marker runs. Forward every call unchanged to Node's real spawn.
    const observer = path.join(f.dir, 'observe-spawn.cjs'), spawnRecord = path.join(f.home, 'worker-spawn');
    fs.writeFileSync(observer, `const cp=require('node:child_process'),fs=require('node:fs'),original=cp.spawn;
cp.spawn=function(command,args,opts){
  if(command==='claude'||(opts?.shell&&String(command).includes('target.json')))
    fs.appendFileSync(${JSON.stringify(spawnRecord)},JSON.stringify({command,args})+'\\n');
  return original.apply(this,arguments);
};`);
    f.env.NODE_OPTIONS = `--require=${observer}`;
    const task = kind === 'script' ? script('target', 'printf spawned > "$HOME/target.json"', { worktree: 'none' })
      : llm('target', { worktree: 'none' });
    const r = f.launch([task]), marker = path.join(f.home, 'target.json');
    try {
      await until(() => fs.existsSync(waiting));
      assert.ok(!fs.existsSync(marker), 'worker must still be waiting for verification');
      if (stop === 'cancel') {
        const cancel = spawnSync(process.execPath, [entry, 'cancel', r.id, '--task', 'target', '--reason', 'operator stopped pending verification'],
          { cwd: f.repo, env: f.env, encoding: 'utf8', timeout: 5000 });
        assert.equal(cancel.status, 0, cancel.stdout + cancel.stderr);
        await until(() => r.state().tasks[0].cancellation?.reason === 'operator stopped pending verification');
      } else {
        r.child.kill('SIGTERM');
        await until(() => /runner: received SIGTERM/.test(r.output()));
      }
      fs.writeFileSync(release, 'release');
      const exit = await r.finish(), state = r.state(), result = state.tasks[0];
      console.log('SF1_R3_STOP_VERIFY', JSON.stringify({ kind, stop, exit, status: result.status,
        cancellation: result.cancellation, spawned: fs.existsSync(marker), spawnCalled: fs.existsSync(spawnRecord), liveLog: result.live_log }));
      assert.ok(!fs.existsSync(spawnRecord), 'MF5: stopped task must never call spawn after pending verification');
      assert.ok(!fs.existsSync(marker), 'MF5: stopped task must never spawn after pending verification');
      assert.equal(state.status, 'failed');
      assert.equal(result.status, 'failed'); // MF5 terminal cancellation uses failed + attribution, not a new enum.
      if (stop === 'cancel') {
        assert.equal(result.cancellation.by, 'cli');
        assert.equal(result.cancellation.reason, 'operator stopped pending verification');
        assert.match(result.live_log.join('\n'), /Cancelled by cli: operator stopped pending verification/);
      } else assert.match(r.output(), /runner: received SIGTERM/);
    } finally { fs.writeFileSync(release, 'release'); }
  });
}

test('SF1 T4 validation: reject invalid worktree and continueWorktree combinations before launch', { timeout: 60000 }, async t => {
  for (const fields of [{ worktree: 'shared' }, { worktree: false }, { worktree: null }, { worktree: 'none', continueWorktree: true }]) {
    const f = fixture(t), r = f.launch([script('invalid', 'echo launched > "$HOME/launched"', fields)]);
    await r.finish();
    assert.match(r.output(), /invalid worktree|worktree.*none.*continueWorktree/);
    assert.ok(!fs.existsSync(path.join(f.home, 'launched')));
  }
});

test('SF1 T4 resume: cannot switch a prior worktree task to scratch', { timeout: 60000 }, async t => {
  const f = fixture(t);
  const old = f.launch([script('prior', 'echo kept > output; exit 1')]); await old.finish();
  const r = f.launch([script('prior', 'true', { worktree: 'none' })], ['--resume', old.id]); await r.finish();
  assert.match(r.output(), /worktree.*none.*resume/);
});

test('SF1 T5 blocked worktree parent: scratch sibling still completes', { timeout: 60000 }, async t => {
  const f = fixture(t);
  fs.writeFileSync(path.join(f.repo, '.worktrees'), 'not a directory');
  const r = f.launch([script('bad', 'echo WRONG'), script('good', 'echo good > "$HOME/good"', { worktree: 'none' })]);
  await r.finish();
  const state = r.state();
  assert.equal(state.status, 'failed');
  assert.equal(state.tasks[0].status, 'failed');
  assert.match(state.tasks[0].live_log.join('\n'), /EEXIST|ENOTDIR|not a directory/);
  assert.equal(state.tasks[1].status, 'completed');
  assert.ok(fs.existsSync(path.join(f.home, 'good')));
});

test('SF1 T5 foreign-dir: a real preparation failure fails only its task and settles the pipeline', { timeout: 60000 }, async t => {
  const f = fixture(t);
  fs.mkdirSync(path.join(f.repo, '.worktrees/task_bad'), { recursive: true });
  fs.writeFileSync(path.join(f.repo, '.worktrees/task_bad/foreign'), 'must not remove');
  const r = f.launch([script('bad', 'echo WRONG'), script('good', 'echo good > "$HOME/good"')]);
  await r.finish();
  const state = r.state();
  assert.equal(state.status, 'failed');
  assert.equal(state.tasks[0].status, 'failed');
  assert.match(state.tasks[0].live_log.join('\n'), /exists and is not a git worktree/);
  assert.equal(state.tasks[1].status, 'completed');
  assert.equal(fs.readFileSync(path.join(f.repo, '.worktrees/task_bad/foreign'), 'utf8'), 'must not remove');
});
