// Real CLI/watchdogs/locks and OS processes. Only the model executable and delayed signal delivery are fixtures.
const test = require('node:test'), assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { spawn, spawnSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const entry = path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const alive = pid => { try { process.kill(pid, 0); return true; } catch { return false; } };
async function until(check) {
  const end = Date.now() + 20000;
  while (Date.now() < end) { if (check()) return; await delay(25); }
  assert.ok(check(), 'process-tree condition not reached');
}
function fixture(t, type, end, descendant) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'exclusive-tree-')));
  const home = path.join(dir, 'home'), repo = path.join(dir, 'repo'), bin = path.join(dir, 'bin');
  for (const p of [home, repo, bin, path.join(dir, 'config')]) fs.mkdirSync(p);
  const file = name => path.join(home, name), has = name => fs.existsSync(file(name));
  const read = name => JSON.parse(fs.readFileSync(file(name), 'utf8'));
  const rotation = [{ provider: 'a', model: 'stub', weight: 1 }];
  fs.writeFileSync(path.join(dir, 'config/santaclaude.json'), JSON.stringify({ mode_routes: { fast: { rotation } },
    shared_pool: { rotation }, engine_policy: { step_timeout_seconds: end === 'idle' && !descendant ? 1 : 60 } }));
  const env = cleanEnv({ HOME: home, CLAUDE_CONFIG_DIR: home, XDG_DATA_HOME: home, SANTACLAUDE_ROOT: dir,
    PATH: bin + ':' + process.env.PATH, SANTA_NO_DELEGATE: '1', SANTA_STUDIO_HOST: '127.0.0.1',
    SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1' });
  for (const args of [['init', '-q'], ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'initial', '--allow-empty']]) {
    const r = spawnSync('git', args, { cwd: repo, env, encoding: 'utf8' }); assert.equal(r.status, 0, r.stderr);
  }
  const worker = path.join(bin, 'claude'), leaf = path.join(dir, 'leaf.cjs');
  fs.writeFileSync(leaf, `const fs=require('fs'),p=process.env.HOME+'/';process.on('SIGTERM',()=>{});
fs.writeFileSync(p+'leaf.pid',String(process.pid));setInterval(()=>fs.writeFileSync(p+'heartbeat',String(Date.now())),25);`);
  fs.writeFileSync(worker, `#!${process.execPath}
const fs=require('fs'),p=process.env.HOME+'/';
process.stdin.resume();process.on('SIGTERM',()=>{fs.writeFileSync(p+'term',String(Date.now()));${descendant ? 'setTimeout(()=>process.exit(0),100);' : ''}});
fs.writeFileSync(p+'root.pid',String(process.pid));
${descendant ? `require('child_process').spawn(process.execPath,[${JSON.stringify(leaf)}],{detached:true,stdio:'ignore'}).unref();` : ''}
setInterval(()=>{${descendant ? '' : "fs.writeFileSync(p+'heartbeat',String(Date.now()));"}
if(fs.existsSync(p+'finish')) { ${type === 'llm_worker' ? "console.log(JSON.stringify({type:'result',subtype:'success',is_error:false,result:'done'}));" : ''} process.exit(${end === 'failure' ? 7 : 0}); }
},25);
`, { mode: 0o755 });
  // Delay actual SIGKILL delivery to the separately tracked tool group. This deterministic
  // OS-boundary interleaving exposes "sent kill" vs "confirmed gone" without replacing runner logic.
  const hook = path.join(dir, 'delivery.cjs');
  fs.writeFileSync(hook, `const fs=require('fs'),kill=process.kill.bind(process);process.kill=(pid,sig)=>{
const f=process.env.HOME+'/leaf.pid';if(sig==='SIGKILL'&&fs.existsSync(f)&&Math.abs(pid)===Number(fs.readFileSync(f))){
setTimeout(()=>{try{kill(pid,sig);}catch{}},600);return true;}return kill(pid,sig);};`);
  const observe = path.join(dir, 'observe.cjs');
  fs.writeFileSync(observe, `const fs=require('fs'),p=process.env.HOME+'/',ids=['root.pid','leaf.pid'].filter(n=>fs.existsSync(p+n)).map(n=>Number(fs.readFileSync(p+n)));
fs.writeFileSync(p+'observed',JSON.stringify({at:Date.now(),alive:ids.filter(pid=>{try{process.kill(pid,0);return true;}catch{return false;}}),heartbeat:Number(fs.readFileSync(p+'heartbeat'))}));`);
  const command = script => `exec ${JSON.stringify(process.execPath)} ${JSON.stringify(script)}`;
  const holder = { id: 'holder', type, worktree: 'none', exclusive: 'deploy',
    ...(type === 'script_only' ? { command: command(worker) } : { prompt: 'fixture', model: 'stub', provider: 'a',
      ...(end === 'idle' ? { idleTimeoutMinutes: descendant ? 0.07 : 0.015 } : {}),
      ...(end === 'budget' ? { maxDurationMinutes: 0.07 } : {}) }) };
  const next = { id: 'next', type: 'script_only', worktree: 'none', exclusive: 'deploy', command: command(observe) };
  const children = [];
  function run(id, tasks) {
    const spec = path.join(dir, id + '.json'); fs.writeFileSync(spec, JSON.stringify({ mode: 'fast', tasks }));
    const child = spawn(process.execPath, [entry, 'run', spec, '--foreground', '--pipeline-id', id], {
      cwd: repo, env: { ...env, ...(descendant ? { NODE_OPTIONS: '--require=' + hook } : {}) }, stdio: ['ignore', 'pipe', 'pipe'] });
    let text = ''; child.stdout.on('data', d => text += d); child.stderr.on('data', d => text += d);
    const closed = new Promise(resolve => child.once('close', (code, signal) => resolve({ code, signal })));
    const r = { child, closed, text: () => text }; children.push(r); return r;
  }
  t.after(async () => {
    for (const r of children) if (r.child.exitCode === null && r.child.signalCode === null) r.child.kill('SIGTERM');
    await Promise.all(children.map(r => r.closed));
    const pids = ['root.pid', 'leaf.pid'].filter(has).map(read);
    for (const pid of pids) if (alive(pid)) process.kill(pid, 'SIGKILL');
    await until(() => pids.every(pid => !alive(pid))); fs.rmSync(dir, { recursive: true, force: true });
  });
  return { file, has, read, run, holder, next, env, repo, lock: file('.santaclaude/locks/exclusive-deploy') };
}

