// P1 Swarm Worker execution guards: the repetition-loop detector.
// Unit tests run the real built detector from mods/claude-mod/dist; the end-to-end test runs the real
// runner with a stubbed model CLI, reproducing the pipe_mx5ph75prfsi scenario (a/xmtp/mimo-v2.6-pro
// streamed the same sentence for 687s because streaming text kept resetting the idle watchdog).
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { stripInheritedEnv } = require('./helpers/env');

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { RepetitionDetector, REPETITION_MIN_BLOCK_CHARS, REPETITION_CONSECUTIVE_REPEATS,
        REPETITION_WINDOW_REPEATS, REPETITION_WINDOW_CHARS, REPETITION_BUFFER_CHARS } =
  require(path.join(DIST, 'supervisor', 'repetitionDetector.js'));
const { StreamJsonLog } = require(path.join(DIST, 'supervisor', 'workerOutput.js'));
const { PiStreamLog, AgyStreamLog, MuseEventLog } = require(path.join(DIST, 'supervisor', 'cliBackends.js'));

// The real degenerate output from pipe_mx5ph75prfsi (a/xmtp/mimo-v2.6-pro, 687s of this sentence).
const MIMO = 'Everything is verified. The dependency worktree is unchanged and clean. Let me summarize the review.';

test('detector constants pin the spec: >=32-char blocks, 6 consecutive or 8 dominant repeats', () => {
  assert.equal(REPETITION_MIN_BLOCK_CHARS, 32);
  assert.equal(REPETITION_CONSECUTIVE_REPEATS, 6);
  assert.equal(REPETITION_WINDOW_REPEATS, 8);
  assert.equal(REPETITION_WINDOW_CHARS, 1024);
  assert.equal(REPETITION_BUFFER_CHARS, 8192);
});

test('triggers on the real mimo-v2.6-pro loop sentence repeated 6 times in one message', () => {
  const d = new RepetitionDetector();
  const hit = d.feed(Array(6).fill(MIMO).join('\n\n'));
  assert.equal(hit.looped, true);
  assert.ok((hit.count || 0) >= 6, `count ${hit.count}`);
  assert.ok(hit.snippet.includes('everything is verified'), hit.snippet);
});

test('triggers when the loop streams one sentence per assistant message, not before 6', () => {
  const d = new RepetitionDetector();
  for (let i = 0; i < 5; i++) assert.equal(d.feed(MIMO).looped, false, `repeat ${i + 1} must not trigger`);
  const hit = d.feed(MIMO);
  assert.equal(hit.looped, true);
  assert.equal(hit.count, 6);
});

test('triggers when copies are separated only by whitespace and punctuation', () => {
  const d = new RepetitionDetector();
  const hit = d.feed(Array(6).fill(MIMO).join(' --- \n\n*** \t '));
  assert.equal(hit.looped, true);
});

test('five repeats alone never trigger', () => {
  const d = new RepetitionDetector();
  assert.equal(d.feed(Array(5).fill(MIMO).join(' ')).looped, false);
});

test('repetition that stops and is followed by normal prose does not trigger', () => {
  const d = new RepetitionDetector();
  d.feed(Array(5).fill(MIMO).join(' '));
  const hit = d.feed('I have now completed the full verification pass and the branch is ready for a final merge review.');
  assert.equal(hit.looped, false);
});

test('normal prose never triggers', () => {
  const d = new RepetitionDetector();
  const prose = [
    'I started by reading the dependency graph in dagRunner.ts and tracing how relay failover picks the next model.',
    'The idle watchdog uses a monotonic last-event timestamp, which streaming text keeps refreshing.',
    'After the third attempt I benchmarked the parser: NDJSON rendering stayed under 2ms per chunk.',
    'Then I verified the handoff capture: git status showed exactly the two files the worker edited.',
    'Finally I wrote the report, updated the summary file, and left the worktree clean for review.',
    'One open question remains about whether the budget note should mention the default wall cap.',
  ].join(' ');
  assert.equal(d.feed(prose).looped, false);
  for (const paragraph of prose.match(/.{1,120}(\s|$)/g)) assert.equal(d.feed(paragraph).looped, false);
});

