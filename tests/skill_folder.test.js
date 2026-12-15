// A skill travels as a whole folder (mods/claude-mod/dist, real code; only the resolver RPC boundary is faked):
//  - sync sent SKILL.md alone, so unity-render-offscreen reached the store without render_ui.sh / render_ui.cs
//  - the sync cache hashed SKILL.md only, so editing just a helper script never re-synced the skill
//  - the JIT pull injected SKILL.md text alone: it told the session to run ~/.claude/skills/<id>/render_ui.sh,
//    a path that does not exist on a host the skill was never installed on
const test = require('node:test');
const assert = require('node:assert');
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { stripInheritedEnv } = require('./helpers/env');

// Staging defaults under $HOME: keep every write in a throwaway home.
// A swarm worker inherits SANTA_SWARM=1, and sync then takes the worker-skip path instead of uploading.
const HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'sf-home-'));
process.env.HOME = HOME;
stripInheritedEnv();
const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { readSkillFolder, folderDigest } = require(path.join(DIST, 'skills', 'skillFolder.js'));
const { AutoSkillLearner } = require(path.join(DIST, 'skills', 'autoSkillLearner.js'));
const { SantaServicesBridge } = require(path.join(DIST, 'services', 'bridgeClient.js'));

const MD = '---\nname: render\n---\nRun ~/.claude/skills/render/render_ui.sh <prefab> and read {SKILL_DIR}/lib/util.py\n';
const SH = '#!/bin/sh\nunity command eval "$1"\n';

function skillDir() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'sf-'));
  const d = path.join(root, 'render');
  fs.mkdirSync(path.join(d, 'lib'), { recursive: true });
  fs.writeFileSync(path.join(d, 'SKILL.md'), MD);
  fs.writeFileSync(path.join(d, 'render_ui.sh'), SH);
  fs.writeFileSync(path.join(d, 'render_ui.cs'), 'class R {}\n');
  fs.writeFileSync(path.join(d, 'lib', 'util.py'), 'X = 1\n');
  return { root, d };
}

test('readSkillFolder takes every text file and leaves credentials, caches and stray binaries behind', () => {
  const { d } = skillDir();
  fs.writeFileSync(path.join(d, '.env'), 'OPENAI_API_KEY=x');
  fs.writeFileSync(path.join(d, 'credentials.json'), '{}');
  fs.writeFileSync(path.join(d, '.DS_Store'), Buffer.from([0, 1]));
  fs.writeFileSync(path.join(d, 'tool.bin'), Buffer.from([0xff, 0xfe, 0]));
  fs.mkdirSync(path.join(d, '__pycache__'));
  fs.writeFileSync(path.join(d, '__pycache__', 'u.pyc'), 'x');
  fs.mkdirSync(path.join(d, 'examples'));
  fs.writeFileSync(path.join(d, 'examples', 'SKILL.md'), 'nested');
  const { companions, skipped } = readSkillFolder(d);
  assert.deepStrictEqual(companions.map(c => c.rel_path).sort(), ['lib/util.py', 'render_ui.cs', 'render_ui.sh']);
  const why = Object.fromEntries(skipped.map(s => [s.path, s.reason]));
  assert.strictEqual(why['.env'], 'credential_file_not_sent');
  assert.strictEqual(why['credentials.json'], 'credential_file_not_sent');
  assert.strictEqual(why['tool.bin'], 'binary_outside_assets');
  assert.strictEqual(why['examples/SKILL.md'], 'nested_skill_md');
  assert.strictEqual(why['__pycache__/'], 'ignored_directory');
});

function syncFixture(learnReply) {
  const { root, d } = skillDir();
  const calls = [];
  const services = {
    listStoreSkills: async () => ['render'],
    learnSkill: async (id, name, md, companions) => { calls.push({ id, companions }); return learnReply(companions); },
    forgetSkill: async () => ({ status: 'ok' }),
  };
  return { root, d, calls, statePath: path.join(root, 'state.json'), learner: new AutoSkillLearner(services) };
}

