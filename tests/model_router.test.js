// ModelRouter's three pick rules, through the real dist module (no copies of the logic):
//   fast   → plain round-robin over the eligible entries in config order (any `weight` key is ignored),
//            cursor persisted per scope so a fresh router continues the rotation
//   normal → every pick is a weighted RANDOM draw, P = weight / sum over the eligible unbenched entries;
//            the RNG is injectable so a test can measure the distribution
//   pinned → uniform random per job card, avoiding recent failures across tasks; relays draw without
//            replacement from the SAME card, returning null when exhausted (never another pool)
// Plus the pool edits saved by the dashboard must reach a long-running router (dirty-cache on config mtime).
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { ModelRouter, DEFAULT_ENABLED, MODE_PRIORITY, JOB_NAME_RE, PINNED_RECENT_FAILURE_TTL_MS } = require('../mods/claude-mod/dist/supervisor/modelRouter.js');
const { providerEligible } = require('../mods/claude-mod/dist/supervisor/taskProviders.js');

const tmp = p => fs.mkdtempSync(path.join(os.tmpdir(), p));
const write = (dir, cfg) => {
  const file = path.join(dir, 'santaclaude.json');
  fs.writeFileSync(file, JSON.stringify(cfg));
  return file;
};
const cfg = fast => ({ mode_routes: { fast: { rotation: fast } }, shared_pool: { rotation: fast } });

/** Deterministic uniform [0,1) so a weighted draw can be measured instead of flaked on. */
function lcg(seed) {
  let s = seed >>> 0;
  return () => { s = (s * 1664525 + 1013904223) >>> 0; return s / 2 ** 32; };
}

test('router picks up a config edit without being recreated', () => {
  const dir = tmp('mr-');
  const file = write(dir, cfg([{ model: 'alpha', weight: 1 }]));
  const r = new ModelRouter(file, dir);
  assert.deepStrictEqual(r.pool('fast').map(m => m.model), ['alpha']);
  fs.writeFileSync(file, JSON.stringify(cfg([{ model: 'beta', weight: 3 }, { model: 'gamma', weight: 1 }])));
  const t = new Date(Date.now() + 5000); fs.utimesSync(file, t, t);  // guarantee a different mtime
  assert.deepStrictEqual(r.pool('fast').map(m => m.model), ['beta', 'gamma']);
  assert.strictEqual(r.next('fast', 'x').model, 'beta');  // config order, not the weight, decides the first turn
});

test('legacy gateway prefixes normalize to provider a and obey provider filters', () => {
  const dir = tmp('mr-');
  const file = write(dir, cfg([{ provider: 'glm', model: 'glm-5.3-flash', weight: 1 }]));
  const badge = new ModelRouter(file, dir).pool('fast')[0];
  assert.strictEqual(badge.provider, 'a');
  assert.strictEqual(providerEligible({ allowProviders: ['a'] }, badge), true);
  assert.strictEqual(providerEligible({ excludeProviders: ['a'] }, badge), false);
});

test('claude-* gateway models are skipped by the default Claude harness', () => {
  const dir = tmp('mr-');
  const file = write(dir, cfg([{ model: 'claude-opus-5-5' }, { model: 'glm-5.3-flash' }]));
  assert.deepStrictEqual(new ModelRouter(file, dir).pool('fast').map(m => m.model), ['glm-5.3-flash']);
});

test('gateway models follow live backend changes in every pool, including relays', t => {
  const dir = tmp('mr-cli-');
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const pi = path.join(dir, 'pi');
  fs.writeFileSync(pi, '#!/bin/sh\n', { mode: 0o700 });
  const models = ['claude-one', 'cc/claude-two', 'anthropic/three', 'vercel/anthropic/four', 'other'];
  const rotation = models.map(model => ({ provider: 'a', model }));
  const config = cfg(rotation);
  config.mode_routes.pinned = { cards: [{ names: ['review'], models: rotation }] };
  config.engine_policy = { default_cli: 'pi' };
  const file = write(dir, config);
  const router = new ModelRouter(file, dir, { env: { SANTA_PI_BIN: pi }, rng: () => 0 });
  for (const [i, cli] of ['pi', 'claude', 'pi'].entries()) {
    config.engine_policy.default_cli = cli;
    write(dir, config);
    fs.utimesSync(file, 100 + i, 100 + i);
    const expected = cli === 'pi' ? models : ['other'];
    for (const [mode, scope] of [['fast', 'fast pool'], ['pinned', 'pinned card "review"']]) {
      assert.deepStrictEqual(router.pool(mode, 'review').map(m => m.model), expected);
      let pick = router.next(mode, `run-${i}`, undefined, 'review');
      const tried = new Set();
      for (const model of expected) {
        assert.strictEqual(pick.model, model);
        tried.add(model);
        pick = router.failover(mode, pick, tried, undefined, 'review');
      }
      assert.strictEqual(pick, null);
      for (const model of models.slice(0, -1)) {
        assert.strictEqual(router.warnings().some(w => w.includes(`skipped a/${model} in ${scope}`)), cli === 'claude');
      }
    }
  }
});

