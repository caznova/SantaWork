"""Memory Gateway — FastAPI, bound to the numeric Tailscale IP only.

Security posture:
  * Default deny. Every route except /healthz requires a Bearer credential.
  * Request bodies are bounded by counting ACTUALLY RECEIVED bytes, not by
    trusting Content-Length (which is absent for chunked bodies and forgeable).
  * Redacted errors: clients never learn which credential half failed, and
    never see internal exception text.
  * Structured audit with IDs only (including WHICH admin key acted); no secret
    ever reaches a log line.
  * Every blocking call (PBKDF2, SQLite, embedding HTTP, Qdrant) is executed in
    a bounded worker thread pool, never inline on the event loop.

HTTP truthfulness: an approval or update whose vector write failed returns 202
Accepted with published=false. It is NOT a 200 -- the memory is not live and the
caller must not believe it is.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from typing import List, Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from . import auth, concurrency, db, importer, mem0_engine, santa_policy, store
from .gate import attest as gate_attest, checks as gate_checks, intake as gate_intake, report as gate_report, rules as gate_rules
from .gate import review as gate_review
from .auth import Principal

MAX_BODY = 64 * 1024        # bounded request size (actual bytes)
# Gate envelopes carry a whole SKILL.md (S1 hard cap 256 KiB) plus evidence excerpts.
GATE_MAX_BODY = 512 * 1024
GATE_PROPOSALS_PATH = "/v1/knowledge/proposals"
# Shadow tee: every santa/remember is also screened by the gate (recorded, never applied).
GATE_SHADOW_TEE = os.environ.get("WM_GATE_SHADOW", "1") != "0"
# Enforce: the gate's decision decides what remember writes (reject: nothing; approve: approved; anything
# else: pending for /santaclaude:review). A gate that cannot decide falls back to the legacy policy.
GATE_ENFORCE = os.environ.get("WM_GATE_ENFORCE", "1") != "0"
MAX_TEXT = 8 * 1024

@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Register the real mem0 providers and build the engine at boot.

    Doing this here (rather than lazily on the first request) means a
    misconfigured embedder/vector store is visible in the service log at start,
    and the first user request does not pay the construction cost. Failure is
    recorded and surfaces as unavailability at request time -- never silently
    downgraded to a fake backend.
    """
    mem0_engine.register_providers()
    try:
        await run_in_threadpool(mem0_engine.memory)
    except Exception as exc:  # noqa: BLE001
        await run_in_threadpool(
            db.audit, "startup.mem0", False, None, None, "admin", None, None,
            {"error": type(exc).__name__})
    else:
        await run_in_threadpool(
            db.audit, "startup.mem0", True, None, None, "admin", None, None,
            {**concurrency.limits(), "collection": mem0_engine.COLLECTION})
    yield


app = FastAPI(title="Worker Memory Gateway", version="1.1.0",
              docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=_lifespan)


class _BodyTooLarge(Exception):
    pass


@app.middleware("http")
async def _guard(request: Request, call_next):
    """Bound the body by metering the ASGI receive stream.

    Content-Length is only an early-reject hint: it is missing for
    Transfer-Encoding: chunked and can disagree with what is actually sent, so
    the real limit is enforced on the bytes we consume.
    """
    limit = GATE_MAX_BODY if request.url.path == GATE_PROPOSALS_PATH else MAX_BODY
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            declared = int(cl)
        except ValueError:
            return JSONResponse({"detail": "bad request"}, status_code=400)
        if declared < 0:
            return JSONResponse({"detail": "bad request"}, status_code=400)
        if declared > limit:
            return JSONResponse({"detail": "payload too large"}, status_code=413)

    original_receive = request.receive
    state = {"n": 0, "too_large": False}

    async def metered_receive():
        if state["too_large"]:
            return {"type": "http.disconnect"}
        message = await original_receive()
        if message["type"] == "http.request":
            state["n"] += len(message.get("body", b"") or b"")
            if state["n"] > limit:
                # Stop feeding the endpoint and report 413 below. Raising from
                # inside receive() would surface as whatever error the endpoint
                # makes of a truncated body (e.g. a JSON 400), which is a lie.
                state["too_large"] = True
                return {"type": "http.disconnect"}
        return message

    request._receive = metered_receive  # noqa: SLF001 -- Starlette's documented hook

    try:
        response = await call_next(request)
    except _BodyTooLarge:
        return JSONResponse({"detail": "payload too large"}, status_code=413)
    except HTTPException:
        raise
    except store.IndexUnavailable:
        # Fail closed and say so: never an empty 200 that looks like "no hits".
        await run_in_threadpool(
            db.audit, "index_unavailable", False, None, None, "anon", None, None,
            {"path": request.url.path})
        return JSONResponse({"detail": "retrieval backend unavailable"},
                            status_code=503)
    except Exception:
        # Redacted: no stack, no internal detail to the caller.
        await run_in_threadpool(
            db.audit, "internal_error", False, None, None, "anon", None, None,
            {"path": request.url.path})
        return JSONResponse({"detail": "internal error"}, status_code=500)
    if state["too_large"]:
        return JSONResponse({"detail": "payload too large"}, status_code=413)
    return response


# ------------------------------------------------------------------- models

class ProposeIn(BaseModel):
    scope: str = Field(pattern="^(shared|project)$")
    project: Optional[str] = None
    kind: str = Field(default="fact", pattern="^(preference|fact|decision)$")
    text: str = Field(min_length=1, max_length=MAX_TEXT)


