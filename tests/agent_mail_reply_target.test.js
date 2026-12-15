const assert = require('node:assert/strict');
const { test } = require('node:test');
const { replyTarget } = require('../mods/claude-mod/dist/services/agentMail.js');

function view(summary = {}, messages = [], spawns = []) {
  return { thread: { thread: 'letter:reopened', from: 'peer/origin', to: 'host:master',
    opened_session: 'master/new', requester: 'peer/dashboard-human', ended_parties: [], ...summary }, messages, spawns };
}

test('reopened worker replies to requester when root sender ended', () => {
  assert.equal(replyTarget(view({ ended_parties: ['peer/origin'] }), 'master/new'), 'peer/dashboard-human');
});
test('live root sender still takes precedence over reopen requester', () => {
  assert.equal(replyTarget(view(), 'master/new'), 'peer/origin');
});
test('both senders ended: last live direct writer wins, ignoring peer letters', () => {
  const result = view({ requester: 'peer/requester', ended_parties: ['peer/origin', 'peer/requester', 'peer/gone'] }, [
    { id: '1', from: 'peer/helper', to: 'master/new' },
    { id: '2', from: 'peer/gone', to: 'master/new' },
    { id: 'peer:3', from: 'peer/peer', to: 'master/new' },
  ]);
  assert.equal(replyTarget(result, 'master/new'), 'peer/helper');
});
test('both senders ended with no live writer: requester host human is fallback', () => {
  assert.equal(replyTarget(view({ requester: 'other/requester', ended_parties: ['peer/origin', 'other/requester'] }),
    'master/new'), 'other/dashboard-human');
});
test('root, newest requester and checker skip ended opened session for newest live worker', () => {
  const result = view({ opened_session: 'master/gone', ended_parties: ['master/gone'] }, [], [
    { session: 'master/older', spawn_kind: 'worker', state: 'opened', opened_at: 1 },
    { session: 'master/live', spawn_kind: 'worker', state: 'opened', opened_at: 2 },
    { session: 'master/gone', spawn_kind: 'worker', state: 'opened', opened_at: 3 },
    { session: 'peer/checker', spawn_kind: 'checker', state: 'opened', opened_at: 4 },
  ]);
  for (const mine of ['peer/origin', 'peer/dashboard-human', 'peer/checker']) {
    assert.equal(replyTarget(result, mine), 'master/live');
  }
});
test('all workers ended: do not fan out to host after a session was opened', () => {
  assert.throws(() => replyTarget(view({ ended_parties: ['master/new'] }), 'peer/origin'),
    /msg: no live reply target on thread letter:reopened/);
});
test('host fallback is allowed only before any recipient session exists', () => {
  assert.equal(replyTarget(view({ opened_session: null }), 'peer/origin'), 'host:master');
});
test('older PO responses retain root, worker and direct-recipient routing', () => {
  const result = view();
  delete result.thread.requester;
  delete result.thread.ended_parties;
  assert.equal(replyTarget(result, 'master/new'), 'peer/origin');
  assert.equal(replyTarget(result, 'peer/origin'), 'master/new');
  result.messages = [{ id: 'direct', from: 'master/new', to: 'peer/later' }];
  assert.equal(replyTarget(result, 'peer/later'), 'master/new');
  assert.throws(() => replyTarget(result, 'peer/stranger'), /not a party/);
});