// ---------------------------------------------------------------- fast: plain round-robin

test('fast is plain round-robin: equal turns over k*n picks, in config order, ignoring any weight key', () => {
  const dir = tmp('mr-');
  const file = write(dir, cfg([
    { provider: 'a', model: 'one', weight: 80 },   // weight is ignored on purpose
    { provider: 'a', model: 'two', weight: 10 },
    { provider: 'a', model: 'three', weight: 10 },
  ]));
  const r = new ModelRouter(file, dir);
  assert.deepStrictEqual(r.weights('fast'), [1, 1, 1]);
  const counts = {};
  const order = [];
  for (let i = 0; i < 30; i++) {            // k*n with n = 3
    const m = r.next('fast', 'rr').model;
    counts[m] = (counts[m] || 0) + 1;
    order.push(m);
  }
  assert.deepStrictEqual(counts, { one: 10, two: 10, three: 10 });
  assert.deepStrictEqual(order.slice(0, 6), ['one', 'two', 'three', 'one', 'two', 'three']);
  assert.strictEqual(r.peek('fast', 'rr').model, 'one');   // cursor wrapped back to the top
});

test("fast's turn cursor is persisted per scope, so a fresh router continues the same rotation", () => {
  const dir = tmp('mr-');
  const file = write(dir, cfg([{ model: 'a1' }, { model: 'a2' }, { model: 'a3' }]));
  const first = new ModelRouter(file, dir);
  assert.deepStrictEqual([first.next('fast', 'p').model, first.next('fast', 'p').model], ['a1', 'a2']);
  // a new process (plugin invocation) with the same state dir picks up where the last one left off
  const second = new ModelRouter(file, dir);
  assert.strictEqual(second.peek('fast', 'p').model, 'a3');
  assert.strictEqual(second.next('fast', 'p').model, 'a3');
  // scopes do not share a cursor
  assert.strictEqual(second.next('fast', 'other').model, 'a1');
});

test('fast rotates only its own eligible subset and skips benched entries', () => {
  const dir = tmp('mr-');
  const file = write(dir, cfg([{ model: 'a1' }, { model: 'a2' }, { model: 'a3' }]));
  const r = new ModelRouter(file, dir);
  const onlyA2 = m => m.model === 'a2';
  assert.deepStrictEqual([r.next('fast', 'f', onlyA2).model, r.next('fast', 'f', onlyA2).model], ['a2', 'a2']);
  r.cooldowns.bench({ provider: 'a', model: 'a1', effort: 'low', backend: '9router' }, Date.now() + 60_000, 'limit');
  assert.deepStrictEqual(r.pool('fast').map(m => m.model), ['a2', 'a3']);
  assert.deepStrictEqual([r.next('fast', 'g').model, r.next('fast', 'g').model], ['a2', 'a3']);
});

// ---------------------------------------------------------------- fast: configurable effort

test('fast effort defaults to low, accepts low|medium|high, and warns on invalid values', () => {
  const dir = tmp('mr-fe-');
  const rDefault = new ModelRouter(write(dir, { mode_routes: { fast: { rotation: [{ provider: 'a', model: 'm1' }] } } }), dir);
  assert.strictEqual(rDefault.fastEffort(), 'low');
  assert.strictEqual(rDefault.pool('fast')[0].effort, 'low');

  const dir2 = tmp('mr-fe2-');
  const rMed = new ModelRouter(write(dir2, { mode_routes: { fast: { effort: 'medium', rotation: [{ provider: 'a', model: 'm1' }] } } }), dir2);
  assert.strictEqual(rMed.fastEffort(), 'medium');
  assert.strictEqual(rMed.pool('fast')[0].effort, 'medium');
  assert.deepStrictEqual(rMed.warnings(), []);

  const dir3 = tmp('mr-fe3-');
  const rBad = new ModelRouter(write(dir3, { mode_routes: { fast: { effort: 'ultra', rotation: [{ provider: 'a', model: 'm1' }] } } }), dir3);
  assert.strictEqual(rBad.fastEffort(), 'low');
  assert.ok(rBad.warnings().some(w => w.includes('mode_routes.fast.effort ("ultra") invalid')));
});