test('markdown tables with varied rows never trigger', () => {
  const d = new RepetitionDetector();
  const rows = [];
  rows.push('| attempt | model | outcome | duration | reason |');
  rows.push('| --- | --- | --- | --- | --- |');
  const models = ['glm-5.4', 'mimo-v2.6-pro', 'claude-opus-5-5', 'gemini-4-argon', 'muse-wonder-1.4', 'gpt-6-luna', 'kimi-k3-max'];
  for (const [i, model] of models.entries()) {
    rows.push(`| ${i + 1} | ${model} | ${i % 2 ? 'exit' : 'ok'} | ${(i * 1.7 + 0.4).toFixed(1)}s | ${i % 2 ? 'relay to next' : 'completed cleanly'} |`);
  }
  assert.equal(d.feed(rows.join('\n')).looped, false);
});

test('repetitive-looking but distinct code never triggers', () => {
  const d = new RepetitionDetector();
  const code = [
    'export function parseEvent(line: string): StreamEvent | null {',
    '  try { return JSON.parse(line) as StreamEvent; } catch { return null; }',
    '}',
    'export function renderEvent(event: StreamEvent): string {',
    '  if (event.type === "text") return event.text;',
    '  if (event.type === "tool_use") return `🔧 ${event.name}`;',
    '  return event.type;',
    '}',
    'for (const line of stdout.split("\\n")) {',
    '  const event = parseEvent(line);',
    '  if (event) results.push(renderEvent(event));',
    '}',
  ].join('\n');
  assert.equal(d.feed(code).looped, false);
  // Six similar-but-distinct validation lines (the kind a worker legitimately emits in bulk)
  const checks = Array.from({ length: 8 }, (_, i) =>
    `assert.equal(state.tasks[${i}].status, "completed"); expect(exitCodes[${i}]).toBe(0);`).join('\n');
  assert.equal(d.feed(checks).looped, false);
});

test('varied short outputs never trigger (no 32-char periodic block exists)', () => {
  const d = new RepetitionDetector();
  assert.equal(d.feed(Array.from({ length: 50 }, (_, i) => `step ${i}: ok`).join('\n')).looped, false);
  assert.equal(d.feed(Array.from({ length: 50 }, (_, i) => `retry ${i} of 50 failed`).join(' ')).looped, false);
});

test('a degenerate chant of one short phrase forms a periodic block and triggers', () => {
  // "are you sure?" x50 is periodic, so the >=32-char block "are you sure are you sure are you sure"
  // repeats 6+ times back-to-back — exactly the degenerate output this guard exists to kill.
  const d = new RepetitionDetector();
  const hit = d.feed(Array.from({ length: 50 }, () => 'are you sure?').join(' '));
  assert.equal(hit.looped, true);
});

test('rule B: a long phrase interleaved with short varying interjections dominates the tail window', () => {
  const d = new RepetitionDetector();
  const phrase = 'the full acceptance suite is green and every staged artifact has been reviewed by the release captain';
  assert.ok(phrase.length >= 96, 'rule B needs long blocks to reach 75% of the 1024-char window');
  // Streaming contract: one assistant message per feed. The varying interjections break rule A
  // adjacency (never periodic), so only rule B can catch this loop.
  const pieces = [];
  for (let i = 0; i < 13; i++) pieces.push(`check ${i}`, phrase);
  let hit = { looped: false };
  for (const piece of pieces) hit = d.feed(piece);
  assert.equal(hit.looped, true);
  assert.ok((hit.count || 0) >= 8, `count ${hit.count}`);
});

test('rule B does not fire when the repeats do not dominate the window', () => {
  const d = new RepetitionDetector();
  const phrase = 'the full acceptance suite is green and every staged artifact has been reviewed by the release captain';
  const fillers = [
    'Meanwhile the operator reviewed the dashboard and triaged two unrelated failures in the render pipeline.',
    'After that the pool rotation was adjusted, a benched model was restored, and the slots were re-counted.',
    'The reviewer then read the summary file, compared it with the diff, and asked for one more commit.',
    'While waiting, the runner swept stale prompt files, pruned old run directories, and re-read the config.',
    'A sibling task finished around the same time, so the dependency gate released two downstream workers.',
  ];
  const pieces = [];
  for (let i = 0; i < 9; i++) pieces.push(phrase, fillers[i % fillers.length] + ` (note ${i})`);
  assert.equal(d.feed(pieces.join(' ')).looped, false);
});

test('the bounded buffer still detects a loop after thousands of characters', () => {
  const d = new RepetitionDetector();
  const hit = d.feed(Array(120).fill(MIMO).join('\n\n'));
  assert.equal(hit.looped, true);
  assert.ok(d.normalized.length <= REPETITION_BUFFER_CHARS, `buffer ${d.normalized.length}`);
});

