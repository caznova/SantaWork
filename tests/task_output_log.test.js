// Full per-task output records (mods/claude-mod/dist, real code; `claude` is a stub on PATH):
//  - a task's output used to vanish with the run: live_log keeps 6 lines in the persisted snapshot and
//    liveLog 2000 in memory, and the detached runner's own log holds only the final dashboard render —
//    a landing script's passing test summaries were unreadable afterwards
//  - every task must append its FULL output to ~/.santawork/runs/<pipelineId>/<taskId>.log
//    (stdout verbatim, stderr raw with an [ERR] prefix per line, one header per attempt, exit footer)
//  - the persisted snapshot gains a log_file field pointing at it; the live log gains one 📄 line
//  - a failure to write that file must never fail the task: one ⚠️ task log line instead
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');
const { stripInheritedEnv } = require('./helpers/env');

const tmp = p => fs.mkdtempSync(path.join(os.tmpdir(), p));
const home = tmp('tol-home-');
const root = tmp('tol-root-');
const bin = tmp('tol-bin-');
fs.mkdirSync(path.join(root, 'config'));
const rot = ['bad', 'good'].map(model => ({ provider: 'a', model, weight: 1 }));
fs.writeFileSync(path.join(root, 'config', 'santawork.json'), JSON.stringify({
  mode_routes: { fast: { rotation: rot } }, shared_pool: { rotation: rot }, engine_policy: { step_timeout_seconds: 60 },
}));
// stub CLI: argv is `--print --model <m> ...`; same shape as tests/swarm_worker.test.js
fs.writeFileSync(path.join(bin, 'maki'), `#!/bin/sh
m=""; prev=""; for a in "$@"; do [ "$prev" = "--model" ] && m="\${a#9router/}"; m="\${m#a/}"; prev="$a"; done
case "$m" in
  bad)  echo 'upstream exploded' >&2; exit 1 ;;
  leaked) printf 'NINEROUT' >&2
           printf '{"type":"assistant","message":{"content":[{"type":"text","text":"MAKI_GATE'
           sleep 0.05
           echo 'ER_KEY="task-output-log-secret"' >&2
           echo 'WAY_KEY=task-output-log-secret"}]}}'
           echo '{"type":"assistant","message":{"content":[{"type":"text","text":"Bearer task-output-log-secret"}]}}'
           echo '{"type":"result","subtype":"success","is_error":false,"result":"done"}'; exit 0 ;;
  chatty)
    awk 'BEGIN { for (i = 0; i < 20000; i++) printf "{\\\"type\\\":\\\"stream_event\\\",\\\"i\\\":%d}\\n", i }'
    echo '{"type":"assistant","message":{"content":[{"type":"text","text":"chatty by chatty"}]}}'
    echo '{"type":"result","subtype":"success","is_error":false,"result":"chatty done\\\\n**JOB DONE**"}'; exit 0 ;;
  *)    echo '{"type":"stream_event","event":{"type":"content_block_delta"}}'
        echo '{"type":"assistant","message":{"content":[{"type":"text","text":"done by '"$m"'"},{"type":"tool_use","name":"Bash","input":{"command":"ls"}}]}}'
        echo '{"type":"result","subtype":"success","is_error":false,"result":"done\\\\n**JOB DONE**"}'; exit 0 ;;
esac
`, { mode: 0o755 });
stripInheritedEnv();
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = root;
process.env.PATH = `${bin}:${process.env.PATH}`;

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'supervisor');
const { SupervisorBridge } = require(path.join(DIST, 'supervisorBridge.js'));
const { DAGPipelineRunner } = require(path.join(DIST, 'dagRunner.js'));
const { taskLogPath, createPipelinePersister } = require(path.join(DIST, 'pipelineState.js'));

const badge = model => ({ provider: 'a', model, effort: 'low', backend: '9router' });
const llm = (id, model) => ({ id, title: id, type: 'llm_worker', prompt: 'do it', scope: [], dependsOn: [], status: 'pending', liveLog: [], modelBadge: badge(model) });
const script = (id, command) => ({ id, title: id, type: 'script_only', command, scope: [], dependsOn: [], status: 'pending', liveLog: [] });
const pipeline = tasks => ({ pipelineId: `pipe_tol_${Math.random().toString(36).slice(2)}`, name: 't', status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks });
const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null,
  proposeTaskSkill: async () => { throw Error('no task skill should be proposed'); } };