// ---------------------------------------------------------------- pinned: job cards + legacy jobs map

const pinnedCards = [
  {
    title: 'Root Cause',
    description: 'Card description for rca',
    names: [
      { name: 'rca', description: 'Find root cause with evidence' },
      { name: 'flaky-test' }, // falls back to card description
    ],
    models: [
      { provider: 'agy', model: 'claude-opus-5-5-high', effort: 'high' },
      { provider: 'agy', model: 'gemini-4-argon-high', effort: 'high' },
    ],
  },
  {
    title: 'Code Review',
    names: [
      { name: 'review' }, // no name or card description → falls back to name
      { name: 'triage-findings', description: 'Triage review findings' },
    ],
    models: [
      { provider: 'a', model: 'gpt-6-sol[1m]' },
      { provider: 'agy', model: 'claude-opus-5-5-high', effort: 'high' },
      { provider: 'agy', model: 'claude-opus-5-5-medium', effort: 'medium' }, // duplicate base inside one card → collapsed
      { provider: 'a', model: 'gpt-6-sol[1m]', effort: 'high' },              // duplicate inside one card → collapsed
    ],
  },
  {
    title: 'Empty Models',
    names: [{ name: 'empty' }],
    models: [],
  },
];
const pinnedCfg = extra => ({ mode_routes: { fast: { rotation: [{ provider: 'a', model: 'fast-x' }] },
  pinned: { default_job: 'rca', cards: pinnedCards, ...extra } },
  shared_pool: { rotation: [{ provider: 'a', model: 'normal-x', weight: 1 }] } });

test('pinned cards: two names in one card share its base-model candidates, and variant duplicates collapse with warning', () => {
  const dir = tmp('mr-');
  const r = new ModelRouter(write(dir, pinnedCfg()), dir);
  const pc = r.pinnedConfig();
  assert.deepStrictEqual(pc.jobs, ['rca', 'flaky-test', 'review', 'triage-findings', 'empty']);
  assert.strictEqual(pc.defaultJob, 'rca');
  assert.strictEqual(pc.jev, false);
  // option text = name.description || card.description || name
  assert.deepStrictEqual(pc.descriptions, {
    rca: 'Find root cause with evidence',
    'flaky-test': 'Card description for rca',
    review: 'review',
    'triage-findings': 'Triage review findings',
    empty: 'empty',
  });
  assert.deepStrictEqual(pc.nameToCard, {
    rca: 'Root Cause',
    'flaky-test': 'Root Cause',
    review: 'Code Review',
    'triage-findings': 'Code Review',
    empty: 'Empty Models',
  });
  // both names in card 0 resolve to the same stripped base model list
  assert.deepStrictEqual(r.allPool('pinned', 'rca').map(m => m.model), ['claude-opus-5-5', 'gemini-4-argon']);
  assert.deepStrictEqual(r.allPool('pinned', 'flaky-test').map(m => m.model), ['claude-opus-5-5', 'gemini-4-argon']);
  // both names in card 1 resolve to the collapsed list (opus-high + opus-medium collapsed to one claude-opus-5-5)
  assert.deepStrictEqual(r.allPool('pinned', 'review').map(m => m.model), ['gpt-6-sol[1m]', 'claude-opus-5-5']);
  assert.deepStrictEqual(r.allPool('pinned', 'triage-findings').map(m => m.model), ['gpt-6-sol[1m]', 'claude-opus-5-5']);
  assert.ok(r.warnings().some(w => w.includes('collapsed duplicate model agy/claude-opus-5-5 in pinned card "Code Review"')));
  assert.ok(r.warnings().some(w => w.includes('collapsed duplicate model a/gpt-6-sol[1m] in pinned card "Code Review"')));
  assert.ok(r.warnings().some(w => w.includes('pinned card "Empty Models" has no models')));
  // Random within the card — no turn state, no weights, no predictable peek.
  assert.deepStrictEqual(r.weights('pinned', 'rca'), [1, 1]);
  assert.strictEqual(r.peek('pinned', 'p', 'rca'), null);
  for (const job of ['rca', 'flaky-test', 'review']) {
    const picked = r.next('pinned', 'p', undefined, job);
    assert.ok(r.allPool('pinned', job).some(m => m.model === picked.model));
  }
  assert.strictEqual(r.next('pinned', 'p', undefined, 'empty'), null);
  assert.strictEqual(r.next('pinned', 'p', undefined, 'no-such-job'), null);
  assert.ok(!fs.existsSync(path.join(dir, 'pool-pinned-p.json')));
  assert.strictEqual(r.next('fast', 'p').model, 'fast-x');
});

