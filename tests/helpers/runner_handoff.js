// CLI-boundary fixtures only: never replace runner implementation or signal unrelated PIDs.
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { cleanEnv } = require('./env');
const entry = path.resolve(__dirname, '../../mods/claude-mod/dist/index.js');
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const alive = pid => {
  try { process.kill(pid, 0); return true; }
  catch (e) { if (e.code === 'ESRCH') return false; throw e; }
};
async function until(predicate, message) {
  for (let i = 0; i < 600; i++) { if (predicate()) return; await delay(25); }
  assert.fail(message);
}
function fixture(action = '', blockMs = 0) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'runner-handoff-'));
  const home = path.join(dir, 'home'), root = path.join(dir, 'root'), bin = path.join(dir, 'bin');
  for (const p of [home, path.join(root, 'config'), bin]) fs.mkdirSync(p, { recursive: true });
  const rotation = [{ provider: 'a', model: 'stub', weight: 1 }];
  fs.writeFileSync(path.join(root, 'config/santaclaude.json'), JSON.stringify({
    mode_routes: { fast: { rotation } }, shared_pool: { rotation }, engine_policy: { step_timeout_seconds: 60 },
  }));
  const ready = path.join(dir, 'ready'), worker = path.join(dir, 'worker'), exit = path.join(dir, 'exit');
  fs.writeFileSync(path.join(bin, 'claude'), `#!${process.execPath}\nrequire('fs').writeFileSync(${JSON.stringify(worker)}, String(process.pid)); require('fs').readFileSync(0); console.log(JSON.stringify({type:'result',subtype:'success',is_error:false,result:'PONG'}));\n`, { mode: 0o755 });
  const preload = path.join(dir, 'preload.cjs');
  fs.writeFileSync(preload, `
if (process.argv.includes('--runner-input')) {
  const fs = require('node:fs');
  fs.writeFileSync(${JSON.stringify(ready)}, JSON.stringify({pid: process.pid, input: process.argv[process.argv.indexOf('--runner-input') + 1]}));
  process.on('exit', code => fs.writeFileSync(${JSON.stringify(exit)}, String(code)));
  if (${JSON.stringify(action)} === 'term') process.kill(process.pid, 'SIGTERM');
  if (${blockMs}) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ${blockMs});
}
`);
  const env = cleanEnv({ HOME: home, XDG_DATA_HOME: home, CLAUDE_CONFIG_DIR: home,
    SANTACLAUDE_ROOT: root, PATH: `${bin}:${process.env.PATH}`, SANTA_NO_DELEGATE: '1',
    SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1',
    NODE_OPTIONS: `--require=${preload}`, SANTA_RUNNER_HANDOFF_TIMEOUT_MS: '1500',
    CLAUDE_SESSION_ID: '', SANTA_PARENT_SESSION: '' });
  const inputDir = path.join(home, '.santaclaude/runner-inputs');
  const files = () => fs.existsSync(inputDir) ? fs.readdirSync(inputDir) : [];
  const states = () => fs.readdirSync(path.join(home, '.santaclaude/pipelines')).filter(n => n.endsWith('.json'))
    .map(n => JSON.parse(fs.readFileSync(path.join(home, '.santaclaude/pipelines', n))));
  return { dir, home, env, ready, worker, exit, inputDir, files, states };
}
function launch(f, args = ['--task', 'Private handoff fixture', '--mode', 'fast']) {
  const child = spawn(process.execPath, [entry, 'run', ...args], { cwd: f.dir, env: f.env, stdio: ['ignore', 'pipe', 'pipe'] });
  let output = '';
  child.stdout.on('data', d => { output += d; }); child.stderr.on('data', d => { output += d; });
  const closed = new Promise(resolve => child.once('close', (code, signal) => resolve({ code, signal, output })));
  return { child, closed };
}
async function cleanup(f, launcher) {
  if (launcher && launcher.child.exitCode === null && launcher.child.signalCode === null) launcher.child.kill('SIGKILL');
  const result = launcher ? await launcher.closed : null;
  const pid = fs.existsSync(f.ready) ? JSON.parse(fs.readFileSync(f.ready)).pid
    : Number(result?.output.match(/Runner:\s+pid (\d+)/)?.[1]);
  // Let the owned runner settle normally (including timeout/missing-input handling) before removing fixtures.
  if (pid) await until(() => !alive(pid), 'owned runner did not exit');
  fs.rmSync(f.dir, { recursive: true, force: true });
}
module.exports = { fixture, launch, cleanup, until, alive, entry };
