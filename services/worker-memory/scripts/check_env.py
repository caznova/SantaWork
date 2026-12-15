#!/usr/bin/env python3
"""Validate that the two installed venvs match their pinned requirements.

Checks, per runtime:
  * the interpreter is the expected Python minor version;
  * every pinned package is installed at EXACTLY the pinned version;
  * the runtime split is respected -- MLX must not be importable from the
    gateway runtime's requirement set, and mem0/qdrant must not be required by
    the embed runtime.

Extra packages present in a venv but absent from the pin file are reported as
warnings, not failures: both venvs were built incrementally and carry unrelated
wheels (mlx-lm, datasets, opencv...) that the services never import. They are
listed so the drift is visible rather than hidden.

Run on host:  python3 scripts/check_env.py
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

RUNTIMES = [
    {"name": "gateway", "python": os.path.join(ROOT, ".venv310/bin/python"),
     "req": os.path.join(ROOT, "requirements-gateway-py310.txt"),
     "expect": (3, 10), "forbid_import": ["mlx"]},
    {"name": "embed", "python": os.path.join(ROOT, ".venv/bin/python"),
     "req": os.path.join(ROOT, "requirements-embed-py311.txt"),
     "expect": (3, 11), "forbid_import": []},
]

LIST_SNIPPET = (
    "import importlib.metadata as m, json\n"
    "out = {}\n"
    "for d in m.distributions():\n"
    "    n = d.metadata['Name']\n"
    "    if n:\n"
    "        out[n.lower().replace('_','-')] = d.version\n"
    "print(json.dumps(out))\n"
)

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append({"check": name, "pass": bool(cond), "detail": str(detail)[:300]})
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else f"  <- {detail}"))
    return bool(cond)


def parse_req(path):
    pins = {}
    for line in open(path):
        line = line.split("#", 1)[0].strip()
        if not line or "==" not in line:
            continue
        name, ver = line.split("==", 1)
        pins[name.strip().lower().replace("_", "-")] = ver.strip()
    return pins


def main() -> int:
    warnings = []
    for rt in RUNTIMES:
        print(f"\n=== {rt['name']} ({rt['python']}) ===")
        if not check(f"{rt['name']}: interpreter exists", os.path.exists(rt["python"])):
            continue

        v = subprocess.run([rt["python"], "-c",
                            "import sys;print('%d.%d' % sys.version_info[:2])"],
                           capture_output=True, text=True).stdout.strip()
        check(f"{rt['name']}: python {rt['expect'][0]}.{rt['expect'][1]}",
              v == f"{rt['expect'][0]}.{rt['expect'][1]}", v)

        installed = json.loads(subprocess.run(
            [rt["python"], "-c", LIST_SNIPPET],
            capture_output=True, text=True).stdout or "{}")
        pins = parse_req(rt["req"])

        missing, mismatched = [], []
        for name, want in pins.items():
            got = installed.get(name)
            if got is None:
                missing.append(name)
            elif got != want:
                mismatched.append(f"{name} pinned {want} installed {got}")
        check(f"{rt['name']}: all pinned packages installed", not missing, missing)
        check(f"{rt['name']}: all versions match the pins", not mismatched, mismatched)

        extra = sorted(set(installed) - set(pins))
        if extra:
            warnings.append({"runtime": rt["name"], "unpinned_present": extra})
            print(f"WARN  {rt['name']}: {len(extra)} installed-but-unpinned packages "
                  f"(not imported by the services): {', '.join(extra[:8])}"
                  + (" ..." if len(extra) > 8 else ""))

        for mod in rt["forbid_import"]:
            check(f"{rt['name']}: '{mod}' is not in the pinned set",
                  mod not in pins and f"{mod}-metal" not in pins, mod)

    # Cross-runtime invariant: the split must be real.
    gw = parse_req(RUNTIMES[0]["req"])
    emb = parse_req(RUNTIMES[1]["req"])
    check("gateway pins mem0ai + qdrant-client",
          "mem0ai" in gw and "qdrant-client" in gw, sorted(gw)[:5])
    check("gateway does NOT pin mlx", not any(k.startswith("mlx") for k in gw),
          [k for k in gw if k.startswith("mlx")])
    check("embed pins mlx", any(k.startswith("mlx") for k in emb),
          [k for k in emb if k.startswith("mlx")])
    check("embed does NOT pin mem0ai",
          "mem0ai" not in emb, "mem0ai present")

    npass = sum(1 for r in RESULTS if r["pass"])
    print(f"\n==== {npass}/{len(RESULTS)} env checks passed ====")
    ev = os.path.join(ROOT, "evidence", "env_consistency.json")
    os.makedirs(os.path.dirname(ev), exist_ok=True)
    with open(ev, "w") as fh:
        json.dump({"passed": npass, "total": len(RESULTS),
                   "results": RESULTS, "warnings": warnings}, fh, indent=2)
    print(f"evidence: {ev}")
    return 0 if npass == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
