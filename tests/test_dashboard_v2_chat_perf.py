"""Regression tests for the v2 Chat tab freeze: tail/history race and redundant re-renders.

Each case runs the real app.js + chat.js (and agents.js for the merged sidebar) in its own node process.
"""
from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from test_dashboard_v2_chat import DOM_SHIM, FOLLOWUP_PRELUDE_JS, STATIC

CHAT_LOAD = "  vm.runInThisContext(fs.readFileSync(process.env.CHATJS_PATH"
# agents.js needs replaceChildren, which the shared DOM shim does not provide.
AGENTS_LOAD = r"""  const shimMakeEl = makeEl;
  makeEl = function (tag) {
    const el = shimMakeEl(tag);
    el.replaceChildren = (...kids) => { el.textContent = ""; el.append(...kids); };
    return el;
  };
  vm.runInThisContext(fs.readFileSync(process.env.AGENTSJS_PATH, "utf8"), { filename: process.env.AGENTSJS_PATH });
"""
assert CHAT_LOAD in FOLLOWUP_PRELUDE_JS

# Extra helpers shared by the cases: every GET is logged with its query so offsets can be asserted.
PERF_PRELUDE_JS = r"""
const gets = [];
const gates = new Map();  // pathname -> handler(req) returning a Promise of a payload (or rejecting)
const followupFetch = globalThis.fetch;
globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET") !== "GET") return followupFetch(url, options);
  const req = new URL(url, win.location.origin);
  gets.push({ path: req.pathname, session: req.searchParams.get("session_id"), offset: req.searchParams.get("offset") });
  const gate = gates.get(req.pathname);
  if (!gate) return followupFetch(url, options);
  const body = await gate(req);
  return { ok: true, status: 200, text: async () => JSON.stringify(body) };
};
const tails = () => gets.filter((g) => g.path === "/api/svc/chat/tail");
const histories = () => gets.filter((g) => g.path === "/api/svc/chat/history");
const sessionLinks = () => nodes(page).filter((el) => String(el.className).split(/\s+/).includes("chat-session-link"));
"""