const runner = () => { const b = new SupervisorBridge(); b.sendMacNotification = () => {}; return new DAGPipelineRunner(b, 4, { mintRunToken: async () => null }, undefined, skills); };
// The settle probe: releaseWorktree runs in the same microtask chain that flips a task to completed/failed —
// before the scheduler's 50 ms tick and the worktree removal hand the stream a grace window to flush in.
// Reading there (instead of after executePipeline) is what makes the old fire-and-forget end() FAIL every run,
// not just under verify-run load; super.releaseWorktree still runs, so nothing about the pipeline is faked.
const runnerWithSettleProbe = onSettled => {
  class ProbeBridge extends SupervisorBridge {
    constructor() { super(); this.sendMacNotification = () => {}; }
    releaseWorktree(worktreePath, baseDir) { onSettled(); return super.releaseWorktree(worktreePath, baseDir); }
  }
  return new DAGPipelineRunner(new ProbeBridge(), 4, { mintRunToken: async () => null }, undefined, skills);
};
const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' }).trim();
const repo = () => { const d = tmp('tol-repo-'); git(d, 'init', '-q'); git(d, 'commit', '-q', '--allow-empty', '-m', 'one'); return d; };
const flush = (ms = 300) => new Promise(r => setTimeout(r, ms)); // the persister throttles to one write per 200ms

test('taskLogPath lives under ~/.santawork/runs and sanitizes ids like worktree names', () => {
  assert.strictEqual(taskLogPath('pipe_x', 'printer'),
                     path.join(home, '.santawork', 'runs', 'pipe_x', 'printer.log'));
  assert.strictEqual(taskLogPath('pipe y', 'a/b:c'), path.join(home, '.santawork', 'runs', 'pipe_y', 'a_b_c.log'));
});

test('script task: all 300 stdout lines, raw [ERR] stderr, header and exit 0 footer land in the file', async () => {
  const cmd = 'for i in $(seq 1 300); do echo "line-$i"; done; echo err-one >&2; echo err-two >&2; echo err-three >&2';
  const p = pipeline([script('printer', cmd)]);
  const dir = repo();
  const persist = createPipelinePersister({ cwd: dir, sessionId: null });
  assert.strictEqual(await runner().executePipeline(p, dir, q => persist(q)), true);
  await flush();
  assert.strictEqual(p.tasks[0].status, 'completed');

  const file = taskLogPath(p.pipelineId, 'printer');
  assert.ok(fs.existsSync(file), `task log file exists at ${file}`);
  const body = fs.readFileSync(file, 'utf8');
  assert.deepStrictEqual([...body.matchAll(/line-(\d+)/g)].map(m => Number(m[1])),
                         Array.from({ length: 300 }, (_, i) => i + 1), 'all 300 stdout lines, in order');
  assert.deepStrictEqual([...body.matchAll(/\[ERR\] (err-\S+)/g)].map(m => m[1]), ['err-one', 'err-two', 'err-three'],
                         'the 3 stderr lines, raw and [ERR]-prefixed');
  assert.match(body, new RegExp(`^=== \\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}.* script task printer \\(pipeline ${p.pipelineId}\\) cwd=.+ ===$`, 'm'),
    'header names the task, pipeline and cwd');
  assert.match(body, /^=== exit 0 after \d+(\.\d+)?s ===$/m, 'exit 0 footer');
  assert.ok(body.startsWith('=== '), 'the header is the first thing in the file');
  assert.ok(body.indexOf('exit 0 after') > body.indexOf('[ERR] err-three'), 'the footer closes the record');

  const docFile = path.join(home, '.santawork', 'pipelines', `${p.pipelineId}.json`);
  const doc = JSON.parse(fs.readFileSync(docFile, 'utf8'));
  assert.ok(doc.tasks[0].live_log.length <= 6, `persisted live_log stays a 6-line tail, got ${doc.tasks[0].live_log.length}`);
  assert.strictEqual(doc.tasks[0].log_file, file, 'snapshot log_file points at the full record');
  assert.ok(p.tasks[0].liveLog.includes(`📄 full output: ${file}`), 'the live log advertises the file once at task start');
  assert.strictEqual(p.tasks[0].liveLog.filter(l => l.startsWith('📄')).length, 1);
});

