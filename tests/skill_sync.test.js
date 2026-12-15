// Regressions in skill sync (mods/claude-mod/dist, real code; only the resolver RPC boundary is faked):
//  - swarm workers inherit the plugin's SessionStart/Stop hooks and HOME, so a worker that wrote or deleted a
//    SKILL.md published or pruned skills in the shared store with no review
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { AutoSkillLearner } = require(path.join(DIST, 'skills', 'autoSkillLearner.js'));
const { formatSyncResult } = require(path.join(DIST, 'index.js'));
const { stripInheritedEnv } = require('./helpers/env');

stripInheritedEnv(); // a swarm worker's SANTA_SWARM=1 would make the boss-session sync a no-op

function fixture() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ss-'));
  const root = path.join(dir, 'skills');
  fs.mkdirSync(path.join(root, 'new-skill'), { recursive: true });
  fs.writeFileSync(path.join(root, 'new-skill', 'SKILL.md'), '---\nname: new-skill\n---\nbody');
  const statePath = path.join(dir, 'state.json');
  // 'gone-skill' was pushed by this client earlier and is no longer on disk: a normal sync would prune it
  fs.writeFileSync(statePath, JSON.stringify({ 'gone-skill': 'sha' }));
  const rpc = [];
  const services = {
    learnSkill: async id => { rpc.push(`learn:${id}`); return { status: 'ok' }; },
    forgetSkill: async id => { rpc.push(`forget:${id}`); return { status: 'ok' }; },
    listStoreSkills: async () => { rpc.push('list'); return ['gone-skill']; },
  };
  return { root, statePath, rpc, services };
}

test('a swarm worker never publishes or prunes skills', async () => {
  const f = fixture();
  process.env.SANTA_SWARM = '1';
  try {
    const res = await new AutoSkillLearner(f.services).syncDiscoveredSkills([f.root], f.statePath);
    assert.deepStrictEqual(f.rpc, []);
    assert.deepStrictEqual([res.synced, res.removed], [[], []]);
    assert.match(res.skipped[0].reason, /swarm/);
    assert.match(formatSyncResult(res), /skill sync skipped \(swarm worker/);
    assert.deepStrictEqual(JSON.parse(fs.readFileSync(f.statePath, 'utf8')), { 'gone-skill': 'sha' });
  } finally {
    delete process.env.SANTA_SWARM;
  }
});

test('the boss session still syncs (publish + prune of its own skills)', async () => {
  const f = fixture();
  delete process.env.SANTA_SWARM; // independent of test order and of being run inside a swarm worker
  const res = await new AutoSkillLearner(f.services).syncDiscoveredSkills([f.root], f.statePath);
  assert.deepStrictEqual([res.synced, res.removed], [['new-skill'], ['gone-skill']]);
  assert.deepStrictEqual(f.rpc, ['list', 'learn:new-skill', 'forget:gone-skill']);
});

test('default roots discover installed Pi and Zcode skill directories and honor the Pi override', t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'ss-home-'));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const defaults = ['.claude/skills', '.santaclaude/skills/own'].map(dir => path.join(home, dir));
  const [pi, zcode, zcli, custom] = ['.pi/agent/skills', '.zcode/skills', '.zcode/cli/skills', 'custom/skills'].map(dir => path.join(home, dir));
  const saved = { ...process.env };
  t.after(() => { for (const key of ['HOME', 'SANTACLAUDE_SKILL_SOURCES', 'PI_CODING_AGENT_DIR']) {
    if (saved[key] === undefined) delete process.env[key]; else process.env[key] = saved[key];
  } });
  process.env.HOME = home;
  delete process.env.SANTACLAUDE_SKILL_SOURCES;
  delete process.env.PI_CODING_AGENT_DIR;
  assert.deepStrictEqual(AutoSkillLearner.defaultSkillSources(), defaults);
  for (const dir of [pi, zcode, zcli, custom]) fs.mkdirSync(dir, { recursive: true });
  assert.deepStrictEqual(AutoSkillLearner.defaultSkillSources(), [...defaults, pi, zcode, zcli]);
  process.env.PI_CODING_AGENT_DIR = path.dirname(custom);
  assert.deepStrictEqual(AutoSkillLearner.defaultSkillSources(), [...defaults, custom, zcode, zcli]);
});

test('a partial root scan prunes only skills from the scanned roots', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ss-roots-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const roots = ['a', 'b'].map(name => {
    const root = path.join(dir, name), folder = path.join(root, `skill-${name}`);
    fs.mkdirSync(folder, { recursive: true });
    fs.writeFileSync(path.join(folder, 'SKILL.md'), 'body');
    return root;
  });
  const state = path.join(dir, 'state.json'), store = new Set(), forgotten = [];
  const learner = new AutoSkillLearner({
    listStoreSkills: async () => [...store],
    learnSkill: async id => { store.add(id); return { status: 'ok' }; },
    forgetSkill: async id => { forgotten.push(id); store.delete(id); return { status: 'ok' }; },
  });
  assert.deepStrictEqual((await learner.syncDiscoveredSkills(roots, state)).synced, ['skill-a', 'skill-b']);
  const before = JSON.parse(fs.readFileSync(state));
  await learner.syncDiscoveredSkills([roots[0]], state);
  assert.deepStrictEqual(forgotten, []);
  fs.rmSync(path.join(roots[0], 'skill-a'), { recursive: true });
  await learner.syncDiscoveredSkills([roots[0]], state);
  assert.deepStrictEqual(forgotten, ['skill-a']);
  const after = JSON.parse(fs.readFileSync(state));
  assert.strictEqual(after['skill-b'], before['skill-b']);
  assert.deepStrictEqual(after.__roots__, { 'skill-b': fs.realpathSync(roots[1]) });
});

test('a skill the Knowledge Gate rejects is not pushed; an unreachable gate does not block', async () => {
  const f = fixture();
  delete process.env.SANTA_SWARM;
  const screened = [];
  f.services.screenSkill = async (id, md, sha) => { screened.push(id); return { action: 'auto_reject', explanation: 'R018 junk' }; };
  const res = await new AutoSkillLearner(f.services).syncDiscoveredSkills([f.root], f.statePath);
  assert.deepStrictEqual(screened, ['new-skill']);
  assert.deepStrictEqual(res.synced, []);
  assert.match(res.skipped[0].reason, /Knowledge Gate: R018 junk/);
  assert.ok(!f.rpc.includes('learn:new-skill'));
  assert.match(formatSyncResult(res), /held back: new-skill/);

  const g = fixture();
  g.services.screenSkill = async () => null;                       // gate down
  const res2 = await new AutoSkillLearner(g.services).syncDiscoveredSkills([g.root], g.statePath);
  assert.deepStrictEqual(res2.synced, ['new-skill']);
});
