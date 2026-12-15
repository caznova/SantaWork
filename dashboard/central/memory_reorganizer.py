"""Built-in Memory Reorganize (in-process, CPU vectors, zero external notifications).

run(apply=False) plans; run(apply=True) executes. Every run first writes an atomic 0600 snapshot
<state_dir>/central/reorganize/snapshots/<run_id>.json, then: quarantines secret-like rows, drops
ephemeral/prompt-echo noise, and dedups exact + near-duplicate memories inside each (scope, project)
bucket (edges: cosine >= similarity_threshold, or mutual top-3 with z-score >= 1.0; components capped
at 6). A merge only archives a row when the keeper keeps every durable token of it
(validate_merge_tokens); otherwise both are kept ("fact_loss"). Writes are compare-and-swap on
`revision` and logged to runs/<run_id>/applied.jsonl; restore() reverts rows whose revision did not drift.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

import numpy as np

from .builtin_memory import SECRET_RES

MAX_COMPONENT = 6
NOISE_RES = [re.compile(p, re.I) for p in (
    r"^\s*(?:ok(?:ay)?|thanks?|thank you|done|yes|no|test(?:ing)?|hello|hi|ping|lgtm)[.!]?\s*$",
    r"^\s*(?:user|assistant|human|system)\s*:",
    r"<system-reminder>|<command-(?:name|message)>",
    r"^\s*(?:currently|right now|today|just now)\b.{0,60}$",
)]
NEGATIONS = {"not", "never", "no", "don't", "dont", "do not", "must", "avoid", "only", "without",
             "cannot", "can't", "forbidden", "prohibited", "\u0e44\u0e21\u0e48", "\u0e2b\u0e49\u0e32\u0e21", "\u0e2d\u0e22\u0e48\u0e32"}
DURABLE_RES = [re.compile(p) for p in (
    r"https?://[^\s'\"<>)]+",                       # URLs
    r"\b[\w.-]+:\d{2,5}\b",                          # host:port
    r"\b[A-Za-z_][A-Za-z0-9_]*=[^\s,;]+",            # KEY=VALUE
    r"(?<![\w])--?[A-Za-z][\w-]*",                   # flags
    r"(?:~|\.{1,2})?/?[\w.-]+(?:/[\w.-]+)+",         # paths
    r"\b[a-z]+_[a-z0-9_]+\b|\b[a-z]+[A-Z]\w*\b|\b\w+\.\w+(?:\.\w+)*\b",  # identifiers
    r"\b\d+(?:\.\d+)*\b",                            # numbers / versions
)]

def durable_tokens(text: str) -> set:
    toks = {m.group(0).rstrip(".,") for rx in DURABLE_RES for m in rx.finditer(text)}
    low = " " + text.lower() + " "
    toks |= {w for w in NEGATIONS if re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", low)}
    return {t for t in toks if t}

def validate_merge_tokens(sources: list, merged: str) -> list:
    """Durable tokens of any source missing from `merged` (empty list = merge is safe)."""
    keep = durable_tokens(merged)
    return sorted({t for s in sources for t in durable_tokens(s)} - keep)

def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())

def _write_private(path: Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(data)
    os.replace(tmp, path)

class MemoryReorganizer:
    DEFAULTS = {"auto_enabled": False, "interval_hours": 24.0, "similarity_threshold": 0.92,
                "max_remove_frac": 0.25, "last_run_at": 0.0}

    def __init__(self, memory, is_master=lambda: True):
        self.memory = memory
        self.is_master = is_master
        self.dir = memory.state_dir / "central" / "reorganize"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self.running = False

    # ------------------------------------------------------------------ settings / schedule

    def settings(self) -> dict:
        try:
            data = json.loads((self.dir / "settings.json").read_text())
        except (OSError, ValueError):
            data = {}
        return {**self.DEFAULTS, **{k: v for k, v in data.items() if k in self.DEFAULTS}}

    def _save_settings(self, data: dict) -> None:
        _write_private(self.dir / "settings.json", json.dumps(data, indent=2))

    def configure_schedule(self, auto_enabled=None, interval_hours=None, similarity_threshold=None,
                           max_remove_frac=None) -> dict:
        cur = self.settings()
        if auto_enabled is not None:
            cur["auto_enabled"] = bool(auto_enabled)
        if interval_hours is not None:
            cur["interval_hours"] = max(0.25, min(float(interval_hours), 24 * 30))
        if similarity_threshold is not None:
            cur["similarity_threshold"] = max(0.5, min(float(similarity_threshold), 1.0))
        if max_remove_frac is not None:
            cur["max_remove_frac"] = max(0.0, min(float(max_remove_frac), 1.0))
        self._save_settings(cur)
        return cur

    def tick(self) -> dict | None:
        cfg = self.settings()
        if not cfg["auto_enabled"] or not self.is_master() or self.running:
            return None
        if time.time() - float(cfg["last_run_at"] or 0) < float(cfg["interval_hours"]) * 3600:
            return None
        return self.run(apply=True, similarity_threshold=cfg["similarity_threshold"],
                        max_remove_frac=cfg["max_remove_frac"])

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()

        def loop():
            while not self._stop.wait(60.0):
                try:
                    self.tick()
                except Exception:
                    pass
        self._thread = threading.Thread(target=loop, name="santawork-memory-reorganize", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------ planning

    def _rows(self, scopes) -> list:
        con = self.memory._con
        rows = [self.memory._mem_row(r) for r in con.execute(
            "SELECT * FROM memories WHERE status='approved' ORDER BY created_at").fetchall()]
        return [r for r in rows if not scopes or r["scope"] in scopes or r["project"] in scopes]

    def _edges(self, items: list, threshold: float) -> list:
        n = len(items)
        if n < 2:
            return []
        vecs = np.asarray(self.memory.embedder.embed([m["text"] for m in items], kind="passage"),
                          dtype=np.float32)
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        vecs = vecs / norms
        sim = vecs @ vecs.T
        np.fill_diagonal(sim, -1.0)
        top = [set(np.argsort(-sim[i])[:3].tolist()) for i in range(n)]
        off = sim[~np.eye(n, dtype=bool)].reshape(n, n - 1)
        mu, sd = off.mean(axis=1), off.std(axis=1)
        edges = []
        for i in range(n):
            for j in range(i + 1, n):
                s = float(sim[i, j])
                mutual = j in top[i] and i in top[j]
                z = max((s - mu[i]) / sd[i] if sd[i] > 1e-6 else 0.0,
                        (s - mu[j]) / sd[j] if sd[j] > 1e-6 else 0.0)
                if s >= threshold or (n >= 4 and mutual and z >= 1.0 and s >= threshold - 0.15):
                    edges.append((s, i, j))
        return sorted(edges, reverse=True)

    def _components(self, n: int, edges: list) -> list:
        parent, size = list(range(n)), [1] * n

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        for _s, i, j in edges:  # strongest edges first; components never exceed MAX_COMPONENT
            a, b = find(i), find(j)
            if a != b and size[a] + size[b] <= MAX_COMPONENT:
                parent[b] = a
                size[a] += size[b]
        groups: dict = {}
        for i in range(n):
            groups.setdefault(find(i), []).append(i)
        return [g for g in groups.values() if len(g) > 1]

    def plan(self, rows: list, threshold: float, max_remove_frac: float) -> dict:
        ops, fact_loss = [], []
        clean = []
        for m in rows:
            if any(rx.search(m["text"]) for rx in SECRET_RES):
                ops.append({"type": "quarantine", "id": m["id"], "revision": m["revision"],
                            "reason": "secret"})
            elif any(rx.search(m["text"]) for rx in NOISE_RES):
                ops.append({"type": "delete", "id": m["id"], "revision": m["revision"],
                            "reason": "noise"})
            else:
                clean.append(m)
        buckets: dict = {}
        for m in clean:
            buckets.setdefault((m["scope"], m["project"]), []).append(m)
        for (_scope, _project), items in buckets.items():
            for comp in self._components(len(items), self._edges(items, threshold)):
                members = [items[i] for i in comp]
                keeper = max(members, key=lambda m: (m["important"], len(durable_tokens(m["text"])),
                                                     len(m["text"]), -m["created_at"]))
                for m in members:
                    if m is keeper:
                        continue
                    missing = validate_merge_tokens([m["text"]], keeper["text"])
                    if missing and _norm(m["text"]) != _norm(keeper["text"]):
                        fact_loss.append({"ids": [keeper["id"], m["id"]],
                                          "why": "fact_loss: " + ", ".join(missing[:10])})
                        continue
                    ops.append({"type": "merge", "id": m["id"], "revision": m["revision"],
                                "into": keeper["id"], "reason": "duplicate"})
        cap = int(max_remove_frac * len(rows))
        removable = [o for o in ops if o["type"] != "quarantine"]  # secrets are always quarantined
        deferred = removable[cap:]
        for o in deferred:
            o["status"] = "deferred"
        return {"ops": ops, "fact_loss": fact_loss, "cap": cap, "deferred": len(deferred)}

    # ------------------------------------------------------------------ run / restore

    def run(self, apply: bool = False, scopes=None, similarity_threshold: float = 0.92,
            max_remove_frac: float = 0.25) -> dict:
        if not self._lock.acquire(blocking=False):
            return {"status": "busy"}
        self.running = True
        try:
            run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "_" + secrets.token_hex(3)
            rows = self._rows(scopes)
            snap = self.dir / "snapshots" / f"{run_id}.json"
            _write_private(snap, json.dumps({"run_id": run_id, "created_at": time.time(),
                                             "rows": rows}, ensure_ascii=False))
            plan = self.plan(rows, float(similarity_threshold), float(max_remove_frac))
            run_dir = self.dir / "runs" / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            applied = conflicts = 0
            con = self.memory._con
            for op in plan["ops"]:
                if op.get("status") == "deferred":
                    continue
                if not apply:
                    op["status"] = "dry_run"
                    continue
                status = "quarantined" if op["type"] == "quarantine" else "archived"
                with con:
                    cur = con.execute(
                        "UPDATE memories SET status=?, superseded_by=?, revision=revision+1, "
                        "updated_at=? WHERE id=? AND revision=? AND status='approved'",
                        (status, op.get("into") or f"reorganize:{run_id}", time.time(),
                         op["id"], op["revision"]))
                if not cur.rowcount:
                    op["status"] = "conflict"
                    conflicts += 1
                    continue
                self.memory.vectors.delete("memories", op["id"])
                op["status"] = "applied"
                applied += 1
                with open(run_dir / "applied.jsonl", "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({**op, "after_revision": op["revision"] + 1,
                                         "ts": time.time()}) + "\n")
            summary = {"run_id": run_id, "mode": "apply" if apply else "dry_run",
                       "created_at": time.time(), "snapshot": str(snap), "rows": len(rows),
                       "similarity_threshold": similarity_threshold,
                       "max_remove_frac": max_remove_frac, "applied": applied,
                       "conflicts": conflicts, "deferred": plan["deferred"],
                       "counts": {t: sum(1 for o in plan["ops"] if o["type"] == t)
                                  for t in ("merge", "delete", "quarantine")},
                       "ops": [{k: v for k, v in o.items()} for o in plan["ops"]],
                       "fact_loss": plan["fact_loss"]}
            _write_private(run_dir / "summary.json", json.dumps(summary, ensure_ascii=False))
            if apply:
                cfg = self.settings()
                cfg["last_run_at"] = time.time()
                self._save_settings(cfg)
            return summary
        finally:
            self.running = False
            self._lock.release()

    def list_runs(self, limit: int = 20) -> list:
        out = []
        dirs = sorted((self.dir / "runs").glob("*"), key=lambda d: d.stat().st_mtime, reverse=True)
        for d in dirs[:limit]:
            try:
                s = json.loads((d / "summary.json").read_text())
            except (OSError, ValueError):
                continue
            out.append({k: s.get(k) for k in ("run_id", "mode", "created_at", "rows", "applied",
                                               "conflicts", "deferred", "counts", "snapshot")}
                       | {"fact_loss": len(s.get("fact_loss") or [])})
        return out

    def restore(self, run_id_or_snapshot: str, apply: bool = False) -> dict:
        ref = str(run_id_or_snapshot or "").strip()
        path = Path(ref) if ref.endswith(".json") else self.dir / "snapshots" / f"{ref}.json"
        snaps = (self.dir / "snapshots").resolve()
        if not re.fullmatch(r"[\w.-]+", path.name) or path.resolve().parent != snaps or not path.is_file():
            return {"status": "error", "error": "unknown snapshot"}
        rows = json.loads(path.read_text()).get("rows") or []
        run_id = path.stem
        changed = {}
        try:
            for line in (self.dir / "runs" / run_id / "applied.jsonl").read_text().splitlines():
                rec = json.loads(line)
                changed[rec["id"]] = rec["after_revision"]
        except (OSError, ValueError):
            pass
        con = self.memory._con
        restored, drifted, unchanged = [], [], 0
        for m in rows:
            cur = con.execute("SELECT status, revision FROM memories WHERE id=?", (m["id"],)).fetchone()
            if cur and cur[0] == m["status"] and cur[1] == m["revision"]:
                unchanged += 1
                continue
            if cur and cur[1] != changed.get(m["id"]):
                drifted.append(m["id"])
                continue
            restored.append(m["id"])
            if not apply:
                continue
            with con:
                if cur:
                    con.execute("UPDATE memories SET status=?, superseded_by=?, text=?, "
                                "revision=revision+1, updated_at=? WHERE id=? AND revision=?",
                                (m["status"], m["superseded_by"], m["text"], time.time(),
                                 m["id"], cur[1]))
                else:
                    con.execute(
                        "INSERT INTO memories (id, text, kind, scope, project, origin, role, important,"
                        " session_id, status, superseded_by, created_at, updated_at, revision)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (m["id"], m["text"], m["kind"], m["scope"], m["project"], m["origin"],
                         m["role"], int(m["important"]), m["session_id"], m["status"],
                         m["superseded_by"], m["created_at"], time.time(), m["revision"] + 1))
            if m["status"] == "approved":
                self.memory._publish(m["id"])
        return {"status": "ok", "mode": "apply" if apply else "dry_run", "snapshot": str(path),
                "restored": restored, "drifted": drifted, "unchanged": unchanged}

    def status(self) -> dict:
        return {"status": "ok", "running": self.running, "settings": self.settings(),
                "runs": self.list_runs(), "notifications": "none"}
