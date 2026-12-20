"""Built-in Skill Resolver (SQLite WAL + CPU embeddings, zero external services).

Payload compatible with mods/claude-mod/src/services/bridgeClient.ts and dashboard/svc_skills.py:
  GET  /health        -> {"status": "ok", "mode": "builtin-cpu"}
  POST /rpc           -> {action, payload} for resolve / export / learn_skill / forget_skill /
                         inventory_get
"""
from __future__ import annotations

import base64
import hashlib
import re
import sqlite3
import threading
import time
from pathlib import Path

from .cpu_embedder import CpuEmbedder
from .vector_store import VectorStore

MAX_SKILL_MD = 512 * 1024
_FM_NAME = re.compile(r"^name:\s*[\"']?([^\"'\n]+?)[\"']?\s*$", re.M)
_FM_DESC = re.compile(r"^description:\s*[\"']?([^\"'\n]+?)[\"']?\s*$", re.M)


def _meta_from_md(skill_md: str) -> tuple:
    name = desc = ""
    m = re.match(r"^---\s*\n([\s\S]*?)\n---", skill_md)
    if m:
        nm = _FM_NAME.search(m.group(1))
        dm = _FM_DESC.search(m.group(1))
        name = nm.group(1).strip() if nm else ""
        desc = dm.group(1).strip() if dm else ""
    if not desc:
        for line in skill_md.splitlines():
            line = line.strip().lstrip("#").strip()
            if line and not line.startswith("---") and not line.startswith("name:"):
                desc = line[:200]
                break
    return name, desc


def _keywords(text: str) -> set:
    low = (text or "").lower()
    toks = set(re.findall(r"[a-z0-9]+", low))
    for run in re.findall(r"[\u0e00-\u0e7f]{2,}", low):
        toks.add(run)
        if len(run) >= 3:
            toks.update(run[i:i + 3] for i in range(len(run) - 2))
    return toks