class SearchIn(BaseModel):
    query: str = Field(min_length=1, max_length=2048)
    scope: str = Field(default="project", pattern="^(shared|project)$")
    project: Optional[str] = None
    limit: int = Field(default=10, ge=1, le=50)


class MintIn(BaseModel):
    project: str = Field(min_length=1, max_length=128)
    role: str = Field(min_length=1, max_length=64)
    run_id: str = Field(min_length=1, max_length=128)
    permissions: List[str] = Field(default_factory=lambda: ["read", "propose"])
    ttl_seconds: int = Field(default=3600, ge=60, le=auth.TOKEN_TTL_MAX)


class EnrollIn(BaseModel):
    host_id: str = Field(min_length=1, max_length=64)
    tailscale_ip: Optional[str] = None
    allowed_projects: List[str] = Field(default_factory=list)
    # Explicit, documented administrative intent. Enrolling an existing host
    # NEVER silently resurrects a revoked one or silently rotates its key.
    rotate_key: bool = False
    reactivate: bool = False


class ChatKeyIn(BaseModel):
    """Provision a long-lived interactive-chat credential for a member host.

    Shared-scope read + propose only; project scope is unreachable by design
    (resolve_scope refuses it for non-run principals).
    """
    label: str = Field(min_length=1, max_length=64)
    host_id: str = Field(min_length=1, max_length=64)
    rotate_key: bool = False
    reactivate: bool = False


class ApproveIn(BaseModel):
    mem_id: str
    expected_revision: Optional[int] = None


class UndeleteIn(BaseModel):
    mem_id: str = Field(min_length=1)
    expected_revision: Optional[int] = None


class UpdateIn(BaseModel):
    mem_id: str
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    expected_revision: int


class ImportItem(BaseModel):
    """One source object staged for migration. Provenance is mandatory."""
    category: str = Field(min_length=1, max_length=64)
    source_key: str = Field(min_length=1, max_length=512)
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    content_hash: str = Field(min_length=64, max_length=64)
    kind: str = Field(default="fact", pattern="^(preference|fact|decision)$")
    source_system: Optional[str] = Field(default=None, max_length=64)
    source_host: Optional[str] = Field(default=None, max_length=128)
    workspace: Optional[str] = Field(default=None, max_length=128)
    observer: Optional[str] = Field(default=None, max_length=128)
    observed: Optional[str] = Field(default=None, max_length=128)
    source_id: Optional[str] = Field(default=None, max_length=256)
    source_ts: Optional[str] = Field(default=None, max_length=64)


class ImportIn(BaseModel):
    batch: str = Field(min_length=1, max_length=128)
    items: List[ImportItem] = Field(min_length=1,
                                    max_length=importer.MAX_ITEMS_PER_BATCH)



# ------------------------------------------------------------------- routes

@app.get("/healthz")
async def healthz():
    """Liveness only. Deliberately unauthenticated and leaks nothing."""
    return {"ok": True, "ts": time.time()}


@app.get("/v1/whoami")
async def whoami(p: Principal = Depends(auth.require_principal)):
    return {"kind": p.kind, "host_id": p.host_id, "role": p.role,
            "project": p.project, "run_id": p.run_id,
            "permissions": p.permissions, "allowed_projects": p.allowed_projects}


@app.post("/v1/run-tokens")
async def mint_run_token(body: MintIn, p: Principal = Depends(auth.require_principal)):
    """A host mints a scoped run token for ITSELF only.

    Escalation blocked here: permissions are intersected with the read/propose
    set, and the project must be in the host's CURRENT server-side enrollment.
    'admin' is not grantable at all -- admin keys are provisioned out-of-band.
    """
    if p.kind not in ("host", "admin"):
        raise HTTPException(403, "forbidden")
    if not p.may_mint_project(body.project):
        await run_in_threadpool(
            db.audit, "token.mint", False, p.audit_id, p.role, p.kind,
            body.project, None, {"reason": "project_not_enrolled"})
        raise HTTPException(403, "forbidden")
    perms = sorted(set(body.permissions) & auth.VALID_PERMS)
    if not perms:
        raise HTTPException(400, "no valid permissions requested")

    def _mint():
        tid = db.new_id("run")
        secret = db.new_secret()
        salt = db.new_secret()
        now = time.time()
        with db.tx() as conn:
            conn.execute(
                "INSERT INTO run_tokens (token_id, token_salt, token_hash, host_id,"
                " project, role, run_id, permissions, issued_at, expires_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (tid, salt, db.hash_secret(secret, salt), p.host_id or "controller",
                 body.project, body.role, body.run_id, json.dumps(perms), now,
                 now + body.ttl_seconds),
            )
        db.audit("token.mint", True, actor_host=p.audit_id, actor_role=p.role,
                 actor_kind=p.kind, project=body.project, target=tid,
                 detail={"perms": perms})
        return tid, secret, now

    tid, secret, now = await run_in_threadpool(_mint)
    # The secret is returned exactly once, over the authenticated channel.
    return {"token_id": tid, "token": f"{tid}.{secret}",
            "expires_at": now + body.ttl_seconds, "permissions": perms,
            "project": body.project, "role": body.role}