test('reset() clears the buffer', () => {
  const d = new RepetitionDetector();
  d.feed(Array(6).fill(MIMO).join('\n\n'));
  d.reset();
  assert.equal(d.normalized, '');
  assert.equal(d.feed('A completely fresh and different answer follows the reset now.').looped, false);
});

test('feed with empty or whitespace-only text is a no-op', () => {
  const d = new RepetitionDetector();
  assert.equal(d.feed('').looped, false);
  assert.equal(d.feed('   \n\t ').looped, false);
  assert.equal(d.normalized, '');
});

// --- The runner wires the detector to assistant prose ONLY (never tool results or raw stdout) ---

test('StreamJsonLog sinks only assistant text blocks, never tool calls or raw stdout', () => {
  const seen = [];
  const s = new StreamJsonLog();
  s.assistantTextSink = t => seen.push(t);
  s.feed([
    JSON.stringify({ type: 'assistant', message: { content: [{ type: 'text', text: 'Analysis of the failing module.\nSecond line.' }] } }),
    JSON.stringify({ type: 'assistant', message: { content: [{ type: 'tool_use', name: 'Bash', input: { command: 'npm test' } }] } }),
    JSON.stringify({ type: 'result', subtype: 'success', is_error: false, result: 'done' }),
  ].join('\n') + '\n');
  assert.deepEqual(seen, ['Analysis of the failing module.\nSecond line.']);

  // Repeating test-log stdout lines (not stream-json events) never reach the detector.
  const raw = new StreamJsonLog();
  const rawSeen = [];
  raw.assistantTextSink = t => rawSeen.push(t);
  raw.feed(Array.from({ length: 12 }, () => 'PASS src/repetition.test.js 0.31s').join('\n') + '\n');
  assert.deepEqual(rawSeen, []);
});

test('PiStreamLog sinks the completed assistant message exactly once', () => {
  const seen = [];
  const p = new PiStreamLog();
  p.assistantTextSink = t => seen.push(t);
  p.feed([
    JSON.stringify({ type: 'session', id: 's1' }),
    JSON.stringify({ type: 'message_update', assistantMessageEvent: { type: 'text_delta', delta: 'Everything is verified. ' } }),
    JSON.stringify({ type: 'message_update', assistantMessageEvent: { type: 'text_delta', delta: 'The worktree is clean.' } }),
    JSON.stringify({ type: 'message_end', message: { role: 'assistant', stopReason: 'stop',
      content: [{ type: 'text', text: 'Everything is verified. The worktree is clean.' }] } }),
    JSON.stringify({ type: 'agent_settled' }),
  ].join('\n') + '\n');
  assert.deepEqual(seen, ['Everything is verified. The worktree is clean.']);
});

test('AgyStreamLog sinks the completed response step exactly once', () => {
  const seen = [];
  const a = new AgyStreamLog();
  a.assistantTextSink = t => seen.push(t);
  a.feed([
    JSON.stringify({ event: 'init', conversation_id: 'c1', init: { model: 'gemini-4-argon' } }),
    JSON.stringify({ event: 'step_update', step_update: { step_index: 0, state: 'ACTIVE', step_type: 'agent_response', text_delta: 'Working on the review. ' } }),
    JSON.stringify({ event: 'step_update', step_update: { step_index: 0, state: 'DONE', step_type: 'agent_response' } }),
    JSON.stringify({ event: 'step_update', step_update: { step_index: 1, state: 'DONE', step_type: 'tool', tool_name: 'Bash', tool_info: { name: 'Bash', parameters: { command: 'git status' } } } }),
  ].join('\n') + '\n');
  assert.deepEqual(seen, ['Working on the review.']);
});

test('PiStreamLog text_delta triggers RepetitionDetector mid-stream without message_end', () => {
  const d = new RepetitionDetector();
  const p = new PiStreamLog();
  let looped = false;
  p.assistantTextSink = t => { if (d.feed(t).looped) looped = true; };
  // Stream 10 copies of MIMO in small chunks inside one single message (no message_end).
  const full = Array(10).fill(MIMO).join(' ');
  for (let i = 0; i < full.length; i += 40) {
    p.feed(JSON.stringify({ type: 'message_update', assistantMessageEvent: { type: 'text_delta', delta: full.slice(i, i + 40) } }) + '\n');
  }
  assert.equal(looped, true);
});

