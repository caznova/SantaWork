"""Server readback + hash reconciliation + live central query. Read-only."""
import json
import sys
from pathlib import Path

from multi_client_resolver.central_client import (
    build_client_from_config, resolve, scan_inventory,
)

cfg_path = sys.argv[1]
project = sys.argv[2]
queries = sys.argv[3:]

client, cfg = build_client_from_config(cfg_path)
root = cfg["skills_root"]

scanned = scan_inventory(root)
local = {s.skill_id: s.sha256 for s in scanned.snapshots}
print("local eligible :", len(local))
print("local quarantined:", len(getattr(scanned, "quarantined", []) or []))

resp = client.rpc("inventory_get", {})
rows = resp.get("skills") or resp.get("rows") or []
print("server generation:", resp.get("generation"))
print("server skills    :", len(rows))

server = {}
for r in rows:
    name = r.get("skill_id") or r.get("name") or r.get("id")
    h = r.get("sha256") or r.get("skill_md_sha256") or r.get("digest")
    if name:
        server[name] = h

only_local = sorted(set(local) - set(server))
only_server = sorted(set(server) - set(local))
common = sorted(set(local) & set(server))
mismatch = [n for n in common if server[n] and server[n] != local[n]]
print("only-local   :", len(only_local), only_local[:5])
print("only-server  :", len(only_server), only_server[:5])
print("hash mismatch: %d / %d" % (len(mismatch), len(common)))
print("comfyui: local=%s server=%s match=%s" % (
    "comfyui" in local, "comfyui" in server,
    local.get("comfyui") == server.get("comfyui")))
if "comfyui" in server:
    print("comfyui sha256:", server["comfyui"])

for q in queries:
    r = resolve(client, root, q, project=project, top_k=3)
    src = getattr(r, "source", None)
    print("\nQUERY %r -> source=%s" % (q, src))
    for it in (getattr(r, "skills", None) or getattr(r, "results", None) or [])[:3]:
        n = getattr(it, "skill_id", None) or getattr(it, "name", None)
        print("   %-40s %s" % (n, getattr(it, "score", "")))