@app.post("/v1/memories/propose")
async def propose(body: ProposeIn, p: Principal = Depends(auth.require_principal)):
    # SantaClaude allows project-scoped propose without restrictions
    if not p.can("propose"):
        await run_in_threadpool(
            db.audit, "memory.propose", False, p.audit_id, p.role, p.kind,
            None, None, {"reason": "no_propose_perm"})
        raise HTTPException(403, "forbidden")
    scope, project = await run_in_threadpool(
        auth.resolve_scope, p, body.scope, body.project)
    return await run_in_threadpool(
        lambda: store.create_proposal(
            scope=scope, project=project, kind=body.kind, text=body.text,
            host_id=p.host_id or "?", role=p.role or "?", actor_id=p.audit_id))


@app.post("/v1/memories/search")
async def search(body: SearchIn, p: Principal = Depends(auth.require_principal)):
    if not p.can("read"):
        raise HTTPException(403, "forbidden")
    scope, project = await run_in_threadpool(
        auth.resolve_scope, p, body.scope, body.project)
    async with concurrency.embed_slot():
        res = await run_in_threadpool(
            store.search, p, body.query, scope, project, body.limit)
    await run_in_threadpool(
        db.audit, "memory.search", True, p.audit_id, p.role, p.kind, project,
        None, {"hits": len(res)})
    return {"results": res}


@app.get("/v1/memories/{mem_id}")
async def get_memory(mem_id: str, p: Principal = Depends(auth.require_principal)):
    if not p.can("read"):
        raise HTTPException(403, "forbidden")
    rec = await run_in_threadpool(store.get, mem_id, p)
    await run_in_threadpool(
        db.audit, "memory.get", rec is not None, p.audit_id, p.role, p.kind,
        None, mem_id, None)
    if rec is None:
        # 404 for "absent", "not published" and "not yours": no existence oracle.
        raise HTTPException(404, "not found")
    return rec


@app.get("/v1/memories")
async def list_memories(scope: str = "project", project: Optional[str] = None,
                        limit: int = 50,
                        p: Principal = Depends(auth.require_principal)):
    if not p.can("read"):
        raise HTTPException(403, "forbidden")
    scope, project = await run_in_threadpool(
        auth.resolve_scope, p, scope, project)
    res = await run_in_threadpool(
        store.list_memories, p, scope, project, min(max(limit, 1), 500))
    return {"results": res}


@app.get("/v1/export")
async def export(scope: str = "project", project: Optional[str] = None,
                 p: Principal = Depends(auth.require_principal)):
    if not p.can("read"):
        raise HTTPException(403, "forbidden")
    scope, project = await run_in_threadpool(
        auth.resolve_scope, p, scope, project)
    res = await run_in_threadpool(store.export, p, scope, project)
    await run_in_threadpool(
        db.audit, "memory.export", True, p.audit_id, p.role, p.kind, project,
        None, {"count": len(res)})
    return {"results": res}


# --------------------------------------------------------------- admin only

@app.get("/v1/admin/pending")
async def admin_pending(p: Principal = Depends(auth.require_principal)):
    await run_in_threadpool(auth.require_admin, p)
    rows = await run_in_threadpool(
        db.query_all, "SELECT * FROM memories WHERE status='pending'"
                      " ORDER BY created_at ASC LIMIT 500")
    return {"results": [store._public(r) for r in rows]}


@app.get("/v1/admin/unpublished")
async def admin_unpublished(p: Principal = Depends(auth.require_principal)):
    """Approved but NOT live (index write outstanding). Operational truth."""
    await run_in_threadpool(auth.require_admin, p)
    rows = await run_in_threadpool(
        db.query_all, "SELECT * FROM memories WHERE status='approved' AND indexed=0"
                      " ORDER BY updated_at ASC LIMIT 500")
    return {"results": [store._public(r) for r in rows], "count": len(rows)}


def _publish_response(result: dict):
    """200 only when the memory is actually live; 202 when it is not yet."""
    if result.get("published"):
        return result
    return JSONResponse(result, status_code=202)


@app.post("/v1/admin/approve")
async def admin_approve(body: ApproveIn, p: Principal = Depends(auth.require_principal)):
    await run_in_threadpool(auth.require_admin, p)
    try:
        res = await run_in_threadpool(
            store.approve, body.mem_id, admin_id=p.audit_id or "controller",
            expected_revision=body.expected_revision)
    except KeyError:
        raise HTTPException(404, "not found")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return _publish_response(res)


@app.post("/v1/admin/reject")
async def admin_reject(body: ApproveIn, p: Principal = Depends(auth.require_principal)):
    await run_in_threadpool(auth.require_admin, p)
    try:
        return await run_in_threadpool(
            store.reject, body.mem_id, admin_id=p.audit_id or "controller")
    except KeyError:
        raise HTTPException(404, "not found")
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.post("/v1/admin/update")
async def admin_update(body: UpdateIn, p: Principal = Depends(auth.require_principal)):
    await run_in_threadpool(auth.require_admin, p)
    try:
        res = await run_in_threadpool(
            store.update, body.mem_id, body.text,
            admin_id=p.audit_id or "controller",
            expected_revision=body.expected_revision)
    except KeyError:
        raise HTTPException(404, "not found")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return _publish_response(res)


