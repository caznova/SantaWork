#!/usr/bin/env python3
"""Restart-persistence + scoped backup/restore exercise.

Proves, with real process restarts (never a machine reboot):
  * an approved fixture survives a full stack restart, byte-identical;
  * vector count and SQLite approved count agree before and after;
  * a scoped backup restores into an ISOLATED temporary Qdrant + SQLite pair,
    never touching live data or any unrelated service.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request

ROOT = os.environ.get("WM_ROOT") or os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
# Keep this default aligned with the gateway port in bin/run-gateway.sh.
BASE = os.environ.get("WM_BASE", "http://127.0.0.1:19642")
ADMIN = open(os.path.join(ROOT, "etc/admin.key")).read().strip()
QKEY = open(os.path.join(ROOT, "etc/qdrant.key")).read().strip()
UID = os.getuid()
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append({"test": name, "pass": bool(cond), "detail": str(detail)[:300]})
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else f"  <- {detail}"))
    return bool(cond)


def call(method, path, token=ADMIN, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except Exception as e:
        return getattr(e, "code", 0), {}


COLL = os.environ.get("WM_MEM0_COLLECTION", "worker_memory_mem0")


def qcount(url="http://127.0.0.1:6343", coll=None):
    coll = coll or COLL
    req = urllib.request.Request(f"{url}/collections/{coll}")
    req.add_header("api-key", QKEY)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())["result"]["points_count"]


def sql_approved(db=os.path.join(ROOT, "var/authority.db")):
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return c.execute("SELECT COUNT(*) FROM memories WHERE status='approved'").fetchone()[0]
    finally:
        c.close()


def wait_ready(tries=60):
    for _ in range(tries):
        s, _ = call("GET", "/healthz")
        if s == 200:
            s2, _ = call("POST", "/v1/memories/search",
                         body={"query": "probe", "scope": "shared"})
            if s2 == 200:
                return True
        time.sleep(2)
    return False


def main():
    tag = "SYNTH-restart-" + str(int(time.time()))
    print("=== seeding an approved fixture ===")
    s, r = call("POST", "/v1/memories/propose", body={
        "scope": "shared", "kind": "preference",
        "text": f"{tag} Reports for operator are written in Thai; internal briefs in English."})
    mem = r["mem_id"]
    s, r = call("POST", "/v1/admin/approve", body={"mem_id": mem})
    check("fixture approved and indexed", s == 200 and r.get("indexed"), r)

    before_vec, before_sql = qcount(), sql_approved()
    s, before_rec = call("GET", f"/v1/memories/{mem}")
    print(f"before: vectors={before_vec} approved_rows={before_sql}")

    # ---------------------------------------------------- real process restart
    print("\n=== restarting ALL three services (process restart, no reboot) ===")
    for svc in ("gateway", "embed", "qdrant"):
        subprocess.run(["launchctl", "kickstart", "-k",
                        f"gui/{UID}/io.santawork.workermem.{svc}"], capture_output=True)
        time.sleep(3)
    check("stack came back ready after restart", wait_ready(), "timeout")

    after_vec, after_sql = qcount(), sql_approved()
    print(f"after:  vectors={after_vec} approved_rows={after_sql}")
    check("vector count consistent across restart", before_vec == after_vec,
          f"{before_vec} -> {after_vec}")
    check("approved row count consistent across restart", before_sql == after_sql,
          f"{before_sql} -> {after_sql}")

    s, after_rec = call("GET", f"/v1/memories/{mem}")
    check("approved fixture identical after restart",
          s == 200 and after_rec.get("text") == before_rec.get("text")
          and after_rec.get("revision") == before_rec.get("revision"), after_rec)

    time.sleep(2)
    s, sr = call("POST", "/v1/memories/search", body={
        "query": "ภาษาที่ใช้เขียนรายงานให้ operator", "scope": "shared"})
    check("semantic retrieval works after restart (thai query)",
          s == 200 and any(x["mem_id"] == mem for x in sr.get("results", [])),
          [x["text"][:50] for x in sr.get("results", [])])

    pids = {}
    out = subprocess.run(["launchctl", "list"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if "workermem" in line:
            p = line.split()
            pids[p[2]] = p[0]
    check("all three services running with live PIDs",
          len(pids) == 3 and all(v != "-" for v in pids.values()), pids)
    print("PIDs:", pids)

    # ------------------------------------------------ scoped backup + restore
    print("\n=== scoped backup ===")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    bdir = os.path.join(ROOT, "backups", stamp)
    os.makedirs(bdir, mode=0o700, exist_ok=True)

    # SQLite: online backup API -- safe while WAL writers are active.
    src = sqlite3.connect(f"file:{os.path.join(ROOT,'var/authority.db')}?mode=ro", uri=True)
    dst = sqlite3.connect(os.path.join(bdir, "authority.db"))
    src.backup(dst)
    dst.close(); src.close()
    os.chmod(os.path.join(bdir, "authority.db"), 0o600)

    # Qdrant: native snapshot of OUR collection only.
    req = urllib.request.Request(
        f"http://127.0.0.1:6343/collections/{COLL}/snapshots", method="POST")
    req.add_header("api-key", QKEY)
    with urllib.request.urlopen(req, timeout=180) as r:
        snap = json.loads(r.read())["result"]["name"]
    snap_src = os.path.join(ROOT, "var/qdrant/snapshots", COLL, snap)
    shutil.copy2(snap_src, os.path.join(bdir, snap))
    os.chmod(os.path.join(bdir, snap), 0o600)
    check("backup artifacts created (sqlite + qdrant snapshot)",
          os.path.exists(os.path.join(bdir, "authority.db"))
          and os.path.exists(os.path.join(bdir, snap)), bdir)
    check("backup is owner-only",
          all((os.stat(os.path.join(bdir, f)).st_mode & 0o077) == 0
              for f in os.listdir(bdir)), "loose perms")

    print("\n=== restore into an ISOLATED temporary service (live data untouched) ===")
    tmp = os.path.join(ROOT, "var/restore-test")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(os.path.join(tmp, "storage"), mode=0o700)
    os.makedirs(os.path.join(tmp, "snapshots"), mode=0o700)
    cfg = os.path.join(tmp, "qdrant.yaml")
    with open(cfg, "w") as fh:
        fh.write(f"""log_level: INFO
