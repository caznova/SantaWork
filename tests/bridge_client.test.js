// JIT gate in SantaServicesBridge.resolveAndLoadFullSkill (mods/claude-mod/dist, real code; only the resolver RPC is faked):
//  - a jev_choice pick is the resolver's inject decision, so its choice probability (e.g. 0.51 when three iOS
//    skills split the vote) must not be dropped by the 0.52 embedding cutoff
//  - low-confidence jev_choice picks below 0.45 are dropped
//  - an embedding hit below 0.52 is still dropped
const test = require('node:test');
const assert = require('node:assert');
const path = require('path');

const { SantaServicesBridge } = require(path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'services', 'bridgeClient.js'));

function bridge(top) {
  const b = new SantaServicesBridge('127.0.0.1');
  b.resolveSkills = async () => ({ status: 'ok', shortlist: top ? [top] : [] });
  b.exportSkill = async id => ({ skill_md: `---\nname: ${id}\n---\nbody`, companion_files: [] });
  return b;
}

test('jev_choice pick below 0.52 is injected', async () => {
  const r = await bridge({ id: 'ios-xcode-simulator-loop', score: 0.51, selector: 'jev_choice' }).resolveAndLoadFullSkill('q');
  assert.strictEqual(r.id, 'ios-xcode-simulator-loop');
  assert.strictEqual(r.score, 0.51);
});

test('embedding hit below 0.52 is dropped', async () => {
  assert.strictEqual(await bridge({ id: '9router', score: 0.5, selector: 'embedding' }).resolveAndLoadFullSkill('q'), null);
  assert.strictEqual(await bridge({ id: '9router', score: 0.5 }).resolveAndLoadFullSkill('q'), null); // older resolver
});

test('jev_choice low-confidence pick below 0.45 is dropped', async () => {
  assert.strictEqual(await bridge({ id: 'santa-goal', score: 0.39, selector: 'jev_choice' }).resolveAndLoadFullSkill('q'), null);
});

test('jev none (empty shortlist) injects nothing', async () => {
  assert.strictEqual(await bridge(null).resolveAndLoadFullSkill('q'), null);
});
