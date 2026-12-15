#!/usr/bin/env python3
"""Run batch indexing for approved unindexed memories."""
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import db, store

def main():
    rows = [dict(r) for r in db.query_all("SELECT * FROM memories WHERE status='approved' AND indexed=0")]
    total = len(rows)
    print(f"Starting indexing for {total:,} approved memories...")
    
    start_time = time.time()
    success, fail = 0, 0
    
    for i, row in enumerate(rows, 1):
        ok, err = store._try_index_row(row)
        if ok:
            success += 1
        else:
            fail += 1
            if fail <= 5:
                print(f"Error indexing {row['mem_id']}: {err}")
                
        if i % 250 == 0 or i == total:
            elapsed = time.time() - start_time
            rate = i / elapsed if elapsed > 0 else 0
            pct = (i / total) * 100
            print(f"Progress: {i:,}/{total:,} ({pct:.1f}%) | {rate:.1f} rec/s | Success: {success:,} | Fail: {fail}")
            
    total_time = time.time() - start_time
    print(f"Indexing completed in {total_time:.1f}s. Indexed: {success:,}, Failed: {fail}")

if __name__ == "__main__":
    main()