storage:
  storage_path: {tmp}/storage
  snapshots_path: {tmp}/snapshots
service:
  host: 127.0.0.1
  http_port: 6353
  grpc_port: 6354
  api_key: {QKEY}
telemetry_disabled: true
""")
    os.chmod(cfg, 0o600)
    proc = subprocess.Popen([os.path.join(ROOT, "bin/qdrant"), "--config-path", cfg],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ok = False
        for _ in range(45):
            time.sleep(2)
            try:
                urllib.request.urlopen("http://127.0.0.1:6353/readyz", timeout=3)
                ok = True
                break
            except Exception:
                pass
        check("temporary isolated qdrant started on :6353", ok, "no readyz")

        # Recover the collection from the snapshot file.
        # NOTE: the `file://` location form is refused with 403 unless Qdrant is
        # started with snapshot recovery from local paths explicitly allowed, so
        # use the multipart upload endpoint, which needs no extra privilege.
        snap_path = os.path.join(bdir, snap)
        boundary = "----wmrestore" + str(int(time.time()))
        with open(snap_path, "rb") as fh:
            blob = fh.read()
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="snapshot"; filename="{snap}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode() + blob + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:6353/collections/{COLL}/snapshots/upload"
            "?priority=snapshot",
            data=body, method="POST")
        req.add_header("api-key", QKEY)
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        with urllib.request.urlopen(req, timeout=300) as r:
            rec = json.loads(r.read())
        check("snapshot recovered into isolated instance", rec.get("result") is True, rec)

        restored_vec = qcount("http://127.0.0.1:6353")
        check("restored vector count matches backup",
              restored_vec == after_vec, f"{restored_vec} vs {after_vec}")

        rdb = sqlite3.connect(f"file:{os.path.join(bdir,'authority.db')}?mode=ro", uri=True)
        row = rdb.execute("SELECT text, status, revision FROM memories WHERE mem_id=?",
                          (mem,)).fetchone()
        rdb.close()
        check("restored sqlite contains the approved fixture intact",
              row is not None and row[1] == "approved"
              and row[0] == before_rec["text"], row)

        check("live qdrant untouched by the restore drill", qcount() == after_vec,
              "live count changed")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)
    check("temporary restore instance cleaned up", not os.path.exists(tmp))

    # ------------------------------------------------------------- cleanup
    print("\n=== cleanup ===")
    call("DELETE", f"/v1/admin/memories/{mem}")
    s, r = call("GET", f"/v1/memories/{mem}")
    check("restart fixture removed afterwards", s == 404, s)
    s, ex = call("GET", "/v1/export?scope=shared")
    check("no SYNTH records remain in shared scope",
          not [x for x in ex.get("results", []) if x["text"].startswith("SYNTH-")],
          ex.get("results"))

    npass = sum(1 for r in RESULTS if r["pass"])
    print(f"\n==== {npass}/{len(RESULTS)} passed ====")
    print(f"backup retained at: {bdir}")
    with open(os.path.join(ROOT, "evidence/restart_backup.json"), "w") as fh:
        json.dump({"passed": npass, "total": len(RESULTS), "backup_dir": bdir,
                   "pids": pids, "vectors": after_vec, "approved_rows": after_sql,
                   "results": RESULTS}, fh, indent=2)
    return 0 if npass == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
