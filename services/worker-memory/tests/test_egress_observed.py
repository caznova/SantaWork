#!/usr/bin/env python3
"""Observed-egress test for the mem0 retrieval path.

The remediation task explicitly forbids claiming "no egress" on the strength of
environment flags alone. This test therefore OBSERVES the process's real
sockets while it performs actual mem0 add/search/delete work:

  * a watcher thread polls `lsof -nP -p <self> -iTCP` several times per second
    and records every TCP peer the process is connected to;
  * anything outside 127.0.0.0/8 / ::1 is recorded as external egress;
  * the PostHog telemetry endpoint (us.i.posthog.com) is resolved up front and
    its addresses are checked explicitly.

Honest limitation, stated rather than hidden: this observes sockets belonging
to THIS process at ~10 Hz for the duration of the run. A connection opened and
closed entirely between two polls could be missed, and it says nothing about
other processes. It is evidence of the expected behaviour, not a kernel-level
proof; a packet-level capture would require privileges this deployment does not
have.

Run (on the server host):
  set -a; . etc/gateway.env; set +a
  .venv310/bin/python tests/test_egress_observed.py
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.environ.get("WM_ROOT") or os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
TELEMETRY_HOSTS = ["us.i.posthog.com", "app.posthog.com", "api.openai.com"]
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append({"test": name, "pass": bool(cond), "detail": str(detail)[:400]})
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else f"  <- {detail}"))
    return bool(cond)


def peers(pid):
    """Remote endpoints of ESTABLISHED TCP sockets owned by this PID.

    Two lsof traps this works around:
      * selection criteria are OR-ed by default, so `-p PID -iTCP` lists every
        TCP socket on the MACHINE plus every file of the PID. `-a` ANDs them.
      * column-splitting the human-readable output is ambiguous (the DEVICE
        column and long command names shift fields). `-F n` emits one
        machine-readable `n<name>` record per socket instead.
    """
    out = subprocess.run(
        ["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:ESTABLISHED", "-Fn"],
        capture_output=True, text=True).stdout
    found = set()
    for line in out.splitlines():
        if not line.startswith("n") or "->" not in line:
            continue
        remote = line[1:].split("->", 1)[1]
        remote = remote.split(" ")[0]           # drop a trailing "(ESTABLISHED)"
        host = remote.rsplit(":", 1)[0].strip("[]")
        if "%" in host:                          # strip IPv6 zone index
            host = host.split("%", 1)[0]
        found.add(host)
    return found


def main():
    pid = os.getpid()

    telemetry_ips = set()
    for h in TELEMETRY_HOSTS:
        try:
            for info in socket.getaddrinfo(h, 443, proto=socket.IPPROTO_TCP):
                telemetry_ips.add(info[4][0])
        except OSError:
            pass
    print(f"resolved telemetry/cloud endpoints: {len(telemetry_ips)} addresses")

    observed = set()
    stop = threading.Event()

    def watch():
        while not stop.is_set():
            observed.update(peers(pid))
            time.sleep(0.1)

    t = threading.Thread(target=watch, daemon=True)
    t.start()

    # ---- real mem0 work under observation ---------------------------------
    from app import mem0_engine as M

    print("engine:", json.dumps(M.health()))
    vids = []
    try:
        vids.append(M.add(mem_id="mem_egress_probe",
                          text="Egress observation fixture: loopback only.",
                          scope="project", project="egress-probe",
                          revision=1, lineage_id="lin_egress"))
        M.search("loopback only fixture", "project", "egress-probe", 5)
        M.search("การสังเกตการเชื่อมต่อออกภายนอก", "project", "egress-probe", 5)
    finally:
        for v in vids:
            try:
                M.delete_vector(v)
            except Exception:
                pass
        time.sleep(1.0)
        stop.set()
        t.join(timeout=5)

    external = set()
    for host in observed:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            external.add(host)
            continue
        if not (ip.is_loopback or ip.is_unspecified):
            external.add(host)

    print(f"\nobserved TCP peers: {sorted(observed)}")
    check("all observed connections are loopback", not external, sorted(external))
    check("no connection to a telemetry/cloud endpoint",
          not (observed & telemetry_ips), sorted(observed & telemetry_ips))

    from mem0.memory import telemetry
    check("mem0 telemetry flag is disabled", telemetry.MEM0_TELEMETRY is False,
          telemetry.MEM0_TELEMETRY)
    check("posthog client is disabled",
          telemetry.AnonymousTelemetry().posthog.disabled is True, "enabled!")

    npass = sum(1 for r in RESULTS if r["pass"])
    print(f"\n==== {npass}/{len(RESULTS)} passed ====")
    ev = os.path.join(ROOT, "evidence/egress_observed.json")
    os.makedirs(os.path.dirname(ev), exist_ok=True)
    with open(ev, "w") as fh:
        json.dump({
            "passed": npass, "total": len(RESULTS),
            "observed_peers": sorted(observed),
            "external_peers": sorted(external),
            "limitation": ("~10 Hz lsof polling of this process only; a "
                           "connection opened and closed between two polls "
                           "could be missed. Not a packet capture."),
            "results": RESULTS,
        }, fh, indent=2)
    print(f"evidence: {ev}")
    return 0 if npass == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