@app.delete("/v1/admin/memories/{mem_id}")
async def admin_delete(mem_id: str, expected_revision: Optional[int] = None,
                       p: Principal = Depends(auth.require_principal)):
    """Delete a whole lineage. With ?expected_revision=N it is a compare-and-delete: 409 unless mem_id is
    the current approved head at revision N (a concurrent edit makes it stale). Omitted = legacy unguarded."""
    await run_in_threadpool(auth.require_admin, p)
    try:
        res = await run_in_threadpool(
            store.delete, mem_id, admin_id=p.audit_id or "controller",
            expected_revision=expected_revision)
    except KeyError:
        raise HTTPException(404, "not found")
    except ValueError as e:
        raise HTTPException(409, str(e))
    # Data is already unreadable, but tell the truth about the index state.
    if not res.get("fully_purged"):
        return JSONResponse(res, status_code=202)
    return res


def _undelete(mem_id: str, expected_revision: Optional[int], p: Principal):
    try:
        res = store.undelete(mem_id, admin_id=p.audit_id or "controller",
                             expected_revision=expected_revision)
    except KeyError:
        raise HTTPException(404, "not found")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return _publish_response(res)


@app.post("/v1/admin/undelete")
async def admin_undelete(body: UndeleteIn, p: Principal = Depends(auth.require_principal)):
    """Exact inverse of the delete: same mem_ids / revisions / texts / lineage; the HIGHEST revision comes
    back approved. 409 unless every row of the lineage is deleted, no vector purge is pending (run
    /v1/admin/reconcile first), and it was once approved. 200 only when the restored head is live again,
    else 202 (approved, index write outstanding)."""
    await run_in_threadpool(auth.require_admin, p)
    return await run_in_threadpool(_undelete, body.mem_id, body.expected_revision, p)


@app.post("/v1/admin/memories/{mem_id}/undelete")
async def admin_undelete_by_path(mem_id: str, expected_revision: Optional[int] = None,
                                 p: Principal = Depends(auth.require_principal)):
    """Compatibility alias of POST /v1/admin/undelete {mem_id}; drop once nothing calls it."""
    await run_in_threadpool(auth.require_admin, p)
    return await run_in_threadpool(_undelete, mem_id, expected_revision, p)


@app.post("/v1/admin/hosts")
async def admin_enroll(body: EnrollIn, p: Principal = Depends(auth.require_principal)):
    """Enroll a new host, or re-scope / rotate / reactivate an existing one.

    Explicit administrative intent is REQUIRED for anything destructive:
      * an existing host is never silently re-keyed  -> rotate_key=true
      * a REVOKED host is never silently resurrected -> reactivate=true
    Without those flags an existing host may only have its project scope and IP
    updated, and a revoked host is refused with 409.
    """
    await run_in_threadpool(auth.require_admin, p)
    if "*" in body.allowed_projects:
        raise HTTPException(400, "wildcard project grant is not allowed")
    hid = body.host_id if body.host_id.startswith("host_") else f"host_{body.host_id}"

    def _enroll():
        now = time.time()
        with db.tx() as conn:
            row = conn.execute("SELECT * FROM hosts WHERE host_id=?", (hid,)).fetchone()
            if row is None:
                secret, salt = db.new_secret(), db.new_secret()
                conn.execute(
                    "INSERT INTO hosts (host_id, tailscale_ip, key_salt, key_hash,"
                    " allowed_projects, can_admin, created_at)"
                    " VALUES (?,?,?,?,?,0,?)",
                    (hid, body.tailscale_ip, salt, db.hash_secret(secret, salt),
                     json.dumps(body.allowed_projects), now),
                )
                return {"action": "created", "secret": secret}

            if row["revoked_at"] is not None and not body.reactivate:
                return {"action": "revoked_conflict"}
            if body.rotate_key or (row["revoked_at"] is not None and body.reactivate):
                secret, salt = db.new_secret(), db.new_secret()
                conn.execute(
                    "UPDATE hosts SET key_salt=?, key_hash=?, allowed_projects=?,"
                    " tailscale_ip=?, revoked_at=NULL WHERE host_id=?",
                    (salt, db.hash_secret(secret, salt),
                     json.dumps(body.allowed_projects), body.tailscale_ip, hid),
                )
                action = "reactivated" if row["revoked_at"] is not None else "rotated"
                return {"action": action, "secret": secret}
            # Non-destructive update: scope/IP only, key untouched.
            conn.execute(
                "UPDATE hosts SET allowed_projects=?, tailscale_ip=? WHERE host_id=?",
                (json.dumps(body.allowed_projects), body.tailscale_ip, hid))
            return {"action": "rescoped", "secret": None}

    res = await run_in_threadpool(_enroll)
    if res["action"] == "revoked_conflict":
        await run_in_threadpool(
            db.audit, "host.enroll", False, p.audit_id, p.role, "admin", None,
            hid, {"reason": "revoked_requires_reactivate"})
        raise HTTPException(
            409, "host is revoked; set reactivate=true to reinstate it explicitly")
    await run_in_threadpool(
        db.audit, "host.enroll", True, p.audit_id, p.role, "admin", None, hid,
        {"action": res["action"], "projects": body.allowed_projects,
         "ip": body.tailscale_ip, "key_issued": res["secret"] is not None})
    out = {"host_id": hid, "action": res["action"],
           "allowed_projects": body.allowed_projects}
    if res["secret"]:
        out["host_key"] = f"{hid}.{res['secret']}"
    return out


