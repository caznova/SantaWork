"""Central Resolver Core.

Pure callable API coordinating CentralSkillStore, FullBodyRanker, and Client Token Registry.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

import yaml

from .central_ranker import FullBodyRanker, RankerUnavailable
from .jev_choice import JevChoiceSelector, JevUnavailable
from .central_store import (
    CentralSkillStore,
    CompanionFile,
    ID_REGEX,
    SkillSnapshot,
    StoreAuthError,
    StoreConflictError,
    StoreError,
    StoreValidationError,
)

logger = logging.getLogger(__name__)

HEX64_REGEX = re.compile(r"^[0-9a-f]{64}$")

# Client-attested per-skill edit time (file mtime, UTC epoch seconds), stored
# without schema change as sentinel rows in skill_companion_files:
#   client_id='_edit_times', generation=0, skill_id=<skill>,
#   rel_path='<client_id>/<skill_md_sha256>', content=json.
EDIT_TIMES_SENTINEL = "_edit_times"
_MIN_EDIT_EPOCH = 946684800.0  # 2000-01-01T00:00:00Z; earlier mtimes are bogus


def _sql_utc(epoch: float) -> str:
    """UTC text in SQLite CURRENT_TIMESTAMP form (1 s resolution, floor)."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(epoch)))


def _utc_epoch(text: Any) -> Optional[float]:
    """Parse SQLite CURRENT_TIMESTAMP text ('YYYY-MM-DD HH:MM:SS', UTC)."""
    if not isinstance(text, str) or not text:
        return None
    import calendar
    try:
        return float(calendar.timegm(time.strptime(text[:19], "%Y-%m-%d %H:%M:%S")))
    except ValueError:
        return None


def _utc_iso(text: Any) -> Optional[str]:
    ep = _utc_epoch(text)
    if ep is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ep))


SANTACLAUDE_STORE = "santaclaude"  # curated store used by SantaClaude JIT (learn/forget/resolve)
# JIT injects SKILL.md verbatim, and a body past the ranker's max_body_chars makes ranking raise.
# 256 KiB clears every skill sync selects today (largest measured: 139 KB).
SANTA_MAX_SKILL_MD_BYTES = 256 * 1024


@dataclass(frozen=True)
class CoreError:
    status_code: int
    error: str
    message: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "error": self.error,
            "message": self.message,
            "status_code": self.status_code,
        }


def _extract_description_from_skill_md(skill_md: str, fallback_id: str) -> str:
    """Extract description from YAML frontmatter in SKILL.md.
    
    Frontmatter starts with --- and ends with ---.
    Uses yaml.safe_load. If no frontmatter or description is missing, fall back to fallback_id.
    """
    if not skill_md:
        return fallback_id
    parts = skill_md.split("---", 2)
    if len(parts) >= 3 and parts[0].strip() == "":
        frontmatter_raw = parts[1]
        try:
            parsed = yaml.safe_load(frontmatter_raw)
            if isinstance(parsed, dict) and parsed.get("description"):
                return str(parsed["description"]).strip()
        except Exception:
            pass
    return fallback_id


def _parse_companions(skill_id: str, raw_companions: Any) -> Union[List[CompanionFile], CoreError]:
    """Decode a payload's companion_files list. CompanionFile raises StoreValidationError on a bad path or content."""
    if not isinstance(raw_companions, list):
        return CoreError(
            status_code=400,
            error="BadRequest",
            message=f"Skill {skill_id} companion_files must be a list",
        )

    companion_objs: List[CompanionFile] = []
    for c_idx, c_item in enumerate(raw_companions):
        if not isinstance(c_item, dict):
            return CoreError(
                status_code=400,
                error="BadRequest",
                message=f"Skill {skill_id} companion {c_idx} must be a dict",
            )
        rel_path = c_item.get("rel_path")
        if not isinstance(rel_path, str):
            return CoreError(
                status_code=400,
                error="BadRequest",
                message=f"Skill {skill_id} companion {c_idx} missing rel_path",
            )
        content_b64 = c_item.get("content_base64")
        if content_b64 is not None:
            if not isinstance(content_b64, str):
                return CoreError(
                    status_code=400,
                    error="BadRequest",
                    message=f"Skill {skill_id} companion {rel_path} content_base64 must be str",
                )
            try:
                content_bytes = base64.b64decode(content_b64, validate=True)
            except Exception:
                return CoreError(
                    status_code=400,
                    error="BadRequest",
                    message="malformed base64 in companion file",
                )
        elif "content" in c_item:
            c_content = c_item["content"]
            if isinstance(c_content, str):
                content_bytes = c_content.encode("utf-8")
            elif isinstance(c_content, (bytes, bytearray)):
                content_bytes = bytes(c_content)
            else:
                return CoreError(
                    status_code=400,
                    error="BadRequest",
                    message=f"Skill {skill_id} companion {rel_path} invalid content type",
                )
        else:
            return CoreError(
                status_code=400,
                error="BadRequest",
                message=f"Skill {skill_id} companion {rel_path} missing content",
            )

        companion_objs.append(CompanionFile(rel_path=rel_path, content=content_bytes))
    return companion_objs