test('sync uploads the helper files and re-syncs when only a helper changes', async () => {
  const f = syncFixture(c => ({ status: 'ok', companion_count: c.length }));
  let res = await f.learner.syncDiscoveredSkills([f.root], f.statePath);
  assert.deepStrictEqual(res.synced, ['render']);
  const sent = Object.fromEntries(f.calls[0].companions.map(c => [c.rel_path, c.content.toString()]));
  assert.deepStrictEqual(sent, { 'lib/util.py': 'X = 1\n', 'render_ui.cs': 'class R {}\n', 'render_ui.sh': SH });

  res = await f.learner.syncDiscoveredSkills([f.root], f.statePath);
  assert.strictEqual(res.unchanged, 1);
  fs.writeFileSync(path.join(f.d, 'render_ui.sh'), SH + 'echo v2\n');
  res = await f.learner.syncDiscoveredSkills([f.root], f.statePath);
  assert.deepStrictEqual(res.synced, ['render']);
  assert.strictEqual(f.calls.length, 2);
});

test('a resolver that answers ok but drops the helper files is a failure, not a cached success', async () => {
  const f = syncFixture(() => ({ status: 'ok' }));   // pre-companion resolver: no companion_count
  const res = await f.learner.syncDiscoveredSkills([f.root], f.statePath);
  assert.deepStrictEqual(res.synced, []);
  assert.match(res.failed[0].error, /kept 0\/3 helper files/);
  assert.ok(!fs.existsSync(f.statePath) || !JSON.parse(fs.readFileSync(f.statePath, 'utf8')).render);
});

function b64(s) { return Buffer.from(s).toString('base64'); }
function sha(s) { return crypto.createHash('sha256').update(Buffer.from(s)).digest('hex'); }

// `store` = the resolver's skills by id (export answers from it); `render` is what resolve picks
function bridge(companionFiles, md = MD, extra = {}, store = {}) {
  const b = new SantaServicesBridge('127.0.0.1');
  const all = { render: { skill_md: md, companion_files: companionFiles, ...extra }, ...store };
  b.postJson = async (url, body) => body.action === 'resolve'
    ? { status: 'ok', shortlist: [{ id: 'render', score: 0.9, selector: 'jev_choice' }] }
    : (all[body.payload.skill_id] ? { id: body.payload.skill_id, ...all[body.payload.skill_id] } : { error: 'not found' });
  return b;
}

const GOOD = [
  { rel_path: 'render_ui.sh', content_base64: b64(SH), sha256: sha(SH) },
  { rel_path: 'lib/util.py', content_base64: b64('X = 1\n'), sha256: sha('X = 1\n') },
];

test('JIT pull stages the helper files and points SKILL.md at them', async () => {
  const r = await bridge(GOOD).resolveAndLoadFullSkill('render a prefab');
  assert.ok(r.dir.startsWith(path.join(HOME, '.santaclaude', 'skill-stage', 'render-')));
  assert.strictEqual(fs.readFileSync(path.join(r.dir, 'render_ui.sh'), 'utf8'), SH);
  assert.strictEqual(fs.readFileSync(path.join(r.dir, 'lib', 'util.py'), 'utf8'), 'X = 1\n');
  assert.strictEqual(fs.statSync(path.join(r.dir, 'render_ui.sh')).mode & 0o111, 0o111);   // shebang → runnable
  assert.ok(r.content.includes(`Run ${r.dir}/render_ui.sh <prefab>`), r.content);
  assert.ok(r.content.includes(`read ${r.dir}/lib/util.py`), r.content);
  assert.ok(!r.content.includes('.claude/skills/'));
  // same content → same dir, no rewrite
  assert.strictEqual((await bridge(GOOD).resolveAndLoadFullSkill('again')).dir, r.dir);
});

test('a skill with nothing to repoint is injected as before and stages nothing', async () => {
  const plain = '---\nname: render\n---\nJust advice, no files.\n';
  const r = await bridge([], plain).resolveAndLoadFullSkill('q');
  assert.strictEqual(r.content, plain);
  assert.strictEqual(r.dir, undefined);
});

// --- path rewrite limits -------------------------------------------------------------------------------------

test('limit 1: paths through a source folder not named like the skill are repointed', async () => {
  const md = '---\nname: render\n---\nRun ~/.claude/skills/render-tools/render_ui.sh <prefab>\n';
  const r = await bridge([GOOD[0]], md, { source_dir: 'render-tools' }).resolveAndLoadFullSkill('q');
  assert.ok(r.content.includes(`Run ${r.dir}/render_ui.sh <prefab>`), r.content);
  assert.ok(!r.content.includes('.claude/skills/'));
});