for (const type of ['script_only', 'llm_worker']) test(`${type}: TERM-trapping watchdog holder cannot overlap successor (review probe)`, { timeout: 35000 }, async t => {
  const f = fixture(t, type, 'idle', type === 'llm_worker');
  const r = f.run('probe', [f.holder, f.next]);
  await until(() => f.has('observed')); await r.closed;
  assert.ok(f.has('term'), r.text());
  assert.deepEqual(f.read('observed').alive, [], 'same-key successor started while predecessor tree remained alive');
  assert.equal(fs.existsSync(f.lock), false);
});

for (const type of ['script_only', 'llm_worker']) for (const end of ['success', 'failure', 'cancel', 'shutdown', ...(type === 'llm_worker' ? ['budget'] : [])]) {
  test(`${type}: ${end} waits for descendants before exclusive release`, { timeout: 35000 }, async t => {
    const f = fixture(t, type, end, true), a = f.run('holderpipe', [f.holder]);
    await until(() => f.has('leaf.pid') && f.has('heartbeat'));
    const b = f.run('nextpipe', [f.next]);
    await delay(2400); // Let the production process-tree sampler discover the detached tool.
    assert.equal(f.has('observed'), false);
    if (end === 'cancel') {
      const r = spawnSync(process.execPath, [entry, 'cancel', 'holderpipe', '--reason', 'tree test'], { cwd: f.repo, env: f.env, encoding: 'utf8' });
      assert.equal(r.status, 0, r.stderr);
    } else if (end === 'shutdown') a.child.kill('SIGTERM');
    else if (end !== 'budget') fs.writeFileSync(f.file('finish'), '');
    await until(() => f.has('observed')); await a.closed; await b.closed;
    assert.deepEqual(f.read('observed').alive, [], 'release/reclaim must wait for the whole predecessor tree');
    assert.equal(fs.existsSync(f.lock), false);
  });
}
