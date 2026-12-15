"""Live central retrieval check. Prints source + top-3 ids. Read-only."""
import sys
from multi_client_resolver.central_client import build_client_from_config, resolve

cfg_path, project = sys.argv[1], sys.argv[2]
client, cfg = build_client_from_config(cfg_path)
root = cfg["skills_root"]
bad = 0
for q in sys.argv[3:]:
    r = resolve(client, root, q, project=project, top_k=3)
    src = getattr(r, "source", None)
    rows = getattr(r, "skills", None) or []
    print("\nQUERY %r -> source=%s reason=%s" % (q, src, getattr(r, "fallback_reason", None)))
    for it in rows[:3]:
        d = it if isinstance(it, dict) else {}
        print("   %-42s %s" % (d.get("id"), d.get("score")))
    if src != "central" or not rows:
        bad += 1
        print("   !! NOT CENTRAL or empty")
print("\nnon-central queries:", bad)
sys.exit(1 if bad else 0)