test('task summary redacts values before escaping quotes and bounds live lines', () => {
  const { writeTaskSummary } = require(path.join(DIST, 'workerOutput.js'));
  const text = 'Bearer my-secret"quoted NINEROUTER_KEY=abc"def';
  const clean = 'Bearer [REDACTED]"quoted NINEROUTER_KEY=[REDACTED]"def';
  const task = { ...llm('quoted', 'good'), title: text, attempts: [{ reason: text }],
    liveLog: ['📦 handoff: ' + text, 'x'.repeat(300000), text], finalResult: text };
  writeTaskSummary('pipe_summary', task);
  const summary = JSON.parse(fs.readFileSync(taskLogPath('pipe_summary', task.id).replace(/\.log$/, '.summary.json'), 'utf8'));
  for (const value of [summary.title, summary.reason, summary.attempts[0].reason, summary.finalResult, summary.liveLog[2]]) {
    assert.strictEqual(value, clean);
  }
  assert.strictEqual(summary.handoff, '📦 handoff: ' + clean);
  assert.strictEqual(summary.liveLog[1], 'x'.repeat(2000) + '…');
});

const piMessage = (stopReason, content) => JSON.stringify({ type: 'message_end', message: { role: 'assistant', stopReason, content } });

test('Pi defers finalAnswer until agent_settled, not an intermediate tool turn', () => {
  const { PiStreamLog } = require(path.join(DIST, 'cliBackends.js'));
  const log = new PiStreamLog();
  log.feed(piMessage('toolUse', [{ type: 'text', text: 'Checking' }, { type: 'toolCall', name: 'read' }]) + '\n');
  assert.strictEqual(log.finalAnswer, undefined);
  log.feed(piMessage('stop', [{ type: 'text', text: 'Done' }]) + '\n');
  assert.strictEqual(log.finalAnswer, undefined);
  log.feed('{"type":"agent_settled"}\n');
  assert.strictEqual(log.finalAnswer, 'Done');
  assert.strictEqual(log.resultEvent, true);
});

test('Pi EOF promotes only a stopped assistant message, even without a trailing newline', () => {
  const { PiStreamLog } = require(path.join(DIST, 'cliBackends.js'));
  for (const stopReason of ['stop', 'toolUse']) {
    const log = new PiStreamLog();
    log.feed(piMessage(stopReason, [{ type: 'text', text: 'last' }]));
    assert.deepStrictEqual(log.flush(), ['last']);
    assert.strictEqual(log.finalAnswer, stopReason === 'stop' ? 'last' : undefined);
    assert.strictEqual(log.resultEvent, false);
  }
});

test('script task exiting 3: the footer says exit 3', async () => {
  const p = pipeline([script('loser', 'echo about-to-fail; exit 3')]);
  assert.strictEqual(await runner().executePipeline(p, tmp('tol-')), false);
  const body = fs.readFileSync(taskLogPath(p.pipelineId, 'loser'), 'utf8');
  assert.match(body, /^=== exit 3 after \d+(\.\d+)?s ===$/m);
  assert.match(body, /about-to-fail/);
  assert.match(p.tasks[0].liveLog.join('\n'), /📄 full output: /);
});