test('limit 1: sync tells the resolver the folder name only when it differs from the skill', async () => {
  const f = syncFixture(c => ({ status: 'ok', companion_count: c.length }));
  const sent = {};
  f.learner.services.learnSkill = async (id, name, md, companions, sourceDir) => {
    sent[id] = sourceDir; return { status: 'ok', companion_count: companions.length };
  };
  const other = path.join(f.root, 'render-tools');
  fs.mkdirSync(other);
  fs.writeFileSync(path.join(other, 'SKILL.md'), '---\nname: unity-render-offscreen\n---\nbody\n');
  await f.learner.syncDiscoveredSkills([f.root], f.statePath);
  assert.deepStrictEqual(sent, { render: undefined, 'unity-render-offscreen': 'render-tools' });
});

test('limit 2: paths into another skill point at a staged copy of that skill', async () => {
  const md = '---\nname: render\n---\nSetup: ~/.claude/skills/9router/SKILL.md. Missing: ~/.claude/skills/gone/SKILL.md\n';
  const store = { '9router': { skill_md: '---\nname: 9router\n---\nsetup\n',
                               companion_files: [{ rel_path: 'env.sh', content_base64: b64('export X=1\n') }] } };
  const r = await bridge([], md, {}, store).resolveAndLoadFullSkill('q');
  const m = r.content.match(/Setup: (\S+)\/SKILL\.md\./);
  assert.ok(m && m[1].includes(`${path.sep}skill-stage${path.sep}9router-`), r.content);
  assert.strictEqual(fs.readFileSync(path.join(m[1], 'SKILL.md'), 'utf8'), store['9router'].skill_md);
  assert.strictEqual(fs.readFileSync(path.join(m[1], 'env.sh'), 'utf8'), 'export X=1\n');
  // a skill the store does not have keeps its path and is named in a note
  assert.ok(r.content.includes('Missing: ~/.claude/skills/gone/SKILL.md'));
  assert.match(r.content, /could not be staged: gone;/);
});

test('limit 2: a link followed from a linked skill also lands on a staged copy, and cycles end', async () => {
  // render -> 9router -> 9router-image, and 9router <-> 9router-chat
  const store = {
    '9router': { skill_md: 'Image: ~/.claude/skills/9router-image/SKILL.md\nChat: ~/.claude/skills/9router-chat/SKILL.md\n' },
    '9router-image': { skill_md: 'draw\n' },
    '9router-chat': { skill_md: 'Setup: ~/.claude/skills/9router/SKILL.md\n' },
  };
  const md = '---\nname: render\n---\nSee ~/.claude/skills/9router/SKILL.md\n';
  const r = await bridge([], md, {}, store).resolveAndLoadFullSkill('q');
  const routerDir = r.content.match(/See (\S+)\/SKILL\.md/)[1];
  const router = fs.readFileSync(path.join(routerDir, 'SKILL.md'), 'utf8');
  const imageDir = router.match(/Image: (\S+)\/SKILL\.md/)[1];
  const chatDir = router.match(/Chat: (\S+)\/SKILL\.md/)[1];
  assert.strictEqual(fs.readFileSync(path.join(imageDir, 'SKILL.md'), 'utf8'), 'draw\n');
  assert.strictEqual(fs.readFileSync(path.join(chatDir, 'SKILL.md'), 'utf8'), `Setup: ${routerDir}/SKILL.md\n`);
  assert.ok(!router.includes('.claude/skills/'));
  assert.ok(!/could not be staged/.test(r.content));
});