test('AgyStreamLog and MuseEventLog trigger RepetitionDetector mid-stream without terminal events', () => {
  const dAgy = new RepetitionDetector();
  const a = new AgyStreamLog();
  let agyLooped = false;
  a.assistantTextSink = t => { if (dAgy.feed(t).looped) agyLooped = true; };
  const full = Array(8).fill(MIMO).join(' ');
  for (let i = 0; i < full.length; i += 45) {
    a.feed(JSON.stringify({ event: 'step_update', step_update: { step_index: 0, state: 'ACTIVE', step_type: 'agent_response', text_delta: full.slice(i, i + 45) } }) + '\n');
  }
  assert.equal(agyLooped, true);

  const dMuse = new RepetitionDetector();
  const m = new MuseEventLog();
  let museLooped = false;
  m.assistantTextSink = t => { if (dMuse.feed(t).looped) museLooped = true; };
  for (let i = 0; i < full.length; i += 45) {
    m.feed(JSON.stringify({ payload_type: 'run.output.delta', payload: { text: full.slice(i, i + 45) } }) + '\n');
  }
  assert.equal(museLooped, true);
});

test('PiStreamLog multi-chunk streaming (>256 chars) followed by message_end does not double-feed', () => {
  const seen = [];
  const p = new PiStreamLog();
  p.assistantTextSink = t => seen.push(t);
  const full = 'First paragraph explains the architecture in detail and how components interact cleanly. '
    + 'Second paragraph covers the edge cases around buffering, word boundaries, and offset tracking. '
    + 'Third paragraph confirms all regression tests pass without any duplicate emissions at message_end.';
  assert.ok(full.length > 256);
  for (let i = 0; i < full.length; i += 50) {
    p.feed(JSON.stringify({ type: 'message_update', assistantMessageEvent: { type: 'text_delta', delta: full.slice(i, i + 50) } }) + '\n');
  }
  p.feed(JSON.stringify({ type: 'message_end', message: { role: 'assistant', stopReason: 'stop', content: [{ type: 'text', text: full }] } }) + '\n');
  assert.ok(seen.length >= 2, 'expected incremental mid-stream emit plus tail');
  assert.equal(seen.join(' '), full);
});

for (const stopReason of ['stop', 'aborted', 'error']) {
  test(`PiStreamLog clears partial streamed text after empty ${stopReason} message_end`, () => {
    const p = new PiStreamLog(), d = new RepetitionDetector(), seen = [];
    let looped = false;
    p.assistantTextSink = text => { seen.push(text); looped ||= d.feed(text).looped; };
    const feed = event => p.feed(JSON.stringify(event) + '\n');
    feed({ type: 'message_update', assistantMessageEvent: { type: 'text_delta', delta: 'x'.repeat(300) + ' unfinished' } });
    assert.equal(seen.length, 1, 'partial text was streamed');
    feed({ type: 'message_end', message: { role: 'assistant', stopReason, content: [] } });
    seen.length = 0;
    const full = Array(6).fill(MIMO).join(' ');
    feed({ type: 'message_end', message: { role: 'assistant', stopReason: 'stop', content: [{ type: 'text', text: full }] } });
    assert.deepEqual(seen, [full]);
    assert.equal(looped, true);
  });
}

test('PiStreamLog emits the full completed message when its streamed prefix diverges', () => {
  const p = new PiStreamLog(), d = new RepetitionDetector(), seen = [];
  let looped = false;
  p.assistantTextSink = text => { seen.push(text); looped ||= d.feed(text).looped; };
  p.feed(JSON.stringify({ type: 'message_update', assistantMessageEvent: { type: 'text_delta', delta: 'x'.repeat(300) + ' ' } }) + '\n');
  const full = Array(6).fill(MIMO).join(' ');
  p.feed(JSON.stringify({ type: 'message_end', message: { role: 'assistant', content: [{ type: 'text', text: full }] } }) + '\n');
  assert.equal(seen[1], full);
  assert.equal(looped, true);
  p.feed(JSON.stringify({ type: 'message_end', message: { role: 'assistant', content: [{ type: 'text', text: 'Fresh message.' }] } }) + '\n');
  assert.equal(seen[2], 'Fresh message.', 'completion resets both buffer and offset');
});