test('pinned relay takes the other model of the SAME card (even via an alias) and stops when exhausted', () => {
  const dir = tmp('mr-');
  const r = new ModelRouter(write(dir, pinnedCfg()), dir);
  const first = r.next('pinned', 'p', undefined, 'flaky-test');
  const second = r.failover('pinned', first, new Set([first.model]), () => true, 'flaky-test');
  assert.deepStrictEqual([first.model, second.model].sort(), ['claude-opus-5-5', 'gemini-4-argon']);
  // the card is spent: nothing left, and no borrowing from fast/normal or another card
  assert.strictEqual(r.failover('pinned', second, new Set([first.model, second.model]), () => true, 'flaky-test'), null);
  assert.ok(['claude-opus-5-5', 'gemini-4-argon'].includes(r.next('pinned', 'p', undefined, 'rca').model));
  const reviewFirst = r.next('pinned', 'p', undefined, 'triage-findings');
  const reviewSecond = r.failover('pinned', reviewFirst, new Set([reviewFirst.model]), () => true, 'triage-findings');
  assert.deepStrictEqual([reviewFirst.model, reviewSecond.model].sort(), ['claude-opus-5-5', 'gpt-6-sol[1m]']);
  assert.strictEqual(r.failover('pinned', reviewSecond, new Set([reviewFirst.model, reviewSecond.model]), () => true, 'triage-findings'), null);
});

function failureFixture(t, policy = {}) {
  const dir = tmp('mr-fail-');
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const models = ['one', 'two', 'three'].map((model, i) => ({ provider: 'agy', model, weight: 10 ** i }));
  const config = { engine_policy: policy, mode_routes: { fast: { rotation: models }, pinned: { cards: [
    { names: ['job'], models }, { names: ['solo'], models: [models[0]] },
  ] } }, shared_pool: { rotation: models } };
  const file = write(dir, config);
  const r = new ModelRouter(file, dir, { rng: lcg(20261130) });
  return { dir, file, r, models, recentFile: path.join(dir, 'pinned-recent-failures.json') };
}

test('pinned uniform random ignores weights: 9000 draws within 3pp; relays draw without replacement', t => {
  const { r } = failureFixture(t);
  const counts = { one: 0, two: 0, three: 0 };
  for (let i = 0; i < 9000; i++) counts[r.next('pinned', 'p', undefined, 'job').model]++;
  for (const count of Object.values(counts)) assert.ok(Math.abs(count / 9000 - 1 / 3) <= 0.03);
  assert.strictEqual(r.peek('pinned', 'p', 'job'), null);
  const relayCounts = { two: 0, three: 0 };
  for (let i = 0; i < 1000; i++) {
    let current = r.allPool('pinned', 'job')[0];
    const tried = new Set([current.model]);
    current = r.failover('pinned', current, tried, undefined, 'job');
    relayCounts[current.model]++;
    tried.add(current.model);
    current = r.failover('pinned', current, tried, undefined, 'job');
    assert.ok(!tried.has(current.model));
    tried.add(current.model);
    assert.strictEqual(tried.size, 3);
    assert.strictEqual(r.failover('pinned', current, tried, undefined, 'job'), null);
  }
  for (const count of Object.values(relayCounts)) assert.ok(Math.abs(count / 1000 - 0.5) < 0.05);
});

