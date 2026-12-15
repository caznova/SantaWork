// node --test tests/  — exercises the compiled hook module (mods/claude-mod/dist), not a copy.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { decideTitle, readTranscriptTitle } = require('../mods/claude-mod/dist/hooks/sessionTitle.js');

test('prefixes the UI title with today\'s number', () => {
  assert.strictEqual(decideTitle(1, 'Parallel worker cards', false, null), '1:Parallel worker cards');
});

test('idempotent once prefixed (no title churn every turn)', () => {
  assert.strictEqual(decideTitle(1, '1:Parallel worker cards', false, null), null);
});

test('stale number from an earlier day is replaced', () => {
  assert.strictEqual(decideTitle(2, '7:Old session', false, null), '2:Old session');
});

test('first turn without a title leaves it alone so Desktop can generate one', () => {
  assert.strictEqual(decideTitle(3, null, true, 'fix the login bug'), null);
});

test('later turn without any title falls back to the first prompt', () => {
  assert.strictEqual(decideTitle(3, null, false, 'fix   the login bug'), '3:fix the login bug');
});

test('reads the latest custom-title from the transcript tail', () => {
  const f = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'st-')), 't.jsonl');
  fs.writeFileSync(f, '{"type":"user"}\n{"type":"custom-title","customTitle":"A"}\n{"type":"custom-title","customTitle":"B"}\n');
  assert.strictEqual(readTranscriptTitle(f), 'B');
  assert.strictEqual(readTranscriptTitle(path.join(os.tmpdir(), 'nope.jsonl')), null);
});
