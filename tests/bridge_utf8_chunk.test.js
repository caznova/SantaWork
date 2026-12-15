// Thai text coming back through SantaServicesBridge must survive a chunk boundary in the HTTP
// response (mods/claude-mod/dist, real code; only the response body is faked by a local server).
// `body += chunk` decoded every chunk on its own, so a 3-byte Thai character cut in half by a
// chunk boundary turned into U+FFFD on both sides — recall / exportSkill payloads arrived
// corrupted, and a quote split the same way made JSON.parse fail so the raw string was returned
// instead. The fake server writes the response in two res.write() calls that meet INSIDE one
// character, with the socket's Nagle delay off and a pause between writes, so the two segments
// cannot coalesce back into one chunk on the wire.
const test = require('node:test');
const assert = require('node:assert');
const http = require('http');
const path = require('path');
const { stripInheritedEnv } = require('./helpers/env');

stripInheritedEnv();

const { SantaServicesBridge } = require(path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'services', 'bridgeClient.js'));

const NOTE = 'สวัสดีครับ นี่คือการทดสอบการแบ่งชังก์กลางอักขระไทย';

function listen(makeServer) {
  return new Promise((resolve, reject) => {
    const srv = makeServer();
    srv.once('error', reject);
    srv.listen(0, '127.0.0.1', () => resolve(srv));
  });
}

// Split the encoded JSON body right after the FIRST byte of the note's first Thai character, so
// the boundary lands in the middle of a 3-byte sequence. Per-chunk UTF-8 decoding turns that
// character into U+FFFD; decoding the reassembled stream cannot.
function splitInsideFirstThaiChar(payload) {
  const seq = Buffer.from(NOTE, 'utf8');
  assert.strictEqual(Buffer.from(NOTE[0], 'utf8').length, 3, 'test fixture: expected a 3-byte Thai character');
  assert.strictEqual(seq.subarray(3).toString('utf8'), NOTE.slice(1), 'test fixture: first char is not one 3-byte sequence');
  const raw = Buffer.from(JSON.stringify(payload), 'utf8');
  const marker = Buffer.from('"note":"');
  const start = raw.indexOf(marker);
  assert.ok(start > 0, 'test fixture: note field not found in the encoded body');
  const cut = raw.indexOf(seq.subarray(0, 1), start + marker.length);
  assert.strictEqual(cut, start + marker.length, 'test fixture: Thai character does not start right after the note field');
  return [raw.subarray(0, cut + 1), raw.subarray(cut + 1)];
}

test('a Thai character split across two response chunks survives the bridge request', async () => {
  const payload = { status: 'ok', shortlist: [{ id: 'thai-chunk-test', score: 0.9, note: NOTE }] };
  const [first, rest] = splitInsideFirstThaiChar(payload);
  const wrote = [];
  const srv = await listen(() => http.createServer((req, res) => {
    res.socket.setNoDelay(true); // never let Nagle merge the two writes back into one chunk
    res.writeHead(200, { 'Content-Type': 'application/json', 'Content-Length': String(first.length + rest.length) });
    res.write(first);
    wrote.push('first');
    setTimeout(() => {
      res.write(rest);
      wrote.push('rest');
      res.end();
    }, 50);
  }));
  try {
    const res = await new SantaServicesBridge('127.0.0.1', 1, srv.address().port, 1).resolveSkills('q', 1, 4000);
    assert.deepStrictEqual(wrote, ['first', 'rest'], 'server must have written the body in two parts');
    assert.deepStrictEqual(res, payload, `Thai text corrupted by the chunk boundary: ${JSON.stringify(res)}`);
  } finally { srv.close(); }
});