test('recent failures normalize base keys, skip next/relay, preserve singletons and leave other pools unchanged', t => {
  const { r, models, recentFile, dir } = failureFixture(t);
  const now = Date.now();
  r.recordPinnedFailure({ provider: 'agy', model: 'one-high' }, now);
  r.recordPinnedFailure('agy/two', now);
  assert.deepStrictEqual(r.recentPinnedFailures(now), { 'agy/one': now, 'agy/two': now });
  assert.deepStrictEqual(JSON.parse(fs.readFileSync(recentFile, 'utf8')), { v: 1, models: { 'agy/one': now, 'agy/two': now } });
  for (let i = 0; i < 20; i++) {
    assert.strictEqual(r.next('pinned', 'p', undefined, 'job').model, 'three');
    assert.strictEqual(r.failover('pinned', models[0], new Set(['one']), undefined, 'job').model, 'three');
  }
  assert.strictEqual(r.next('pinned', 'p', undefined, 'solo').model, 'one');
  assert.strictEqual(r.failover('pinned', models[0], new Set(['one']), undefined, 'solo'), null);
  assert.strictEqual(r.next('fast').model, 'one');
  r.setRng(() => 0);
  assert.strictEqual(r.next('normal').model, 'one');
  assert.ok(!fs.existsSync(path.join(dir, 'model-cooldowns.json')));
  r.clearPinnedFailure({ provider: 'agy', model: 'one-low' }, now);
  assert.strictEqual(r.next('pinned', 'p', undefined, 'job').model, 'one');
  assert.deepStrictEqual(r.recentPinnedFailures(now), { 'agy/two': now });
  const before = fs.statSync(recentFile);
  r.clearPinnedFailure('absent', now);
  assert.strictEqual(fs.statSync(recentFile).ino, before.ino, 'absent clear must not write');
  r.recordPinnedFailure({ model: 'default-provider' }, now);
  assert.strictEqual(r.recentPinnedFailures(now)['a/default-provider'], now);
});

test('all-failed fallback excludes latest timestamps, draws uniformly among older ones, and handles ties', t => {
  const { r, models } = failureFixture(t);
  const now = Date.now();
  models.forEach((m, i) => r.recordPinnedFailure(m, now - 3 + i));
  const counts = { one: 0, two: 0 };
  for (let i = 0; i < 1000; i++) counts[r.pickPinnedCandidate(models, now).model]++;
  assert.deepStrictEqual(Object.keys(counts), ['one', 'two']);
  for (const count of Object.values(counts)) assert.ok(Math.abs(count / 1000 - 0.5) < 0.05);
  models.forEach(m => r.recordPinnedFailure(m, now));
  for (const [rng, expected] of [[-1, 'one'], [1, 'three'], [0.5, 'two']]) {
    r.setRng(() => rng);
    assert.strictEqual(r.pickPinnedCandidate(models, now).model, expected);
  }
});

test('recent failures persist, merge fresh disk mutations, detect same-ms atomic renames and return copies', t => {
  const { r, dir, file, recentFile } = failureFixture(t);
  const now = Date.now();
  const other = new ModelRouter(file, dir);
  assert.deepStrictEqual(other.recentPinnedFailures(now), {});
  r.recordPinnedFailure('agy/one', now);
  assert.deepStrictEqual(other.recentPinnedFailures(now), { 'agy/one': now });
  other.recordPinnedFailure('agy/two', now);
  r.recordPinnedFailure('agy/three', now);
  other.clearPinnedFailure('agy/two', now);
  assert.deepStrictEqual(new ModelRouter(file, dir).recentPinnedFailures(now), { 'agy/one': now, 'agy/three': now });
  const stamp = new Date(1700000000000);
  fs.writeFileSync(recentFile, JSON.stringify({ v: 1, models: { 'agy/one': now } }));
  fs.utimesSync(recentFile, stamp, stamp);
  assert.deepStrictEqual(r.recentPinnedFailures(now), { 'agy/one': now });
  const replacement = `${recentFile}.replacement`;
  fs.writeFileSync(replacement, JSON.stringify({ v: 1, models: { 'agy/two': now } }));
  fs.utimesSync(replacement, stamp, stamp);
  fs.renameSync(replacement, recentFile);
  assert.deepStrictEqual(r.recentPinnedFailures(now), { 'agy/two': now });
  const copy = r.recentPinnedFailures(now); copy['agy/one'] = now;
  assert.deepStrictEqual(r.recentPinnedFailures(now), { 'agy/two': now });
});

