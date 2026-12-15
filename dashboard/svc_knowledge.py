"""Service tab: knowledge — the Knowledge Gate's background work, seen and decided from the dashboard.

What it shows (all from the worker-memory gateway on 19642, admin token read server-side only):
  * the review queue (GET /v1/knowledge/queue): what waits for the boss, why, with approve/reject
  * what the gate decided recently (GET /v1/knowledge/shadow-report): by rule, actor, source, tag
  * the rules in force (GET /v1/knowledge/rules): version, file errors, the YAML itself
Writes are only review decisions (POST /v1/knowledge/review), each one confirm()-gated in the UI.
Single operator or team on a private SantaWork Network: the admin key is the boss, no extra signing.
"""
from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from svc_common import WORKER_MEMORY_URL, ServiceError, read_token, svc_json

TOKEN_REL = ".santawork/worker-memory.token"
CACHE_TTL_S = 15.0
_KP = re.compile(r"kp_[0-9a-f]{16}")

_cache: dict = {}
_cache_lock = threading.Lock()


def _token() -> str:
    return read_token(TOKEN_REL)  # optional: the built-in in-app memory needs no token file


def _gw(path: str, body: dict | None = None, timeout: float = 8.0):
    return svc_json(WORKER_MEMORY_URL + path, body, token=_token(), timeout=timeout)


def _cached(key: str, fn, refresh: bool):
    if not refresh:
        with _cache_lock:
            hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_TTL_S:
            return hit[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (time.time(), val)
    return val


def _q(query: dict, name: str, default: str = "") -> str:
    v = (query or {}).get(name)
    return (v[0] if isinstance(v, list) and v else v if isinstance(v, str) else default).strip() or default


def _enrich_queue_item(item: dict) -> dict:
    att = item.get("attestation")
    if isinstance(att, str) and att.lstrip().startswith("{"):
        try:
            att = json.loads(att)
        except ValueError:
            pass
    kind = att.get("kind") if isinstance(att, dict) else att if isinstance(att, str) else None
    eff = item.get("actor_kind_effective") or item.get("actor_effective") or item.get("actor")
    claimed = item.get("actor_kind_claimed") or item.get("actor_claimed")
    return {**item, "attestation_summary": {"kind": str(kind or "unattested"), "actor_effective": eff,
            "actor_claimed": claimed, "downgraded": bool(claimed and eff and claimed != eff),
            "run_id": item.get("run_id"), "project": item.get("project")}}

def _overview(refresh: bool, days: float) -> dict:
    def fetch():
        jobs = {"queue": "/v1/knowledge/queue?limit=100", "report": f"/v1/knowledge/shadow-report?days={days}",
                "rules": "/v1/knowledge/rules"}
        out, errors = {}, {}
        with ThreadPoolExecutor(max_workers=3) as ex:
            futs = {k: ex.submit(_gw, path) for k, path in jobs.items()}
            for k, f in futs.items():
                try:
                    out[k] = f.result()
                except ServiceError as e:
                    errors[k] = e.message
        rules = out.get("rules") or {}
        return {
            "status": "ok" if not errors else "partial", "errors": errors, "days": days,
            "queue": [_enrich_queue_item(item) for item in (out.get("queue") or {}).get("items", [])],
            "report": out.get("report") or {},
            "rules": {k: rules.get(k) for k in ("version", "sha256", "created_at", "source", "file_error", "yaml")},
        }
    return _cached(f"overview:{days}", fetch, refresh)


def handle_get(sub: str, query: dict) -> tuple[int, dict] | None:
    if sub == "overview":
        try:
            days = min(max(float(_q(query, "days", "7")), 0.04), 90.0)
        except ValueError:
            days = 7.0
        return 200, _overview(_q(query, "refresh") == "1", days)
    return None


def handle_post(sub: str, body: dict) -> tuple[int, dict] | None:
    if sub != "review":
        return None
    pid = str((body or {}).get("proposal_id") or "")
    verdict = str((body or {}).get("verdict") or "")
    note = str((body or {}).get("note") or "")[:500] or None
    if not _KP.fullmatch(pid) or verdict not in ("approve", "reject"):
        return 400, {"status": "error", "message": "proposal_id (kp_...) and verdict approve|reject required"}
    res = _gw("/v1/knowledge/review", {"proposal_id": pid, "verdict": verdict, "note": note}, timeout=30.0)
    with _cache_lock:
        _cache.clear()
    # the gateway's own "status" (approved/rejected/...) is the outcome; "status" stays the transport verdict
    return 200, {**res, "outcome": res.get("status"), "status": "ok"}