test('llm worker: the raw stream-json lines and the attempt header land in the file, the live log stays rendered', async () => {
  const p = pipeline([llm('thinker', 'good')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  const body = fs.readFileSync(taskLogPath(p.pipelineId, 'thinker'), 'utf8');
  assert.match(body, /^=== \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}.* attempt 1 a\/good ===$/m, 'attempt header');
  assert.ok(!body.includes('"type":"stream_event"'), 'SF5: partial progress events stay off disk');
  assert.ok(body.includes('"type":"result"'), 'the raw result event is in the file');
  assert.match(body, /^=== exit 0 after \d+(\.\d+)?s ===$/m);
  const live = p.tasks[0].liveLog.join('\n');
  assert.doesNotMatch(live, /stream_event|"type":"result"/); // raw events never reach the live log
  assert.match(live, /done by good/);                          // only the rendered lines do
});

test('worker stdout and stderr redact 9router credentials before task-log and live-log persistence', async () => {
  const p = pipeline([llm('redacted', 'leaked')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  const file = fs.readFileSync(taskLogPath(p.pipelineId, 'redacted'), 'utf8');
  assert.doesNotMatch(file, /task-output-log-secret/);
  assert.match(file, /NINEROUTER_KEY=\[REDACTED\]/);
  assert.match(file, /Bearer \[REDACTED\]/);
  assert.doesNotMatch(p.tasks[0].liveLog.join('\n'), /task-output-log-secret/);
});

test('relay bad→good: two attempt headers in one file, each with its own exit footer', async () => {
  const p = pipeline([llm('relayme', 'bad')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  const body = fs.readFileSync(taskLogPath(p.pipelineId, 'relayme'), 'utf8');
  assert.match(body, /^=== .* attempt 1 a\/bad ===$/m);
  assert.match(body, /^=== .* attempt 2 a\/good ===$/m);
  assert.match(body, /\[ERR\] upstream exploded/, 'the failed attempt kept its raw stderr');
  assert.match(body, /^=== exit 1 after \d+(\.\d+)?s ===$/m, 'first attempt footer');
  assert.match(body, /^=== exit 0 after \d+(\.\d+)?s ===$/m, 'second attempt footer');
  assert.ok(body.indexOf('attempt 2') > body.indexOf('exit 1 after'), 'attempts append in order');
});

// The verify run failed only under full-suite load: node --test runs test files in parallel processes and
// their fs activity saturates libuv's shared 4-thread pool, so the log stream's writes (footer included) were
// still queued when the task settled. congestFsPool reproduces that condition deterministically: a self-
// refilling pump keeps ~16 no-op 4 MB rewrites of one scratch file in flight for as long as the test needs,
// so any write a non-awaiting task submits sits behind tens of ms of queued work when the reader looks. The
// awaited end() just waits its turn (≪ the 5 s bound), which is exactly the fix under test.
async function congestFsPool() {
  const fsp = require('fs').promises;
  const fh = await fsp.open(path.join(tmp('tol-ballast-'), 'ballast'), 'w');
  const buf = Buffer.alloc(4 * 1024 * 1024, 0x78);
  let running = true;
  const inflight = new Set();
  const submit = () => {
    const p = fh.write(buf, 0, buf.length, 0).then(() => { inflight.delete(p); if (running) pump(); });
    inflight.add(p);
  };
  const pump = () => { while (running && inflight.size < 400) submit(); };
  pump(); // 1.6 GB queued: deep enough to outlast the pipeline's synchronous git execs, which block the refill
  return async () => {
    running = false;
    await Promise.all([...inflight]);
    await fh.close();
  };
}

const readSnap = file => {
  const snap = { exists: fs.existsSync(file), body: '' };
  if (snap.exists) snap.body = fs.readFileSync(file, 'utf8');
  return snap;
};

// Regression (race caught by the 6aa96b3 clean-worktree verify): end() used to return void, so the task's
// outcome resolved while stdout chunks and the footer were still in the WriteStream buffer — a reader that
// trusted a completed/failed status read a short file. The settle probe reads the file at the moment the
// task's outcome settles (inside releaseWorktree, same microtask chain); its snapshot is asserted AFTER the
// pipeline resolves because the runner wraps releaseWorktree in a swallowing try/catch.
test('TaskLogWriter.end resolves only after the flush: a 4 MB single write is fully on disk, footer last', async () => {
  const { TaskLogWriter } = require(path.join(DIST, 'workerOutput.js'));
  const warns = [];
  const w = new TaskLogWriter(`pipe_tol_${Math.random().toString(36).slice(2)}`, 'big', m => warns.push(m));
  const big = 'x'.repeat(4 * 1024 * 1024); // one write() call, 256× the 16 KB highWaterMark
  w.line('=== header ===');
  w.write(big);
  await w.end('=== footer ===');
  assert.deepStrictEqual(warns, []);
  assert.ok(fs.existsSync(w.file), `task log file exists at ${w.file}`);
  const body = fs.readFileSync(w.file, 'utf8');
  assert.strictEqual(body.length, '=== header ===\n'.length + big.length + '=== footer ===\n'.length,
                     `the whole 4 MB is on disk (file holds ${body.length} bytes)`);
  assert.ok(body.startsWith('=== header ===\n'), 'header first');
  assert.ok(body.endsWith('=== footer ===\n'), 'the file ends with the flushed footer');
});

test('script task printing ~2 MB: the tail and footer are on disk by the time the task settles', async () => {
  const p = pipeline([script('firehose', 'yes 0123456789abcdef | head -c 2000000; echo LAST-LINE')]);
  const file = taskLogPath(p.pipelineId, 'firehose');
  let snap;
  const drain = await congestFsPool();
  try {
    const ok = await runnerWithSettleProbe(() => { snap = readSnap(file); }).executePipeline(p, repo());
    assert.strictEqual(ok, true);
  } finally { await drain(); }
  assert.strictEqual(p.tasks[0].status, 'completed');
  assert.ok(snap, 'the settle probe ran');
  assert.ok(snap.exists, `settle probe: the log file exists at ${file}`);
  const atSettle = snap.body.trimEnd().split('\n').pop();
  assert.match(atSettle, /^=== exit 0 after \d+(\.\d+)?s ===$/, 'settle probe: the exit footer is flushed last');
  assert.ok(snap.body.includes('LAST-LINE'), 'settle probe: the final stdout line is on disk');
  assert.ok(snap.body.length >= 2000000, `settle probe: the ~2 MB of stdout is on disk (file holds ${snap.body.length} bytes)`);

  const body = fs.readFileSync(file, 'utf8');
  const last = body.trimEnd().split('\n').pop();
  assert.match(last, /^=== exit 0 after \d+(\.\d+)?s ===$/, 'after executePipeline: the footer is flushed last');
  assert.ok(body.includes('LAST-LINE'), 'after executePipeline: the final stdout line is on disk');
});

test('chatty llm worker (20000 stream events): the last event and the footer are on disk when the task settles', async () => {
  const p = pipeline([llm('motor', 'chatty')]);
  const file = taskLogPath(p.pipelineId, 'motor');
  let snap;
  const drain = await congestFsPool();
  try {
    const ok = await runnerWithSettleProbe(() => { snap = readSnap(file); }).executePipeline(p, repo());
    assert.strictEqual(ok, true);
  } finally { await drain(); }
  assert.strictEqual(p.tasks[0].status, 'completed');
  assert.ok(snap, 'the settle probe ran');
  assert.ok(snap.exists, `settle probe: the log file exists at ${file}`);
  assert.match(snap.body, /^=== .* attempt 1 a\/chatty ===$/m, 'settle probe: the attempt header is there');
  const atSettle = snap.body.trimEnd().split('\n').pop();
  assert.match(atSettle, /^=== exit 0 after \d+(\.\d+)?s ===$/, 'settle probe: the exit footer is flushed last');
  assert.ok(snap.body.includes('"type":"result"'), 'settle probe: the final result is on disk');
  assert.ok(!snap.body.includes('"type":"stream_event"'), 'SF5: none of the 20000 partials persist');

  const body = fs.readFileSync(file, 'utf8');
  const last = body.trimEnd().split('\n').pop();
  assert.match(last, /^=== exit 0 after \d+(\.\d+)?s ===$/, 'after executePipeline: the footer is flushed last');
  assert.ok(body.includes('"type":"result"'), 'after executePipeline: the final result is on disk');
});

test('unwritable runs dir: the task still completes with one ⚠️ task log line and no exception', async () => {
  const h2 = tmp('tol-home2-');
  fs.mkdirSync(path.join(h2, '.santawork'));
  fs.writeFileSync(path.join(h2, '.santawork', 'runs'), 'not a directory'); // runs is now a FILE
  const saved = process.env.HOME;
  process.env.HOME = h2;
  try {
    const s = pipeline([script('blocked', 'echo still-runs')]);
    assert.strictEqual(await runner().executePipeline(s, tmp('tol-')), true, 'script task unaffected');
    assert.strictEqual(s.tasks[0].status, 'completed');
    assert.match(s.tasks[0].liveLog.join('\n'), /⚠️ task log: /);
    assert.doesNotMatch(s.tasks[0].liveLog.join('\n'), /📄/);

    const l = pipeline([llm('blocked2', 'good')]);
    assert.strictEqual(await runner().executePipeline(l, repo()), true, 'llm worker unaffected');
    assert.strictEqual(l.tasks[0].status, 'completed');
    assert.match(l.tasks[0].liveLog.join('\n'), /⚠️ task log: /);
    assert.ok(!fs.existsSync(path.join(h2, '.santawork', 'runs', l.pipelineId)), 'no partial log dir');
  } finally {
    process.env.HOME = saved;
  }
});

// Regression for the remote host incident (pipe_mwxbk99wp4gr.json bloated to 6.4 MB): pi occasionally emits one
// huge malformed/truncated NDJSON line (observed: a ~2.1 MB broken {"type":"agent_end","messages":[... record).
// render()'s JSON.parse catch returned it verbatim into task.liveLog and pipelineSnapshot() persisted it into
// ~/.santawork/pipelines/*.json on every state flush. Only the live-log VIEW is bounded now: the verbatim
// bytes still land in ~/.santawork/runs/<pipelineId>/<taskId>.log via TaskLogWriter.
test('a >100 KB malformed NDJSON line is capped in liveLog and pipelines/*.json, but kept verbatim in the task log', async () => {
  const { PiStreamLog } = require(path.join(DIST, 'cliBackends.js'));
  const { appendLog, MAX_LIVE_LOG_LINE_CHARS, TaskLogWriter } = require(path.join(DIST, 'workerOutput.js'));
  const huge = '{"type":"agent_end","messages":[' + 'x'.repeat(120 * 1024); // broken JSON, like the 2.1 MB production line
  assert.ok(huge.length > 100 * 1024, 'the malformed line is >100 KB');

  const log = new PiStreamLog();
  const rendered = log.feed(huge + '\n');
  assert.strictEqual(rendered.length, 1, 'the malformed line still surfaces as one raw fallback line');
  assert.strictEqual(rendered[0], huge.slice(0, MAX_LIVE_LOG_LINE_CHARS) + '…', 'render() bounds the fallback to head + ellipsis');
  assert.ok(rendered[0].length <= MAX_LIVE_LOG_LINE_CHARS + 1, 'accounting for the ellipsis the line stays within the cap');

  const p = pipeline([llm('bloated', 'good')]);
  for (const line of rendered) appendLog(p.tasks[0], line);
  appendLog(p.tasks[0], huge);              // even a raw appendLog of the monster is bounded
  appendLog(p.tasks[0], 'short and sweet'); // while a normal short line stays untouched
  for (const l of p.tasks[0].liveLog) assert.ok(l.length <= MAX_LIVE_LOG_LINE_CHARS + 1, `in-memory liveLog line capped: ${l.length}`);
  assert.strictEqual(p.tasks[0].liveLog.at(-1), 'short and sweet');

  const persist = createPipelinePersister({ cwd: root, sessionId: null });
  persist(p, true);
  const doc = JSON.parse(fs.readFileSync(path.join(home, '.santawork', 'pipelines', `${p.pipelineId}.json`), 'utf8'));
  assert.strictEqual(doc.tasks[0].live_log.length, 3);
  for (const l of doc.tasks[0].live_log) assert.ok(l.length <= MAX_LIVE_LOG_LINE_CHARS + 1, `persisted live_log line capped: ${l.length}`);
  assert.strictEqual(doc.tasks[0].live_log.at(-1), 'short and sweet', 'normal short lines pass through unchanged');

  // a parsed event's text is never truncated: finalAnswer keeps the CLI's complete answer
  const full = 'y'.repeat(5000);
  const pi = new PiStreamLog();
  assert.deepStrictEqual(pi.feed(piMessage('stop', [{ type: 'text', text: full }]) + '\n'), [full], 'parsed assistant text renders whole');
  pi.feed('{"type":"agent_settled"}\n');
  assert.strictEqual(pi.finalAnswer, full, 'finalAnswer keeps the complete answer');
  appendLog(p.tasks[0], full);
  assert.ok(p.tasks[0].liveLog.at(-1).length <= MAX_LIVE_LOG_LINE_CHARS + 1, 'its live-log view is still bounded');

  // ... and the full verbatim line still lands in ~/.santawork/runs/<pipelineId>/<taskId>.log
  const w = new TaskLogWriter(p.pipelineId, 'bloated', m => assert.fail(m));
  w.writePi(huge + '\n');
  await w.end('=== exit 0 ===');
  assert.ok(fs.readFileSync(w.file, 'utf8').includes(huge), 'TaskLogWriter keeps the full verbatim line');
});

test('task.liveLog pushed outside appendLog is still capped by pipelineSnapshot', () => {
  const { MAX_LIVE_LOG_LINE_CHARS } = require(path.join(DIST, 'workerOutput.js'));
  const t = llm('direct', 'good');
  t.liveLog.push('x'.repeat(50000), 'normal line'); // direct pushes bypass appendLog (build cache, skills, ... do this)
  assert.strictEqual(t.liveLog[0].length, 50000, 'the direct push really bypassed appendLog');
  const p = pipeline([t]);
  const persist = createPipelinePersister({ cwd: root, sessionId: null });
  persist(p, true);
  const doc = JSON.parse(fs.readFileSync(path.join(home, '.santawork', 'pipelines', `${p.pipelineId}.json`), 'utf8'));
  assert.deepStrictEqual(doc.tasks[0].live_log, ['x'.repeat(MAX_LIVE_LOG_LINE_CHARS) + '…', 'normal line']);
});

test('9router per-provider 404/model_not_found relays (auth false); gateway auth failures stay auth true', () => {
  const { isAuthFailure } = require(path.join(DIST, 'workerOutput.js'));
  const { PiStreamLog } = require(path.join(DIST, 'cliBackends.js'));
  const perProvider = '404 {"error":{"message":"No active credentials for provider: openai","code":"model_not_found"}}';
  const authFailures = ['Invalid API key', 'authentication_error', '401 Unauthorized', 'No active credentials'];

  assert.strictEqual(isAuthFailure([perProvider]), false, 'the per-provider 404 is relayable');
  assert.strictEqual(isAuthFailure(['test finished in 401ms (line 401)']), false, 'incidental 401 numbers in worker output must not trigger auth failure');
  for (const msg of authFailures) assert.strictEqual(isAuthFailure([msg]), true, msg);

  // PiStreamLog's terminal verdict classifies the same messages identically (auth false relays to another model)
  const settled = msg => {
    const log = new PiStreamLog();
    log.feed(JSON.stringify({ type: 'message_end', message: { role: 'assistant', stopReason: 'error', errorMessage: msg } }) + '\n');
    log.feed('{"type":"agent_settled"}\n');
    return log;
  };
  const relayable = settled(perProvider);
  assert.strictEqual(relayable.verdict.auth, false, 'the per-provider 404 verdict is relayable');
  assert.ok(relayable.diagnostics.some(d => d.includes('model_not_found')), 'diagnostics keep the full error text');
  for (const msg of authFailures) assert.strictEqual(settled(msg).verdict.auth, true, msg);

  const terminal = settled('Usage limit reached for 5 hours');
  assert.strictEqual(terminal.verdict.auth, false, 'a usage limit is not an auth failure');
  assert.match(terminal.terminalError || '', /usage limit reached/i, 'terminalError still captures terminal API errors');
});