test('recent failures expire at TTL and are pruned on writes; positive finite numeric override only', t => {
  assert.strictEqual(PINNED_RECENT_FAILURE_TTL_MS, 600000);
  for (const override of [undefined, 0, -1, '2', null, 0.5]) {
    const { r, recentFile } = failureFixture(t, { pinned_failure_avoid_minutes: override });
    const ttl = override === 0.5 ? 30000 : PINNED_RECENT_FAILURE_TTL_MS;
    const now = Date.now();
    r.recordPinnedFailure('agy/one', now);
    assert.deepStrictEqual(r.recentPinnedFailures(now + ttl - 1), { 'agy/one': now });
    assert.deepStrictEqual(r.recentPinnedFailures(now + ttl), {});
    r.recordPinnedFailure('agy/two', now + ttl);
    assert.deepStrictEqual(JSON.parse(fs.readFileSync(recentFile, 'utf8')).models, { 'agy/two': now + ttl });
    r.clearPinnedFailure('agy/two', now + ttl);
    assert.deepStrictEqual(r.recentPinnedFailures(now + ttl), {});
  }
});

test('live TTL edits invalidate the failure cache and re-evaluate disk timestamps', t => {
  const { r, file } = failureFixture(t, { pinned_failure_avoid_minutes: 1 });
  const now = Date.now();
  r.recordPinnedFailure('agy/one', now - 120000);
  assert.deepStrictEqual(r.recentPinnedFailures(now), {});
  const config = JSON.parse(fs.readFileSync(file, 'utf8'));
  config.engine_policy.pinned_failure_avoid_minutes = 10;
  fs.writeFileSync(file, JSON.stringify(config));
  fs.utimesSync(file, new Date(now + 5000), new Date(now + 5000));
  assert.deepStrictEqual(r.recentPinnedFailures(now), { 'agy/one': now - 120000 });
});

test('recent failures tolerate corrupt/missing files and invalid entries; active cooldowns remain independent', t => {
  const { r, recentFile, models, dir } = failureFixture(t);
  const now = Date.now();
  for (const raw of ['{broken', 'null', '{"v":2,"models":{}}', '{"v":1,"models":[]}', '{"v":1,"models":{"agy/one":"bad"}}']) {
    fs.writeFileSync(recentFile, raw);
    assert.deepStrictEqual(r.recentPinnedFailures(now), {});
  }
  r.recordPinnedFailure(models[0], now);
  r.cooldowns.bench(models[1], now + 60000, 'quota');
  assert.strictEqual(r.next('pinned', 'p', undefined, 'job').model, 'three');
  const cooldownFile = path.join(dir, 'model-cooldowns.json');
  const cooldownContents = fs.readFileSync(cooldownFile, 'utf8');
  r.clearPinnedFailure(models[0], now);
  assert.strictEqual(fs.readFileSync(cooldownFile, 'utf8'), cooldownContents);
  r.setRng(() => 0);
  assert.strictEqual(r.next('pinned', 'p', undefined, 'job').model, 'one');
  fs.rmSync(recentFile);
  assert.deepStrictEqual(r.recentPinnedFailures(now), {});
});

test('pinned honours provider filters and never falls back to another pool', () => {
  const dir = tmp('mr-');
  const r = new ModelRouter(write(dir, pinnedCfg()), dir);
  const noAgy = b => b.provider !== 'agy';
  assert.strictEqual(r.next('pinned', 'p', noAgy, 'rca'), null);      // both rca entries are agy
  assert.strictEqual(r.next('pinned', 'p', noAgy, 'review').model, 'gpt-6-sol[1m]');
  // an empty pinned pool stays empty (unlike normal, which falls back to fast)
  const empty = new ModelRouter(write(tmp('mr-'), { mode_routes: { fast: { rotation: [{ model: 'only-fast' }] } } }), tmp('mr-'));
  assert.deepStrictEqual(empty.pool('pinned'), []);
  assert.strictEqual(empty.next('pinned', 'e'), null);
  assert.deepStrictEqual(empty.pool('normal').map(m => m.model), ['only-fast']);
  assert.deepStrictEqual(empty.pool('pinned', 'rca'), []);
});