@app.post("/v1/admin/hosts/{host_id}/revoke")
async def admin_revoke_host(host_id: str, p: Principal = Depends(auth.require_principal)):
    """Revoking an absent or already-revoked host is a 404, not a fake success."""
    await run_in_threadpool(auth.require_admin, p)

    def _revoke():
        now = time.time()
        with db.tx() as conn:
            cur = conn.execute(
                "UPDATE hosts SET revoked_at=? WHERE host_id=? AND revoked_at IS NULL",
                (now, host_id))
            if cur.rowcount != 1:
                return None
            tok = conn.execute(
                "UPDATE run_tokens SET revoked_at=? WHERE host_id=? AND revoked_at IS NULL",
                (now, host_id))
            return tok.rowcount

    n = await run_in_threadpool(_revoke)
    if n is None:
        await run_in_threadpool(
            db.audit, "host.revoke", False, p.audit_id, p.role, "admin", None,
            host_id, {"reason": "absent_or_already_revoked"})
        raise HTTPException(404, "not found")
    await run_in_threadpool(
        db.audit, "host.revoke", True, p.audit_id, p.role, "admin", None,
        host_id, {"tokens_revoked": n})
    return {"host_id": host_id, "revoked": True, "tokens_revoked": n}


@app.post("/v1/admin/run-tokens/{token_id}/revoke")
async def admin_revoke_token(token_id: str, p: Principal = Depends(auth.require_principal)):
    """Revoking an absent or already-revoked token is a 404, not a fake success."""
    await run_in_threadpool(auth.require_admin, p)

    def _revoke():
        with db.tx() as conn:
            cur = conn.execute(
                "UPDATE run_tokens SET revoked_at=? WHERE token_id=?"
                " AND revoked_at IS NULL", (time.time(), token_id))
            return cur.rowcount

    n = await run_in_threadpool(_revoke)
    if n != 1:
        await run_in_threadpool(
            db.audit, "token.revoke", False, p.audit_id, p.role, "admin", None,
            token_id, {"reason": "absent_or_already_revoked"})
        raise HTTPException(404, "not found")
    await run_in_threadpool(
        db.audit, "token.revoke", True, p.audit_id, p.role, "admin", None,
        token_id, None)
    return {"token_id": token_id, "revoked": True}


@app.post("/v1/admin/reconcile")
async def admin_reconcile(p: Principal = Depends(auth.require_principal)):
    await run_in_threadpool(auth.require_admin, p)
    async with concurrency.embed_slot():
        res = await run_in_threadpool(store.reconcile)
    if not res.get("ok"):
        return JSONResponse(res, status_code=202)
    return res


@app.get("/v1/admin/audit")
async def admin_audit(limit: int = 100, p: Principal = Depends(auth.require_principal)):
    await run_in_threadpool(auth.require_admin, p)
    rows = await run_in_threadpool(
        db.query_all, "SELECT * FROM audit ORDER BY id DESC LIMIT ?",
        (min(max(limit, 1), 1000),))
    return {"results": [dict(r) for r in rows]}


# ------------------------------------------------------- migration (admin only)
#
# Imported records are PENDING: stored with full provenance, NOT indexed, NOT
# searchable and invisible to every worker read path. Approval remains a
# separate, deliberate admin action -- importing never auto-approves.

@app.post("/v1/admin/import")
async def admin_import(body: ImportIn, p: Principal = Depends(auth.require_principal)):
    await run_in_threadpool(auth.require_admin, p)
    try:
        return await run_in_threadpool(
            importer.import_batch, body.batch,
            [i.model_dump() for i in body.items],
            admin_id=p.audit_id or "controller")
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/v1/admin/import/{batch}")
async def admin_import_stats(batch: str,
                             p: Principal = Depends(auth.require_principal)):
    await run_in_threadpool(auth.require_admin, p)
    await run_in_threadpool(importer.ensure_schema)
    return await run_in_threadpool(importer.batch_stats, batch)


@app.get("/v1/admin/import/{batch}/hashes")
async def admin_import_hashes(batch: str, limit: int = 5000, offset: int = 0,
                              p: Principal = Depends(auth.require_principal)):
    await run_in_threadpool(auth.require_admin, p)
    await run_in_threadpool(importer.ensure_schema)
    rows = await run_in_threadpool(
        importer.batch_hashes, batch, min(max(limit, 1), 5000), max(offset, 0))
    return {"results": rows, "count": len(rows)}


@app.get("/v1/admin/import/record/{import_id}")
async def admin_import_record(import_id: str,
                              p: Principal = Depends(auth.require_principal)):
    """Controller-only raw readback, used to verify source->destination fidelity."""
    await run_in_threadpool(auth.require_admin, p)
    await run_in_threadpool(importer.ensure_schema)
    rec = await run_in_threadpool(importer.get_record, import_id)
    if rec is None:
        raise HTTPException(404, "not found")
    return rec


@app.post("/v1/admin/import/{batch}/rollback")
async def admin_import_rollback(batch: str,
                                p: Principal = Depends(auth.require_principal)):
    await run_in_threadpool(auth.require_admin, p)
    return await run_in_threadpool(
        importer.rollback_batch, batch, admin_id=p.audit_id or "controller")



# ------------------------------------------------- interactive chat keys

