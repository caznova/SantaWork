#!/usr/bin/env python3
"""Acceptance suite for the Memory Gateway.

Runs against the LIVE service over the numeric Tailscale IP. Uses synthetic
fixtures only (prefix SYNTH-), and cleans them up at the end.

Covers, per assignment:
  auth rejection, revocation, host->admin and host->project escalation,
  cross-project isolation (search/get/list/export/update/delete, incl. guessed
  IDs and forged filters), pending invisibility, semantic retrieval in Thai and
  English, update-supersede, delete-hides-derived-copies, concurrency/
  idempotency, and dependency-failure fail-closed behaviour.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

# Keep this default aligned with the gateway port in bin/run-gateway.sh.
BASE = os.environ.get("WM_BASE", "http://127.0.0.1:19642")
ROOT = os.environ.get("WM_ROOT") or os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
ADMIN = open(os.path.join(ROOT, "etc/admin.key")).read().strip()

RESULTS = []
SYNTH = "SYNTH-" + str(int(time.time()))


def call(method, path, token=None, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {"transport_error": type(e).__name__}


def check(name, cond, detail=""):
    RESULTS.append({"test": name, "pass": bool(cond), "detail": str(detail)[:300]})
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else f"  <- {detail}"))
    return bool(cond)


def hostkey(h):
    return open(os.path.join(ROOT, f"etc/hostkeys/{h}.key")).read().strip()


def main():
    print(f"=== acceptance run {SYNTH} against {BASE} ===\n")

    # ---------------------------------------------------------- 1. auth basics
    st, _ = call("GET", "/v1/whoami")
    check("unauthenticated is rejected", st == 401, st)
    st, _ = call("GET", "/v1/whoami", "host_mac.wrongsecret")
    check("wrong host key is rejected", st == 401, st)
    st, _ = call("GET", "/v1/whoami", "host_nosuch.abc")
    check("unknown host id is rejected", st == 401, st)

    mac, win = hostkey("mac"), hostkey("win")
    st, me = call("GET", "/v1/whoami", mac)
    check("enrolled host authenticates", st == 200 and me.get("kind") == "host", me)
    check("host is NOT admin", me.get("kind") != "admin", me)

    # --------------------------------------------- 2. host cannot escalate
    st, _ = call("GET", "/v1/admin/pending", mac)
    check("host cannot read admin pending queue", st == 403, st)
    st, r = call("POST", "/v1/admin/hosts", mac,
                 {"host_id": "evil", "allowed_projects": ["x"]})
    check("host cannot enroll hosts", st == 403, st)
    st, r = call("POST", "/v1/run-tokens", mac,
                 {"project": "secret-proj", "role": "worker", "run_id": "r1"})
    check("host cannot mint token for un-enrolled project", st == 403, st)
    st, r = call("POST", "/v1/run-tokens", mac,
                 {"project": "worker-memory", "role": "worker", "run_id": "r1",
                  "permissions": ["read", "propose", "admin"]})
    check("minted token cannot carry admin permission",
          st == 200 and "admin" not in r.get("permissions", []), r.get("permissions"))
    tok_a = r["token"]
    tok_a_id = r["token_id"]

    # win host is enrolled ONLY for worker-memory; mac also has demo-app
    st, r = call("POST", "/v1/run-tokens", mac,
                 {"project": "demo-app", "role": "worker", "run_id": "r2"})
    check("host mints token for its other enrolled project", st == 200, st)
    tok_b = r["token"]

    st, r = call("POST", "/v1/run-tokens", win,
                 {"project": "demo-app", "role": "worker", "run_id": "r3"})
    check("win cannot mint for demo-app (not enrolled)", st == 403, st)

    # A host credential authenticates the MACHINE. It may mint and read shared
    # scope, but project memory requires a scoped run token.
    st, _ = call("GET", "/v1/memories?scope=project&project=worker-memory", mac)
    check("host key cannot list project memory without a run token", st == 403, st)
    st, _ = call("GET", "/v1/export?scope=project&project=worker-memory", mac)
    check("host key cannot export project memory", st == 403, st)
    st, _ = call("POST", "/v1/memories/search", mac,
                 {"query": "anything", "scope": "project", "project": "worker-memory"})
    check("host key cannot search project memory", st == 403, st)
    st, _ = call("GET", "/v1/memories?scope=shared", mac)
    check("host key CAN read shared scope", st == 200, st)

    # read-only token for the approval test
    st, r = call("POST", "/v1/run-tokens", mac,
                 {"project": "worker-memory", "role": "reader", "run_id": "r4",
                  "permissions": ["read"]})
    tok_ro = r["token"]

    # ------------------------------------------- 3. proposals are not authority
    st, p1 = call("POST", "/v1/memories/propose", tok_a, {
        "scope": "project", "project": "worker-memory", "kind": "decision",
        "text": f"{SYNTH} The gateway must bind only the numeric Tailscale address."})
    check("worker can submit a proposal", st == 200 and p1.get("status") == "pending", p1)
    mem1 = p1["mem_id"]

    st, r = call("GET", f"/v1/memories/{mem1}", tok_a)
    check("unapproved proposal is invisible to its own author", st == 404, st)
    st, r = call("POST", "/v1/memories/search", tok_a, {
        "query": "numeric Tailscale address binding", "scope": "project",
        "project": "worker-memory"})
    check("unapproved proposal is invisible to search",
          st == 200 and not any(x["mem_id"] == mem1 for x in r["results"]), r)

    st, r = call("POST", "/v1/admin/approve", tok_ro, {"mem_id": mem1})
    check("read-only worker cannot approve", st == 403, st)
    st, r = call("POST", "/v1/memories/propose", tok_ro, {
        "scope": "project", "project": "worker-memory", "text": "nope"})
    check("read-only worker cannot propose", st == 403, st)

    # ----------------------------------------------- 4. approval + retrieval
    st, r = call("POST", "/v1/admin/approve", ADMIN, {"mem_id": mem1})
    check("admin approves and indexes", st == 200 and r.get("indexed") is True, r)

    # Thai fixture
    st, p2 = call("POST", "/v1/memories/propose", tok_a, {
        "scope": "project", "project": "worker-memory", "kind": "fact",
        "text": f"{SYNTH} เซิร์ฟเวอร์ Qdrant เปิดเฉพาะ loopback และต้องใช้ API key เสมอ"})
    mem2 = p2["mem_id"]
    call("POST", "/v1/admin/approve", ADMIN, {"mem_id": mem2})

    time.sleep(1)
    st, r = call("POST", "/v1/memories/search", tok_a, {
        "query": "which address does the gateway listen on?",
        "scope": "project", "project": "worker-memory"})
    check("english semantic retrieval finds approved fixture",
          st == 200 and any(x["mem_id"] == mem1 for x in r["results"]),
          [x["text"][:60] for x in r.get("results", [])])

    st, r = call("POST", "/v1/memories/search", tok_a, {
        "query": "คิวแดรนต์ ใช้คีย์ไหม ปลอดภัยแค่ไหน",
        "scope": "project", "project": "worker-memory"})
    check("thai semantic retrieval finds approved fixture",
          st == 200 and any(x["mem_id"] == mem2 for x in r["results"]),
          [x["text"][:60] for x in r.get("results", [])])

    # Cross-lingual: English query must retrieve the Thai-language memory
    st, r = call("POST", "/v1/memories/search", tok_a, {
        "query": "is the vector database exposed to the network?",
        "scope": "project", "project": "worker-memory"})
    check("cross-lingual EN query retrieves TH memory",
          any(x["mem_id"] == mem2 for x in r.get("results", [])),
          [x["text"][:50] for x in r.get("results", [])])

    # ------------------------------------------- 5. cross-project isolation
    st, pb = call("POST", "/v1/memories/propose", tok_b, {
        "scope": "project", "project": "demo-app", "kind": "fact",
        "text": f"{SYNTH} demo-app tile themes live under the art pipeline root."})
    memB = pb["mem_id"]
    call("POST", "/v1/admin/approve", ADMIN, {"mem_id": memB})
    time.sleep(1)

    st, r = call("GET", f"/v1/memories/{memB}", tok_a)
    check("project A cannot GET project B memory by exact id", st == 404, st)
    st, r = call("POST", "/v1/memories/search", tok_a, {
        "query": "demo-app tile themes art pipeline", "scope": "project",
        "project": "worker-memory"})
    check("project A search cannot surface project B",
          not any(x["mem_id"] == memB for x in r.get("results", [])), r)
    st, r = call("POST", "/v1/memories/search", tok_a, {
        "query": "demo-app tile themes", "scope": "project", "project": "demo-app"})
    check("forged project filter in body is rejected (A asking for B)", st == 403, st)
    st, r = call("GET", "/v1/memories?scope=project&project=demo-app", tok_a)
    check("forged project filter in query string is rejected", st == 403, st)
    st, r = call("GET", "/v1/export?scope=project&project=demo-app", tok_a)
    check("cross-project export is rejected", st == 403, st)
    st, r = call("POST", "/v1/admin/update", tok_a, {
        "mem_id": memB, "text": "hijacked", "expected_revision": 1})
    check("worker cannot update another project's memory", st == 403, st)
    st, r = call("DELETE", f"/v1/admin/memories/{memB}", tok_a)
    check("worker cannot delete another project's memory", st == 403, st)

    # guessed / malformed ids must not leak existence
    st, r = call("GET", "/v1/memories/mem_deadbeefdeadbeef", tok_a)
    check("guessed id returns 404, no existence oracle", st == 404, st)

    # ----------------------------------------------- 6. update / supersede
    st, r = call("POST", "/v1/admin/update", ADMIN, {
        "mem_id": mem1, "text": f"{SYNTH} The gateway binds 127.0.0.1:19642 only.",
        "expected_revision": 1})
    check("admin update creates revision 2", st == 200 and r.get("revision") == 2, r)
    mem1_v2 = r["mem_id"]
    st, r = call("POST", "/v1/admin/update", ADMIN, {
        "mem_id": mem1, "text": "stale writer", "expected_revision": 1})
    check("stale expected_revision is rejected (optimistic concurrency)",
          st == 409, st)
    st, r = call("GET", f"/v1/memories/{mem1}", tok_a)
    check("superseded revision is no longer readable", st == 404, st)
    time.sleep(1)
    st, r = call("POST", "/v1/memories/search", tok_a, {
        "query": "what address does the gateway bind", "scope": "project",
        "project": "worker-memory"})
    ids = [x["mem_id"] for x in r.get("results", [])]
    check("search returns new revision and drops the old one",
          mem1_v2 in ids and mem1 not in ids, ids)

    # ------------------------------------------ 7. concurrency / idempotency
    st, p3 = call("POST", "/v1/memories/propose", tok_a, {
        "scope": "project", "project": "worker-memory",
        "text": f"{SYNTH} concurrency probe record"})
    mem3 = p3["mem_id"]
    outcomes = []
    lock = threading.Lock()

    def approve_once():
        s, _ = call("POST", "/v1/admin/approve", ADMIN, {"mem_id": mem3})
        with lock:
            outcomes.append(s)

    ths = [threading.Thread(target=approve_once) for _ in range(5)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    check("exactly one concurrent approval wins",
          outcomes.count(200) == 1 and outcomes.count(409) == 4, outcomes)

    st, r = call("POST", "/v1/admin/reconcile", ADMIN)
    check("reconcile is callable and idempotent", st == 200, r)
    st, r2 = call("POST", "/v1/admin/reconcile", ADMIN)
    check("second reconcile is a no-op", st == 200 and r2.get("reindexed") == 0, r2)

    # ------------------------------------------------ 8. delete hides copies
    st, r = call("DELETE", f"/v1/admin/memories/{mem1_v2}", ADMIN)
    check("delete removes the whole lineage",
          st == 200 and len(r.get("deleted", [])) >= 2, r)
    st, r = call("GET", f"/v1/memories/{mem1_v2}", tok_a)
    check("deleted memory is not readable", st == 404, st)
    time.sleep(1)
    st, r = call("POST", "/v1/memories/search", tok_a, {
        "query": "what address does the gateway bind", "scope": "project",
        "project": "worker-memory"})
    ids = [x["mem_id"] for x in r.get("results", [])]
    check("deleted memory and all derived copies vanish from search",
          mem1 not in ids and mem1_v2 not in ids, ids)

    # ------------------------------------------------- 9. token revocation
    st, _ = call("POST", f"/v1/admin/run-tokens/{tok_a_id}/revoke", ADMIN)
    check("revoked run token is rejected",
          call("GET", "/v1/whoami", tok_a)[0] == 401, "still valid")
    st, _ = call("POST", f"/v1/admin/run-tokens/{tok_a_id}/revoke", ADMIN)
    check("re-revoking an already-revoked token is 404, not fake success",
          st == 404, st)
    st, _ = call("POST", "/v1/admin/run-tokens/run_nonexistent/revoke", ADMIN)
    check("revoking a nonexistent token is 404", st == 404, st)
    st, _ = call("POST", "/v1/admin/hosts/host_nonexistent/revoke", ADMIN)
    check("revoking a nonexistent host is 404", st == 404, st)

    # Revocation is exercised on a SYNTHETIC host created here and torn down in
    # the cleanup block -- never on a real enrolled member such as host_win,
    # which must keep working for the machines that depend on it.
    synth_host = f"synth-{int(time.time())}"
    st, r = call("POST", "/v1/admin/hosts", ADMIN,
                 {"host_id": synth_host, "allowed_projects": ["worker-memory"],
                  "tailscale_ip": None})
    check("synthetic host enrolled for the revocation test", st == 200, r)
    synth_key = r["host_key"]
    synth_id = r["host_id"]
    st, r = call("POST", "/v1/run-tokens", synth_key,
                 {"project": "worker-memory", "role": "w", "run_id": "rv"})
    tok_w = r["token"]

    # Re-enrolling an existing host must NOT silently rotate its key...
    st, r2 = call("POST", "/v1/admin/hosts", ADMIN,
                  {"host_id": synth_host, "allowed_projects": ["worker-memory"]})
    check("re-enroll does not silently re-key an active host",
          st == 200 and "host_key" not in r2, r2)
    check("synthetic host key still valid after re-enroll",
          call("GET", "/v1/whoami", synth_key)[0] == 200, "key changed")

    st, _ = call("POST", f"/v1/admin/hosts/{synth_id}/revoke", ADMIN)
    check("host revocation succeeds", st == 200, st)
    st, _ = call("GET", "/v1/whoami", synth_key)
    check("revoked host key is rejected", st == 401, st)
    st, _ = call("GET", "/v1/whoami", tok_w)
    check("revoking a host kills tokens it already minted", st == 401, st)

    # ...and a REVOKED host is not resurrected by a plain re-enroll.
    st, _ = call("POST", "/v1/admin/hosts", ADMIN,
                 {"host_id": synth_host, "allowed_projects": ["worker-memory"]})
    check("revoked host is not silently resurrected by re-enroll", st == 409, st)
    st, _ = call("GET", "/v1/whoami", synth_key)
    check("revoked host still rejected after the re-enroll attempt", st == 401, st)

    # Explicit administrative reactivation is the only way back.
    st, r = call("POST", "/v1/admin/hosts", ADMIN,
                 {"host_id": synth_host, "allowed_projects": ["worker-memory"],
                  "reactivate": True})
    check("explicit reactivation works and issues a new key",
          st == 200 and r.get("action") == "reactivated" and "host_key" in r, r)
    check("the old revoked key stays dead after reactivation",
          call("GET", "/v1/whoami", synth_key)[0] == 401, "old key revived")
    call("POST", f"/v1/admin/hosts/{synth_id}/revoke", ADMIN)

    # ------------------------------ 9b. real members survive unchanged
    for name in ("mac", "win", "node-b"):
        st, me = call("GET", "/v1/whoami", hostkey(name))
        check(f"enrolled member {name} still authenticates after remediation",
              st == 200 and me.get("kind") == "host", me)

    # ------------------------------------------- 10. dependency fail-closed
    print("\n-- stopping embed service to prove fail-closed --")
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/io.santawork.workermem.embed"],
                   capture_output=True)
    time.sleep(4)
    st, r = call("POST", "/v1/memories/search", ADMIN, {
        "query": "anything at all", "scope": "project", "project": "worker-memory"},
        timeout=40)
    check("search fails closed when embedding backend is down (no fake success)",
          st >= 500, f"status={st} body={r}")
    check("failure response leaks no internals",
          "Traceback" not in json.dumps(r) and "embedding service" not in json.dumps(r), r)
    st, r = call("GET", "/v1/memories?scope=project&project=worker-memory", ADMIN)
    check("non-vector reads still serve authoritative data during outage",
          st == 200, st)
    check("outage does not leak stale/unapproved rows",
          all(x["status"] == "approved" for x in r.get("results", [])), r)
    subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}",
                    os.path.expanduser("~/Library/LaunchAgents/io.santawork.workermem.embed.plist")],
                   capture_output=True)
    for _ in range(40):
        time.sleep(2)
        s, _ = call("POST", "/v1/memories/search", ADMIN, {
            "query": "recovery probe", "scope": "project", "project": "worker-memory"})
        if s == 200:
            break
    check("service recovers automatically after backend returns", s == 200, s)

    # -------------------------------------------------------- 11. cleanup
    print("\n-- cleaning synthetic fixtures --")
    st, allrec = call("GET", "/v1/export?scope=project&project=worker-memory", ADMIN)
    st2, allrec2 = call("GET", "/v1/export?scope=project&project=demo-app", ADMIN)
    for rec in allrec.get("results", []) + allrec2.get("results", []):
        if rec["text"].startswith("SYNTH-"):
            call("DELETE", f"/v1/admin/memories/{rec['mem_id']}", ADMIN)
    st, a1 = call("GET", "/v1/export?scope=project&project=worker-memory", ADMIN)
    st, a2 = call("GET", "/v1/export?scope=project&project=demo-app", ADMIN)
    left = [r for r in a1.get("results", []) + a2.get("results", [])
            if r["text"].startswith("SYNTH-")]
    check("all synthetic fixtures removed", not left, left)

    # audit must exist and carry no secrets
    st, aud = call("GET", "/v1/admin/audit?limit=200", ADMIN)
    blob = json.dumps(aud)
    check("audit trail recorded", st == 200 and len(aud.get("results", [])) > 10,
          len(aud.get("results", [])))
    check("audit contains no secret material",
          ADMIN.split(".")[1] not in blob and mac.split(".")[1] not in blob, "leak!")

    npass = sum(1 for r in RESULTS if r["pass"])
    print(f"\n==== {npass}/{len(RESULTS)} passed ====")
    with open(os.path.join(ROOT, "evidence/acceptance.json"), "w") as fh:
        json.dump({"run": SYNTH, "base": BASE, "passed": npass,
                   "total": len(RESULTS), "results": RESULTS}, fh, indent=2)
    return 0 if npass == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