test('legacy jobs map (+ job_descriptions) still loads as one card per job, and duplicate names across cards warn with first card winning', () => {
  const dir = tmp('mr-');
  const r = new ModelRouter(write(dir, { mode_routes: { pinned: {
    default_job: 'gone',
    job_descriptions: { rca: 'x'.repeat(400), 'Bad Name': 'nope', missing: 'left out' },
    jobs: { rca: [{ provider: 'agy', model: 'gemini-4-argon-high' }], 'Bad Name': [{ model: 'nope' }], ok_job: [{ model: 'k' }], zz: [{ model: 'n' }] },
  } } }), dir);
  const pc = r.pinnedConfig();
  assert.deepStrictEqual(pc.jobs, ['rca', 'ok_job', 'zz']);     // "Bad Name" is dropped by JOB_NAME_RE
  assert.strictEqual(pc.defaultJob, null);                     // "gone" is not a configured job
  assert.strictEqual(pc.descriptions.rca.length, 300);
  // legacy jobs without a description fall back to the job name for Jev option text
  assert.deepStrictEqual(pc.descriptions, { rca: 'x'.repeat(300), ok_job: 'ok_job', zz: 'zz' });
  assert.strictEqual(pc.cards.length, 3);
  assert.strictEqual(r.allPool('pinned', 'rca')[0].model, 'gemini-4-argon');
  for (const ok of ['rca', 'money-data-path', 'unity_client', 'a', '1', 'x'.repeat(32)]) assert.ok(JOB_NAME_RE.test(ok), ok);
  for (const bad of ['', 'Bad Name', '-lead', '_lead', 'x'.repeat(33), 'sp ace']) assert.ok(!JOB_NAME_RE.test(bad), bad);

  // Duplicate name across cards: warning emitted, FIRST card wins
  const dupDir = tmp('mr-dup-');
  const dupRouter = new ModelRouter(write(dupDir, {
    mode_routes: {
      pinned: {
        cards: [
          { title: 'First Card', names: [{ name: 'shared-name' }], models: [{ provider: 'a', model: 'first-model' }] },
          { title: 'Second Card', names: [{ name: 'shared-name' }, { name: 'other-name' }], models: [{ provider: 'a', model: 'second-model' }] },
        ],
      },
    },
  }), dupDir);
  assert.strictEqual(dupRouter.next('pinned', 'p', undefined, 'shared-name').model, 'first-model');
  assert.strictEqual(dupRouter.cardForJob('shared-name').label, 'First Card');
  assert.deepStrictEqual(dupRouter.pinnedConfig().duplicateNames, ['shared-name']);
  assert.ok(dupRouter.warnings().some(w => w.includes('duplicate job name "shared-name"') && w.includes('first card "First Card" wins')));
});

test('suffix strip + variant collapse + effort rules on load across fast and pinned (including default_boss)', () => {
  const dir = tmp('mr-eff-');
  const r = new ModelRouter(write(dir, {
    mode_routes: {
      fast: {
        effort: 'high',
        rotation: [
          { provider: 'agy', model: 'gemini-4-argon-high', effort: 'high' },
          { provider: 'agy', model: 'gemini-4-argon-low', effort: 'low' },
          { provider: 'muse', model: 'muse-wonder-1.0-xhigh', effort: 'xhigh' },
        ],
      },
      pinned: {
        default_boss: 'snippet-code',
        cards: [{
          names: [{ name: 'snippet-code' }, { name: 'pseudo-code' }],
          models: [
            { provider: 'agy', model: 'claude-opus-5-5-high', effort: 'high' },
            { provider: 'agy', model: 'claude-opus-5-5-medium', effort: 'medium' },
          ],
        }],
      },
    },
  }), dir);
  assert.strictEqual(r.fastEffort(), 'high');
  assert.deepStrictEqual(r.pool('fast').map(m => [m.provider, m.model, m.effort]), [
    ['agy', 'gemini-4-argon', 'high'],
    ['muse', 'muse-wonder-1.0', 'high'],
  ]);
  assert.deepStrictEqual(r.pool('pinned', 'snippet-code').map(m => [m.provider, m.model]), [['agy', 'claude-opus-5-5']]);
  assert.strictEqual(r.cardForJob('snippet-code').label, 'snippet-code'); // no title → first name is the card label
  assert.strictEqual(r.pinnedConfig().defaultBoss, 'snippet-code');
  assert.strictEqual(r.cardForLabel('snippet-code')?.label, 'snippet-code');
  const warns = r.warnings();
  assert.ok(warns.some(w => w.includes('collapsed duplicate model agy/gemini-4-argon in fast pool')));
  assert.ok(warns.some(w => w.includes('collapsed duplicate model agy/claude-opus-5-5 in pinned card "snippet-code"')));
});