test('limit 2: changing a skill two links away gives the whole group fresh copies', async () => {
  const store = (draw) => ({
    '9router': { skill_md: 'Image: ~/.claude/skills/9router-image/SKILL.md\n' },
    '9router-image': { skill_md: draw },
  });
  const md = '---\nname: render\n---\nSee ~/.claude/skills/9router/SKILL.md\n';
  const read = async (draw) => {
    const r = await bridge([], md, {}, store(draw)).resolveAndLoadFullSkill('q');
    const routerDir = r.content.match(/See (\S+)\/SKILL\.md/)[1];
    const imageDir = fs.readFileSync(path.join(routerDir, 'SKILL.md'), 'utf8').match(/Image: (\S+)\/SKILL\.md/)[1];
    return fs.readFileSync(path.join(imageDir, 'SKILL.md'), 'utf8');
  };
  assert.strictEqual(await read('v1\n'), 'v1\n');
  assert.strictEqual(await read('v2\n'), 'v2\n');
});

test('limit 3: relative mentions of the skill\'s own files become absolute, nothing else does', async () => {
  const md = '---\nname: render\n---\nRun ./render_ui.sh or `lib/util.py`; see [notes](lib/util.py).\n'
           + 'Untouched: my-lib/util.py, lib/util.pyc, scripts/missing.sh, https://x.dev/lib/util.py\n';
  const r = await bridge(GOOD, md).resolveAndLoadFullSkill('q');
  assert.ok(r.content.includes(`Run ${r.dir}/render_ui.sh or \`${r.dir}/lib/util.py\`; see [notes](${r.dir}/lib/util.py).`), r.content);
  assert.ok(r.content.includes('Untouched: my-lib/util.py, lib/util.pyc, scripts/missing.sh, https://x.dev/lib/util.py'), r.content);
});

test('limit 4: install paths inside helper files are repointed too, binaries copied as is', async () => {
  const sh = '#!/bin/zsh\nsrc=$(cat ~/.claude/skills/render/render_ui.cs)\ncfg={SKILL_DIR}/lib/util.py\n'
           + '. ~/.claude/skills/9router/env.sh\n';
  const png = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0xff, 0x00, 0x7e]);
  const store = { '9router': { skill_md: '---\nname: 9router\n---\nx\n' } };
  const files = [{ rel_path: 'render_ui.sh', content_base64: b64(sh) },
                 { rel_path: 'assets/p.png', content_base64: png.toString('base64') }];
  const r = await bridge(files, MD, {}, store).resolveAndLoadFullSkill('q');
  const staged = fs.readFileSync(path.join(r.dir, 'render_ui.sh'), 'utf8');
  assert.ok(staged.includes(`src=$(cat ${r.dir}/render_ui.cs)`), staged);
  assert.ok(staged.includes(`cfg=${r.dir}/lib/util.py`), staged);
  assert.match(staged, /\. \S+skill-stage\/9router-[0-9a-f]{12}\/env\.sh/);
  assert.ok(!staged.includes('.claude/skills/'));
  assert.deepStrictEqual(fs.readFileSync(path.join(r.dir, 'assets', 'p.png')), png);
});

for (const [name, bad] of [
  ['path traversal', { rel_path: '../escape.sh', content_base64: b64('x'), sha256: sha('x') }],
  ['SKILL.md overwrite', { rel_path: 'skill.md', content_base64: b64('x'), sha256: sha('x') }],
  ['hash mismatch', { rel_path: 'render_ui.sh', content_base64: b64('tampered'), sha256: sha(SH) }],
]) {
  test(`an export with a ${name} stages nothing and says the helpers are missing`, async () => {
    const stageRoot = path.join(HOME, '.santaclaude', 'skill-stage');
    const before = fs.existsSync(stageRoot) ? fs.readdirSync(stageRoot).sort() : [];
    const r = await bridge([GOOD[1], bad]).resolveAndLoadFullSkill('q');
    assert.match(r.content, /helper files of render could not be staged/);
    assert.ok(r.content.endsWith(MD));
    assert.strictEqual(r.dir, undefined);
    assert.deepStrictEqual(fs.existsSync(stageRoot) ? fs.readdirSync(stageRoot).sort() : [], before);
    assert.ok(!fs.existsSync(path.join(HOME, '.santaclaude', 'escape.sh')));
  });
}

test('folderDigest changes with any helper file, not only SKILL.md', () => {
  const a = folderDigest(MD, [{ rel_path: 'x.sh', content: Buffer.from('1') }]);
  assert.notStrictEqual(a, folderDigest(MD, [{ rel_path: 'x.sh', content: Buffer.from('2') }]));
  assert.notStrictEqual(a, folderDigest(MD, []));
});