@app.post("/v1/admin/chat-keys")
async def admin_provision_chat_key(body: ChatKeyIn,
                                   p: Principal = Depends(auth.require_principal)):
    """Provision a long-lived chat credential bound to a member host.

    Same explicit-intent rules as host enrollment: an existing chat key is
    never silently re-keyed (rotate_key=true) and a revoked one is never
    silently resurrected (reactivate=true). The secret is returned exactly
    once, over the authenticated admin channel.
    """
    await run_in_threadpool(auth.require_admin, p)
    hid = body.host_id if body.host_id.startswith("host_") else f"host_{body.host_id}"
    kid = db.new_id("chat")

    def _provision():
        now = time.time()
        with db.tx() as conn:
            row = conn.execute(
                "SELECT key_id, revoked_at FROM chat_keys WHERE label=?"
                " ORDER BY created_at DESC LIMIT 1", (body.label,)).fetchone()
            if row is not None:
                if row["revoked_at"] is not None and not body.reactivate:
                    raise HTTPException(
                        409, "chat key with this label is revoked; reactivate=true"
                             " + rotate_key=true required")
                if row["revoked_at"] is None and not body.rotate_key:
                    raise HTTPException(
                        409, "an active chat key with this label already exists;"
                             " rotate_key=true required")
                # Rotate: revoke the old key, mint a fresh one under the label.
                conn.execute(
                    "UPDATE chat_keys SET revoked_at=? WHERE key_id=?",
                    (now, row["key_id"]))
            secret, salt = db.new_secret(), db.new_secret()
            conn.execute(
                "INSERT INTO chat_keys (key_id, key_salt, key_hash, label,"
                " host_id, created_at) VALUES (?,?,?,?,?,?)",
                (kid, salt, db.hash_secret(secret, salt), body.label, hid, now))
        db.audit("chat_key.create", True, actor_host=p.audit_id,
                 actor_role=p.role, actor_kind="admin", target=kid,
                 detail={"label": body.label, "host_id": hid})
        return secret

    secret = await run_in_threadpool(_provision)
    return {"key_id": kid, "token": f"{kid}.{secret}", "label": body.label,
            "host_id": hid, "permissions": ["read", "propose"],
            "scope": "shared"}


@app.post("/v1/admin/chat-keys/{key_id}/revoke")
async def admin_revoke_chat_key(key_id: str,
                                p: Principal = Depends(auth.require_principal)):
    """Revoking an absent or already-revoked chat key is a 404, not fake success."""
    await run_in_threadpool(auth.require_admin, p)

    def _revoke():
        with db.tx() as conn:
            cur = conn.execute(
                "UPDATE chat_keys SET revoked_at=? WHERE key_id=?"
                " AND revoked_at IS NULL", (time.time(), key_id))
            return cur.rowcount

    n = await run_in_threadpool(_revoke)
    if n != 1:
        await run_in_threadpool(
            db.audit, "chat_key.revoke", False, p.audit_id, p.role, "admin",
            None, key_id, {"reason": "absent_or_already_revoked"})
        raise HTTPException(404, "not found")
    await run_in_threadpool(
        db.audit, "chat_key.revoke", True, p.audit_id, p.role, "admin",
        None, key_id, None)
    return {"key_id": key_id, "revoked": True}


@app.get("/v1/admin/chat-keys")
async def admin_list_chat_keys(p: Principal = Depends(auth.require_principal)):
    """Key IDs and labels only -- never salts, hashes or secrets."""
    await run_in_threadpool(auth.require_admin, p)

    def _list():
        with db.tx() as conn:
            rows = conn.execute(
                "SELECT key_id, label, host_id, created_at, revoked_at"
                " FROM chat_keys ORDER BY created_at").fetchall()
            return [dict(r) for r in rows]

    return {"chat_keys": await run_in_threadpool(_list)}

@app.post("/api/v1/memory/search")
async def search_v1_alias(req: Request, p: Principal = Depends(auth.require_principal)):
    body = await req.json()
    scope = body.get("scope", "shared")
    query = body.get("query", "")
    project = body.get("project")
    limit = int(body.get("limit", 10))
    resolved_scope, resolved_project = await run_in_threadpool(
        auth.resolve_scope, p, scope, project)
    async with concurrency.embed_slot():
        res = await run_in_threadpool(
            store.search, p, query, resolved_scope, resolved_project, limit)
    await run_in_threadpool(
        db.audit, "memory.search", True, p.audit_id, p.role, p.kind, resolved_project,
        None, {"query": query, "hits": len(res)})
    return {"results": res, "query": query, "scope": resolved_scope, "project": resolved_project}


# ------------------------------------------------- SantaClaude memory policy
# Placement/approval rules live in santa_policy.py. remember needs the propose permission.
# The body's role is a caller claim and never approves. Interim: origin=chat still auto-approves
# until the review gate (docs/knowledge-gate-design.md) replaces this policy.