test('pinned example fixture has 6 cards, 30 names, base model ids, and no load warnings', () => {
  const repoCfg = path.join(__dirname, '..', 'config', 'santaclaude-example.json');
  const seed = JSON.parse(fs.readFileSync(repoCfg, 'utf8'));
  seed.mode_routes.pinned.jev = false;
  const r = new ModelRouter(write(tmp('mr-seed-'), seed), tmp('mr-seed-state-'));
  const pc = r.pinnedConfig();
  assert.strictEqual(pc.cards.length, 6);
  assert.strictEqual(pc.jobs.length, 30);
  assert.strictEqual(r.fastEffort(), 'medium');
  assert.strictEqual(pc.defaultJob, 'general');
  assert.strictEqual(pc.defaultBoss, 'analysis-smart');
  assert.strictEqual(r.cardForLabel(pc.defaultBoss)?.label, 'analysis-smart');
  assert.strictEqual(pc.jev, false);
  assert.deepStrictEqual(r.warnings(), []);
  assert.strictEqual(r.cardForJob('rca')?.label, 'critical-debug');
  assert.strictEqual(r.cardForJob('coding')?.label, 'engineering');
  assert.strictEqual(r.cardForJob('review')?.label, 'analysis-smart');
  for (const m of [...r.allPool('fast'), ...pc.cards.flatMap(c => c.models)]) {
    assert.ok(!(m.provider === 'agy' && m.model.startsWith('claude-')), `unexpected agy/claude-* in fixture: ${m.provider}/${m.model}`);
    if (m.provider === 'a') {
      assert.ok(r.cliUsable(m.model, 'a', 'maki'), `model should be usable on maki: ${m.provider}/${m.model}`);
    }
  }
  // ccd is disabled in 9router since 2026-10-31, but the router still does not deny the ccd/* prefix.
  assert.ok(r.cliUsable('ccd/claude-fable-5-1', 'a'));
  assert.ok(r.cliUsable('ccd/claude-fable-5', 'a'));
  assert.deepStrictEqual(r.allPool('pinned', 'review').map(m => `${m.provider}/${m.model}`), [
    'a/cx/gpt-6.3-astra[1m]',
    'a/cc/claude-fable-5-2',
    'agy/gemini-4-neon',
  ]);
});

// ---------------------------------------------------------------- enabled ticks

test('enabled ticks: pinned is always on, fast is toggleable, priority is pinned > fast', () => {
  const base = { mode_routes: { fast: { rotation: [{ model: 'f' }] }, pinned: { jobs: { g: [{ model: 'p' }] } } } };
  assert.deepStrictEqual(new ModelRouter(write(tmp('mr-'), base), tmp('mr-')).enabled(), ['pinned', 'fast']);
  assert.deepStrictEqual([...DEFAULT_ENABLED].sort(), ['fast', 'pinned']);
  assert.deepStrictEqual(MODE_PRIORITY, ['pinned', 'fast']);
  for (const [tick, want] of [[['pinned'], ['pinned']], [['fast', 'pinned'], ['pinned', 'fast']],
                              [['fast'], ['pinned', 'fast']], [['fast', 'normal', 'pinned'], ['pinned', 'fast']],
                              [[], ['pinned']], [['nope'], ['pinned']],
                              [['normal'], ['pinned']]]) {
    const dir = tmp('mr-');
    const r = new ModelRouter(write(dir, { mode_routes: { ...base.mode_routes, enabled: tick } }), dir);
    assert.deepStrictEqual(r.enabled(), want, `ticks ${JSON.stringify(tick)}`);
  }
  // the ticks are read live, like the pools: a dashboard edit reaches a long-running router
  const dir = tmp('mr-');
  const file = write(dir, base);
  const r = new ModelRouter(file, dir);
  assert.deepStrictEqual(r.enabled(), ['pinned', 'fast']);
  fs.writeFileSync(file, JSON.stringify({ mode_routes: { ...base.mode_routes, enabled: ['pinned'] } }));
  const t = new Date(Date.now() + 5000); fs.utimesSync(file, t, t);
  assert.deepStrictEqual(r.enabled(), ['pinned']);
});