PERF_CASES = {
    "tail_waits_for_history": r"""
  // The history request is slow (a 14.8 MB session): polls in that window must not tail from offset 0.
  let release;
  gates.set("/api/svc/chat/history", () => new Promise((resolve) => { release = resolve; }));
  await tick();
  assert.equal(histories().length, 1, "history requested once");
  for (let i = 0; i < 4; i++) await poll();
  assert.ok(typeof release === "function", "history is still in flight");
  assert.deepEqual(tails(), [], "no tail request while the history is in flight");
  assert.equal(histories().length, 1, "polling does not stack history requests");
  gates.delete("/api/svc/chat/history");
  tail.end = 4242;  // the server echoes the offset back when nothing new arrived
  release({ ...payloads["/api/svc/chat/history"], end: 4242 });
  await tick(); await poll();
  assert.ok(tails().length >= 2, "tail polling resumes once the history has set the offset");
  assert.deepEqual([...new Set(tails().map((t) => t.offset))], ["4242"], "every tail continues from the history's end");
""",
    "history_failure_never_tails_from_zero": r"""
  // A failed history must not fall back to a full offset=0 tail; the next poll retries the bounded history.
  let fail = true;
  gates.set("/api/svc/chat/history", async () => {
    if (fail) throw new Error("history down");
    return { ...payloads["/api/svc/chat/history"], end: 777 };
  });
  await tick();
  for (let i = 0; i < 3; i++) await poll();
  assert.deepEqual(tails(), [], "no tail request after a failed history");
  assert.ok(histories().length >= 2, "the poll retries the history instead");
  assert.ok(!nodes(page).find((el) => el.className === "chat-error").hidden, "the failure is shown");
  fail = false; tail.end = 777;
  await poll(); await poll();
  assert.ok(tails().length >= 1, "tailing starts after the history recovers");
  assert.deepEqual([...new Set(tails().map((t) => t.offset))], ["777"]);
""",
    "overlapping_tails_share_one_request": r"""
  // A slow tail must not be stacked by further callers (Stop also runs loadTail while the poll is in flight).
  await tick();
  const before = tails().length;
  let release;
  gates.set("/api/svc/chat/tail", () => new Promise((resolve) => { release = resolve; }));
  await poll();
  reply(200, { status: "ok", stopped: true });
  button("Stop").click(); await tick();
  await poll();
  assert.equal(tails().length, before + 1, "one tail request in flight for the session");
  gates.delete("/api/svc/chat/tail");
  release(tail); await tick(); await poll();
  assert.ok(tails().length > before + 1, "polling continues after the slow tail resolves");
""",
    "idle_polls_do_not_rerender": r"""
  // /tail always returns followup_inputs (an array): unchanged polls must leave the transcript DOM alone.
  payloads["/api/svc/chat/history"].messages = [
    { uuid: "a1", sender: "assistant", ts: 1700000000, blocks: [{ type: "text", text: "a long **markdown** answer" }] }];
  await tick();
  const answer = rowsWith("markdown")[0];
  assert.ok(answer, "history rendered");
  let polled = tails().length;
  for (let i = 0; i < 3; i++) await poll();
  assert.ok(tails().length >= polled + 3, "the polls really ran");
  assert.equal(rowsWith("markdown")[0], answer, "followup_inputs: [] must not rebuild the transcript");

  await queue("q1", "queued ask");
  tail.followup_inputs = [{ id: "q1", status: "queued", input_pid: null, input_seq: null }]; await poll();
  const bubble = rowsWith("queued ask")[0], answerAfterSend = rowsWith("markdown")[0];
  assert.equal(meta("queued ask"), "You · " + FOLLOWUP);
  polled = tails().length;
  for (let i = 0; i < 3; i++) await poll();
  assert.ok(tails().length >= polled + 3);
  assert.equal(rowsWith("queued ask")[0], bubble, "an unchanged follow-up record must not rebuild the transcript");
  assert.equal(rowsWith("markdown")[0], answerAfterSend);

  // A genuine status transition still re-renders, once.
  Object.assign(tail, { input_pid: 200, inputs_sent: 1, inputs_acked: 0,
    followup_inputs: [{ id: "q1", status: "sent", input_pid: 200, input_seq: 1 }] }); await poll();
  assert.equal(meta("queued ask"), "You · sent");
  const sent = rowsWith("queued ask")[0];
  assert.notEqual(sent, bubble, "the transition rebuilt the row");
  await poll(); await poll();
  assert.equal(rowsWith("queued ask")[0], sent, "the unchanged sent record does not rebuild again");
  tail.followup_inputs = [{ id: "q1", status: "delivered", input_pid: 200, input_seq: 1 }]; await poll();
  assert.equal(meta("queued ask"), "You · delivered");
  const delivered = rowsWith("queued ask")[0];
  await poll(); await poll();
  assert.equal(rowsWith("queued ask")[0], delivered, "delivered records repeated by the tail do not rebuild");

  // New transcript messages and the end of the turn (labels depend on busy) still render.
  tail.messages = [{ uuid: "a2", sender: "assistant", blocks: [{ type: "text", text: "fresh reply" }] }]; tail.end = 30; await poll();
  assert.equal(rowsWith("fresh reply").length, 1);
""",
    "turn_end_relabels_pending": r"""
  // Labels depend on busy: the poll that sees the turn end must still re-render a pending bubble.
  await tick();
  reply(200, { status: "ok", steered: true, input_seq: 5, input_pid: 100 });
  await enter("late steer");
  assert.ok(meta("late steer").includes("interrupting") || meta("late steer").includes("queued"), meta("late steer"));
  tail.busy = false; await poll();
  assert.equal(meta("late steer"), "You · unconfirmed");
""",
    "directory_polls_do_not_rerender": r"""
  // The merged sidebar is rebuilt only when the directory, the local sessions or the filters change.
  Date.now = () => 1700000000000;  // relative times refresh once a minute; keep this case inside one
  const bus = () => gets.filter((g) => g.path === "/api/agents/sessions").length;
  await tick(); await poll(); await poll();
  assert.ok(bus() >= 1, "the directory poll started");
  const link = sessionLinks()[0];
  assert.equal(link.getAttribute("data-address"), "mac/session-1", "the merged directory list is shown");
  const polled = bus();
  for (let i = 0; i < 3; i++) await poll();
  assert.ok(bus() >= polled + 3, "the directory polls really ran");
  assert.equal(sessionLinks()[0], link, "unchanged directory data must not rebuild the sidebar");
  payloads["/api/agents/sessions"].sessions[0].state = "idle";
  payloads["/api/agents/sessions"].sessions[0].last_seen = 1699999999;
  await poll();
  assert.notEqual(sessionLinks()[0], link, "changed directory data rebuilds the sidebar");
  const changed = sessionLinks()[0];
  await poll(); await poll();
  assert.equal(sessionLinks()[0], changed);
  payloads["/api/svc/chat/sessions"].sessions[0].title = "Renamed elsewhere";
  await poll();
  assert.notEqual(sessionLinks()[0], changed, "a changed local session rebuilds the sidebar");
  assert.ok(sessionLinks()[0].textContent.includes("Renamed elsewhere"));
""",
}

BUS_PAYLOADS_JS = r"""
payloads["/api/agents/status"] = { configured: true, enabled: true, host: "mac" };
payloads["/api/agents/sessions"] = { stale: false, sessions: [
  { address: "mac/session-1", host: "mac", session_id: "session-1", role: "human", origin: "chat",
    project: "project", state: "busy", status: "active", last_seen: 1699999990 }] };
"""


def perf_case_js(name: str) -> str:
    prelude = FOLLOWUP_PRELUDE_JS
    if name.startswith("directory"):
        prelude = prelude.replace(CHAT_LOAD, AGENTS_LOAD + CHAT_LOAD, 1)
    # No tick before the case body: it must be able to gate the very first history request.
    return DOM_SHIM + prelude + PERF_PRELUDE_JS + BUS_PAYLOADS_JS + "(async () => {\n" + PERF_CASES[name] + (
        "  assert.deepEqual(out.errors, []);\n"
        "  process.stdout.write(\"perf case passed: " + name + "\", () => process.exit(0));\n"
        "})().catch((error) => { console.error(error.stack); process.exit(1); });\n")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
@pytest.mark.parametrize("case", sorted(PERF_CASES))
def test_chat_perf(case: str) -> None:
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), CHATJS_PATH=str(STATIC / "tabs" / "chat.js"),
               AGENTSJS_PATH=str(STATIC / "tabs" / "agents.js"))
    result = subprocess.run(["node", "-e", perf_case_js(case)], capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr or result.stdout
    assert f"perf case passed: {case}" in result.stdout