class SantaRememberIn(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    kind: str = Field(default="fact", pattern="^(preference|fact|decision)$")
    project: Optional[str] = None
    origin: str = Field(default="chat", pattern="^(chat|swarm)$")
    role: Optional[str] = None
    important: bool = False
    session_id: Optional[str] = Field(default=None, max_length=100)   # caller's Claude session, for attestation


class SantaRecallIn(BaseModel):
    query: str = Field(min_length=1, max_length=2048)
    project: Optional[str] = None
    limit: int = 5


def _santa_approver(p: Principal) -> str:
    return "santa-policy:%s" % (p.audit_id or "anon")


@app.post("/v1/santa/remember")
async def santa_remember(body: SantaRememberIn, p: Principal = Depends(auth.require_principal)):
    if not p.can("propose"):
        await run_in_threadpool(
            db.audit, "memory.propose", False, p.audit_id, p.role, p.kind,
            body.project, None, {"reason": "no_propose_perm", "route": "santa/remember"})
        raise HTTPException(403, "forbidden")
    scope, project, approve_now = santa_policy.target(
        body.origin, body.project, body.important)
    # Shadow first: the gate must judge this remember against the state BEFORE it is written,
    # otherwise it finds the row just approved and calls every remember a duplicate of itself.
    shadow = await _gate_shadow_tee(body, p, scope) if (GATE_SHADOW_TEE or GATE_ENFORCE) else None
    enforced = GATE_ENFORCE and bool(shadow) and shadow.get("status") == "ok"
    if shadow is not None:
        shadow["mode"] = "enforce" if enforced else "shadow"
    if enforced and shadow["action"] == "auto_reject":
        return {"mem_id": None, "scope": scope, "project": project, "status": "rejected",
                "reason": shadow["decision"], "gate_shadow": shadow}
    if enforced and shadow["state"] == "merged":
        return {"mem_id": None, "scope": scope, "project": project, "status": "merged",
                "merged_into": shadow["merged_into"], "gate_shadow": shadow}
    prop = await run_in_threadpool(
        lambda: store.create_proposal(
            scope=scope, project=project, kind=body.kind, text=body.text,
            host_id=p.host_id or "?", role=body.role or body.origin, actor_id=p.audit_id))
    out = {"mem_id": prop["mem_id"], "scope": scope, "project": project, "status": "pending"}
    if (shadow["action"] == "auto_approve") if enforced else approve_now:
        res = await run_in_threadpool(
            lambda: store.approve(prop["mem_id"], admin_id=_santa_approver(p)))
        out.update(status="approved", published=res["published"])
    if shadow is not None:
        if shadow.get("proposal_id"):
            try:
                await run_in_threadpool(gate_intake.link_memory, shadow["proposal_id"], prop["mem_id"])
            except Exception as exc:  # noqa: BLE001 -- shadow bookkeeping must not fail a written remember
                shadow["link_error"] = type(exc).__name__
        out["gate_shadow"] = shadow
    return out


async def _gate_shadow_tee(body: "SantaRememberIn", p: Principal, scope: str) -> dict:
    """Run this remember through the gate in shadow. Never changes the remember's outcome.

    Everything, envelope validation included, sits inside the try: a remember the gate cannot
    model (blank text, an over-long project name) is reported as skipped, never as a 500.
    A gate failure is audited and reported (gate_shadow.status=error), so a broken gate is
    visible instead of silently collecting nothing.
    """
    try:
        env = gate_intake.EnvelopeIn(
            envelope_version=1,
            # A run token is bound to its run: the remember it makes belongs to that run (runner_attested)
            work_unit={"kind": "swarm_task" if body.origin == "swarm" or p.kind == "run" else "boss_session",
                       "ref": f"tee:santa/remember:{db.new_id('rem')}",
                       "run_id": p.run_id if p.kind == "run" else None},
            # The origin project, also for shared ("important") remembers; a run token's own when omitted
            provenance={"project": body.project, "boss_session": body.session_id, "collector": "tee:santa/remember",
                        # declared actor (trusted, single user); hooks refine to boss_human / subagent
                        "actor_kind_claimed": "swarm" if body.origin == "swarm" else "boss_model"},
            proposals=[{"proposal_key": "k1", "op": "new", "target": "memory", "kind": body.kind,
                        "payload": {"text": body.text}, "requested_scope": scope}])
    except ValidationError as exc:
        return {"status": "skipped", "error": f"not a valid gate proposal ({exc.error_count()} errors)"}
    try:
        results, warning = await run_in_threadpool(gate_intake.submit, p, env, "tee:santa/remember")
    except gate_intake.ProjectMismatch:
        return {"status": "skipped", "error": "project_mismatch"}
    except Exception as exc:  # noqa: BLE001 -- shadow must never break remember; the failure is surfaced below
        try:
            await run_in_threadpool(
                db.audit, "gate.shadow_tee", False, p.audit_id, p.role, p.kind, None, None,
                {"error": type(exc).__name__})
        except Exception as audit_exc:  # noqa: BLE001 -- the DB may be what broke; say so in the response
            return {"status": "error", "error": type(exc).__name__, "audit": type(audit_exc).__name__}
        return {"status": "error", "error": type(exc).__name__}
    res = results[0]
    dec = res["decision"] or {}
    out = {"status": "ok", "proposal_id": res["proposal_id"], "state": res["state"],
           "action": dec.get("action"), "rule_id": dec.get("rule_id"), "decision": dec.get("explanation"),
           "merged_into": res.get("merged_into"), "tags": res.get("tags")}
    if warning:
        out["ruleset_warning"] = _public_warning(p, warning)
    return out


def _public_warning(p: Principal, warning: str) -> str:
    """The parse error can quote the admin-only rules file; only admins get the detail."""
    return warning if p.is_admin else "rules file invalid; the last valid version is in force"


@app.post("/v1/santa/recall")
async def santa_recall(body: SantaRecallIn, p: Principal = Depends(auth.require_principal)):
    limit = min(max(body.limit, 1), 20)
    hits = []
    async with concurrency.embed_slot():
        for scope, project in santa_policy.read_scopes(body.project):
            hits += await run_in_threadpool(store.search, p, body.query, scope, project, limit)
    hits.sort(key=lambda h: h.get("score") or 0, reverse=True)
    return {"results": hits[:limit]}


@app.post("/v1/santa/boss-review")
async def santa_boss_review(p: Principal = Depends(auth.require_principal)):
    # Retired: it approved every pending row in a project (other pipelines, failed tasks, imports)
    # with no review. Pending swarm proposals wait for an admin decision (/v1/admin/approve|reject).
    raise HTTPException(410, "boss-review is retired; review pending proposals via /v1/admin/approve|reject")


# ------------------------------------------------------------- Knowledge Gate (Phase B: shadow)
# Proposals are screened (S1) and decided by the versioned rules; nothing is applied.
# Payloads are stored redacted. See docs/knowledge-gate-design.md.

class RulesDryRunIn(BaseModel):
    yaml: str = Field(min_length=1, max_length=60 * 1024)
    since_days: float = Field(default=30, gt=0, le=365)


@app.post(GATE_PROPOSALS_PATH, status_code=202)
async def gate_proposals(env: gate_intake.EnvelopeIn, p: Principal = Depends(auth.require_principal)):
    project, ref = gate_checks.scrub(env.provenance.project), gate_checks.scrub(env.work_unit.ref)
    if not p.can("propose"):
        await run_in_threadpool(
            db.audit, "gate.propose", False, p.audit_id, p.role, p.kind, project, ref, {"reason": "no_propose_perm"})
        raise HTTPException(403, "forbidden")
    try:
        results, warning = await run_in_threadpool(gate_intake.submit, p, env, "intake")
    except gate_intake.ProjectMismatch:
        await run_in_threadpool(
            db.audit, "gate.propose", False, p.audit_id, p.role, p.kind, project, ref, {"reason": "project_mismatch"})
        raise HTTPException(403, "forbidden")
    out = {"mode": "shadow", "proposals": results}
    if warning:
        out["ruleset_warning"] = _public_warning(p, warning)
    return out


@app.post("/v1/knowledge/attestations", status_code=202)
async def gate_attestations(att: gate_attest.AttestationIn, p: Principal = Depends(auth.require_principal)):
    if not p.can("propose"):
        raise HTTPException(403, "forbidden")
    return await run_in_threadpool(gate_attest.record, p, att)


def _admin_read(fn):
    def run(p: Principal):
        auth.require_admin(p)
        with db.tx() as conn:
            return fn(conn)
    return run


@app.get("/v1/knowledge/rules")
async def gate_rules_get(p: Principal = Depends(auth.require_principal)):
    def _get(conn):
        version, _, warning = gate_rules.active(conn)
        row = conn.execute("SELECT yaml, sha256, created_at FROM gate_rulesets WHERE version=?",
                           (version,)).fetchone()
        return {"version": version, "sha256": row["sha256"], "created_at": row["created_at"],
                "source": gate_rules.RULES_PATH, "file_error": warning, "yaml": row["yaml"]}
    return await run_in_threadpool(_admin_read(_get), p)


@app.post("/v1/knowledge/rules/dry-run")
async def gate_rules_dry_run(body: RulesDryRunIn, p: Principal = Depends(auth.require_principal)):
    since = time.time() - body.since_days * 86400
    await run_in_threadpool(auth.require_admin, p)
    try:   # parse before touching the DB: a hostile ruleset never runs under the lock
        await run_in_threadpool(gate_rules.parse, body.yaml)
    except gate_rules.RuleError as exc:
        raise HTTPException(422, f"invalid ruleset: {str(exc)[:500]}")
    rows = await run_in_threadpool(_admin_read(lambda conn: gate_rules.replay_rows(conn, since)), p)
    return await run_in_threadpool(gate_rules.replay, rows, body.yaml)


class ReviewIn(BaseModel):
    proposal_id: str = Field(pattern=r"^kp_[0-9a-f]{16}$")
    verdict: str = Field(pattern="^(approve|reject)$")
    note: Optional[str] = Field(default=None, max_length=500)


@app.get("/v1/knowledge/queue")
async def gate_queue(limit: int = 50, p: Principal = Depends(auth.require_principal)):
    """What waits for the boss (admin key = boss in this single-user deployment)."""
    await run_in_threadpool(auth.require_admin, p)
    await run_in_threadpool(gate_review.expire)
    items = await run_in_threadpool(_admin_read(lambda conn: gate_review.queue(conn, min(max(limit, 1), 200))), p)
    return {"items": items, "count": len(items)}


@app.post("/v1/knowledge/review")
async def gate_review_decide(body: ReviewIn, p: Principal = Depends(auth.require_principal)):
    await run_in_threadpool(auth.require_admin, p)
    try:
        return await run_in_threadpool(gate_review.decide, p, body.proposal_id, body.verdict, body.note)
    except gate_review.ReviewError as exc:
        raise HTTPException(exc.status, str(exc))


@app.get("/v1/knowledge/shadow-report")
async def gate_shadow_report(days: float = 7, p: Principal = Depends(auth.require_principal)):
    since = time.time() - min(max(days, 0.01), 365) * 86400
    return await run_in_threadpool(_admin_read(lambda conn: gate_report.shadow_report(conn, since)), p)
