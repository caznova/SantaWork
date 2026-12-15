// Real bridge entry point shared by the one-process and two-process regression.
const fs = require('node:fs');
const path = require('node:path');
const { SupervisorBridge } = require('../../mods/claude-mod/dist/supervisor/supervisorBridge');
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
async function until(file) {
  const deadline = Date.now() + 15000;
  while (!fs.existsSync(file)) {
    if (Date.now() > deadline) throw new Error(`Timed out waiting for ${file}`);
    await delay(10);
  }
}
async function cycles(repo, role, n) {
  const bridge = new SupervisorBridge(), failures = [];
  for (let i = 0; i < n; i++) {
    try {
      if (role === 'remove') {
        const dir = await bridge.createInstantWorktree(`remove_${i}`, repo);
        if (!await bridge.releaseWorktree(dir, repo)) throw new Error('release returned false');
      } else {
        await until(path.join(repo, `.window-${i}`));
        const dir = await bridge.createInstantWorktree(`add_${i}`, repo);
        if (!await bridge.releaseWorktree(dir, repo)) throw new Error('release returned false');
      }
    } catch (err) { failures.push({ role, cycle: i, message: err.message }); }
    if (role === 'add') fs.writeFileSync(path.join(repo, `.done-${i}`), 'done');
    else await until(path.join(repo, `.done-${i}`));
  }
  return failures;
}
async function nativeCycles(repo, role, n) {
  const bridge = new SupervisorBridge(), failures = [];
  for (let i = 0; i < n; i++) {
    try {
      const dir = await bridge.createInstantWorktree(`${role}_${i}`, repo);
      if (!await bridge.releaseWorktree(dir, repo)) throw new Error('release returned false');
    } catch (err) { failures.push({ role, cycle: i, message: err.message }); }
  }
  return failures;
}
module.exports = { cycles, nativeCycles };
if (require.main === module) {
  (process.argv[5] === 'native' ? nativeCycles : cycles)(process.argv[2], process.argv[3], Number(process.argv[4])).then(failures => {
    process.send(failures);
    process.disconnect();
  }).catch(err => { console.error(err); process.exitCode = 1; process.disconnect(); });
}
