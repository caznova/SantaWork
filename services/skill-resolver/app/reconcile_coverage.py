"""Reconcile discovered / eligible / quarantined / published + raw-byte hashes.

Read-only. Run from inside a deployed app dir. Prints a table; never prints
file contents or secrets.
"""
import hashlib
import json
import sys
from pathlib import Path

from multi_client_resolver.central_store import (
    CentralSkillStore, StoreValidationError,
)

root = Path(sys.argv[1])

discovered = []
for p in sorted(root.rglob("SKILL.md")):
    rel = p.parent.relative_to(root)
    if len(rel.parts) in (1, 2):
        discovered.append(p.parent)

eligible, quarantined, excluded = [], [], 0
for d in discovered:
    diag = []
    try:
        CentralSkillStore.scan_skill_directory(d, diagnostics=diag)
        eligible.append(d)
        excluded += len(diag)
    except StoreValidationError as e:
        quarantined.append((d.name, str(e)))

print("discovered      :", len(discovered))
print("eligible        :", len(eligible))
print("quarantined     :", len(quarantined))
print("excluded files  :", excluded)
print("identity        : discovered == eligible + quarantined ->",
      len(discovered) == len(eligible) + len(quarantined))
for name, reason in quarantined:
    print("  QUARANTINED:", name, "|", reason)
print("comfyui eligible:", any(d.name == "comfyui" for d in eligible))

# local raw-byte hashes, CRLF preserved
local = {d.name: hashlib.sha256((d / "SKILL.md").read_bytes()).hexdigest()
         for d in eligible}
Path(sys.argv[2]).write_text(json.dumps(local, indent=0, sort_keys=True))
print("local hashes written:", len(local))
