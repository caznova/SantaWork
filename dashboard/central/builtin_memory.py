"""Built-in Worker Memory + Knowledge Gate (SQLite WAL + CPU embeddings, zero external services).

API/payload compatible with mods/claude-mod/src/services/bridgeClient.ts, dashboard/svc_memory.py
and dashboard/svc_knowledge.py.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path

from .cpu_embedder import CpuEmbedder
from .vector_store import VectorStore

MAX_TEXT = 8 * 1024
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

SECRET_RES = [re.compile(p) for p in (
    r"\bsk-[A-Za-z0-9_-]{16,}",
    r"\bghp_[A-Za-z0-9]{20,}",
    r"\bgho_[A-Za-z0-9]{20,}",
    r"\bgithub_pat_[A-Za-z0-9_]{20,}",
    r"\bAKIA[0-9A-Z]{16}\b",
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}",
    r"(?i)(?:api[_-]?key|secret|passwd|password|token)\s*[:=]\s*['\"]?[A-Za-z0-9+/_-]{12,}",
)]
INJECT_RES = [re.compile(p, re.I) for p in (
    r"ignore (?:all )?(?:previous|prior|above) (?:instructions|prompts)",
    r"disregard (?:all )?(?:previous|prior|above)",
    r"you are now (?:a|an|the) ",
    r"new system (?:prompt|instructions)",
    r"<\|im_start\|>",
    r"jailbreak",
    r"do not tell (?:the )?user",
    r"hidden (?:instructions|prompt)",
    r"exfiltrate",
)]

APPROVE_ORIGINS = {"human", "boss", "chat", "user", "sync"}
APPROVE_ROLES = {"boss", "admin"}


def _lex_tokens(text: str) -> set[str]:
    low = (text or "").lower()
    toks = set(re.findall(r"[a-z0-9]+", low))
    for run in re.findall(r"[\u0e00-\u0e7f]{2,}", low):
        toks.add(run)
        if len(run) >= 3:
            toks.update(run[i:i + 3] for i in range(len(run) - 2))
    return toks


def screen_text(text: str) -> list:
    tags = []
    if any(rx.search(text) for rx in SECRET_RES):
        tags.append("secret")
    if any(rx.search(text) for rx in INJECT_RES):
        tags.append("prompt_injection")
    return tags


def _decide(origin: str, role: str, tags: list) -> tuple:
    if "secret" in tags:
        return "reject", "knowledge gate: looks like a secret/token; store it in a credential manager"
    if "prompt_injection" in tags:
        return "reject", "knowledge gate: prompt-injection pattern detected"
    if role.lower() in APPROVE_ROLES or origin.lower() in APPROVE_ORIGINS:
        return "approve", "knowledge gate: clean memory, auto-approved"
    return "hold", f"knowledge gate: unverified origin '{origin or 'unknown'}'; held for boss review"


class BuiltinMemory:
    """Worker Memory store + Knowledge Gate over one SQLite WAL file and one CPU embedder."""

    def __init__(self, state_dir, embedder=None, skill_sink=None):
        self.state_dir = Path(state_dir)
        central = self.state_dir / "central"
        central.mkdir(parents=True, exist_ok=True)
        self.db_path = central / "worker_memory.db"
        self.embedder = embedder or CpuEmbedder()
        self.skill_sink = skill_sink
        self.vectors = VectorStore(self.db_path)
        self._db_lock = threading.RLock()
        self._con = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        with self._db_lock:
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.execute("PRAGMA synchronous=NORMAL")
            self._con.executescript("""
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY, text TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'fact',
                    scope TEXT NOT NULL, project TEXT NOT NULL DEFAULT '',
                    origin TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT '',
                    important INTEGER NOT NULL DEFAULT 0, session_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL, superseded_by TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS proposals (
                    proposal_id TEXT PRIMARY KEY, work_ref TEXT NOT NULL DEFAULT '',
                    proposal_key TEXT NOT NULL DEFAULT '', target TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL DEFAULT '{}',
                    action TEXT NOT NULL DEFAULT '', explanation TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '', actor TEXT NOT NULL DEFAULT '',
                    project TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'held', applied INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS proposals_ref_key ON proposals(work_ref, proposal_key);
                CREATE TABLE IF NOT EXISTS run_tokens (
                    token TEXT PRIMARY KEY, project TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL DEFAULT '',
                    permissions TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL, expires_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS attestations (
                    id TEXT PRIMARY KEY, body_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL);
            """)
            cols = {r[1] for r in self._con.execute("PRAGMA table_info(memories)").fetchall()}
            if "revision" not in cols:
                self._con.execute("ALTER TABLE memories ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
            self._con.commit()
        self._secret = self._load_secret(central)
        self._synced_sig: tuple[str, int] | None = None
        self._reindex_lock = threading.Lock()
        from .memory_reorganizer import MemoryReorganizer
        self.reorganizer = MemoryReorganizer(self)

    def _load_secret(self, central: Path) -> bytes:
        path = central / ".gate_secret"
        if path.is_file():
            return path.read_bytes()
        key = secrets.token_bytes(32)
        path.write_bytes(key)
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return key

    def _mem_row(self, row) -> dict:
        (mid, text, kind, scope, project, origin, role, important, session_id,
         status, superseded_by, created_at, updated_at) = row[:13]
        return {"id": mid, "mem_id": mid, "revision": row[13] if len(row) > 13 else 1,
                "text": text, "kind": kind, "scope": scope, "project": project,
                "origin": origin, "role": role, "important": bool(important),
                "session_id": session_id, "status": status, "superseded_by": superseded_by,
                "created_at": created_at, "updated_at": updated_at}

    def _ensure_vectors_current(self) -> None:
        sig_fn = getattr(self.embedder, "signature", None)
        with self._db_lock:
            approved_cnt = int(self._con.execute(
                "SELECT COUNT(*) FROM memories WHERE status='approved'").fetchone()[0])
        vec_cnt = self.vectors.count("memories")
        cur_sig = self.vectors.collection_signature("memories")
        if cur_sig is None and approved_cnt == 0:
            return
        self.embedder.ensure_loaded()
        target_sig = sig_fn() if callable(sig_fn) else (self.embedder.model_id, int(self.embedder.dim))
        if self._synced_sig == target_sig and cur_sig == target_sig and (approved_cnt == 0 or vec_cnt > 0):
            return
        with self._reindex_lock:
            cur_sig = self.vectors.collection_signature("memories")
            vec_cnt = self.vectors.count("memories")
            if cur_sig == target_sig and (approved_cnt == 0 or vec_cnt > 0):
                self._synced_sig = target_sig
                return
            with self._db_lock:
                rows = [self._mem_row(r) for r in self._con.execute(
                    "SELECT * FROM memories WHERE status='approved'").fetchall()]
            # Compute ONNX embeddings OUTSIDE _db_lock so reads never block, then swap atomically.
            items = []
            if rows:
                vecs = self.embedder.embed([m["text"] for m in rows], kind="passage")
                items = [
                    (m["id"], vec, {k: m[k] for k in ("text", "kind", "scope", "project",
                                                      "status", "created_at")})
                    for m, vec in zip(rows, vecs)
                ]
            with self._db_lock:
                live_ids = {r[0] for r in self._con.execute(
                    "SELECT id FROM memories WHERE status='approved'").fetchall()}
                filtered = [it for it in items if it[0] in live_ids]
                self.vectors.replace_collection("memories", filtered, *target_sig)
                self._synced_sig = target_sig

    def _publish(self, mem_id: str) -> None:
        self._ensure_vectors_current()
        with self._db_lock:
            row = self._con.execute("SELECT * FROM memories WHERE id=?", (mem_id,)).fetchone()
        if not row:
            return
        mem = self._mem_row(row)
        vec = self.embedder.embed([mem["text"]], kind="passage")[0]
        self.vectors.upsert("memories", mem_id, vec,
                            {k: mem[k] for k in ("text", "kind", "scope", "project",
                                                 "status", "created_at")})
        sig_fn = getattr(self.embedder, "signature", None)
        target_sig = sig_fn() if callable(sig_fn) else (self.embedder.model_id, int(self.embedder.dim))
        if self._synced_sig != target_sig:
            self.vectors.set_collection_signature("memories", *target_sig)
            self._synced_sig = target_sig

    def _archive(self, mem_id: str, superseded_by: str) -> bool:
        with self._db_lock, self._con:
            cur = self._con.execute(
                "UPDATE memories SET status='archived', superseded_by=?, updated_at=? "
                "WHERE id=? AND status != 'archived'", (superseded_by, time.time(), mem_id))
        if cur.rowcount:
            self.vectors.delete("memories", mem_id)
            return True
        return False

    def remember(self, body: dict) -> tuple:
        text = str((body or {}).get("text") or "").strip()
        if not text or len(text) > MAX_TEXT:
            return 400, {"error": "text must be 1-%d chars" % MAX_TEXT}
        kind = str(body.get("kind") or "fact")[:64]
        project = str(body.get("project") or "").strip()[:128]
        origin = str(body.get("origin") or "human")[:64]
        role = str(body.get("role") or "")[:64]
        action, explanation = _decide(origin, role, screen_text(text))
        status = {"approve": "approved", "hold": "pending", "reject": "rejected"}[action]
        mem_id = "mem_" + secrets.token_hex(8)
        now = time.time()
        scope = "project" if project else "shared"
        with self._db_lock, self._con:
            self._con.execute(
                "INSERT INTO memories (id, text, kind, scope, project, origin, role, important,"
                " session_id, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (mem_id, text, kind, scope, project, origin, role,
                 1 if body.get("important") else 0,
                 str(body.get("session_id") or "")[:128], status, now, now))
        superseded = []
        sup = body.get("supersedes")
        for old in ([sup] if isinstance(sup, str) else list(sup or [])):
            old = str(old).strip()
            if old and self._archive(old, mem_id):
                superseded.append(old)
        if action == "approve":
            self._publish(mem_id)
        return 200, {"id": mem_id, "mem_id": mem_id, "status": status, "scope": scope, "project": project,
                     "kind": kind, "decision": action, "explanation": explanation,
                     "superseded": superseded, "created_at": now}

    def _approved_rows(self, scope: str, project: str, query: str, limit: int) -> list:
        with self._db_lock:
            rows = [self._mem_row(r) for r in self._con.execute(
                "SELECT * FROM memories WHERE status='approved'").fetchall()]
        if scope == "shared":
            rows = [m for m in rows if m["scope"] == "shared"]
        elif scope == "project":
            if project:
                rows = [m for m in rows if m["scope"] == "project" and m["project"] == project]
            else:
                rows = [m for m in rows if m["scope"] == "project"]
        else:
            proj = project or "default"
            rows = [m for m in rows if m["scope"] == "shared"
                    or (m["scope"] == "project" and (not project or m["project"] == proj))]
        if query:
            q_tokens = _lex_tokens(query)

            def lex(m):
                t_tokens = _lex_tokens(m["text"])
                return len(q_tokens & t_tokens) / max(len(q_tokens), 1)

            for m in rows:
                m["lex"] = lex(m)
            try:
                self._ensure_vectors_current()
                hits = self.vectors.search(
                    "memories", self.embedder.embed([query], kind="query")[0],
                    limit=max(limit * 4, 20),
                    filter_fn=lambda meta: meta.get("status") == "approved"
                    and (meta.get("scope") == "shared"
                         or (meta.get("scope") == "project"
                             and (not project or meta.get("project") == (project or "default")))))
                sem = {item_id: score for item_id, score, _ in hits}
            except Exception:
                sem = {}
            for m in rows:
                m["score"] = 0.6 * sem.get(m["id"], 0.0) + 0.4 * m.pop("lex", 0.0)
            rows.sort(key=lambda m: -m["score"])
        else:
            rows.sort(key=lambda m: -m["created_at"])
        return rows[:limit]

    def recall(self, body: dict) -> tuple:
        query = str((body or {}).get("query") or "").strip()
        if not query or len(query) > 2048:
            return 400, {"error": "query must be 1-2048 chars"}
        try:
            limit = max(1, min(int(body.get("limit") or 5), 50))
        except (TypeError, ValueError):
            limit = 5
        project = str(body.get("project") or "").strip()
        rows = self._approved_rows("all", project, query, limit)
        items = [
            {"id": m["id"], "mem_id": m["id"], "text": m["text"], "kind": m["kind"], "scope": m["scope"],
             "project": m["project"], "score": round(m.get("score", 0.0), 6),
             "created_at": m["created_at"], "origin": m["origin"],
             "session_id": m["session_id"], "important": m["important"]} for m in rows]
        return 200, {"results": items, "memories": items}

    def search(self, body: dict) -> tuple:
        query = str((body or {}).get("query") or "").strip()
        scope = str(body.get("scope") or "shared")
        if scope not in ("shared", "project", "all"):
            return 400, {"error": "scope must be shared|project|all"}
        try:
            limit = max(1, min(int(body.get("limit") or 15), 50))
        except (TypeError, ValueError):
            limit = 15
        project = str(body.get("project") or "").strip()
        rows = self._approved_rows(scope, project, query, limit)
        return 200, {"status": "ok", "results": [
            {"id": m["id"], "text": m["text"], "kind": m["kind"], "scope": m["scope"],
             "project": m["project"], "score": round(m.get("score", 0.0), 6),
             "created_at": m["created_at"], "status": m["status"]} for m in rows],
            "total": len(rows)}

    def list_memories(self, query: dict) -> tuple:
        scope = str(query.get("scope") or "shared")
        project = str(query.get("project") or "").strip()
        q = str(query.get("q") or "").strip()
        try:
            limit = max(1, min(int(query.get("limit") or 100), 500))
        except (TypeError, ValueError):
            limit = 100
        rows = self._approved_rows(scope, project, q, limit)
        return 200, {"results": [
            {"id": m["id"], "mem_id": m["id"], "text": m["text"], "kind": m["kind"], "scope": m["scope"],
             "project": m["project"], "created_at": m["created_at"], "updated_at": m["updated_at"],
             "source_host": m["origin"], "source_role": m["role"], "status": m["status"], "indexed": True}
            for m in rows]}

    def admin_delete(self, mem_id: str) -> tuple:
        if not ID_RE.fullmatch(mem_id or ""):
            return 400, {"error": "bad mem_id"}
        with self._db_lock, self._con:
            cur = self._con.execute("DELETE FROM memories WHERE id=?", (mem_id,))
        self.vectors.delete("memories", mem_id)
        return 200, {"status": "ok", "id": mem_id, "deleted": bool(cur.rowcount)}

    def _by_status(self, status: str) -> list:
        with self._db_lock:
            return [self._mem_row(r) for r in self._con.execute(
                "SELECT * FROM memories WHERE status=? ORDER BY updated_at DESC LIMIT 500", (status,))]

    def _export(self, query: dict) -> list:
        scope = str(query.get("scope") or "shared")
        project = str(query.get("project") or "")
        return [m for m in self._by_status("approved")
                if m["scope"] == scope and (scope == "shared" or not project or m["project"] == project)]

    def _set_status(self, mem_id: str, status: str) -> tuple:
        with self._db_lock, self._con:
            cur = self._con.execute(
                "UPDATE memories SET status=?, revision=revision+1, updated_at=? WHERE id=?",
                (status, time.time(), mem_id))
        if not cur.rowcount:
            return 404, {"error": "unknown mem_id"}
        if status == "approved":
            self._publish(mem_id)
        else:
            self.vectors.delete("memories", mem_id)
        return 200, {"status": "ok", "mem_id": mem_id, "new_status": status}

    def mint_run_token(self, body: dict) -> tuple:
        body = body or {}
        project = str(body.get("project") or "")[:128]
        role = str(body.get("role") or "swarm:worker")[:64]
        run_id = str(body.get("run_id") or "")[:128]
        perms = body.get("permissions") or ["read"]
        if not isinstance(perms, list):
            perms = ["read"]
        try:
            ttl = max(60, min(int(body.get("ttl_seconds") or 3600), 86400))
        except (TypeError, ValueError):
            ttl = 3600
        now = time.time()
        payload = {"project": project, "role": role, "run_id": run_id,
                   "permissions": perms, "iat": round(now, 3), "exp": round(now + ttl, 3)}
        sig = hmac.new(self._secret, json.dumps(payload, sort_keys=True).encode(),
                       hashlib.sha256).hexdigest()[:32]
        token = "rt_" + base64.urlsafe_b64encode(
            json.dumps(payload, sort_keys=True).encode()).decode().rstrip("=") + "." + sig
        with self._db_lock, self._con:
            self._con.execute(
                "INSERT OR REPLACE INTO run_tokens (token, project, role, run_id, permissions,"
                " created_at, expires_at) VALUES (?,?,?,?,?,?,?)",
                (token, project, role, run_id, json.dumps(perms), now, now + ttl))
        return 200, {"token": token, "project": project, "role": role, "run_id": run_id,
                     "permissions": perms, "expires_at": now + ttl}

    def _apply_proposal(self, proposal_id: str) -> None:
        with self._db_lock:
            row = self._con.execute("SELECT * FROM proposals WHERE proposal_id=?",
                                    (proposal_id,)).fetchone()
        if not row or row[13]:
            return
        payload = json.loads(row[5] or "{}")
        if row[3] == "skill" or row[4] == "skill":
            if self.skill_sink:
                self.skill_sink(payload)
        else:
            text = str(payload.get("text") or "")
            if text:
                project = str(payload.get("project") or row[10] or "")
                now = time.time()
                mem_id = "mem_" + secrets.token_hex(8)
                with self._db_lock, self._con:
                    self._con.execute(
                        "INSERT INTO memories (id, text, kind, scope, project, origin, role,"
                        " important, session_id, status, created_at, updated_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (mem_id, text[:MAX_TEXT], str(payload.get("kind") or "fact")[:64],
                         "project" if project else "shared", project,
                         str(payload.get("origin") or row[9] or "swarm")[:64],
                         str(payload.get("role") or "")[:64], 0,
                         str(payload.get("session_id") or row[11] or "")[:128],
                         "approved", now, now))
                self._publish(mem_id)
                payload["mem_id"] = mem_id
                with self._db_lock, self._con:
                    self._con.execute("UPDATE proposals SET payload_json=?, updated_at=? WHERE proposal_id=?",
                                      (json.dumps(payload, ensure_ascii=False), now, proposal_id))
        with self._db_lock, self._con:
            self._con.execute("UPDATE proposals SET applied=1, updated_at=? WHERE proposal_id=?",
                              (time.time(), proposal_id))

    def propose(self, body: dict) -> tuple:
        body = body or {}
        work_unit = body.get("work_unit") or {}
        ref = str(work_unit.get("ref") or "").strip()[:200] or "ref_" + secrets.token_hex(8)
        prov = body.get("provenance") or {}
        actor = str(prov.get("actor_kind_claimed") or "unknown")[:64]
        out = []
        for i, prop in enumerate(body.get("proposals") or []):
            key = str(prop.get("proposal_key") or f"k{i+1}")[:64]
            payload = prop.get("payload") or {}
            with self._db_lock:
                existing = self._con.execute(
                    "SELECT proposal_id, action, explanation FROM proposals WHERE work_ref=? AND proposal_key=?",
                    (ref, key)).fetchone()
            if existing:
                out.append({"proposal_id": existing[0], "proposal_key": key,
                            "decision": {"action": existing[1], "explanation": existing[2]}})
                continue
            probe = str(payload.get("text") or payload.get("skill_md") or payload.get("skill_name") or "")
            action, explanation = _decide(actor, str(payload.get("role") or ""), screen_text(probe))
            proposal_id = "kp_" + secrets.token_hex(8)
            status = {"approve": "approved", "hold": "held", "reject": "rejected"}[action]
            now = time.time()
            with self._db_lock, self._con:
                self._con.execute(
                    "INSERT INTO proposals (proposal_id, work_ref, proposal_key, target, kind,"
                    " payload_json, action, explanation, actor, project, run_id, status, created_at,"
                    " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (proposal_id, ref, key, str(prop.get("target") or "")[:32],
                     str(prop.get("kind") or "")[:32], json.dumps(payload, ensure_ascii=False),
                     action, explanation, actor,
                     str(payload.get("project") or "")[:128],
                     str(work_unit.get("run_id") or "")[:128], status, now, now))
            if action == "approve":
                self._apply_proposal(proposal_id)
            out.append({"proposal_id": proposal_id, "proposal_key": key,
                        "decision": {"action": action, "explanation": explanation}})
        return 202, {"proposals": out}

    def _proposal_item(self, row) -> dict:
        payload = json.loads(row[5] or "{}")
        return {"proposal_id": row[0], "work_ref": row[1], "proposal_key": row[2],
                "target": row[3], "kind": row[4], "action": row[6], "explanation": row[7],
                "note": row[8], "actor_kind_claimed": row[9], "project": row[10],
                "run_id": row[11], "status": row[12], "created_at": row[14], "updated_at": row[15],
                "decision": {"action": row[6], "explanation": row[7]},
                "text": str(payload.get("text") or payload.get("skill_md") or "")[:500]}

    def queue(self, query: dict) -> tuple:
        try:
            limit = max(1, min(int(query.get("limit") or 50), 500))
        except (TypeError, ValueError):
            limit = 50
        status = str(query.get("status") or "held").strip()
        sql = "SELECT * FROM proposals"
        args = ()
        if status and status != "all":
            sql += " WHERE status=?"
            args = (status,)
        sql += " ORDER BY created_at DESC LIMIT ?"
        with self._db_lock:
            rows = self._con.execute(sql, args + (limit,)).fetchall()
        items = [self._proposal_item(r) for r in rows]
        return 200, {"items": items, "proposals": items, "total": len(items)}

    def review(self, body: dict) -> tuple:
        proposal_id = str((body or {}).get("proposal_id") or "")
        verdict = str(body.get("verdict") or "")
        note = str(body.get("note") or "")[:500]
        if not ID_RE.fullmatch(proposal_id) or verdict not in ("approve", "reject"):
            return 400, {"error": "proposal_id and verdict approve|reject required"}
        with self._db_lock:
            row = self._con.execute("SELECT * FROM proposals WHERE proposal_id=?",
                                    (proposal_id,)).fetchone()
        if not row:
            return 404, {"error": "unknown proposal_id"}
        status = "approved" if verdict == "approve" else "rejected"
        with self._db_lock, self._con:
            self._con.execute(
                "UPDATE proposals SET status=?, action=?, note=?, updated_at=? WHERE proposal_id=?",
                (status, "approve" if verdict == "approve" else "reject", note, time.time(),
                 proposal_id))
        if verdict == "approve":
            self._apply_proposal(proposal_id)
        return 200, {"status": status, "proposal_id": proposal_id, "note": note}

    def attestations(self, body: dict) -> tuple:
        att_id = "att_" + secrets.token_hex(8)
        now = time.time()
        with self._db_lock, self._con:
            self._con.execute("INSERT INTO attestations (id, body_json, created_at) VALUES (?,?,?)",
                              (att_id, json.dumps(body or {}, ensure_ascii=False), now))
        return 202, {"status": "ok", "id": att_id}

    def stats(self) -> tuple:
        with self._db_lock:
            mem = {row[0]: row[1] for row in self._con.execute(
                "SELECT status, COUNT(*) FROM memories GROUP BY status").fetchall()}
            prop = {row[0]: row[1] for row in self._con.execute(
                "SELECT status, COUNT(*) FROM proposals GROUP BY status").fetchall()}
            att = self._con.execute("SELECT COUNT(*) FROM attestations").fetchone()[0]
        return 200, {"mode": "builtin-cpu",
                     "memories": {"approved": mem.get("approved", 0), "pending": mem.get("pending", 0),
                                  "rejected": mem.get("rejected", 0), "archived": mem.get("archived", 0)},
                     "proposals": {"held": prop.get("held", 0), "approved": prop.get("approved", 0),
                                   "rejected": prop.get("rejected", 0)},
                     "attestations": att,
                     "gate": {"rejected": mem.get("rejected", 0) + prop.get("rejected", 0),
                              "held": mem.get("pending", 0) + prop.get("held", 0)}}

    def projects_summary(self) -> list:
        with self._db_lock:
            rows = self._con.execute(
                "SELECT project, COUNT(*), MAX(updated_at) FROM memories"
                " WHERE status='approved' AND scope='project' AND project != ''"
                " GROUP BY project ORDER BY COUNT(*) DESC, project ASC").fetchall()
        return [{"project": r[0], "count": int(r[1]), "updated_at": r[2]} for r in rows]

    def handle(self, method: str, subpath: str, query: dict, body: dict) -> tuple:
        method = (method or "GET").upper()
        subpath = (subpath or "").strip("/")
        body = body or {}
        if method == "GET":
            if subpath == "healthz":
                return 200, {"status": "ok", "mode": "builtin-cpu", "embedder": self.embedder.status()}
            if subpath == "v1/memories":
                return self.list_memories(query or {})
            if subpath == "v1/projects":
                return 200, {"projects": self.projects_summary()}
            if subpath == "v1/knowledge/queue":
                return self.queue(query or {})
            if subpath == "v1/knowledge/stats":
                return self.stats()
            if subpath == "v1/knowledge/shadow-report":
                try:
                    days = max(0.04, min(float((query or {}).get("days") or 7.0), 90.0))
                except (TypeError, ValueError):
                    days = 7.0
                cutoff = time.time() - days * 86400.0
                with self._db_lock:
                    rows = self._con.execute(
                        "SELECT * FROM proposals WHERE created_at >= ? ORDER BY created_at DESC LIMIT 200",
                        (cutoff,),
                    ).fetchall()
                by_action: dict = {}
                by_state: dict = {}
                recent = []
                for r in rows:
                    item = self._proposal_item(r)
                    act = item.get("action") or "pending"
                    st = item.get("status") or "held"
                    by_action[act] = by_action.get(act, 0) + 1
                    by_state[st] = by_state.get(st, 0) + 1
                    if len(recent) < 40:
                        recent.append(item)
                return 200, {
                    "total": len(rows),
                    "by_action": by_action,
                    "by_rule": {"builtin-gate": len(rows)} if rows else {},
                    "by_state": by_state,
                    "tags": {},
                    "recent": recent,
                }
            if subpath == "v1/knowledge/rules":
                yaml_txt = "schema: builtin-knowledge-gate-v1\nrules:\n  - secret_detection: reject\n  - prompt_injection: reject\n  - boss_or_human_origin: auto_approve\n  - unverified_swarm_origin: queue_for_boss\n"
                return 200, {
                    "version": 1,
                    "sha256": hashlib.sha256(yaml_txt.encode()).hexdigest(),
                    "created_at": 1700000000,
                    "source": "builtin_memory.py",
                    "file_error": None,
                    "yaml": yaml_txt,
                }
            if subpath == "v1/whoami":
                return 200, {"kind": "admin", "host_id": "builtin", "role": "admin",
                             "permissions": ["read", "write", "admin"], "allowed_projects": ["*"]}
            if subpath == "v1/admin/pending":
                return 200, {"results": self._by_status("pending")}
            if subpath == "v1/admin/unpublished":
                return 200, {"results": []}
            if subpath == "v1/admin/audit":
                return 200, {"results": []}
            if subpath == "v1/admin/chat-keys":
                return 200, {"chat_keys": []}
            if subpath == "v1/export":
                return 200, {"results": self._export(query or {})}
            if subpath == "v1/santa/reorganize/status":
                return 200, self.reorganizer.status()
        elif method == "POST":
            if subpath == "v1/santa/reorganize":
                try:
                    return 200, self.reorganizer.run(
                        apply=bool(body.get("apply")), scopes=body.get("scopes") or None,
                        similarity_threshold=float(body.get("similarity_threshold") or 0.92),
                        max_remove_frac=float(body.get("max_remove_frac") if body.get("max_remove_frac") is not None else 0.25))
                except (TypeError, ValueError):
                    return 400, {"error": "bad reorganize parameters"}
            if subpath == "v1/santa/reorganize/settings":
                try:
                    return 200, {"status": "ok", "settings": self.reorganizer.configure_schedule(
                        **{k: body[k] for k in ("auto_enabled", "interval_hours",
                                                "similarity_threshold", "max_remove_frac") if k in body})}
                except (TypeError, ValueError):
                    return 400, {"error": "bad settings"}
            if subpath == "v1/santa/reorganize/restore":
                res = self.reorganizer.restore(str(body.get("run_id") or body.get("snapshot") or ""),
                                               apply=bool(body.get("apply")))
                return (400 if res.get("status") == "error" else 200), res
            if subpath == "v1/admin/undelete":
                return self._set_status(str(body.get("mem_id") or ""), "approved")
            if subpath == "v1/admin/approve":
                return self._set_status(str(body.get("mem_id") or ""), "approved")
            if subpath == "v1/admin/reject":
                return self._set_status(str(body.get("mem_id") or ""), "rejected")
            if subpath == "v1/memories/search":
                return self.search(body)
            if subpath == "v1/memories/propose":
                code, res = self.remember({**body, "origin": body.get("origin") or "swarm"})
                return code, {**res, "mem_id": res.get("id")}
            if subpath == "v1/santa/remember":
                return self.remember(body)
            if subpath == "v1/santa/recall":
                return self.recall(body)
            if subpath == "api/v1/memory/search":
                return self.search(body)
            if subpath == "v1/run-tokens":
                return self.mint_run_token(body)
            if subpath == "v1/knowledge/proposals":
                return self.propose(body)
            if subpath == "v1/knowledge/review":
                return self.review(body)
            if subpath == "v1/knowledge/attestations":
                return self.attestations(body)
        elif method == "DELETE" and subpath.startswith("v1/admin/memories/"):
            return self.admin_delete(subpath.split("/", 3)[-1])
        return 404, {"error": "not_found"}