class BuiltinSkills:
    def __init__(self, state_dir, embedder=None):
        self.state_dir = Path(state_dir)
        central = self.state_dir / "central"
        central.mkdir(parents=True, exist_ok=True)
        self.db_path = central / "skills_store.db"
        self.embedder = embedder or CpuEmbedder()
        self.vectors = VectorStore(self.db_path)
        self._synced_sig: tuple[str, int] | None = None
        self._reindex_lock = threading.Lock()
        self._db_lock = threading.RLock()
        self._con = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        with self._db_lock:
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.execute("PRAGMA synchronous=NORMAL")
            self._con.executescript("""
                CREATE TABLE IF NOT EXISTS skills (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '', skill_md TEXT NOT NULL DEFAULT '',
                    source_dir TEXT NOT NULL DEFAULT '', owner_client_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS companions (
                    skill_id TEXT NOT NULL, rel_path TEXT NOT NULL,
                    content_base64 TEXT NOT NULL DEFAULT '', PRIMARY KEY (skill_id, rel_path));
            """)
            self._con.commit()

    def _ensure_vectors_current(self) -> None:
        sig_fn = getattr(self.embedder, "signature", None)
        with self._db_lock:
            skill_cnt = int(self._con.execute("SELECT COUNT(*) FROM skills").fetchone()[0])
        vec_cnt = self.vectors.count("skills")
        cur_sig = self.vectors.collection_signature("skills")
        if cur_sig is None and skill_cnt == 0:
            return
        self.embedder.ensure_loaded()
        target_sig = sig_fn() if callable(sig_fn) else (self.embedder.model_id, int(self.embedder.dim))
        if self._synced_sig == target_sig and cur_sig == target_sig and (skill_cnt == 0 or vec_cnt > 0):
            return
        with self._reindex_lock:
            cur_sig = self.vectors.collection_signature("skills")
            vec_cnt = self.vectors.count("skills")
            if cur_sig == target_sig and (skill_cnt == 0 or vec_cnt > 0):
                self._synced_sig = target_sig
                return
            with self._db_lock:
                rows = self._con.execute("SELECT id, name, description, skill_md FROM skills").fetchall()
            # Compute ONNX embeddings OUTSIDE _db_lock, then swap atomically.
            items = []
            if rows:
                texts = [f"{r[1]}\n{r[2]}\n{r[3][:2000]}" for r in rows]
                vecs = self.embedder.embed(texts, kind="passage")
                items = [
                    (r[0], vec, {"id": r[0], "name": r[1], "description": r[2]})
                    for r, vec in zip(rows, vecs)
                ]
            with self._db_lock:
                live_ids = {r[0] for r in self._con.execute("SELECT id FROM skills").fetchall()}
                filtered = [it for it in items if it[0] in live_ids]
                self.vectors.replace_collection("skills", filtered, *target_sig)
                self._synced_sig = target_sig

    def learn(self, payload: dict) -> tuple:
        self._ensure_vectors_current()
        skill_id = str((payload or {}).get("skill_id") or "").strip()
        skill_md = str(payload.get("skill_md") or "")
        if not skill_id or len(skill_id) > 128:
            return 400, {"error": "skill_id required"}
        if not skill_md or len(skill_md) > MAX_SKILL_MD:
            return 400, {"error": "skill_md must be 1-%d chars" % MAX_SKILL_MD}
        fm_name, fm_desc = _meta_from_md(skill_md)
        name = str(payload.get("skill_name") or fm_name or skill_id)[:200]
        desc = (str(payload.get("description") or "").strip() or fm_desc)[:500]
        companions = []
        for comp in payload.get("companion_files") or payload.get("companions") or []:
            if not isinstance(comp, dict) or not comp.get("rel_path"):
                continue
            content_b64 = str(comp.get("content_base64") or "")
            if not content_b64 and comp.get("content") is not None:
                raw = comp["content"]
                content_b64 = base64.b64encode(
                    raw.encode() if isinstance(raw, str) else bytes(raw)).decode()
            companions.append((str(comp["rel_path"])[:512], content_b64))
        vec = self.embedder.embed([f"{name}\n{desc}\n{skill_md[:2000]}"], kind="passage")[0]
        now = time.time()
        with self._db_lock, self._con:
            self._con.execute(
                "INSERT OR REPLACE INTO skills (id, name, description, skill_md, source_dir,"
                " owner_client_id, created_at, updated_at) VALUES (?,?,?,?,?,?,"
                " COALESCE((SELECT created_at FROM skills WHERE id=?), ?), ?)",
                (skill_id, name, desc, skill_md, str(payload.get("source_dir") or "")[:1024],
                 str(payload.get("owner_client_id") or "")[:128], skill_id, now, now))
            self._con.execute("DELETE FROM companions WHERE skill_id=?", (skill_id,))
            self._con.executemany(
                "INSERT INTO companions (skill_id, rel_path, content_base64) VALUES (?,?,?)",
                [(skill_id, rel, b64) for rel, b64 in companions])
        self.vectors.upsert("skills", skill_id, vec,
                            {"id": skill_id, "name": name, "description": desc})
        sig_fn = getattr(self.embedder, "signature", None)
        target_sig = sig_fn() if callable(sig_fn) else (self.embedder.model_id, int(self.embedder.dim))
        if self._synced_sig != target_sig:
            self.vectors.set_collection_signature("skills", *target_sig)
            self._synced_sig = target_sig
        return 200, {"status": "ok", "skill_id": skill_id, "name": name,
                     "companion_count": len(companions)}

    def learn_from_gate(self, payload: dict) -> None:
        self.learn(payload if isinstance(payload, dict) else {})

    def forget(self, skill_id: str) -> tuple:
        skill_id = str(skill_id or "").strip()
        with self._db_lock, self._con:
            cur = self._con.execute("DELETE FROM skills WHERE id=?", (skill_id,))
            self._con.execute("DELETE FROM companions WHERE skill_id=?", (skill_id,))
        self.vectors.delete("skills", skill_id)
        return 200, {"status": "ok", "skill_id": skill_id, "deleted": bool(cur.rowcount)}

    def inventory(self) -> tuple:
        with self._db_lock:
            rows = self._con.execute(
                "SELECT s.id, s.name, s.description, s.updated_at, s.source_dir, s.skill_md,"
                " (SELECT COUNT(*) FROM companions c WHERE c.skill_id = s.id) FROM skills s"
                " ORDER BY s.updated_at DESC").fetchall()
        return 200, {"client_id": "santawork", "generation": len(rows), "skills": [
            {"id": r[0], "name": r[1], "description": r[2], "updated_at": r[3],
             "sha256": hashlib.sha256((r[5] or "").encode("utf-8")).hexdigest(),
             "companion_count": int(r[6]), "source_dir": r[4]} for r in rows]}

    def export(self, skill_id: str, owner_client_id: str = "") -> tuple:
        with self._db_lock:
            row = self._con.execute("SELECT * FROM skills WHERE id=?",
                                    (str(skill_id or "").strip(),)).fetchone()
            if not row:
                return 404, {"error": "skill not found"}
            comps = [{"rel_path": r[0], "content_base64": r[1]} for r in self._con.execute(
                "SELECT rel_path, content_base64 FROM companions WHERE skill_id=? ORDER BY rel_path",
                (row[0],)).fetchall()]
        return 200, {"skill_id": row[0], "skill_name": row[1], "skill_md": row[3],
                     "companion_files": comps, "source_dir": row[4],
                     "owner_client_id": row[5] or owner_client_id}

    def resolve(self, query: str, limit: int = 5) -> tuple:
        query = str(query or "").strip()
        if not query:
            return 400, {"error": "query required"}
        limit = max(1, min(int(limit or 5), 50))
        with self._db_lock:
            rows = self._con.execute("SELECT id, name, description, skill_md FROM skills").fetchall()
        if not rows:
            return 200, {"shortlist": [], "skills": [], "selector": "cpu_embedding"}
        sem = {}
        try:
            self._ensure_vectors_current()
            for item_id, score, _ in self.vectors.search(
                    "skills", self.embedder.embed([query], kind="query")[0], limit=len(rows)):
                sem[item_id] = score
        except Exception:
            pass
        q_tokens = _keywords(query)
        scored = []
        for sid, name, desc, skill_md in rows:
            kw = _keywords(f"{name} {desc}") | _keywords(skill_md[:1500])
            kw_score = len(q_tokens & kw) / max(len(q_tokens), 1)
            title_score = len(q_tokens & _keywords(name)) / max(len(q_tokens), 1)
            score = 0.6 * sem.get(sid, 0.0) + 0.3 * kw_score + 0.1 * title_score
            scored.append({"id": sid, "name": name, "description": desc,
                           "score": round(score, 6), "selector": "cpu_embedding"})
        scored.sort(key=lambda s: -s["score"])
        shortlist = scored[:limit]
        return 200, {"shortlist": shortlist, "skills": shortlist,
                     "selector": "cpu_embedding", "count": len(scored)}

    def handle(self, method: str, subpath: str, query: dict, body: dict) -> tuple:
        method = (method or "GET").upper()
        subpath = (subpath or "").strip("/")
        if method == "GET" and subpath == "health":
            return 200, {"status": "ok", "mode": "builtin-cpu"}
        if method == "POST" and subpath == "rpc":
            body = body or {}
            action = str(body.get("action") or "")
            payload = body.get("payload") if isinstance(body.get("payload"), dict) else body
            if action == "resolve":
                return self.resolve(str(payload.get("query") or ""),
                                    payload.get("limit") or 5)
            if action == "export":
                return self.export(str(payload.get("skill_id") or ""),
                                   str(payload.get("owner_client_id") or ""))
            if action == "learn_skill":
                return self.learn(payload)
            if action == "forget_skill":
                return self.forget(str(payload.get("skill_id") or ""))
            if action == "inventory_get":
                return self.inventory()
            return 400, {"error": f"unknown action '{action}'"}
        return 404, {"error": "not_found"}