test('MuseEventLog resets a streamed whitespace offset before using terminal text', () => {
  const m = new MuseEventLog(), d = new RepetitionDetector(), seen = [];
  let looped = false;
  m.assistantTextSink = text => { seen.push(text); looped ||= d.feed(text).looped; };
  m.feed(JSON.stringify({ payload_type: 'run.output.delta', payload: { text: ' '.repeat(300) } }) + '\n');
  const full = Array(6).fill(MIMO).join(' ');
  m.feed(JSON.stringify({ payload_type: 'run.terminal.completed', payload: { terminal: 'completed', text: full } }) + '\n');
  assert.deepEqual(seen, [full]);
  assert.equal(looped, true);
});

// --- End-to-end: a looping worker is watchdog-killed and relayed (real runner, stubbed CLI) ---

stripInheritedEnv();
const tmp = prefix => fs.mkdtempSync(path.join(os.tmpdir(), prefix));
const home = tmp('rep-home-'), root = tmp('rep-root-'), bin = tmp('rep-bin-');
fs.mkdirSync(path.join(root, 'config'));
const rotation = ['looper', 'good'].map(model => ({ provider: 'a', model, weight: 1 }));
fs.writeFileSync(path.join(root, 'config', 'santawork.json'), JSON.stringify({
  mode_routes: { fast: { rotation } }, shared_pool: { rotation }, engine_policy: { step_timeout_seconds: 60 },
}));
fs.writeFileSync(path.join(bin, 'maki'), `#!/bin/sh
m=""; prev=""; for a in "$@"; do [ "$prev" = "--model" ] && m="\${a#9router/}"; m="\${m#a/}"; prev="$a"; done
case "$m" in
  looper)
    i=0
    while [ $i -lt 40 ]; do
      printf '%s\\n' '{"type":"assistant","message":{"content":[{"type":"text","text":"${MIMO}"}]}}'
      i=$((i+1)); sleep 0.15
    done
    sleep 60 ;;
  good)
    printf '%s\\n' '{"type":"assistant","message":{"content":[{"type":"text","text":"ALL GOOD"}]}}'
    printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"done"}' ;;
esac
`, { mode: 0o755 });
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = root;
process.env.PATH = `${bin}:${process.env.PATH}`;

const { SupervisorBridge } = require(path.join(DIST, 'supervisor', 'supervisorBridge.js'));
const { DAGPipelineRunner } = require(path.join(DIST, 'supervisor', 'dagRunner.js'));
const ledger = path.join(home, '.santawork', 'model-attempts.jsonl');
const badge = model => ({ provider: 'a', model, effort: 'low', backend: '9router' });
const llm = (model, extras = {}) => ({ id: 'one', title: 'one', type: 'llm_worker', prompt: 'Review the dependency worktree.', scope: [],
  dependsOn: [], status: 'pending', liveLog: [], modelBadge: badge(model), ...extras });
const pipeline = task => ({ pipelineId: `pipe_rep_${Math.random().toString(36).slice(2)}`, name: 'repetition',
  status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks: [task] });
const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null, proposeTaskSkill: async () => null };
const runner = () => { const b = new SupervisorBridge(); b.sendMacNotification = () => {};
  return new DAGPipelineRunner(b, 4, { mintRunToken: async () => null }, undefined, skills); };
const entries = p => fs.existsSync(ledger) ? fs.readFileSync(ledger, 'utf8').split('\n').filter(Boolean)
  .map(JSON.parse).filter(e => e.pipeline_id === p.pipelineId) : [];
const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' });
const repo = () => { const d = tmp('rep-repo-'); git(d, 'init', '-q'); git(d, 'commit', '-q', '--allow-empty', '-m', 'one'); return d; };

test('a looping mimo-style worker is killed by the repetition guard and relays to the next model', { timeout: 30000 }, async () => {
  const p = pipeline(llm('looper', { idleTimeoutMinutes: 5 })); // only the repetition guard can stop it
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  assert.strictEqual(p.tasks[0].status, 'completed');
  const lines = entries(p);
  assert.deepStrictEqual(lines.map(e => [e.model, e.outcome]), [['looper', 'stalled'], ['good', 'ok']]);
  assert.match(lines[0].reason, /repetition_loop/);
  assert.strictEqual(lines[0].relay_to, 'a/good');
  const log = p.tasks[0].liveLog.join('\n');
  assert.match(log, /watchdog kill: repetition_loop/);
  assert.match(log, /repeated 6x/);
  assert.match(log, /🔄 \[Relay Failover\] looper stalled \(repetition_loop:/);
});
