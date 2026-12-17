"""Service tab: skills — Skill Fleet view, read-only, against the SantaClaude resolver.

See svc_common.py for the handler contract. Everything here is READ-ONLY: no share grant/revoke,
no conflict_resolve, no forget/learn. Upstream reads are cached briefly (CACHE_TTL_S).

Identity: SantaClaude talks to the resolver (19753) WITHOUT a token, exactly like
mods/claude-mod/src/services/bridgeClient.ts. The resolver maps that to the anonymous "santaclaude"
client, which may call inventory_get / resolve / export but NOT sync_status (401). The fleet
sections therefore render as "unavailable" unless a SantaClaude-owned client token is provisioned at
~/.santawork/skill-resolver.token (read server-side only, never sent to the browser or logged).

Local facts (no network):
- ~/.santawork/skill-sync-state.json — id → sha256 of the last push `skill-sync` confirmed.
- SKILL.md files under the same roots `skill-sync` scans (+ the auto-learned dir) — pending edits.
- Claude transcripts — how often the prompt hook JIT-injected each skill.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import threading
import time
from collections import Counter
from pathlib import Path

import svc_common
from svc_common import SKILL_RESOLVER_URL, ServiceError, read_token, svc_json

RESOLVER_TOKEN_REL = ".santawork/skill-resolver.token"  # optional; absent today
CACHE_TTL_S = 20.0       # successful upstream reads
ERROR_TTL_S = 5.0        # failures: short, so a recovering resolver shows up quickly
LOCAL_TTL_S = 30.0       # local SKILL.md scan
USAGE_RESCAN_S = 30.0    # transcript directory listing
MAX_SKILLS = 5000
MAX_TABLE_ROWS = 500     # fleet table row bound
MAX_QUERY_CHARS = 500
HEX64 = re.compile(r"^[0-9a-f]{64}$")
# Exactly what mods/claude-mod/src/index.ts writes: `--- [SantaWork Active Skill: <id> (score 0.62)] ---`
# Legacy `[SantaClaude Active Skill: ...]` marks are NOT counted.
_INJECT_MARK = re.compile(r"\[SantaWork Active Skill: ([\w:.-]+) \(score ([0-9.]+)\)\]")

_cache: dict = {}
_cache_lock = threading.Lock()
_local_lock = threading.Lock()
_local_cache: dict = {}
_usage_lock = threading.Lock()
_usage_files: dict = {}      # path -> (mtime, size, {skill: [count, last_ts, last_score]})
_usage_listing: dict = {}    # {"at": float, "files": [Path], "days": int}


def _reset_caches() -> None:
    """Tests only."""
    with _cache_lock:
        _cache.clear()
    with _local_lock:
        _local_cache.clear()
    with _usage_lock:
        _usage_files.clear()
        _usage_listing.clear()


# ── Upstream (resolver RPC) ──

def _rpc(action: str, payload: dict, token: str = "", timeout: float = 6.0) -> dict:
    res = svc_json(SKILL_RESOLVER_URL + "/rpc", {"action": action, "payload": payload}, token=token, timeout=timeout)
    if not isinstance(res, dict):
        raise ServiceError(502, f"resolver {action}: non-object response")
    if res.get("error") and res.get("status_code"):  # CoreError delivered with a 200 (defensive)
        raise ServiceError(int(res.get("status_code") or 502), f"resolver {action}: {res.get('message') or res['error']}")
    return res


def _cached(key: str, fn, now: float | None = None):
    """Memoise fn() for CACHE_TTL_S (errors for ERROR_TTL_S). The lock is never held across the network call;
    two concurrent misses may both fetch, which is harmless for read-only RPCs."""
    now = time.time() if now is None else now
    with _cache_lock:
        hit = _cache.get(key)
    if hit is not None:
        at, ok, val = hit
        if now - at < (CACHE_TTL_S if ok else ERROR_TTL_S):
            if ok:
                return val, at
            raise val
    try:
        val = fn()
    except ServiceError as e:
        with _cache_lock:
            _cache[key] = (now, False, e)
        raise
    with _cache_lock:
        _cache[key] = (now, True, val)
    return val, now


def _inventory() -> tuple:
    def fetch() -> dict:
        raw = _rpc("inventory_get", {})
        skills = raw.get("skills")
        if not isinstance(skills, list):
            raise ServiceError(502, "resolver inventory_get: missing skills list")
        rows = []
        for s in skills[:MAX_SKILLS]:
            if isinstance(s, dict) and isinstance(s.get("id"), str):
                sha = s.get("sha256") if isinstance(s.get("sha256"), str) and HEX64.match(s["sha256"]) else ""
                rows.append({"id": s["id"], "name": str(s.get("name") or s["id"]), "sha256": sha})
        rows.sort(key=lambda r: r["id"])
        gen = raw.get("generation")
        return {"client_id": str(raw.get("client_id") or "?"),
                "generation": gen if isinstance(gen, int) else None, "skills": rows}
    return _cached("inventory_get", fetch)


def _fleet_projection(raw: dict) -> dict:
    """Fleet view: clients, latest commits, coverage gaps and conflicts (+ derived stats)."""
    clients = [c for c in (raw.get("clients") or []) if isinstance(c, dict) and isinstance(c.get("client_id"), str)]
    latest = raw.get("latest") if isinstance(raw.get("latest"), dict) else {}
    gaps = raw.get("coverage_gaps") if isinstance(raw.get("coverage_gaps"), dict) else {}
    conflicted = [c for c in (raw.get("conflicted") or []) if isinstance(c, dict) and isinstance(c.get("skill_id"), str)]
    shared = [s for s in (raw.get("shared_to_me") or []) if isinstance(s, dict)]
    resolutions = [r for r in (raw.get("conflict_resolutions") or []) if isinstance(r, dict)]
    client_ids = sorted(c["client_id"] for c in clients)
    holders = {sid: [h for h in hs if isinstance(h, str)] for sid, hs in gaps.items()
               if isinstance(sid, str) and isinstance(hs, list)}
    all_ids = sorted(set(latest) | set(holders) | {c["skill_id"] for c in conflicted})
    skills = []
    for sid in all_ids:
        info = latest.get(sid) if isinstance(latest.get(sid), dict) else {}
        held = {cid: (cid in holders[sid]) if sid in holders else True for cid in client_ids}
        skills.append({"id": sid, "last_client_id": info.get("last_client_id"),
                       "committed_at": info.get("committed_at"), "held_by": held})
    skills.sort(key=lambda s: (str(s.get("committed_at") or ""), s["id"]), reverse=True)
    decided = {r.get("skill_id") for r in resolutions}
    conflicts = []
    for c in conflicted:
        hashes = c.get("hashes") if isinstance(c.get("hashes"), dict) else {}
        conflicts.append({"skill_id": c["skill_id"], "latest": c.get("latest") if isinstance(c.get("latest"), dict) else {},
                          "hashes": {k: str(v) for k, v in hashes.items() if isinstance(v, str)},
                          "edited_at": c.get("edited_at") if isinstance(c.get("edited_at"), dict) else {},
                          "winner": c.get("winner") if isinstance(c.get("winner"), dict) else None,
                          "decided": c["skill_id"] in decided})
    total = len(skills)
    n_gaps = sum(1 for s in skills if not all(s["held_by"].values()))
    return {
        "available": True,
        "clients": [{"client_id": c["client_id"], "generation": c.get("generation"),
                     "skills_count": c.get("skills_count"), "updated_at": c.get("updated_at")} for c in clients],
        "client_ids": client_ids,
        "skills_total": total,
        "sync_pct": round(100.0 * (total - n_gaps) / (total or 1)),
        "gaps": n_gaps,
        "conflicted": conflicts,
        "shared_to_me": [{"skill_id": s.get("skill_id"), "owner_client_id": s.get("owner_client_id")} for s in shared],
        "resolutions": [{"skill_id": r.get("skill_id"), "winner_client_id": r.get("winner_client_id")} for r in resolutions],
        "skills": skills[:MAX_TABLE_ROWS],
        "truncated": total > MAX_TABLE_ROWS,
        "excluded_clients": [x for x in (raw.get("excluded_clients") or []) if isinstance(x, str)],
    }


def _fleet() -> tuple:
    token = read_token(RESOLVER_TOKEN_REL)

    def fetch() -> dict:
        raw = _rpc("sync_status", {}, token=token)
        if raw.get("status") != "ok":
            raise ServiceError(502, "resolver sync_status: unexpected response")
        return _fleet_projection(raw)
    try:
        return _cached("sync_status:" + ("token" if token else "anon"), fetch)
    except ServiceError as e:
        reason = e.message
        if e.status in (401, 403):
            reason = (f"sync_status needs a registered resolver client token (HTTP {e.status}). SantaClaude uses the "
                      "anonymous 'santaclaude' identity, which may only read its own inventory and resolve; "
                      f"{'the token in ~/' + RESOLVER_TOKEN_REL + ' was rejected' if token else 'no ~/' + RESOLVER_TOKEN_REL + ' is provisioned'}.")
        return {"available": False, "status": e.status, "reason": reason}, time.time()


# ── Local: this Mac's skill-sync state and SKILL.md roots (mirrors mods/claude-mod autoSkillLearner.ts) ──

def _skill_roots() -> list:
    roots = [("own", svc_common.santawork_home() / "skills/own")]
    if os.environ.get("SANTAWORK_SCAN_HARNESS_SKILLS") == "1":  # opt-in legacy harness dirs
        home = Path.home()
        roots += [("claude", home / ".claude/skills"), ("antigravity", home / ".gemini/config/skills"),
                  ("codex", home / ".codex/skills"), ("pi", home / ".pi/agent/skills"),
                  ("zcode", home / ".zcode/skills")]
    roots += [("extra", Path(p)) for p in os.environ.get("SANTAWORK_SKILL_SOURCES", "").split(":") if p]
    roots.append(("learned", Path(os.environ.get("SANTAWORK_LEARNED_SKILLS_DIR") or svc_common.santawork_home() / "skills" / "learned")))
    return roots


def _find_skill_files(root: Path, max_depth: int = 5) -> list:
    """findSkillFiles(): skips dot-dirs, node_modules, 'santaclaude', symlinked dirs/files."""
    found = []

    def walk(d: Path, depth: int) -> None:
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        for e in entries:
            try:
                if e.name == "SKILL.md" and e.is_file(follow_symlinks=False):
                    found.append(Path(e.path))
                elif (e.is_dir(follow_symlinks=False) and depth < max_depth and not e.name.startswith(".")
                      and e.name not in ("node_modules", "santaclaude")):
                    walk(Path(e.path), depth + 1)
            except OSError:
                continue
    walk(root, 0)
    return found


_FM = re.compile(r"^---\s*\n([\s\S]*?)\n---")
_FM_NAME = re.compile(r"^name:\s*[\"']?([^\"'\n]+?)[\"']?\s*$", re.M)


def _skill_id_for(path: Path, content: str) -> str:
    fm = _FM.match(content)
    m = _FM_NAME.search(fm.group(1)) if fm else None
    return (m.group(1) if m else path.parent.name).strip()


def _local_scan(refresh: bool = False) -> dict:
    with _local_lock:
        hit = _local_cache.get("scan")
        if not refresh and hit and time.time() - hit[0] < LOCAL_TTL_S:
            return hit[1]
        state_path = svc_common.santawork_home() / "skill-sync-state.json"
        state, state_mtime, state_error = {}, None, None
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            state = {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(raw, dict) else {}
            state_mtime = state_path.stat().st_mtime
        except FileNotFoundError:
            state_error = "no skill-sync-state.json yet (skill-sync never confirmed a push)"
        except (OSError, ValueError) as e:
            state_error = f"skill-sync-state.json unreadable: {e}"
        files = {}  # id -> {sha, root, path, mtime}; newest file wins, like syncDiscoveredSkills
        roots_meta = []
        for label, root in _skill_roots():
            paths = _find_skill_files(root)
            roots_meta.append({"root": label, "path": str(root), "exists": root.is_dir(), "skills_count": len(paths)})
            for f in paths:
                try:
                    with open(f, encoding="utf-8", errors="replace", newline="") as fh:  # keep CRLF: TS hashes raw text
                        content = fh.read()
                    mtime = f.stat().st_mtime
                except OSError:
                    continue
                sid = _skill_id_for(f, content)
                prev = files.get(sid)
                if prev is None or mtime > prev["mtime"]:
                    files[sid] = {"sha": hashlib.sha256(content.encode("utf-8")).hexdigest(), "root": label,
                                  "path": str(f), "mtime": mtime}
        out = {"state": state, "state_mtime": state_mtime, "state_error": state_error, "files": files, "roots_meta": roots_meta}
        _local_cache["scan"] = (time.time(), out)
        return out


def _local_status(sid: str, central_sha: str, local: dict) -> str:
    """synced | pending (edited since last push) | drift (central ≠ last push) | local-missing | learned | central-only."""
    pushed = local["state"].get(sid)
    f = local["files"].get(sid)
    if pushed is not None:
        if central_sha and pushed != central_sha:
            return "drift"
        if f is None:
            return "local-missing"
        return "synced" if f["sha"] == pushed else "pending"
    if f is not None and f["root"] == "learned":
        return "learned"
    return "central-only"


# ── Local: JIT injections in Claude transcripts ──

def _stats_path() -> Path:
    return svc_common.santawork_home() / "skill-stats.json"


def _reset_at() -> float:
    """Inject-stats baseline; atomically created on first read so pre-SantaWork transcripts count as 0."""
    path = _stats_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("reset_at"), (int, float)):
            return float(data["reset_at"])
    except (OSError, ValueError):
        pass
    now = time.time()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"reset_at": now}, fh)
        return now
    except FileExistsError:
        try:
            return float(json.loads(path.read_text(encoding="utf-8")).get("reset_at"))
        except (OSError, ValueError, AttributeError, TypeError):
            return now


def _write_stats_reset() -> float:
    now = time.time()
    svc_common.write_json(_stats_path(), {"reset_at": now})
    return now


def _iso_ts(text) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        return datetime.datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


def _scan_transcript(path: Path) -> dict:
    """{skill: [(ts, score), ...]} from UserPromptSubmit hook attachments only (not chat text that merely quotes
    the marker). One injection is counted once even if the hook output repeats it."""
    per: dict = {}
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if "SantaWork Active Skill" not in line or "UserPromptSubmit" not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or rec.get("type") != "attachment":
                    continue
                att = rec.get("attachment")
                if not isinstance(att, dict) or att.get("hookEvent") != "UserPromptSubmit":
                    continue
                ts = _iso_ts(rec.get("timestamp"))
                seen = {}
                for m in _INJECT_MARK.finditer(str(att.get("content") or "") + "\n" + str(att.get("stdout") or "")):
                    seen.setdefault(m.group(1), m.group(2))
                for sid, score in seen.items():
                    per.setdefault(sid, []).append((ts, float(score)))
    except OSError:
        pass
    return per


def _jit_usage(days: int = 30) -> dict:
    days = max(1, min(int(days), 365))
    root = Path.home() / ".claude" / "projects"
    with _usage_lock:  # local file I/O only, never network
        now = time.time()
        cutoff = now - days * 86400
        if (not _usage_listing or now - _usage_listing.get("at", 0) > USAGE_RESCAN_S
                or _usage_listing.get("days") != days):
            files = []
            try:
                for p in root.rglob("*.jsonl"):
                    try:
                        if p.stat().st_mtime >= cutoff:
                            files.append(p)
                    except OSError:
                        continue
            except OSError:
                pass
            _usage_listing.update({"at": now, "files": files, "days": days})
        per: dict = {}
        sessions = Counter()
        reset_at = _reset_at()
        for p in _usage_listing["files"]:
            try:
                st = p.stat()
            except OSError:
                continue
            hit = _usage_files.get(str(p))
            if hit is None or hit[0] != st.st_mtime or hit[1] != st.st_size:
                hit = _usage_files[str(p)] = (st.st_mtime, st.st_size, _scan_transcript(p))
            for sid, hits in hit[2].items():
                hits = [h for h in hits if h[0] is not None and h[0] >= cutoff and h[0] >= reset_at]  # window + clean-slate baseline
                if not hits:
                    continue
                sessions[sid] += 1
                agg = per.setdefault(sid, {"count": 0, "last_ts": None, "last_score": None})
                agg["count"] += len(hits)
                for ts, score in hits:
                    if ts is not None and (agg["last_ts"] is None or ts >= agg["last_ts"]):
                        agg["last_ts"], agg["last_score"] = ts, score
        for sid, agg in per.items():
            agg["transcripts"] = sessions[sid]
        return {"days": days, "transcripts_scanned": len(_usage_listing["files"]),
                "injected": sum(a["count"] for a in per.values()), "distinct": len(per), "skills": per}


# ── Handlers ──

def _qint(query: dict, key: str, default: int) -> int:
    try:
        return int((query.get(key) or [default])[0])
    except (TypeError, ValueError):
        return default


def _overview(query: dict) -> dict:
    out: dict = {"status": "ok", "resolver_url": SKILL_RESOLVER_URL}
    local = _local_scan()
    try:
        inv, inv_at = _inventory()
        counts = Counter(_local_status(s["id"], s["sha256"], local) for s in inv["skills"])
        out["central"] = {"ok": True, "client_id": inv["client_id"], "generation": inv["generation"],
                          "skills_total": len(inv["skills"]), "fetched_at": inv_at}
    except ServiceError as e:
        inv, counts = None, Counter()
        out["central"] = {"ok": False, "status": e.status, "error": e.message}
    central_ids = {s["id"] for s in inv["skills"]} if inv else set()
    local_only = Counter(f["root"] for sid, f in local["files"].items() if inv and sid not in central_ids)
    tracked = len(local["state"])
    out["local"] = {
        "client_id": inv["client_id"] if inv else "santaclaude",
        "state_tracked": tracked,
        "state_updated_at": local["state_mtime"],
        "state_error": local["state_error"],
        "status_counts": dict(counts),
        "sync_pct": round(100.0 * counts.get("synced", 0) / tracked) if tracked and inv else None,
        "local_only_by_root": dict(local_only),
        "roots_summary": [{**r, "local_only_count": local_only[r["root"]]} for r in local["roots_meta"]],
    }
    fleet, fleet_at = _fleet()
    fleet["fetched_at"] = fleet_at
    out["fleet"] = fleet
    usage = _jit_usage(_qint(query, "days", 30))
    top = sorted(usage["skills"].items(), key=lambda kv: (-kv[1]["count"], kv[0]))[:12]
    out["usage"] = {"days": usage["days"], "injected": usage["injected"], "distinct": usage["distinct"],
                    "transcripts_scanned": usage["transcripts_scanned"],
                    "top": [{"id": k, **v} for k, v in top]}
    out["cache_ttl_s"] = CACHE_TTL_S
    out["central_role"] = svc_common.central_role_info()
    return out


def _inventory_view(query: dict) -> dict:
    inv, inv_at = _inventory()  # ServiceError propagates (upstream status passthrough)
    local = _local_scan()
    usage = _jit_usage(_qint(query, "days", 30))["skills"]
    rows = []
    for s in inv["skills"]:
        f = local["files"].get(s["id"])
        u = usage.get(s["id"]) or {}
        rows.append({**s, "local_status": _local_status(s["id"], s["sha256"], local),
                     "local_root": f["root"] if f else None,
                     "jit_count": u.get("count", 0), "jit_last_ts": u.get("last_ts"), "jit_last_score": u.get("last_score")})
    central_ids = {s["id"] for s in inv["skills"]}
    local_only = sorted(({"id": sid, "root": f["root"]} for sid, f in local["files"].items() if sid not in central_ids),
                        key=lambda r: (r["root"], r["id"]))
    return {"status": "ok", "client_id": inv["client_id"], "generation": inv["generation"], "fetched_at": inv_at,
            "skills_total": len(rows), "skills": rows, "local_only": local_only,
            "central_role": svc_common.central_role_info(),
            # The central core exposes no chat-health check; do not fabricate one.
            "chat_health": "unavailable"}


def _resolve(query_text, limit) -> tuple:
    q = str(query_text or "").strip()
    if not q:
        return 400, {"status": "error", "message": "query required"}
    if len(q) > MAX_QUERY_CHARS:
        return 400, {"status": "error", "message": f"query longer than {MAX_QUERY_CHARS} chars"}
    try:
        n = max(1, min(int(limit), 20))
    except (TypeError, ValueError):
        n = 5
    t0 = time.time()
    raw = _rpc("resolve", {"query": q, "limit": n}, timeout=10.0)
    items = raw.get("shortlist") if isinstance(raw.get("shortlist"), list) else raw.get("skills") or []
    shortlist = []
    for it in items:
        if isinstance(it, dict) and (it.get("id") or it.get("name")):
            score = it.get("score")
            shortlist.append({"id": str(it.get("id") or it.get("name")),
                              "description": str(it.get("description") or it.get("name") or ""),
                              "score": float(score) if isinstance(score, (int, float)) else None,
                              "selector": str(it.get("selector") or "embedding")})
    # mods/claude-mod's prompt hook injects only the top hit: for a jev_choice pick (above decidedMinScore), else
    # only when score ≥ 0.52 (bridgeClient.ts minScore)
    return 200, {"status": "ok", "query": q, "limit": n, "elapsed_ms": round((time.time() - t0) * 1000),
                 "inject_threshold": 0.52, "selector": str(raw.get("selector") or "embedding"),
                 "jev_fallback": raw.get("jev_fallback"),
                 "shortlist": shortlist}


def _skill_detail(query: dict) -> tuple:
    sid = query.get("id", "")
    sid = (sid[0] if isinstance(sid, list) and sid else sid)
    if not isinstance(sid, str) or not sid.strip() or any(x in sid for x in ("/", "..", "\x00")):
        return 400, {"status": "error", "message": "invalid skill id"}
    local = _local_scan()
    info = local["files"].get(sid, {})
    if not info:  # A skill may have been installed since the cached scan.
        local = _local_scan(refresh=True)
        info = local["files"].get(sid, {})
    out = {"status": "ok", "id": sid, "local_found": False, "root": None, "path": None,
           "sha256": None, "mtime": None, "local_status": None, "content": "", "truncated": False, "companions": []}
    if info:
        path = Path(info["path"])
        try:
            if not any(path.is_relative_to(root) and path.resolve() == root.resolve() / path.relative_to(root)
                       for _, root in _skill_roots()):
                return 200, out
            with path.open(encoding="utf-8", errors="replace") as stream:
                content = stream.read(32769)
            out.update(local_found=True, root=info["root"], path=str(path), sha256=info["sha"], mtime=info["mtime"],
                       content=content[:32768], truncated=len(content) > 32768)
            for base, dirs, files in os.walk(path.parent):
                dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not (Path(base) / d).is_symlink())
                for name in sorted(files):
                    p = Path(base) / name
                    if name != "SKILL.md" and not name.startswith(".") and not p.is_symlink():
                        out["companions"].append(str(p.relative_to(path.parent)))
                        if len(out["companions"]) == 50:
                            break
                if len(out["companions"]) == 50:
                    break
        except (OSError, RuntimeError):
            pass
    try:
        inv, _ = _inventory()
        skill = next((s for s in inv["skills"] if s["id"] == sid), None)
        out["local_status"] = _local_status(sid, skill["sha256"], local) if skill else "local-only" if info else None
    except ServiceError:
        pass
    return 200, out

def handle_get(sub: str, query: dict) -> tuple | None:
    if sub == "detail":
        return _skill_detail(query)
    if sub == "overview":
        return 200, _overview(query)
    if sub == "inventory":
        return 200, _inventory_view(query)
    if sub == "usage":
        u = _jit_usage(_qint(query, "days", 30))
        rows = sorted(({"id": k, **v} for k, v in u["skills"].items()), key=lambda r: (-r["count"], r["id"]))
        return 200, {"status": "ok", **{k: v for k, v in u.items() if k != "skills"}, "skills": rows}
    return None


def handle_post(sub: str, body: dict) -> tuple | None:
    if sub == "resolve":  # read-only ranking query; POST only so the text stays out of URLs/logs
        body = body if isinstance(body, dict) else {}
        return _resolve(body.get("query"), body.get("limit", 5))
    if sub == "clear_stats":
        reset_at = _write_stats_reset()
        _reset_caches()
        return 200, {"status": "ok", "reset_at": reset_at}
    if sub == "clear_central":
        res = _rpc("clear_all", {})
        try:
            (svc_common.santawork_home() / "skill-sync-state.json").unlink()
        except OSError:
            pass
        learned = svc_common.santawork_home() / "skills" / "learned"
        if learned.is_dir():
            for md in learned.glob("*.md"):
                try:
                    md.unlink()
                except OSError:
                    pass
        _write_stats_reset()
        _reset_caches()
        return 200, {"status": "ok", "deleted": res.get("deleted", 0)}
    return None