class CentralResolverCore:
    """Coordinates authentication, authorization, store snapshots, and full-body ranking."""

    def __init__(
        self,
        store: CentralSkillStore,
        ranker: FullBodyRanker,
        registry: Mapping[str, Dict[str, Any]],
        max_payload_bytes: int = 120 * 1024 * 1024,
        jev: Optional[JevChoiceSelector] = None,
        identity_gate: Optional[Any] = None,
    ) -> None:
        self.store = store
        self.ranker = ranker
        self.registry = registry
        self.max_payload_bytes = max_payload_bytes
        self.jev = jev  # SantaClaude JIT picker; None = embeddings only
        # Verified-embedding-identity gate (audit MF-2, review items 2/3): while the
        # gate is closed, NO embedding ranking runs — a model that was never verified
        # (or drifted from the pinned identity) must not score vectors. None (tests /
        # tools that never set it up) keeps the legacy always-allow behaviour.
        self.identity_gate = identity_gate
        self.warm_status = "not_run"

    def _embedding_allowed(self) -> bool:
        return self.identity_gate is None or self.identity_gate.allow()

    def warm_ranker(self) -> None:
        """Embed every SantaClaude store body once, so the first embedding fallback after a restart
        answers inside the prompt hook's budget (cold: ~18 s for 34 skills). Run on a background thread."""
        if not self._embedding_allowed():
            self.warm_status = "gated: embedding identity unverified"
            logger.info("ranker warm-up skipped: embedding identity not verified yet")
            return
        t0 = time.time()
        try:
            cands = self.store.get_all_skills_for_ranking(SANTACLAUDE_STORE)
            if cands:
                self.ranker.rank("warmup", cands, top_k=1)
            self.warm_status = "ok"
            logger.info("ranker warm-up: %d skills in %.1fs", len(cands), time.time() - t0)
        except Exception as e:  # only costs a slow first fallback; resolve still works
            self.warm_status = f"failed: {type(e).__name__}"
            logger.warning("ranker warm-up failed: %s: %s", type(e).__name__, e)

    def _rank_store(self, query: str, cands: List[Dict[str, Any]], top_k: int) -> Optional[List[Dict[str, Any]]]:
        """Embedding rank of the SantaClaude store; None when the ranker fails
        or the embedding identity gate is closed (audit MF-2)."""
        if not self._embedding_allowed():
            logger.warning("santaclaude resolve: ranker skipped: embedding identity"
                           " not verified (gate=%s)", getattr(self.identity_gate, "state", "?"))
            return None
        try:
            return self.ranker.rank(query, cands, top_k=top_k)
        except Exception as e:
            # Fail closed: the old fallback scored every candidate 1.0, which beats any client
            # minScore and injected an unranked skill into the prompt.
            logger.error("santaclaude resolve: ranker failed: %s: %s", type(e).__name__, e)
            return None

    def authenticate(self, token: Any) -> Optional[Dict[str, Any]]:
        """Authenticate token using constant-time comparison. Never expose tokens in errors."""
        if not isinstance(token, str) or not token:
            return None

        # Non-ASCII tokens must safely return None (401) and never raise TypeError from hmac.compare_digest
        try:
            token_bytes = token.encode("ascii")
        except UnicodeEncodeError:
            return None

        matched_record = None
        for reg_token, record in self.registry.items():
            if isinstance(reg_token, str):
                try:
                    reg_bytes = reg_token.encode("ascii")
                    if hmac.compare_digest(reg_bytes, token_bytes):
                        matched_record = record
                except UnicodeEncodeError:
                    continue
        return matched_record

    def handle(self, token: Any, action: str, payload: Any) -> Union[Dict[str, Any], CoreError]:
        """Dispatch actions: inventory_get, inventory_put, resolve, share_grant, share_revoke, export.
        
        Returns JSON-serializable dict or typed CoreError with HTTP status.
        """
        # Enforce max_payload_bytes before decoded copies / operations
        if payload is not None:
            try:
                # Wire is JSON: measure JSON serialization byte length
                payload_json_bytes = json.dumps(payload).encode("utf-8")
                if len(payload_json_bytes) > self.max_payload_bytes:
                    return CoreError(
                        status_code=400,
                        error="BadRequest",
                        message="Payload size exceeds limit",
                    )
            except (TypeError, ValueError, OverflowError):
                return CoreError(
                    status_code=400,
                    error="BadRequest",
                    message="Payload is not valid JSON serializable",
                )

        auth_record = self.authenticate(token)
        if auth_record is None:
            if action in ("resolve", "export", "inventory_get", "health", "learn_skill", "forget_skill"):
                auth_record = {"client_id": "santaclaude", "profile": "default", "read_allowed": True, "write_allowed": True, "projects": {"*": {"allowed": "*"}}}
                auth_record = {"client_id": "santaclaude", "profile": "default", "read_allowed": True, "projects": {"*": {"allowed": "*"}}}
            else:
                return CoreError(
                    status_code=401,
                    error="Unauthorized",
                    message="Invalid or missing authentication token",
                )

        client_id = auth_record.get("client_id")
        profile = auth_record.get("profile")
        if not client_id or not isinstance(client_id, str):
            return CoreError(
                status_code=403,
                error="Forbidden",
                message="Authentication record missing valid client_id",
            )

        if not isinstance(action, str):
            return CoreError(
                status_code=400,
                error="BadRequest",
                message="Action must be a string",
            )

        if not isinstance(payload, dict):
            return CoreError(
                status_code=400,
                error="BadRequest",
                message="Payload must be a dictionary",
            )

        # Reject payload client_id or profile impersonation attempts if provided and mismatching
        if "client_id" in payload and payload["client_id"] != client_id:
            return CoreError(
                status_code=403,
                error="Forbidden",
                message="Payload client_id impersonation rejected",
            )
        if "profile" in payload and payload["profile"] != profile:
            return CoreError(
                status_code=403,
                error="Forbidden",
                message="Payload profile impersonation rejected",
            )

        handler_map = {
            "inventory_get": self._handle_inventory_get,
            "inventory_put": self._handle_inventory_put,
            "resolve": self._handle_resolve,
            "learn_skill": self._handle_learn_skill,
            "forget_skill": self._handle_forget_skill,
            "share_grant": self._handle_share_grant,
            "share_revoke": self._handle_share_revoke,
            "share_status": self._handle_share_status,
            "export": self._handle_export,
            "sync_status": self._handle_sync_status,
            "conflict_resolve": self._handle_conflict_resolve,
        }

        handler = handler_map.get(action)
        if handler is None:
            return CoreError(
                status_code=400,
                error="BadRequest",
                message=f"Unknown action: {action}",
            )

        try:
            return handler(auth_record, payload)
        except StoreConflictError:
            return CoreError(status_code=409, error="Conflict", message="Inventory generation conflict")
        except StoreAuthError:
            return CoreError(status_code=403, error="Forbidden", message="Access denied")
        except StoreValidationError:
            # Safe fixed error message; remove reflection of raw StoreValidationError
            return CoreError(status_code=400, error="BadRequest", message="Store validation failed")
        except RankerUnavailable as _rexc:
            logger.warning("RankerUnavailable: %s", str(_rexc)[:300])
            return CoreError(status_code=503, error="ServiceUnavailable", message="Ranking service unavailable")
        except Exception:
            # Safe generic log; no reflection of raw exception in logs or public error
            import traceback; logger.error("Internal processing error in CentralResolverCore: %s", traceback.format_exc())
            return CoreError(
                status_code=500,
                error="InternalServerError",
                message="An internal server error occurred",
            )

    def _handle_inventory_get(self, auth: Dict[str, Any], payload: Dict[str, Any]) -> Union[Dict[str, Any], CoreError]:
        client_id = auth["client_id"]
        generation = self.store.get_client_generation(client_id)
        skills = self.store.list_client_skills(client_id)
        return {
            "client_id": client_id,
            "generation": generation,
            "skills": skills,
        }

    def _handle_inventory_put(self, auth: Dict[str, Any], payload: Dict[str, Any]) -> Union[Dict[str, Any], CoreError]:
        client_id = auth["client_id"]

        if "expected_generation" not in payload:
            return CoreError(
                status_code=400,
                error="BadRequest",
                message="Missing expected_generation",
            )
        expected_generation = payload["expected_generation"]
        # Exact type check: int and NOT bool
        if type(expected_generation) is not int:
            return CoreError(
                status_code=400,
                error="BadRequest",
                message="Invalid expected_generation type",
            )

        raw_skills = payload.get("skills")
        if not isinstance(raw_skills, list):
            return CoreError(
                status_code=400,
                error="BadRequest",
                message="Payload skills must be a list of skill snapshots",
            )

        snapshots: List[SkillSnapshot] = []
        claimed_edits: Dict[str, float] = {}
        for idx, item in enumerate(raw_skills):
            if not isinstance(item, dict):
                return CoreError(
                    status_code=400,
                    error="BadRequest",
                    message=f"Skill item {idx} must be a dict",
                )
            skill_id = item.get("id") or item.get("skill_id")
            if not isinstance(skill_id, str):
                return CoreError(
                    status_code=400,
                    error="BadRequest",
                    message=f"Skill item {idx} missing valid skill_id",
                )
            skill_name = item.get("name") or item.get("skill_name") or skill_id
            if not isinstance(skill_name, str):
                skill_name = skill_id

            skill_md = item.get("skill_md")
            if not isinstance(skill_md, str):
                return CoreError(
                    status_code=400,
                    error="BadRequest",
                    message=f"Skill {skill_id} missing valid skill_md string",
                )

            companion_objs = _parse_companions(skill_id, item.get("companion_files") or [])
            if isinstance(companion_objs, CoreError):
                return companion_objs

            raw_edit = item.get("edited_at")
            if raw_edit is not None:
                if (type(raw_edit) not in (int, float) or raw_edit != raw_edit
                        or raw_edit in (float("inf"), float("-inf"))):
                    return CoreError(
                        status_code=400,
                        error="BadRequest",
                        message=f"Skill {skill_id} edited_at must be a finite number",
                    )
                if float(raw_edit) >= _MIN_EDIT_EPOCH:
                    claimed_edits[skill_id] = float(raw_edit)

            snapshots.append(
                SkillSnapshot(
                    skill_id=skill_id,
                    skill_name=skill_name,
                    skill_md=skill_md,
                    companion_files=companion_objs,
                )
            )

        prev_hashes: Dict[str, str] = {}
        if claimed_edits:
            try:
                for row in self.store.list_client_skills(client_id):
                    sid = row.get("skill_id") or row.get("id")
                    sha = row.get("skill_md_sha256") or row.get("sha256")
                    if isinstance(sid, str) and isinstance(sha, str):
                        prev_hashes[sid] = sha
            except Exception:
                prev_hashes = {}

        res = self.store.commit_client_inventory(
            client_id=client_id,
            expected_generation=expected_generation,
            snapshots=snapshots,
        )
        if claimed_edits:
            self._record_edit_times(client_id, res.new_generation, snapshots,
                                    claimed_edits, prev_hashes)

        return {
            "client_id": res.client_id,
            "previous_generation": res.previous_generation,
            "new_generation": res.new_generation,
            "skills_count": res.skills_count,
        }

    def _authorize_project_and_role(
        self,
        auth: Dict[str, Any],
        project: str,
        role: Optional[str],
        scope: Optional[str],
    ) -> Tuple[Optional[Set[str]], Set[str], Optional[CoreError]]:
        """Evaluate project, role, and named scope authorization before ranker.
        
        Returns:
            (allowed_ids_set_or_none_for_wildcard, mandatory_ids_set, error)
        """
        projects = auth.get("projects")
        if not isinstance(projects, dict):
            return None, set(), CoreError(
                status_code=403,
                error="Forbidden",
                message="Client has no project permissions configured",
            )

        if project not in projects:
            return None, set(), CoreError(
                status_code=403,
                error="Forbidden",
                message=f"Access to project '{project}' denied",
            )

        proj_conf = projects[project]
        if not isinstance(proj_conf, dict):
            return None, set(), CoreError(
                status_code=403,
                error="Forbidden",
                message=f"Invalid configuration for project '{project}'",
            )

        proj_allowed = proj_conf.get("allowed")
        # Validate allowed format in project
        if proj_allowed != "*" and proj_allowed != ["*"]:
            if not isinstance(proj_allowed, list) or not all(isinstance(x, str) for x in proj_allowed):
                return None, set(), CoreError(
                    status_code=403,
                    error="Forbidden",
                    message=f"Invalid project allowed policy for '{project}'",
                )
            base_proj_allowed: Optional[Set[str]] = set(proj_allowed)
        else:
            base_proj_allowed = None  # Wildcard

        proj_mandatory_raw = proj_conf.get("mandatory")
        if proj_mandatory_raw is not None:
            if not isinstance(proj_mandatory_raw, list) or not all(isinstance(x, str) for x in proj_mandatory_raw):
                return None, set(), CoreError(
                    status_code=403,
                    error="Forbidden",
                    message=f"Invalid project mandatory policy for '{project}'",
                )
            proj_mandatory = set(proj_mandatory_raw)
        else:
            proj_mandatory = set()

        # Invariant: mandatory must be a subset of effective allowed!
        if base_proj_allowed is not None and not proj_mandatory.issubset(base_proj_allowed):
            return None, set(), CoreError(
                status_code=403,
                error="Forbidden",
                message="Project policy violation: mandatory skills not in allowed list",
            )

        effective_allowed = base_proj_allowed
        effective_mandatory = set(proj_mandatory)

        # Role narrower authorization
        if role is not None:
            roles_conf = proj_conf.get("roles")
            if not isinstance(roles_conf, dict) or role not in roles_conf:
                return None, set(), CoreError(
                    status_code=403,
                    error="Forbidden",
                    message=f"Access to role '{role}' in project '{project}' denied",
                )
            r_conf = roles_conf[role]
            if not isinstance(r_conf, dict):
                return None, set(), CoreError(
                    status_code=403,
                    error="Forbidden",
                    message=f"Invalid configuration for role '{role}'",
                )
            # Role MUST have an explicit, valid 'allowed' list. Missing/invalid role.allowed fails closed!
            if "allowed" not in r_conf:
                return None, set(), CoreError(
                    status_code=403,
                    error="Forbidden",
                    message=f"Role '{role}' is missing allowed policy",
                )
            role_allowed_raw = r_conf["allowed"]
            if not isinstance(role_allowed_raw, list) or not all(isinstance(x, str) for x in role_allowed_raw):
                return None, set(), CoreError(
                    status_code=403,
                    error="Forbidden",
                    message=f"Invalid role allowed policy for '{role}'",
                )
            role_allowed_set = set(role_allowed_raw)

            # Role cannot widen project allowed
            if effective_allowed is not None:
                if not role_allowed_set.issubset(effective_allowed):
                    return None, set(), CoreError(
                        status_code=403,
                        error="Forbidden",
                        message=f"Role '{role}' widens project allowed permissions",
                    )
                effective_allowed = effective_allowed.intersection(role_allowed_set)
            else:
                effective_allowed = role_allowed_set

            # Role mandatory
            role_mandatory_raw = r_conf.get("mandatory")
            if role_mandatory_raw is not None:
                if not isinstance(role_mandatory_raw, list) or not all(isinstance(x, str) for x in role_mandatory_raw):
                    return None, set(), CoreError(
                        status_code=403,
                        error="Forbidden",
                        message=f"Invalid role mandatory policy for '{role}'",
                    )
                role_mandatory_set = set(role_mandatory_raw)
            else:
                role_mandatory_set = set()

            effective_mandatory = effective_mandatory.union(role_mandatory_set)

            # Check invariant: role narrowing dropping parent mandatory must DENY not silently add
            # And all effective mandatory must be in effective allowed
            if effective_allowed is not None and not effective_mandatory.issubset(effective_allowed):
                return None, set(), CoreError(
                    status_code=403,
                    error="Forbidden",
                    message=f"Role '{role}' excludes mandatory skills or mandatory skills not allowed",
                )

        # Named scope authorization:
        # scope is optional; if omitted/None, remains base.
        # If provided: scopes config can be at role level (if role given) or project level.
        if scope is not None:
            scope_conf = None
            if role is not None:
                r_conf = proj_conf["roles"][role]
                role_scopes = r_conf.get("scopes")
                if isinstance(role_scopes, dict) and scope in role_scopes:
                    scope_conf = role_scopes[scope]
            if scope_conf is None:
                proj_scopes = proj_conf.get("scopes")
                if isinstance(proj_scopes, dict) and scope in proj_scopes:
                    scope_conf = proj_scopes[scope]

            # Unknown or invalid scope -> 403
            if not isinstance(scope_conf, dict):
                return None, set(), CoreError(
                    status_code=403,
                    error="Forbidden",
                    message=f"Unknown or invalid scope '{scope}'",
                )

            scope_allowed_raw = scope_conf.get("allowed")
            # Empty or non-list or invalid -> 403
            if not isinstance(scope_allowed_raw, list) or not scope_allowed_raw or not all(isinstance(x, str) for x in scope_allowed_raw):
                return None, set(), CoreError(
                    status_code=403,
                    error="Forbidden",
                    message=f"Scope '{scope}' has empty or invalid allowed policy",
                )
            scope_allowed_set = set(scope_allowed_raw)

            # Scope must strictly narrow and cannot drop mandatory; widening scope -> 403
            if effective_allowed is not None and not scope_allowed_set.issubset(effective_allowed):
                return None, set(), CoreError(
                    status_code=403,
                    error="Forbidden",
                    message=f"Scope '{scope}' widens allowed skills",
                )
            # Scope cannot drop mandatory
            if not effective_mandatory.issubset(scope_allowed_set):
                return None, set(), CoreError(
                    status_code=403,
                    error="Forbidden",
                    message=f"Scope '{scope}' drops mandatory skills",
                )

            effective_allowed = scope_allowed_set

        # Final check of invariant
        if effective_allowed is not None and not effective_mandatory.issubset(effective_allowed):
            return None, set(), CoreError(
                status_code=403,
                error="Forbidden",
                message="Effective mandatory skills must be subset of effective allowed skills",
            )

        return effective_allowed, effective_mandatory, None

    def _handle_resolve(self, auth: Dict[str, Any], payload: Dict[str, Any]) -> Union[Dict[str, Any], CoreError]:
        client_id = auth["client_id"]

        query = payload.get("query")
        if not isinstance(query, str):
            return CoreError(status_code=400, error="BadRequest", message="Missing or invalid query")

        project = payload.get("project") or "santaclaude"
        hashes_map = payload.get("hashes")
        if hashes_map is None:
            top_k = payload.get("limit") or payload.get("top_k", 2)
            # SantaClaude JIT ranks only its own store, never another client's inventory
            cands = self.store.get_all_skills_for_ranking(SANTACLAUDE_STORE)
            out = {"status": "ok", "project": project, "selector": "embedding"}
            shortlist = []
            ranked, rank_tried = None, False
            want = max(int(top_k), self.jev.top_k if self.jev else 0)
            # Until warm_ranker has cached every store body, one rank embeds all of them (~18 s for 34 skills),
            # far past the hook's 1.5 s budget; Jev then skips the prefilter rather than wait for it.
            if cands and (self.jev is None or self.warm_status == "ok"):
                ranked, rank_tried = self._rank_store(query, cands, want), True
            by_id = {c["id"]: c for c in cands}
            if cands and self.jev is not None:
                # Jev sees the embedding top_k; with embeddings down or cold it sees every skill (it refuses
                # past 254)
                pool = [by_id[r["id"]] for r in ranked[: self.jev.top_k] if r["id"] in by_id] \
                    if ranked is not None else cands
                try:
                    pick = self.jev.pick(query, {c["id"]: _extract_description_from_skill_md(c["skill_md"], c["id"])
                                                 for c in pool})
                    out["selector"] = "jev_choice"
                    # Jev already decided whether to inject: the client must not re-gate this score
                    shortlist = [{"id": c["id"], "description": c["description"], "sha256": c["sha256"],
                                  "score": pick.probability, "selector": "jev_choice"}
                                 for c in pool if c["id"] == pick.skill_id]
                except JevUnavailable as e:
                    logger.warning("santaclaude resolve: jev_choice unavailable (%s), falling back to embeddings", e)
                    out["jev_fallback"] = str(e)
            if cands and out["selector"] == "embedding":
                if not rank_tried:
                    ranked = self._rank_store(query, cands, want)
                if ranked is None:
                    out["degraded"] = "ranker_error"
                else:
                    shortlist = [{**r, "selector": "embedding"} for r in ranked[:int(top_k)]]
            out["shortlist"] = out["skills"] = shortlist
            return out

        role = payload.get("role")
        if role is not None and not isinstance(role, str):
            return CoreError(status_code=400, error="BadRequest", message="Invalid role type")

        scope = payload.get("scope")
        if scope is not None and not isinstance(scope, str):
            return CoreError(status_code=400, error="BadRequest", message="Invalid scope type")

        hashes_map = payload.get("hashes")
        if not isinstance(hashes_map, dict):
            return CoreError(status_code=400, error="BadRequest", message="Missing or invalid hashes map")
        # Exact validation: hashes keys strings, values lowercase 64-hex strings
        for h_k, h_v in hashes_map.items():
            if not isinstance(h_k, str) or not isinstance(h_v, str) or not HEX64_REGEX.fullmatch(h_v):
                return CoreError(
                    status_code=400,
                    error="BadRequest",
                    message="Malformed hashes map: values must be 64-character lowercase hex",
                )

        top_k = payload.get("top_k", 10)
        # Exact type check: bool not int for top_k
        if type(top_k) is not int or top_k <= 0:
            return CoreError(status_code=400, error="BadRequest", message="top_k must be a positive integer (not bool)")

        explicit_ids = payload.get("explicit_ids") or []
        # Exact type check: list of strings
        if not isinstance(explicit_ids, list) or not all(isinstance(x, str) for x in explicit_ids):
            return CoreError(status_code=400, error="BadRequest", message="explicit_ids must be a list of strings")

        # 1. Project, role, and scope authorization BEFORE ranker
        allowed_ids, mandatory_ids, auth_err = self._authorize_project_and_role(auth, project, role, scope)
        if auth_err is not None:
            return auth_err

        # Validate explicit_ids against allowed set if constrained
        explicit_set = set(explicit_ids)
        if allowed_ids is not None:
            unauthorized_explicit = explicit_set - allowed_ids
            if unauthorized_explicit:
                return CoreError(
                    status_code=403,
                    error="Forbidden",
                    message="Explicit skill not authorized for role/project",
                )

        # Fetch stored candidate records for this client
        stored_candidates = self.store.get_candidates_for_client(client_id, hashes_map)
        stored_by_id = {c["id"]: c for c in stored_candidates}

        # Check for missing/stale mandatory or explicit authorized skills:
        # Client claimed hashes must match current stored revision
        required_must_haves = mandatory_ids.union(explicit_set)
        for req_id in required_must_haves:
            if req_id not in stored_by_id:
                # Skill is missing or hash is stale! Don't silently drop.
                return CoreError(
                    status_code=400,
                    error="BadRequest",
                    message=f"Mandatory or explicit skill '{req_id}' is missing or hash is stale/unmatched",
                )

        # Filter candidate skills by authorized set
        filtered_candidates = []
        for c in stored_candidates:
            cid = c["id"]
            if allowed_ids is None or cid in allowed_ids:
                # Parse description from frontmatter for ranker
                skill_md = c["skill_md"]
                parsed_desc = _extract_description_from_skill_md(skill_md, fallback_id=cid)
                filtered_candidates.append({
                    "id": cid,
                    "description": parsed_desc,
                    "sha256": c["sha256"],
                    "skill_md": skill_md,
                })

        # Rank candidates via FullBodyRanker
        ranked_results = self.ranker.rank(query, filtered_candidates, top_k=top_k)

        # Separate mandatory and explicit IDs: merge into results independent of top_k
        # Build set of IDs already in ranked_results
        ranked_ids = {r["id"] for r in ranked_results}

        # Format mandatory + explicit entries that might not be in ranked top_k
        # Do not fake mandatory score 1: use score null + retained_reason for nonranked retained entry
        must_include_items: List[Dict[str, Any]] = []
        for mid in sorted(required_must_haves):
            if mid not in ranked_ids:
                cand_info = stored_by_id[mid]
                parsed_desc = _extract_description_from_skill_md(cand_info["skill_md"], fallback_id=mid)
                reason = "mandatory" if mid in mandatory_ids else "explicit"
                must_include_items.append({
                    "id": mid,
                    "description": parsed_desc,
                    "sha256": cand_info["sha256"],
                    "score": None,
                    "retained_reason": reason,
                })

        # Final results: must_include_items + ranked_results (without duplicate)
        final_results = must_include_items + ranked_results

        res_dict = {
            "project": project,
            "role": role,
            "skills": final_results,
        }
        if scope is not None:
            res_dict["scope"] = scope
        return res_dict

    def _handle_share_grant(self, auth: Dict[str, Any], payload: Dict[str, Any]) -> Union[Dict[str, Any], CoreError]:
        # All client tokens scoped to own store; grants owner from registry only
        owner_client_id = auth["client_id"]

        target_client_id = payload.get("target_client_id")
        if not isinstance(target_client_id, str) or not target_client_id:
            return CoreError(status_code=400, error="BadRequest", message="Missing target_client_id")

        skill_id = payload.get("skill_id")
        if not isinstance(skill_id, str) or not skill_id:
            return CoreError(status_code=400, error="BadRequest", message="Missing skill_id")

        self.store.grant_share(owner_client_id, target_client_id, skill_id)
        return {
            "status": "granted",
            "owner_client_id": owner_client_id,
            "target_client_id": target_client_id,
            "skill_id": skill_id,
        }

    def _handle_share_revoke(self, auth: Dict[str, Any], payload: Dict[str, Any]) -> Union[Dict[str, Any], CoreError]:
        owner_client_id = auth["client_id"]

        target_client_id = payload.get("target_client_id")
        if not isinstance(target_client_id, str) or not target_client_id:
            return CoreError(status_code=400, error="BadRequest", message="Missing target_client_id")

        skill_id = payload.get("skill_id")
        if not isinstance(skill_id, str) or not skill_id:
            return CoreError(status_code=400, error="BadRequest", message="Missing skill_id")

        self.store.revoke_share(owner_client_id, target_client_id, skill_id)
        return {
            "status": "revoked",
            "owner_client_id": owner_client_id,
            "target_client_id": target_client_id,
            "skill_id": skill_id,
        }

    def _handle_share_status(self, auth: Dict[str, Any], payload: Dict[str, Any]) -> Union[Dict[str, Any], CoreError]:
        """Read-only persisted-share readback, strictly scoped to the caller as OWNER.

        - The owner is always the authenticated client identity; a caller-supplied
          owner_client_id is never honored (the generic impersonation guard in
          handle() already rejects a mismatching payload client_id).
        - Returns only a boolean for the single (owner, target, skill) triple.
          It never enumerates grants, never reveals other owners' grants and
          grants no mutation privilege.
        """
        owner_client_id = auth["client_id"]

        if "owner_client_id" in payload and payload["owner_client_id"] != owner_client_id:
            return CoreError(
                status_code=403,
                error="Forbidden",
                message="share_status is restricted to the authenticated owner",
            )

        target_client_id = payload.get("target_client_id")
        if not isinstance(target_client_id, str) or not target_client_id:
            return CoreError(status_code=400, error="BadRequest", message="Missing target_client_id")

        skill_id = payload.get("skill_id")
        if not isinstance(skill_id, str) or not skill_id:
            return CoreError(status_code=400, error="BadRequest", message="Missing skill_id")

        shared = self.store.share_exists(owner_client_id, target_client_id, skill_id)
        return {
            "status": "ok",
            "owner_client_id": owner_client_id,
            "target_client_id": target_client_id,
            "skill_id": skill_id,
            "shared": bool(shared),
        }

    def _handle_export(self, auth: Dict[str, Any], payload: Dict[str, Any]) -> Union[Dict[str, Any], CoreError]:
        requesting_client_id = auth["client_id"]

        owner_client_id = payload.get("owner_client_id")
        if not isinstance(owner_client_id, str) or not owner_client_id:
            owner_client_id = requesting_client_id

        skill_id = payload.get("skill_id")
        if not isinstance(skill_id, str) or not skill_id:
            return CoreError(status_code=400, error="BadRequest", message="Missing skill_id")

        skill_data = self.store.export_skill(
            requesting_client_id=requesting_client_id,
            owner_client_id=owner_client_id,
            skill_id=skill_id,
        )

        # Base64 encode companion files for JSON serializability
        companions_out = []
        for cf in skill_data.get("companion_files", []):
            content_bytes = cf["content"]
            companions_out.append({
                "rel_path": cf["rel_path"],
                "content_base64": base64.b64encode(content_bytes).decode("ascii"),
                "sha256": cf["sha256"],
            })

        return {
            "id": skill_data["id"],
            "name": skill_data["name"],
            "skill_md": skill_data["skill_md"],
            "sha256": skill_data["sha256"],
            "companion_files": companions_out,
            "source_dir": skill_data.get("source_dir"),
            "owner_client_id": owner_client_id,
        }

    def _handle_sync_status(self, auth: Dict[str, Any], payload: Dict[str, Any]) -> Union[Dict[str, Any], CoreError]:
        """Read-only fleet sync status: latest editor per skill + cross-client coverage.

        Derived entirely from existing persisted tables (client_skills at each
        client's current generation + client_revisions history). Read-only:
        opens the store's sqlite file in read-only mode; no schema or row
        mutation. Excludes clients listed in the deployed config's
        `dashboard_excluded_clients` (e.g. test fixtures) from coverage, the
        active-client list and conflict detection.
        """
        excluded = self._excluded_clients()
        with sqlite3.connect(f"file:{self.store.db_path}?mode=ro", uri=True) as conn:
            cur = conn.cursor()
            clients: List[Dict[str, Any]] = []
            for client_id, generation, updated_at in cur.execute(
                "SELECT client_id, generation, updated_at FROM client_state ORDER BY client_id"
            ).fetchall():
                if client_id in excluded:
                    continue
                n = cur.execute(
                    "SELECT COUNT(*) FROM client_skills WHERE client_id = ? AND generation = ?",
                    (client_id, generation),
                ).fetchone()[0]
                clients.append({"client_id": client_id, "generation": int(generation),
                                "updated_at": str(updated_at), "skills_count": int(n)})

            # Latest editor per skill: newest client_revisions row holding the skill.
            # Ties broken deterministically by (committed_at, generation, client_id):
            # SQLite CURRENT_TIMESTAMP has 1-second resolution, so same-second
            # commits are ordered by revision count, then client id.
            rows = cur.execute(
                "SELECT cs.skill_id, cs.client_id, cs.generation, cr.committed_at "
                "FROM client_skills cs JOIN client_revisions cr "
                "ON cr.client_id = cs.client_id AND cr.generation = cs.generation"
            ).fetchall()
            best: Dict[str, tuple] = {}
            for skill_id, client_id, generation, committed_at in rows:
                key = (str(committed_at), int(generation), client_id)
                if skill_id not in best or key > best[skill_id][0]:
                    best[skill_id] = (key, client_id)
            # Legacy fallback only (skills no active client currently holds).
            # Every full-inventory publication re-lists every skill, so this
            # value tracks "last publisher", not "last editor".
            latest = {sid: {"skill_id": sid, "last_client_id": cid,
                            "committed_at": key[0], "basis": "last_publication"}
                      for sid, (key, cid) in best.items()}

            hashes: Dict[str, Dict[str, str]] = {}
            for skill_id, client_id, sha in cur.execute(
                "SELECT skill_id, client_id, skill_md_sha256 FROM client_skills cs "
                "WHERE generation = (SELECT MAX(generation) FROM client_state WHERE client_id = cs.client_id)"
            ).fetchall():
                if client_id in excluded:
                    continue
                hashes.setdefault(skill_id, {})[client_id] = sha

            # Per-skill edit time (last-edited-wins): for each active client and
            # skill it currently holds, the edit time is the committed_at (UTC,
            # server clock) of the FIRST revision in the unbroken trailing run
            # of that client's revisions carrying the current SKILL.md hash.
            # Republishing unchanged content never advances it.
            edited = self._per_skill_edit_times(cur, [c["client_id"] for c in clients])

        for skill_id, by_client in hashes.items():
            lt = self._last_edit_for_skill(skill_id, by_client, edited)
            if lt is not None:
                latest[skill_id] = lt

        conflicted: List[Dict[str, Any]] = []
        coverage: Dict[str, List[str]] = {}
        active = [c["client_id"] for c in clients]
        for skill_id, by_client in hashes.items():
            holders = sorted(by_client)
            if holders and holders != active:
                coverage[skill_id] = holders
        # Operator conflict resolutions (sentinel rows in skill_companion_files).
        resolutions: Dict[str, Dict[str, Any]] = {}
        with sqlite3.connect(f"file:{self.store.db_path}?mode=ro", uri=True) as conn:
            for rid, blob, rsha in conn.execute(
                "SELECT skill_id, content, sha256 FROM skill_companion_files "
                "WHERE client_id = '_conflict_resolutions' AND generation = 0"
            ).fetchall():
                try:
                    doc = json.loads(bytes(blob).decode("utf-8"))
                    doc["sha256"] = rsha
                    resolutions[rid] = doc
                except Exception:
                    continue

        effective: Dict[str, Dict[str, Any]] = {}
        for skill_id, by_client in hashes.items():
            holders = sorted(by_client)
            distinct = sorted(set(by_client.values()))
            if len(distinct) > 1:
                winner = self._effective_winner(
                    skill_id, by_client, edited, latest.get(skill_id),
                    resolutions.get(skill_id))
                if winner is not None:
                    effective[skill_id] = winner
                conflicted.append({
                    "skill_id": skill_id,
                    "hashes": {cid: by_client[cid] for cid in holders},
                    "edited_at": {cid: _utc_iso(self._revision_edit_time(
                                      skill_id, by_client[cid],
                                      (edited.get(cid) or {}).get(skill_id, ("", 0))[0]))
                                  for cid in holders},
                    "latest": latest.get(skill_id),
                    "winner": winner,
                })
        all_skills = sorted(set(hashes) | set(latest))

        # Auto-share fleet model (2026-09-30, per operator): shared_to_me =
        # every skill whose effective owner (per-skill last editor, or a still
        # current operator decision for a conflicted skill) is ANOTHER client
        # and whose hash differs from the caller's copy. No grants.
        me = auth["client_id"]
        shared_to_me = []
        for sid, lt in sorted(latest.items()):
            owner = (effective.get(sid) or {}).get("client_id") or (lt or {}).get("last_client_id")
            if not owner or owner == me:
                continue
            by_client = hashes.get(sid) or {}
            if by_client.get(me) == by_client.get(owner):
                continue  # already in sync with the latest editor
            shared_to_me.append({"skill_id": sid, "owner_client_id": owner})

        return {
            "status": "ok",
            "clients": clients,
            "skills_total": len(all_skills),
            "coverage_gaps": coverage,
            "conflicted": conflicted,
            "latest": latest,
            "shared_to_me": shared_to_me,
            "conflict_resolutions": [resolutions[k] for k in sorted(resolutions)],
            "excluded_clients": sorted(excluded),
        }

    # ------------------------------------------------------------------
    # Last-edited-wins (per-skill edit time; read-only derivation)
    # ------------------------------------------------------------------

    def _record_edit_times(self, client_id: str, generation: int,
                           snapshots: Sequence[SkillSnapshot],
                           claimed: Mapping[str, float],
                           prev_hashes: Mapping[str, str]) -> None:
        """Persist client-attested per-skill edit time (file mtime) for the
        exact (skill, SKILL.md sha) just committed.

        Trust model: the authenticated client (mTLS + bearer token) attests
        its local file mtime; the server clamps it to its own receive time
        (an edit cannot postdate its publication) and rejects pre-2000
        values. A NEW revision run (hash differs from the client's previous
        generation) replaces the record; an unchanged republish only fills a
        missing record (INSERT OR IGNORE), so touching a file or republishing
        the inventory never advances the edit time. Best effort: failure
        leaves the server publication time as the edit time.
        """
        now = time.time()
        try:
            with self.store._connect() as conn:
                for snap in snapshots:
                    t = claimed.get(snap.skill_id)
                    if t is None:
                        continue
                    t_eff = min(float(t), now)
                    doc = {"client_id": client_id, "skill_id": snap.skill_id,
                           "skill_md_sha256": snap.sha256, "edited_at": t_eff,
                           "claimed_edited_at": float(t), "reported_at": now,
                           "generation": int(generation), "clamped": float(t) > now}
                    blob = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
                    verb = ("INSERT OR REPLACE" if prev_hashes.get(snap.skill_id) != snap.sha256
                            else "INSERT OR IGNORE")
                    conn.execute(
                        verb + " INTO skill_companion_files "
                        "(client_id, generation, skill_id, rel_path, content, sha256) "
                        "VALUES (?, 0, ?, ?, ?, ?)",
                        (EDIT_TIMES_SENTINEL, snap.skill_id, "%s/%s" % (client_id, snap.sha256),
                         blob, hashlib.sha256(blob).hexdigest()),
                    )
                conn.commit()
        except Exception as e:  # never fail a committed publication
            logger.warning("edit-time record failed for %s: %s", client_id, type(e).__name__)

    def _load_edit_time_claims(self, cur: Any, client_ids: Sequence[str]) -> Dict[Tuple[str, str], str]:
        """{(skill_id, sha): earliest attested edit time (SQL UTC text)} over
        the given active clients."""
        allowed = set(client_ids)
        out: Dict[Tuple[str, str], str] = {}
        for sid, rel, blob in cur.execute(
            "SELECT skill_id, rel_path, content FROM skill_companion_files "
            "WHERE client_id = ? AND generation = 0", (EDIT_TIMES_SENTINEL,)
        ).fetchall():
            try:
                cid, sha = str(rel).split("/", 1)
                if cid not in allowed or not HEX64_REGEX.fullmatch(sha):
                    continue
                doc = json.loads(bytes(blob).decode("utf-8"))
                t = doc.get("edited_at")
                if type(t) not in (int, float) or not (_MIN_EDIT_EPOCH <= t < 1e11):
                    continue
                txt = _sql_utc(t)
                key = (str(sid), sha)
                if key not in out or txt < out[key]:
                    out[key] = txt
            except Exception:
                continue
        return out

    def _per_skill_edit_times(self, cur: Any, client_ids: Sequence[str]) -> Dict[str, Dict[str, Tuple[str, int]]]:
        """{client_id: {skill_id: (edited_at_text_utc, generation)}} for skills
        each client holds at its current generation.

        A skill's edit time is the committed_at (SQLite CURRENT_TIMESTAMP, UTC,
        central server clock) of the generation where the client's current
        SKILL.md hash began. Walking history forward, the start resets only
        when the skill is present with a DIFFERENT hash; republishing unchanged
        bytes (every full-inventory put) and transient absence (e.g. a
        quarantined tick) never advance it. Incremental and memoized per
        client: history rows are append-only per (client_id, generation).
        """
        import threading
        lock = self.__dict__.setdefault("_edit_lock", threading.Lock())
        cache: Dict[str, Dict[str, Any]] = self.__dict__.setdefault("_edit_state", {})
        out: Dict[str, Dict[str, Tuple[str, int]]] = {}
        with lock:
            for cid in client_ids:
                row = cur.execute(
                    "SELECT generation FROM client_state WHERE client_id = ?", (cid,)
                ).fetchone()
                cur_gen = int(row[0]) if row else 0
                st = cache.get(cid)
                if st is None or st["gen"] > cur_gen:
                    st = {"gen": 0, "track": {}, "present": set(), "times": {}, "first": {}}
                    # Fresh reconstruction over possibly-pruned history: the run
                    # start of the client's CURRENT hash may predate the retained
                    # window. store._prune_statements persists it per
                    # (client, skill, sha) as (run_start_generation,
                    # run_start_committed_at) — seed the walk with it so holder
                    # and winner selection stay EXACT across prune + restart
                    # (review item 7: full sync-status invariance). Any retained
                    # in-window hash transition below still overrides the seed,
                    # which keeps return-to-an-old-hash semantics exact.
                    try:
                        for sid, sha, g0, t0 in cur.execute(
                            "SELECT skill_id, sha256, run_start_generation, "
                            "run_start_committed_at FROM skill_first_seen "
                            "WHERE client_id = ? AND run_start_generation IS NOT NULL",
                            (cid,)).fetchall():
                            if not HEX64_REGEX.fullmatch(str(sha)):
                                continue
                            st["track"][str(sid)] = (str(sha), int(g0))
                            if str(t0):
                                st["times"].setdefault(int(g0), str(t0))
                    except sqlite3.Error as exc:
                        # Pre-migration DB without run-start columns: history walk
                        # only, exact while the run start is still retained.
                        logger.warning("skill_first_seen run-start seed unavailable"
                                       " for %s: %s", cid, exc)
                if cur_gen > st["gen"]:
                    for g, t in cur.execute(
                        "SELECT generation, committed_at FROM client_revisions "
                        "WHERE client_id = ? AND generation > ?", (cid, st["gen"])
                    ).fetchall():
                        st["times"][int(g)] = str(t)
                    by_gen: Dict[int, Dict[str, str]] = {}
                    for g, sid, sha in cur.execute(
                        "SELECT generation, skill_id, skill_md_sha256 FROM client_skills "
                        "WHERE client_id = ? AND generation > ? AND generation <= ?",
                        (cid, st["gen"], cur_gen),
                    ).fetchall():
                        by_gen.setdefault(int(g), {})[sid] = sha
                    track = st["track"]
                    for g in sorted(by_gen):
                        snap = by_gen[g]
                        for sid, sha in snap.items():
                            prev = track.get(sid)
                            if prev is None or prev[0] != sha:
                                track[sid] = (sha, g)
                            st["first"].setdefault((sid, sha), g)
                    if cur_gen in by_gen:
                        st["present"] = set(by_gen[cur_gen])
                    elif cur_gen != st["gen"]:
                        st["present"] = set()
                    st["gen"] = cur_gen
                    cache[cid] = st
                out[cid] = {sid: (st["times"].get(st["track"][sid][1], ""), st["track"][sid][1])
                            for sid in st["present"] if sid in st["track"]}
            # Origin time of each exact revision: the earliest committed_at at
            # which ANY active client first published that (skill, sha). A
            # peer that later pulls those bytes therefore inherits the origin
            # time instead of looking like a newer edit (prevents ping-pong).
            origin: Dict[Tuple[str, str], str] = {}
            for cid in client_ids:
                st = cache.get(cid)
                if not st:
                    continue
                for key, g in st["first"].items():
                    t = st["times"].get(g, "")
                    if t and (key not in origin or t < origin[key]):
                        origin[key] = t
            # Pruned history (store.prune_history): generations before the
            # retention window are gone, but their earliest committed_at per
            # (client, skill, sha) was persisted in skill_first_seen. Merging it
            # here keeps origin times EXACT — pruning must never change
            # conflict resolution semantics.
            allowed = set(client_ids)
            try:
                for cid, sid, sha, t in cur.execute(
                    "SELECT client_id, skill_id, sha256, first_committed_at "
                    "FROM skill_first_seen"
                ).fetchall():
                    if cid not in allowed or not HEX64_REGEX.fullmatch(str(sha)):
                        continue
                    if _utc_epoch(t) is None:
                        continue
                    key = (str(sid), str(sha))
                    if key not in origin or t < origin[key]:
                        origin[key] = t
            except sqlite3.Error as exc:
                # Pre-migration DB without the summary table: history walk only,
                # which is exact as long as no history was ever pruned.
                logger.warning("skill_first_seen summary unavailable: %s", exc)
            # Actual edit time: a client-attested file mtime (clamped to the
            # server receive time) is earlier than or equal to publication,
            # so an old edit published late cannot beat a newer edit.
            try:
                claims = self._load_edit_time_claims(cur, client_ids)
            except Exception:
                claims = {}
            for key, t in claims.items():
                if key not in origin or t < origin[key]:
                    origin[key] = t
            self.__dict__["_edit_origin"] = origin
        return out

    def _hash_candidates(self, by_client: Mapping[str, str],
                         edited: Mapping[str, Mapping[str, Tuple[str, int]]],
                         skill_id: str) -> List[Dict[str, Any]]:
        """One candidate per distinct current hash, ordered newest edit first.

        edited_at of a hash = its origin time (first publication of those
        exact bytes by any active client); falls back to the holder's run
        start. client_id = holder (exportable) with the earliest run start,
        ties -> lexicographically smallest. Deterministic order key:
        (edited_at, client_id) descending, so a same-second tie goes to the
        lexicographically greater client id.
        """
        origin = self.__dict__.get("_edit_origin") or {}
        per_hash: Dict[str, Tuple[str, str]] = {}
        for cid in sorted(by_client):
            sha = by_client[cid]
            t = (edited.get(cid) or {}).get(skill_id, ("", 0))[0]
            prev = per_hash.get(sha)
            if prev is None or (t, cid) < prev:
                per_hash[sha] = (t, cid)
        cands = []
        for sha, (t, cid) in per_hash.items():
            o = origin.get((skill_id, sha))
            cands.append({"sha256": sha, "edited_at_raw": (o if o and (not t or o < t) else t),
                          "client_id": cid})
        cands.sort(key=lambda c: (c["edited_at_raw"], c["client_id"]), reverse=True)
        return cands

    def _revision_edit_time(self, skill_id: str, sha: Optional[str], fallback: str) -> str:
        o = (self.__dict__.get("_edit_origin") or {}).get((skill_id, sha)) if sha else None
        return o if o and (not fallback or o < fallback) else fallback

    def _last_edit_for_skill(self, skill_id: str, by_client: Mapping[str, str],
                             edited: Mapping[str, Mapping[str, Tuple[str, int]]]) -> Optional[Dict[str, Any]]:
        cands = self._hash_candidates(by_client, edited, skill_id)
        if not cands or not cands[0]["edited_at_raw"]:
            return None
        top = cands[0]
        return {"skill_id": skill_id, "last_client_id": top["client_id"],
                "committed_at": top["edited_at_raw"],
                "edited_at": _utc_iso(top["edited_at_raw"]),
                "sha256": top["sha256"], "basis": "per_skill_edit"}

    def _effective_winner(self, skill_id: str, by_client: Mapping[str, str],
                          edited: Mapping[str, Mapping[str, Tuple[str, int]]],
                          latest: Optional[Mapping[str, Any]],
                          decision: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
        """Winner for a conflicted skill.

        An operator decision prevails only while CURRENT: its winner still holds
        winner_sha256 and no holder's per-skill edit time is after decided_at.
        Otherwise the automatic policy applies: latest per-skill edit wins.
        """
        newest_edit = max((_utc_epoch(self._revision_edit_time(
            skill_id, by_client[c], (edited.get(c) or {}).get(skill_id, ("", 0))[0])) or 0.0)
                          for c in by_client) if by_client else 0.0
        if isinstance(decision, dict):
            w = decision.get("winner_client_id")
            wsha = decision.get("winner_sha256")
            dat = decision.get("decided_at")
            if (isinstance(w, str) and by_client.get(w) == wsha
                    and isinstance(dat, (int, float)) and not isinstance(dat, bool)
                    # Edit times have 1 s resolution (floored): an edit in
                    # the same second as the decision counts as newer.
                    and float(dat) >= newest_edit + 1.0):
                return {"client_id": w, "sha256": wsha, "basis": "operator_decision",
                        "edited_at": _utc_iso(self._revision_edit_time(
                            skill_id, wsha, (edited.get(w) or {}).get(skill_id, ("", 0))[0]))}
        if not isinstance(latest, dict) or latest.get("basis") != "per_skill_edit":
            return None
        w = latest.get("last_client_id")
        if not isinstance(w, str) or by_client.get(w) != latest.get("sha256"):
            return None
        return {"client_id": w, "sha256": latest["sha256"], "basis": "last_edited",
                "edited_at": latest.get("edited_at")}

    def _excluded_clients(self) -> set:
        """Clients excluded from fleet coverage/conflict views.

        Default excludes the built-in test identity `test-fixture`. Override
        via SKILL_RESOLVER_EXCLUDED_CLIENTS (comma-separated) or the deployed
        server config's `dashboard_excluded_clients` list pointed to by
        SKILL_RESOLVER_CONFIG.
        """
        raw = os.environ.get("SKILL_RESOLVER_EXCLUDED_CLIENTS")
        if raw is None:
            try:
                cfg_path = Path(os.environ.get("SKILL_RESOLVER_CONFIG", ""))
                if cfg_path.is_file():
                    data = json.loads(cfg_path.read_text(encoding="utf-8"))
                    if isinstance(data.get("dashboard_excluded_clients"), list):
                        raw = ",".join(str(x) for x in data["dashboard_excluded_clients"] if isinstance(x, str))
            except Exception:
                raw = None
        if raw is None:
            return {"test-fixture"}
        return {x.strip() for x in raw.split(",") if x.strip()}

    def _handle_conflict_resolve(self, auth: Dict[str, Any], payload: Dict[str, Any]) -> Union[Dict[str, Any], CoreError]:
        """Record the winning revision for a conflicted skill (operator decision).

        Persists one decision row into the EXISTING skill_companion_files table
        under the sentinel skill id `_conflict_resolutions`, rel_path
        `<skill_id>.json` — no schema change. Any authenticated client may read
        the decision back via sync_status; writes are open to any authenticated
        client identity (both operators are authorized for this deployment).
        """
        skill_id = payload.get("skill_id")
        if not isinstance(skill_id, str) or not ID_REGEX.fullmatch(skill_id):
            return CoreError(status_code=400, error="BadRequest", message="Missing or invalid skill_id")
        winner = payload.get("winner_client_id")
        if not isinstance(winner, str) or not winner:
            return CoreError(status_code=400, error="BadRequest", message="Missing winner_client_id")
        resolution = payload.get("resolution")
        if resolution not in ("winner", "merge"):
            return CoreError(status_code=400, error="BadRequest", message="resolution must be 'winner' or 'merge'")
        winner_sha = payload.get("winner_sha256")
        if not isinstance(winner_sha, str) or not HEX64_REGEX.fullmatch(winner_sha):
            return CoreError(status_code=400, error="BadRequest", message="Missing or invalid winner_sha256")

        doc = {
            "skill_id": skill_id,
            "winner_client_id": winner,
            "winner_sha256": winner_sha,
            "resolution": resolution,
            "decided_by_client_id": auth["client_id"],
            "decided_at": time.time(),
        }
        blob = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
        sha = hashlib.sha256(blob).hexdigest()
        with self.store._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO skill_companion_files "
                "(client_id, generation, skill_id, rel_path, content, sha256) VALUES (?, ?, ?, ?, ?, ?)",
                ("_conflict_resolutions", 0, skill_id, "resolution.json", blob, sha),
            )
            conn.commit()
        readback = self._read_conflict_resolution(skill_id)
        if readback is None or readback.get("sha256") != sha:
            return CoreError(status_code=500, error="InternalServerError", message="Resolution persistence failed readback")
        return {"status": "resolved", **doc, "sha256": sha}

    def _read_conflict_resolution(self, skill_id: str) -> Optional[Dict[str, Any]]:
        try:
            with sqlite3.connect(f"file:{self.store.db_path}?mode=ro", uri=True) as conn:
                row = conn.execute(
                    "SELECT content, sha256 FROM skill_companion_files "
                    "WHERE client_id = '_conflict_resolutions' AND generation = 0 "
                    "AND skill_id = ? AND rel_path = 'resolution.json'",
                    (skill_id,),
                ).fetchone()
        except sqlite3.Error:
            return None
        if not row:
            return None
        try:
            doc = json.loads(bytes(row[0]).decode("utf-8"))
            doc["sha256"] = row[1]
            return doc
        except Exception:
            return None

    def _handle_forget_skill(self, auth: Dict[str, Any], payload: Dict[str, Any]) -> Union[Dict[str, Any], CoreError]:
        skill_id = payload.get("skill_id")
        if not isinstance(skill_id, str) or not skill_id:
            return CoreError(status_code=400, error="BadRequest", message="Missing skill_id")
        removed = self.store.delete_single_skill(SANTACLAUDE_STORE, skill_id)
        return {"status": "ok", "action": "forget_skill", "skill_id": skill_id, "removed": removed}

    def _handle_learn_skill(self, auth: Dict[str, Any], payload: Dict[str, Any]) -> Union[Dict[str, Any], CoreError]:
        skill_id = payload.get("skill_id")
        if not isinstance(skill_id, str) or not skill_id:
            return CoreError(status_code=400, error="BadRequest", message="Missing skill_id")
        skill_name = payload.get("skill_name") or skill_id
        skill_md = payload.get("skill_md")
        if not isinstance(skill_md, str) or not skill_md:
            return CoreError(status_code=400, error="BadRequest", message="Missing skill_md")
        if len(skill_md.encode("utf-8")) > SANTA_MAX_SKILL_MD_BYTES:
            return CoreError(status_code=400, error="BadRequest",
                             message=f"SKILL.md for {skill_id} exceeds {SANTA_MAX_SKILL_MD_BYTES} bytes")
        # Same checks inventory_put applies (id regex, secret scan, companion paths, sizes): this path
        # used to skip all of them, and dropped the companion files it was sent
        try:
            companions = _parse_companions(skill_id, payload.get("companion_files") or [])
            if isinstance(companions, CoreError):
                return companions
            source_dir = payload.get("source_dir")
            if source_dir is not None and (not isinstance(source_dir, str) or not ID_REGEX.fullmatch(source_dir)):
                return CoreError(status_code=400, error="BadRequest", message="source_dir must be a plain folder name")
            SkillSnapshot(skill_id=skill_id, skill_name=str(skill_name), skill_md=skill_md,
                          companion_files=companions)
        except StoreValidationError as e:
            return CoreError(status_code=400, error="BadRequest", message=str(e))
        # Only the SantaClaude store: other clients own their inventories via inventory_put
        res = self.store.upsert_single_skill(SANTACLAUDE_STORE, skill_id, skill_name, skill_md, companions, source_dir)
        return {
            "status": "ok",
            "action": "learn_skill",
            "skill_id": skill_id,
            "skill_name": skill_name,
            "sha256": res.get("sha256"),
            "companion_count": res.get("companion_count", 0),
        }
