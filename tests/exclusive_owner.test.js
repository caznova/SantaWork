// Real CLI, process table, signals and lifecycle: short-lived holders never reach the 2s sampler.
const test = require('node:test'), assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { spawn, spawnSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const entry = path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const alive = pid => { try { process.kill(pid, 0); return true; } catch (e) { if (e.code === 'ESRCH') return false; throw e; } };
async function until(check) {
  const end = Date.now() + 20000;
  while (Date.now() < end) { if (check()) return; await delay(25); }
  assert.ok(check(), 'ownership condition not reached');
}
function fixture(t, type, blocked = false, monitor = false) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'exclusive-owner-')));
  const home = path.join(dir, 'home'), repo = path.join(dir, 'repo'), bin = path.join(dir, 'bin');
  for (const p of [home, repo, bin, path.join(dir, 'config')]) fs.mkdirSync(p);
  const file = name => path.join(home, name), has = name => fs.existsSync(file(name));
  const read = name => JSON.parse(fs.readFileSync(file(name), 'utf8'));
  const rotation = [{ provider: 'a', model: 'stub', weight: 1 }];
  fs.writeFileSync(path.join(dir, 'config/santaclaude.json'), JSON.stringify({ mode_routes: { fast: { rotation } }, shared_pool: { rotation } }));
  const reader = path.join(dir, 'initially-missing-reader');
  if (blocked === 'malformed') fs.symlinkSync('/usr/bin/true', reader);
  function restoreScanner() {
    if (fs.existsSync(reader)) fs.unlinkSync(reader);
    fs.symlinkSync(path.join(path.dirname(entry), 'supervisor/process-owner'), reader);
  }
  const env = cleanEnv({ HOME: home, CLAUDE_CONFIG_DIR: home, XDG_DATA_HOME: home, SANTACLAUDE_ROOT: dir,
    PATH: bin + ':' + process.env.PATH, SANTA_NO_DELEGATE: '1', SANTA_STUDIO_HOST: '127.0.0.1',
    SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1', ...(blocked ? { SANTA_OWNER_READER: reader } : {}) });
  for (const args of [['init', '-q'], ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'initial', '--allow-empty']]) {
    const r = spawnSync('git', args, { cwd: repo, env, encoding: 'utf8' }); assert.equal(r.status, 0, r.stderr);
  }
  const leaf = path.join(dir, 'leaf.cjs'), worker = path.join(bin, 'claude'), observe = path.join(dir, 'observe.cjs');
  fs.writeFileSync(leaf, `const fs=require('fs'),p=process.env.HOME+'/';
fs.writeFileSync(p+'leaf.pid',String(process.pid));fs.writeFileSync(p+'owner',JSON.stringify(process.env.SANTA_TASK_OWNER||null));
process.on('SIGTERM',()=>fs.writeFileSync(p+'term',String(Date.now())));
setInterval(()=>fs.writeFileSync(p+'heartbeat',String(Date.now())),25);`);
  fs.writeFileSync(worker, `#!${process.execPath}
const fs=require('fs'),p=process.env.HOME+'/';process.stdin.resume();
fs.writeFileSync(p+'root.pid',String(process.pid));
setTimeout(()=>{require('child_process').spawn(process.execPath,[${JSON.stringify(leaf)}],{detached:true,stdio:'ignore'}).unref();
const timer=setInterval(()=>{if(fs.existsSync(p+'heartbeat')){clearInterval(timer);setTimeout(()=>{
${type === 'llm_worker' ? "console.log(JSON.stringify({type:'result',subtype:'success',is_error:false,result:'done'}));" : ''}
${monitor ? "const finish=setInterval(()=>{if(fs.existsSync(p+'finish')){clearInterval(finish);process.exit(0)}},10);" : 'process.exit(0);'}},400);}},10);},200);
`, { mode: 0o755 });
  fs.writeFileSync(observe, `const fs=require('fs'),p=process.env.HOME+'/',pid=Number(fs.readFileSync(p+'leaf.pid'));let alive=false;
try{process.kill(pid,0);alive=true;}catch(e){if(e.code!=='ESRCH')throw e;}
fs.writeFileSync(p+'observed',JSON.stringify({at:Date.now(),pid,alive,heartbeat:Number(fs.readFileSync(p+'heartbeat')),owner:process.env.SANTA_TASK_OWNER}));`);
  const command = script => `exec ${JSON.stringify(process.execPath)} ${JSON.stringify(script)}`;
  const holder = { id: 'holder', type, worktree: 'none', exclusive: 'deploy',
    ...(type === 'script_only' ? { command: command(worker) } : { prompt: 'fixture', model: 'stub', provider: 'a' }) };
  const next = { id: 'next', type: 'script_only', worktree: 'none', exclusive: 'deploy', command: command(observe) };
  const children = [];
  function run(id, tasks) {
    const spec = path.join(dir, id + '.json'); fs.writeFileSync(spec, JSON.stringify({ mode: 'fast', tasks }));
    const child = spawn(process.execPath, [entry, 'run', spec, '--foreground', '--pipeline-id', id], { cwd: repo, env, stdio: ['ignore', 'pipe', 'pipe'] });
    let text = ''; child.stdout.on('data', d => text += d); child.stderr.on('data', d => text += d);
    const closed = new Promise(resolve => child.once('close', (code, signal) => resolve({ code, signal })));
    const r = { child, closed, text: () => text }; children.push(r); return r;
  }
  t.after(async () => {
    // Restore the real scanner so a deliberately fail-closed runner can finish normal shutdown.
    if (blocked) restoreScanner();
    for (const r of children) if (r.child.exitCode === null && r.child.signalCode === null) r.child.kill('SIGTERM');
    let forced = false;
    const fallback = setTimeout(() => {
      forced = true;
      for (const r of children) if (r.child.exitCode === null && r.child.signalCode === null) r.child.kill('SIGKILL');
    }, 8000);
    await Promise.all(children.map(r => r.closed)); clearTimeout(fallback);
    const pids = ['root.pid', 'leaf.pid'].filter(has).map(read);
    for (const pid of pids) if (alive(pid)) process.kill(pid, 'SIGKILL');
    await until(() => pids.every(pid => !alive(pid)));
    if (!forced) fs.rmSync(dir, { recursive: true, force: true });
    assert.equal(forced, false, `runner failed to drain; diagnostics retained at ${dir}`);
  });
  function startMonitor(label) {
    const script = path.join(dir, 'monitor.cjs');
    fs.writeFileSync(script, `const fs=require('fs'),p=process.env.HOME+'/';
fs.writeFileSync(p+'monitor.ready',JSON.stringify({pid:process.pid,ppid:process.ppid,ownerAbsent:process.env.SANTA_TASK_OWNER===undefined}));
process.on('SIGTERM',()=>{fs.writeFileSync(p+'monitor.term','true');process.exit(0)});setInterval(()=>{},1000);`);
    const token = read('owner');
    const child = spawn(process.execPath, [script, ...(label === 'argv' ? ['SANTA_TASK_OWNER=' + token] : [])],
      { cwd: repo, env: { ...env, ...(label === 'env-value' ? { FOO: 'x SANTA_TASK_OWNER=' + token } : {}) }, stdio: 'ignore' });
    const closed = new Promise(resolve => child.once('close', (code, signal) => resolve({ code, signal })));
    children.push({ child, closed }); return child;
  }
  return { file, has, read, run, holder, next, restoreScanner, startMonitor, lock: file('.santaclaude/locks/exclusive-deploy') };
}
for (const type of ['script_only', 'llm_worker']) test(`${type}: short holder's unsampled detached tool dies before same-key successor`, { timeout: 35000 }, async t => {
  const f = fixture(t, type), r = f.run('fasttool', [f.holder, f.next]);
  await until(() => f.has('observed')); assert.equal((await r.closed).code, 0, r.text());
  const observed = f.read('observed');
  assert.equal(observed.alive, false, 'same-key successor observed a live detached tool (no sampler wait)');
  assert.ok(f.has('term'), 'ownership cleanup gives the tool TERM before escalating');
  assert.ok(observed.at - f.read('term') >= 1500, 'TERM-trapping tool must receive its grace period');
  assert.match(f.read('owner'), /^[0-9a-f-]{36}$/);
  assert.notEqual(observed.owner, f.read('owner'), 'each attempt has a distinct non-secret ownership token');
  assert.equal(fs.existsSync(f.lock), false);
});
for (const label of ['argv', 'env-value']) test(`${label}: independent monitor survives while an owned detached tool is signalled`, { timeout: 35000 }, async t => {
  const f = fixture(t, 'script_only', false, true), r = f.run('monitor', [f.holder, f.next]);
  await until(() => f.has('heartbeat'));
  const monitor = f.startMonitor(label); await until(() => f.has('monitor.ready'));
  assert.equal(f.read('monitor.ready').ownerAbsent, true);
  assert.equal(f.read('monitor.ready').ppid, process.pid);
  fs.writeFileSync(f.file('finish'), '');
  await until(() => f.has('observed')); assert.equal((await r.closed).code, 0, r.text());
  assert.equal(f.read('observed').alive, false, 'real owned detached descendant must be gone');
  assert.ok(f.has('term'), 'real owned descendant must receive TERM');
  assert.equal(f.has('monitor.term'), false, 'text outside an exact owner environment entry is not ownership');
  assert.equal(alive(monitor.pid), true, 'independent monitor must survive');
  assert.equal(r.text().includes(f.read('owner')), false, 'runner must not emit the identifier itself');
});
for (const fault of ['unavailable', 'malformed']) test(`${fault} ownership sweep fails closed through runner shutdown, then recovers`, { timeout: 35000 }, async t => {
  const f = fixture(t, 'script_only', fault), a = f.run('holderpipe', [f.holder]);
  await until(() => f.has('heartbeat') && !alive(f.read('root.pid')));
  const b = f.run('nextpipe', [f.next]);
  await delay(1200);
  assert.equal(f.has('observed'), false, 'unavailable sweep must not release ownership');
  assert.equal(fs.existsSync(f.lock), true);
  assert.match(a.text(), fault === 'unavailable' ? /ownership sweep blocked.*ENOENT.*retaining exclusive lock/
    : /ownership sweep blocked.*environments unavailable or truncated.*retaining exclusive lock/);
  a.child.kill('SIGTERM'); await delay(1800);
  assert.equal(alive(a.child.pid), true, 'shutdown must retain the live lock owner until sweeping succeeds');
  assert.equal(f.has('observed'), false);
  f.restoreScanner();
  await until(() => f.has('observed')); await a.closed; await b.closed;
  assert.equal(f.read('observed').alive, false);
  assert.equal(fs.existsSync(f.lock), false);
});
