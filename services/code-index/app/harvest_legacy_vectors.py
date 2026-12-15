#!/usr/bin/env python3
"""Harvest legacy vectors from a Qdrant collection into the on-disk cache.

Run ON THE VM. Bounded, read-only against Qdrant: pages the collection with
vectors in small slices and writes each (chunk_hash -> vector) into the
server's sqlite vector cache so paid embeddings survive the cleanup of a
failed generation.

Validation performed per point, all recorded in the JSON summary:
  * dims must equal the configured EMBED_DIM (else the vector is INCOMPATIBLE
    with the current model and is rejected, never cached)
  * chunk_hash must be present
  * where the stored payload text is not truncated, sha256(text) must equal
    chunk_hash (proves the cache key really identifies that text)

Nothing is deleted. Nothing is written to Qdrant.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(r"C:\Users\admin\services\code-index")
sys.path.insert(0, str(ROOT / "app"))

import requests  # noqa: E402
from veccache import VectorCache  # noqa: E402

EXPECT_DIM = 2560
TEXT_CAP = 20000          # app.py truncates payload text at this length
PAGE = 128


def main() -> int:
    collection = sys.argv[1] if len(sys.argv) > 1 else "default__main"
    out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else \
        ROOT / "logs" / f"harvest-{collection}.json"

    secrets = json.loads((ROOT / "private" / "secrets.json").read_text())
    qurl = secrets.get("qdrant_url", "http://127.0.0.1:6333").rstrip("/")
    headers = {"api-key": secrets["qdrant_api_key"],
               "Content-Type": "application/json"}

    cache = VectorCache(ROOT / "state" / "vectors.sqlite3")
    before = cache.count()

    summary = {"collection": collection, "scanned": 0, "cached": 0,
               "rejected_dim": 0, "no_hash": 0, "hash_verified": 0,
               "hash_mismatch": 0, "text_truncated": 0,
               "generations": {}, "dims_seen": {},
               "cache_entries_before": before}

    r = requests.get(f"{qurl}/collections/{collection}", headers=headers,
                     timeout=60)
    if r.status_code != 200:
        summary["error"] = f"collection unreachable: {r.status_code} {r.text[:200]}"
        out_path.write_text(json.dumps(summary, indent=2))
        print(json.dumps(summary))
        return 1
    summary["collection_points"] = r.json()["result"].get("points_count")

    nxt = None
    while True:
        body = {"limit": PAGE, "with_payload": True, "with_vector": True}
        if nxt is not None:
            body["offset"] = nxt
        rr = requests.post(f"{qurl}/collections/{collection}/points/scroll",
                           headers=headers, json=body, timeout=300)
        if rr.status_code != 200:
            summary["error"] = f"scroll failed: {rr.status_code} {rr.text[:200]}"
            break
        res = rr.json()["result"]
        pts = res.get("points", [])
        if not pts:
            break
        batch: dict[str, list[float]] = {}
        for p in pts:
            summary["scanned"] += 1
            pl = p.get("payload") or {}
            vec = p.get("vector")
            if isinstance(vec, dict):          # named vectors
                vec = next(iter(vec.values()), None)
            gen = pl.get("generation", "?")
            summary["generations"][gen] = summary["generations"].get(gen, 0) + 1
            if not isinstance(vec, list):
                summary["rejected_dim"] += 1
                continue
            d = len(vec)
            summary["dims_seen"][str(d)] = summary["dims_seen"].get(str(d), 0) + 1
            if d != EXPECT_DIM:
                summary["rejected_dim"] += 1
                continue
            h = pl.get("chunk_hash")
            if not h:
                summary["no_hash"] += 1
                continue
            txt = pl.get("text")
            if isinstance(txt, str):
                if len(txt) >= TEXT_CAP:
                    summary["text_truncated"] += 1
                else:
                    calc = hashlib.sha256(
                        txt.encode("utf-8", "surrogatepass")).hexdigest()
                    if calc == h:
                        summary["hash_verified"] += 1
                    else:
                        summary["hash_mismatch"] += 1
                        continue     # key does not identify the text: reject
            batch[h] = vec
        if batch:
            cache.put_many(batch)
            summary["cached"] += len(batch)
        nxt = res.get("next_page_offset")
        if nxt is None:
            break

    summary["cache_entries_after"] = cache.count()
    summary["cache_path"] = str(ROOT / "state" / "vectors.sqlite3")
    summary["expected_dim"] = EXPECT_DIM
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
