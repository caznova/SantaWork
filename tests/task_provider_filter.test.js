// Task provider eligibility through the real spec command, router and runner (fake CLIs on PATH).
//
// fast is plain round-robin (deterministic), normal is a weighted RANDOM draw, so a runner assertion about
// the normal pool is only sharp when a filter leaves exactly one candidate — otherwise it asserts the set
// of models that could have been drawn. The distribution itself is measured in model_router.test.js.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync, spawnSync } = require('child_process');
const { ModelRouter } = require('../mods/claude-mod/dist/supervisor/modelRouter.js');
const { cleanEnv } = require('./helpers/env');

const tmp = prefix => fs.mkdtempSync(path.join(os.tmpdir(), prefix));
const home = tmp('pf-home-');
const root = tmp('pf-root-');
const bin = tmp('pf-bin-');
const runs = path.join(tmp('pf-runs-'), 'runs');
fs.mkdirSync(path.join(root, 'config'));
// the same three models in fast (round-robin) and normal (weighted random); pinned has its own job lists
const rotation = [
  { provider: 'muse', model: 'muse-first', weight: 3 },
  { provider: 'agy', model: 'agy-second', weight: 2 },
  { provider: 'a', model: 'glm-third', weight: 1 },
];
fs.writeFileSync(path.join(root, 'config', 'santawork.json'), JSON.stringify({
  mode_routes: {
    enabled: ['fast', 'pinned'],
    fast: { rotation },
    pinned: {
      default_job: 'general',
      cards: [
        {
          title: 'crit',
          names: [{ name: 'crit' }],
          models: [
            { provider: 'agy', model: 'claude-opus-5-5' },
            { provider: 'a', model: 'gpt-6-astra[1m]' },
          ],
        },
        {
          title: 'general',
          names: [{ name: 'general' }],
          models: rotation.map(({ provider, model }) => ({ provider, model })),
        },
      ],
    },
  },
  engine_policy: { step_timeout_seconds: 60 },
}));
// `relay` fails its FIRST attempt (whatever the draw) via a marker file, so the relay is observable
const failRelayOnce = `case "$SANTA_TASK_ID" in
  relay) if [ ! -f "${runs}.relay-once" ]; then : > "${runs}.relay-once"; exit 1; fi ;;
esac
`;
fs.writeFileSync(path.join(bin, 'muse'), `#!/bin/sh
printf '%s %s\\n' "$SANTA_TASK_ID" "$4" >> "${runs}"
${failRelayOnce}printf '%s\\n' '{"payload_type":"run.terminal.completed","payload":{"terminal":"completed","text":"ok\\n**JOB DONE**"}}'
`, { mode: 0o755 });
fs.writeFileSync(path.join(bin, 'agy'), `#!/bin/sh
if [ "$1" = "models" ]; then
  printf '%s\\n' agy-second-low agy-second-medium agy-second-high claude-opus-5-5-low claude-opus-5-5-medium claude-opus-5-5-high
  exit 0
fi
printf '%s %s\\n' "$SANTA_TASK_ID" "$7" >> "${runs}"
${failRelayOnce}printf '%s\\n' '{"event":"result","result":{"status":"SUCCESS","response":"ok\\n**JOB DONE**"}}'
`, { mode: 0o755 });
fs.writeFileSync(path.join(bin, 'maki'), `#!/bin/sh
m=""; prev=""; for a in "$@"; do [ "$prev" = "--model" ] && m="\${a#9router/}"; m="\${m#a/}"; prev="$a"; done
printf '%s %s\\n' "$SANTA_TASK_ID" "$m" >> "${runs}"
thinking=$(grep 'always_thinking' "$XDG_CONFIG_HOME/maki/init.lua" 2>/dev/null | tr -d ' ')
printf '%s %s %s\\n' "$SANTA_TASK_ID" "$*" "$thinking" >> "${runs}.argv"
${failRelayOnce}printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"ok\\n**JOB DONE**"}'
`, { mode: 0o755 });
const git = (cwd, ...args) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...args], { cwd, encoding: 'utf8' });
const task = (id, extra = {}) => ({ id, type: 'llm_worker', prompt: 'do it', ...extra });
const configPath = path.join(root, 'config', 'santawork.json');
/** Rewrite only the ticks before a run (pools stay put); today's default is fast + normal. */
function setEnabled(enabled) {
  const cfg = JSON.parse(fs.readFileSync(configPath, 'utf8'));
  cfg.mode_routes.enabled = enabled;
  fs.writeFileSync(configPath, JSON.stringify(cfg));
}
function run(tasks, specExtra = {}, enabled = ['fast', 'pinned']) {
  setEnabled(enabled);
  const repo = tmp('pf-repo-');
  git(repo, 'init', '-q'); git(repo, 'commit', '-q', '--allow-empty', '-m', 'init');
  fs.writeFileSync(path.join(repo, 'spec.json'), JSON.stringify({ tasks, ...specExtra }));
  fs.rmSync(runs, { force: true });
  fs.rmSync(`${runs}.argv`, { force: true });
  fs.rmSync(`${runs}.relay-once`, { force: true });
  fs.rmSync(path.join(home, '.santawork', 'pinned-recent-failures.json'), { force: true });
  fs.rmSync(path.join(home, '.santawork', 'pool-fast-default.json'), { force: true });
  // --foreground: these tests assert the blocking contract (final dashboard + stub side effects), not the launch receipt
  const result = spawnSync(process.execPath, [path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'index.js'), 'run', 'spec.json', '--foreground'], {
    cwd: repo, encoding: 'utf8', timeout: 60000,
    env: cleanEnv({ HOME: home, SANTACLAUDE_ROOT: root, PATH: `${bin}:${process.env.PATH}`,
      SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1' }),
  });
  assert.ifError(result.error);
  const lines = fs.existsSync(runs) ? fs.readFileSync(runs, 'utf8').trim().split('\n').filter(Boolean) : [];
  const folder = path.join(home, '.santawork', 'pipelines');
  const snapshots = fs.existsSync(folder) ? fs.readdirSync(folder).map(file => path.join(folder, file)) : [];
  const latest = snapshots.sort((a, b) => fs.statSync(b).mtimeMs - fs.statSync(a).mtimeMs)[0];
  const logs = latest ? Object.fromEntries(JSON.parse(fs.readFileSync(latest, 'utf8')).tasks.map(t => [t.id, t.live_log])) : {};
  return { output: result.stdout + result.stderr, lines, logs };
}

test('excludeProviders skips muse on the fast pool; a pinned task limited to muse still gets muse', () => {
  // `filtered` explicitly runs on fast (round-robin): muse is next but excluded → agy-second.
  // `plain` draws from pinned (default_job general); allowProviders: muse leaves exactly one candidate.
  const { output, lines } = run([task('filtered', { mode: 'fast', excludeProviders: ['muse'] }),
                                 task('plain', { dependsOn: ['filtered'], allowProviders: ['muse'] })]);
  assert.match(output, /all tasks passed/);
  assert.deepStrictEqual(lines, ['filtered agy-second-low', 'plain muse-first']);
  assert.match(output, /Pool: fast \(task mode in spec\).*excludeProviders: muse/);
});

test('needs main-checkout and sockets automatically exclude muse, but 9router does not', () => {
  for (const need of ['main-checkout', 'sockets']) {
    const { output, lines, logs } = run([task('critical', { needs: [need] })]);
    assert.match(output, /all tasks passed/);
    assert.strictEqual(lines.length, 1);
    assert.match(lines[0], /^critical (agy-second-medium|glm-third)$/);
    assert.doesNotMatch(lines[0], /muse/);
    assert.match(logs.critical.join('\n'), new RegExp(`pool: pinned — muse excluded \\(needs ${need}\\)`));
    assert.match(output, new RegExp(`Pool: pinned, job general \\(default\\).*needs: ${need}`));
  }
  const { providerEligible } = require('../mods/claude-mod/dist/supervisor/taskProviders.js');
  assert.strictEqual(providerEligible({ needs: ['9router'] }, { provider: 'muse' }), true);
  assert.strictEqual(providerEligible({ needs: ['main-checkout'] }, { provider: 'muse' }), false);
});

test('relay skips excluded providers after failure', () => {
  const { output, lines, logs } = run([task('relay', { allowProviders: ['agy', 'a'], excludeProviders: ['muse'] })]);
  assert.match(output, /all tasks passed/);
  assert.deepStrictEqual([...lines].sort(), ['relay agy-second-medium', 'relay glm-third']);
  assert.strictEqual(new Set(lines.map(l => l.split(' ')[1])).size, 2);
  assert.match(logs.relay.join('\n'), /handing off to (agy-second|glm-third)/);
  assert.match(output, /allowProviders: agy, a/);
});

test('all-excluded pool fails fast without spawning a CLI', () => {
  const { output, lines } = run([task('blocked', { excludeProviders: ['muse', 'agy', 'a'] })]);
  assert.match(output, /No eligible model in pinned pool/);
  assert.match(output, /some tasks failed/);
  assert.deepStrictEqual(lines, []);
});

test('provider filters apply to pinned picks; no eligible pinned model fails fast (no fallback pool)', () => {
  const PIN = ['fast', 'pinned'];
  const plain = run([task('crit', { mode: 'pinned', job: 'crit', effort: 'high' })], {}, PIN);
  assert.match(plain.output, /all tasks passed/);
  assert.strictEqual(plain.lines.length, 1);
  assert.ok(['crit claude-opus-5-5-high', 'crit gpt-6-astra[1m]'].includes(plain.lines[0]));
  const noAgy = run([task('crit', { mode: 'pinned', job: 'crit', effort: 'high', excludeProviders: ['agy'] })], {}, PIN);
  assert.match(noAgy.output, /all tasks passed/);
  assert.deepStrictEqual(noAgy.lines, ['crit gpt-6-astra[1m]']);
  assert.match(noAgy.logs.crit.join('\n'), /→ a\/gpt-6-astra\[1m\] \(effort: high \(spec\), pool: pinned, job crit \(card crit\)/);
  // and the maki worker is actually launched with that model and effort in its generated init.lua
  assert.match(fs.readFileSync(`${runs}.argv`, 'utf8'), /^crit --print .* --model 9router\/gpt-6-astra\[1m\] .* always_thinking="high",$/m);
  // muse is in fast but not in pinned crit card: the task must fail, not borrow a muse model from another pool
  const museOnly = run([task('crit', { mode: 'pinned', job: 'crit', allowProviders: ['muse'] })], {}, PIN);
  assert.match(museOnly.output, /No eligible model in pinned pool \(job crit, card crit\)/);
  assert.match(museOnly.output, /some tasks failed/);
  assert.deepStrictEqual(museOnly.lines, []);
});

test('a pinned relay takes the other model of the same job (and the job is spent after that)', () => {
  // The marker fails the first attempt, whichever model the random draw selected.
  const { output, lines, logs } = run([task('relay', { mode: 'pinned', job: 'crit', effort: 'high' })], {}, ['fast', 'pinned']);
  assert.match(output, /all tasks passed/);
  assert.deepStrictEqual([...lines].sort(), ['relay claude-opus-5-5-high', 'relay gpt-6-astra[1m]']);
  assert.ok(logs.relay.join('\n').includes(`handing off to ${lines[1].split(' ')[1].replace(/-high$/, '')}`));
  // a second failure would exhaust the job — see swarm_mode.test.js for that path
  assert.ok(!/no untried model left/.test(logs.relay.join('\n')));
});

test('fast round-robin hands out equal turns in config order across a chain of fast tasks', () => {
  // a dependsOn chain runs one task at a time, so the persisted cursor cannot interleave; spec "mode":
  // "fast" puts all four on the fast pool, whose rotation is exactly the three entries above
  const { output, lines } = run([task('t1'), task('t2', { dependsOn: ['t1'] }), task('t3', { dependsOn: ['t2'] }),
                                 task('t4', { dependsOn: ['t3'] })], { mode: 'fast' });
  assert.match(output, /all tasks passed/);
  assert.deepStrictEqual(lines.map(l => l.split(' ')[1]), ['muse-first', 'agy-second-low', 'glm-third', 'muse-first']);
});

test('a filtered pinned draw is stateless: it excludes filtered providers without moving unfiltered picks', () => {
  const state = tmp('pf-state-');
  const models = [
    { provider: 'muse', model: 'm' },
    { provider: 'agy', model: 'g' },
    { provider: 'a', model: 'x' },
  ];
  const configFile = path.join(state, 'pinned.json');
  fs.writeFileSync(configFile, JSON.stringify({
    mode_routes: { pinned: { default_job: 'general', cards: [{ title: 'general', names: [{ name: 'general' }], models }] } },
  }));
  let seed = 99;
  const w = new ModelRouter(configFile, state, { rng: () => ((seed = (seed * 1664525 + 1013904223) >>> 0) / 2 ** 32) });
  const noMuse = badge => badge.provider !== 'muse';
  const counts = {};
  for (let i = 0; i < 600; i++) { const m = w.next('pinned', 'p', noMuse, 'general').model; counts[m] = (counts[m] || 0) + 1; }
  assert.strictEqual(counts.m, undefined);
  assert.deepStrictEqual(Object.keys(counts).sort(), ['g', 'x']);
  assert.ok(['m', 'g', 'x'].includes(w.next('pinned', 'p', undefined, 'general').model));
});

test('spec rejects unknown providers and needs before spawning workers', () => {
  for (const extra of [{ excludeProviders: ['bogus'] }, { allowProviders: ['muse', 'other'] },
                       { needs: ['main-chekout'] }, { allowProviders: 'agy' }]) {
    const { output, lines } = run([task('invalid', extra)]);
    assert.match(output, /invalid (excludeProviders|allowProviders|needs)/);
    assert.deepStrictEqual(lines, []);
  }
});

test('a pinned muse task cannot bypass its declared capability requirement', () => {
  const { output, lines } = run([task('pinned', { provider: 'muse', model: 'muse-first', needs: ['main-checkout'] })]);
  assert.match(output, /pinned.*muse.*(ineligible|excluded)/i);
  assert.deepStrictEqual(lines, []);
});
