// Preserve synthetic fixtures before teardown, and attach state to the original failure.
const nodeTest = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const fixtures = new WeakMap();

function retainFixture(t, dir, home = path.join(dir, 'home')) {
  const record = { dir, home, keep: process.env.SANTA_TEST_KEEP === '1' };
  if (!fixtures.has(t)) {
    fixtures.set(t, []);
    t.signal.addEventListener('abort', () => {
      // Node also aborts on success, with the same AbortError reason. Its outcome
      // error is set before timeout/cancellation aborts; only those failures retain.
      if (t.error) console.error(evidence(t));
    }, { once: true });
  }
  fixtures.get(t).push(record);
  return () => { if (!record.keep) fs.rmSync(dir, { recursive: true, force: true }); };
}

function evidence(t) {
  return (fixtures.get(t) || []).map(record => {
    record.keep = true;
    const lines = [`Retained fixture: ${record.dir} (HOME=${record.home})`];
    const pipelines = path.join(record.home, '.santaclaude/pipelines');
    if (!fs.existsSync(pipelines)) return lines.concat('Pipeline state: not published').join('\n');
    for (const name of fs.readdirSync(pipelines).filter(name => name.endsWith('.json'))) {
      const file = path.join(pipelines, name);
      try {
        const text = fs.readFileSync(file, 'utf8');
        lines.push(`Pipeline state ${file}:\n${text}`);
        const state = JSON.parse(text);
        for (const task of state.tasks || []) {
          if (!task.log_file) continue;
          // Read only logs owned by this synthetic HOME, never arbitrary paths in state.
          const log = path.resolve(task.log_file);
          if (!log.startsWith(fs.realpathSync(record.home) + path.sep) && !log.startsWith(path.resolve(record.home) + path.sep)) continue;
          try { lines.push(`Task ${task.id} log tail:\n${fs.readFileSync(log, 'utf8').split('\n').slice(-40).join('\n')}`); }
          catch (error) { lines.push(`Task ${task.id} log unavailable: ${error.code}`); }
        }
      } catch (error) { lines.push(`State unavailable: ${error.message}`); }
    }
    const details = lines.join('\n');
    fs.writeFileSync(path.join(record.dir, `retained-${t.name.replace(/[^a-zA-Z0-9-]/g, '_').slice(0, 100)}.txt`), details);
    return details;
  }).join('\n');
}

function test(...args) {
  const body = args.pop();
  return nodeTest(...args, function(t) {
    const failed = error => {
      const details = evidence(t);
      error.message += '\n' + details;
      throw error;
    };
    const passed = value => {
      if (process.env.SANTA_TEST_KEEP === '1') console.log(evidence(t));
      return value;
    };
    try {
      const result = body(t);
      return result && typeof result.then === 'function' ? result.then(passed, failed) : passed(result);
    } catch (error) { return failed(error); }
  });
}
module.exports = { test, retainFixture };
