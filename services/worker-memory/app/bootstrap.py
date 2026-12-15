"""Bootstrap: create the first admin key. Writes to a 0600 file, never stdout."""

from __future__ import annotations

import os
import sys
import time

from . import db
from .paths import SERVICE_ROOT


def main() -> int:
    out = sys.argv[1] if len(sys.argv) > 1 else str(SERVICE_ROOT / "etc/admin.key")
    label = sys.argv[2] if len(sys.argv) > 2 else "coordinator"
    kid = db.new_id("adm")
    secret, salt = db.new_secret(), db.new_secret()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO admin_keys (key_id, key_salt, key_hash, label, created_at)"
            " VALUES (?,?,?,?,?)",
            (kid, salt, db.hash_secret(secret, salt), label, time.time()),
        )
    os.makedirs(os.path.dirname(out), exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(f"{kid}.{secret}\n")
    db.audit("admin_key.create", True, actor_kind="admin", target=kid,
             detail={"label": label})
    print(f"admin key id={kid} written to {out} (mode 0600)")  # id only, no secret
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
