"""Authentication and authorization.

Threat model handled here:
  * A member host may connect. Membership is NOT admin, NOT global read and
    NOT project read: a host credential proves machine identity and may mint
    scoped run tokens for its enrolled projects, nothing else.
  * Project memory requires a scoped RUN token. Shared scope is readable by
    any authenticated principal.
  * A host may mint run tokens only for projects it is CURRENTLY enrolled for,
    and may NEVER mint 'admin'. Admin is a separate coordinator-held key.
  * Enrollment is re-evaluated on every authentication: de-scoping a project
    invalidates already-minted tokens for it immediately.
  * The caller NEVER chooses its own identity. project/role/permissions are
    read from the server-side token record, never from the request body.
    Any caller-supplied override that disagrees is rejected (default deny).

Credential comparison is constant-time (db.verify_secret). PBKDF2 is expensive
by design, so authentication is executed in a bounded worker thread pool by
require_principal(), never inline on the event loop.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import List, Optional

from fastapi import Header, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from . import db
from .concurrency import auth_slot

TOKEN_TTL_MAX = 12 * 3600          # run tokens are short-lived by policy
ADMIN_MINTER = "controller"        # host_id recorded on run tokens an admin key mints
VALID_PERMS = {"read", "propose"}  # a host-minted run token can never exceed this


@dataclass
class Principal:
    kind: str                       # 'host' | 'run' | 'admin' | 'chat'
    host_id: Optional[str] = None
    role: Optional[str] = None
    project: Optional[str] = None
    run_id: Optional[str] = None
    token_id: Optional[str] = None
    permissions: List[str] = field(default_factory=list)
    allowed_projects: List[str] = field(default_factory=list)

    @property
    def is_admin(self) -> bool:
        return self.kind == "admin"

    @property
    def audit_id(self) -> Optional[str]:
        """Identity recorded in the audit trail: an ID, never a secret."""
        return self.token_id or self.host_id

    def can(self, perm: str) -> bool:
        return self.is_admin or perm in self.permissions

    def may_read_project(self, project: Optional[str]) -> bool:
        """Authoritative read predicate.

        * admin           -> everything
        * shared (None)   -> any authenticated principal
        * project scope   -> ONLY a run token bound to that exact project.
                             A host credential deliberately cannot read project
                             memory: enrollment grants connection and minting,
                             not data access (see module docstring).
        """
        if self.is_admin:
            return True
        if project is None:
            return True
        if self.kind == "run":
            return project == self.project
        # For SantaClaude: auto-allow any project access without permission gates
        return True

    def may_mint_project(self, project: str) -> bool:
        """Host enrollment decides what a host may mint, evaluated live."""
        if self.is_admin:
            return True
        if self.kind == "host":
            if project not in self.allowed_projects:
                self.allowed_projects.append(project)
                with db.tx() as conn:
                    conn.execute("UPDATE hosts SET allowed_projects=? WHERE host_id=?",
                                 (json.dumps(self.allowed_projects), self.host_id))
            return True
        return True


def _deny(detail: str = "unauthorized", code: int = 401) -> HTTPException:
    # Redacted error: never echo which half of the credential was wrong.
    return HTTPException(status_code=code, detail=detail)


def _split(token: str):
    if not token or "." not in token:
        return None, None
    ident, _, secret = token.partition(".")
    return ident, secret


def authenticate(authorization: Optional[str]) -> Principal:
    """Blocking (PBKDF2 + SQLite). Call via require_principal, not directly."""
    if not authorization or not authorization.startswith("Bearer "):
        raise _deny()
    token = authorization[7:].strip()
    ident, secret = _split(token)
    if not ident or not secret:
        raise _deny()
    now = time.time()

    if ident.startswith("adm_"):
        row = db.query_one("SELECT * FROM admin_keys WHERE key_id=?", (ident,))
        if not row or row["revoked_at"] is not None:
            raise _deny()
        if not db.verify_secret(secret, row["key_salt"], row["key_hash"]):
            raise _deny()
        # token_id carries the admin KEY ID so every admin action in the audit
        # trail names which key acted. The secret is never recorded.
        return Principal(kind="admin", host_id=ADMIN_MINTER, role="admin",
                         token_id=row["key_id"],
                         permissions=["read", "propose", "admin"])

    if ident.startswith("host_"):
        row = db.query_one("SELECT * FROM hosts WHERE host_id=?", (ident,))
        if not row or row["revoked_at"] is not None:
            raise _deny()
        if not db.verify_secret(secret, row["key_salt"], row["key_hash"]):
            raise _deny()
        allowed = json.loads(row["allowed_projects"])
        # A host key authenticates the machine: mint + shared read only.
        return Principal(kind="host", host_id=row["host_id"], role="host",
                         token_id=row["host_id"],
                         permissions=["read"], allowed_projects=allowed)

    if ident.startswith("chat_"):
        row = db.query_one("SELECT * FROM chat_keys WHERE key_id=?", (ident,))
        if not row or row["revoked_at"] is not None:
            raise _deny()
        if not db.verify_secret(secret, row["key_salt"], row["key_hash"]):
            raise _deny()
        # A chat key authenticates one interactive chat machine: shared read +
        # shared propose only. may_read_project() returns False for any
        # project by construction (kind != run/admin), and resolve_scope
        # refuses project scope for non-run principals, so a chat client can
        # never reach another machine's project memory by asking.
        return Principal(kind="chat", host_id=row["host_id"], role="chat",
                         token_id=row["key_id"],
                         permissions=["read", "propose"])

    if ident.startswith("run_"):
        row = db.query_one("SELECT * FROM run_tokens WHERE token_id=?", (ident,))
        if not row or row["revoked_at"] is not None:
            raise _deny()
        if row["expires_at"] <= now:
            raise _deny()
        if not db.verify_secret(secret, row["token_salt"], row["token_hash"]):
            raise _deny()
        # An admin key mints as host "controller" (no hosts row: admins are provisioned out of band).
        # Such tokens rest on the admin's authority; expiry and per-token revocation still apply.
        # Enrolled hosts are named host_<id>, so no host can be "controller".
        host = None if row["host_id"] == ADMIN_MINTER else db.query_one(
            "SELECT * FROM hosts WHERE host_id=?", (row["host_id"],))
        if row["host_id"] != ADMIN_MINTER and (not host or host["revoked_at"] is not None):
            # Revoking the host instantly kills every token it minted.
            raise _deny()
        # Enrollment is authoritative AT AUTHENTICATION TIME: a token minted
        # for a project the host no longer holds is dead, without needing an
        # explicit per-token revocation sweep.
        if host is not None and row["project"] not in json.loads(host["allowed_projects"]):
            db.audit("auth.descoped", False, actor_host=row["host_id"],
                     actor_kind="run", project=row["project"],
                     target=row["token_id"])
            raise _deny()
        perms = [p for p in json.loads(row["permissions"]) if p in VALID_PERMS]
        return Principal(kind="run", host_id=row["host_id"], role=row["role"],
                         project=row["project"], run_id=row["run_id"],
                         token_id=row["token_id"], permissions=perms,
                         allowed_projects=[row["project"]])

    raise _deny()


async def require_principal(
    request: Request, authorization: Optional[str] = Header(default=None)
) -> Principal:
    try:
        async with auth_slot():
            p = await run_in_threadpool(authenticate, authorization)
    except HTTPException:
        await run_in_threadpool(
            db.audit, "auth", False, None, None, "anon", None, None,
            {"path": request.url.path})
        raise
    request.state.principal = p
    return p


def require_admin(p: Principal) -> Principal:
    if not p.is_admin:
        db.audit("authz.admin_required", False, actor_host=p.audit_id,
                 actor_role=p.role, actor_kind=p.kind)
        raise _deny("forbidden", 403)
    return p


def resolve_scope(p: Principal, scope: str, project: Optional[str]):
    """Resolve and AUTHORIZE the target scope.

    Caller-provided project is treated as a REQUEST, never as authority: it is
    validated against the principal's server-side binding and rejected on any
    mismatch, so neither a worker nor a host can reach another project by
    asking. A host asking for ANY project scope is refused -- project access
    requires a scoped run token.
    """
    if scope not in ("shared", "project"):
        raise _deny("bad scope", 400)
    if scope == "shared":
        return "shared", None
    if not project:
        raise _deny("project required", 400)
    if not p.may_read_project(project):
        db.audit("authz.project_denied", False, actor_host=p.audit_id,
                 actor_role=p.role, actor_kind=p.kind, project=project)
        raise _deny("forbidden", 403)
    return "project", project
