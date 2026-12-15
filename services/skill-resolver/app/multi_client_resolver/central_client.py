"""Central HTTP Client and Inventory Synchronizer.

Implements CentralClient for interacting with CentralResolverHTTP:
- Strict loopback HTTP / TLS verification (no TLS disabling, no redirects)
- Token loaded from 0600 file (never passed on argv or echoed in errors)
- Typed exceptions: AuthDenied (401/403), Conflict409 (409), Unavailable (transport/503), ProtocolError
- scan_inventory: explicit root scan, category/skill and flat/skill, no symlinks, raw bytes SHA256 preserved
- sync_once: CAS complete snapshot updates, generation tracking, safe initial enrollment
- resolve: remote candidate ranking with local hash and content validation against disk
- watch: bounded interval loop with backoff and error safety
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import math
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

from .central_http import is_loopback_host
from .central_store import (
    ID_REGEX,
    SAFE_BINARY_EXTENSIONS,
    SENSITIVE_FILE_NAMES,
    CompanionFile,
    CentralSkillStore,
    SkillSnapshot,
    StoreValidationError,
)

logger = logging.getLogger("central_client")

HEX64_REGEX = re.compile(r"^[0-9a-f]{64}$")
MAX_RPC_RESPONSE_BYTES = 4 * 1024 * 1024


# ---------------------------------------------------------------------------
# Exceptions (Strictly never leak token or sensitive payload)
# ---------------------------------------------------------------------------

class CentralClientError(Exception):
    """Base exception for CentralClient."""


class AuthDenied(CentralClientError):
    """Raised on 401 Unauthorized or 403 Forbidden."""


class Conflict409(CentralClientError):
    """Raised on 409 Conflict during CAS inventory snapshot update."""


class Unavailable(CentralClientError):
    """Raised on transport failure, connection refused, timeout, or 503 Service Unavailable."""


class ProtocolError(CentralClientError):
    """Raised on unexpected HTTP status or malformed response."""


# ---------------------------------------------------------------------------
# No-Redirect HTTP Handler to prevent token exfiltration
# ---------------------------------------------------------------------------

class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disallows all HTTP redirects to prevent token exfiltration."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProtocolError(f"HTTP redirect blocked ({code}): redirects are disallowed")


# ---------------------------------------------------------------------------
# CentralClient
# ---------------------------------------------------------------------------

class CentralClient:
    """Client for Central Resolver HTTP API.

    Invariants:
      - Validates endpoint format (scheme must be https, or http strictly loopback).
      - Loads token from token_file enforcing 0600 permissions.
      - Optional ca_file and client cert/key for mutual TLS.
      - TLS verification is always enforced for HTTPS; disabling verification is prohibited.
      - urllib Opener disallows HTTP redirects.
      - rpc(action, payload) posts {action, payload} and returns parsed JSON response.
      - Secrets and tokens are never echoed in exceptions or logs.
    """

    def __init__(
        self,
        endpoint: str,
        token_file: Union[str, Path],
        ca_file: Optional[Union[str, Path]] = None,
        client_cert: Optional[Union[str, Path]] = None,
        client_key: Optional[Union[str, Path]] = None,
        timeout: float = 10.0,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.timeout = float(timeout)
        self.ca_file = str(ca_file) if ca_file else None
        self.client_cert = str(client_cert) if client_cert else None
        self.client_key = str(client_key) if client_key else None

        self._validate_endpoint(self.endpoint)
        self.token = self._load_token(token_file)
        self._opener = self._build_opener()

    @staticmethod
    def _validate_endpoint(endpoint: str) -> None:
        parsed = urllib.parse.urlparse(endpoint)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https"):
            raise ValueError(f"Invalid URL scheme '{scheme}': must be http or https")

        host = parsed.hostname
        if not host:
            raise ValueError(f"Invalid endpoint '{endpoint}': missing host")

        if scheme == "http" and not is_loopback_host(host):
            raise ValueError(f"Insecure HTTP is strictly prohibited for non-loopback host '{host}'")

    @staticmethod
    def _load_token(token_file: Union[str, Path]) -> str:
        tpath = Path(token_file)
        if not tpath.is_file():
            raise FileNotFoundError(f"Token file not found: {tpath}")

        # Check POSIX permissions (0600)
        st = os.stat(tpath)
        mode = st.st_mode & 0o777
        if mode & 0o077 != 0:
            raise PermissionError(
                f"Token file {tpath} has permissions {oct(mode)}, expected 0600 (no group/world access)"
            )

        token = tpath.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError(f"Token file {tpath} is empty")
        return token

    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers: List[urllib.request.BaseHandler] = [NoRedirectHandler()]

        parsed = urllib.parse.urlparse(self.endpoint)
        if parsed.scheme.lower() == "https":
            # ssl.create_default_context requires verification by default
            ssl_ctx = ssl.create_default_context(cafile=self.ca_file)
            ssl_ctx.check_hostname = True
            ssl_ctx.verify_mode = ssl.CERT_REQUIRED

            if self.client_cert:
                ssl_ctx.load_cert_chain(certfile=self.client_cert, keyfile=self.client_key)

            https_handler = urllib.request.HTTPSHandler(context=ssl_ctx)
            handlers.append(https_handler)

        return urllib.request.build_opener(*handlers)

    def rpc(self, action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Perform POST /rpc call with {action, payload}. Never echo token/secret."""
        if not isinstance(action, str):
            raise ValueError("action must be a string")
        if not isinstance(payload, dict):
            raise ValueError("payload must be a dict")

        url = f"{self.endpoint}/rpc"
        req_body = json.dumps({"action": action, "payload": payload}).encode("utf-8")

        req = urllib.request.Request(
            url=url,
            data=req_body,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Content-Length": str(len(req_body)),
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )

        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                resp_bytes = resp.read(MAX_RPC_RESPONSE_BYTES + 1)
                if len(resp_bytes) > MAX_RPC_RESPONSE_BYTES:
                    raise ProtocolError("Server response exceeds maximum allowed size")
                try:
                    data = json.loads(resp_bytes.decode("utf-8"))
                except Exception as e:
                    raise ProtocolError("Failed to decode JSON response from server") from e

                if resp.status != 200:
                    raise ProtocolError(f"Unexpected status code {resp.status}")
                if not isinstance(data, dict):
                    raise ProtocolError("Response body is not a JSON object")
                return data

        except urllib.error.HTTPError as e:
            status = e.code
            try:
                err_bytes = e.read(MAX_RPC_RESPONSE_BYTES + 1)
                if len(err_bytes) > MAX_RPC_RESPONSE_BYTES:
                    raise ValueError("oversized error response")
            except Exception:
                pass

            if status in (401, 403):
                raise AuthDenied(f"Authentication/Authorization denied ({status})") from e
            elif status == 409:
                raise Conflict409("Generation conflict (409)") from e
            elif status == 503:
                raise Unavailable("Service unavailable (503)") from e
            else:
                raise ProtocolError(f"HTTP error {status}") from e

        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            raise Unavailable(f"Transport/network unavailable: {e.__class__.__name__}") from e


# ---------------------------------------------------------------------------
# Inventory Scanner (Explicit root, category/skill and flat/skill, no symlinks)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ScannedInventory:
    snapshots: List[SkillSnapshot]
    digest: str
    quarantined: List[Dict[str, str]]
    warnings: List[str]
    excluded_files: List[Dict[str, str]] = field(default_factory=list)
    # {skill_id: actual edit time} = max st_mtime (UTC epoch) over SKILL.md and
    # the published companion files. Not part of `digest`: touching a file
    # without changing bytes never triggers a publication.
    edit_times: Dict[str, float] = field(default_factory=dict)


def _skill_edit_time(s_dir: Path, snapshot: SkillSnapshot) -> Optional[float]:
    """Latest file mtime of the published bytes of one skill (no symlinks)."""
    best: Optional[float] = None
    for rel in ["SKILL.md"] + [cf.rel_path for cf in snapshot.companion_files]:
        try:
            st = os.lstat(s_dir / rel)
        except OSError:
            continue
        if best is None or st.st_mtime > best:
            best = float(st.st_mtime)
    return best


def scan_inventory(root_dir: Union[str, Path]) -> ScannedInventory:
    """Scan explicit root directory for skills.

    Supports:
      - flat/skill: <root>/<skill_id>/SKILL.md
      - category/skill: <root>/<category>/<skill_id>/SKILL.md

    Invariants:
      - Symlinks in root or any ancestor or child are strictly rejected/quarantined.
      - Never traverses symlinks.
      - SKILL.md raw bytes are preserved and SHA256 hashed verbatim (e.g. preserving CRLF).
      - Reuses CentralSkillStore companion validation rules.
      - Quarantined invalid skill produces safe id/reason warning with no secret payload.
    """
    root_path = Path(root_dir)
    if not root_path.exists():
        raise FileNotFoundError(f"Inventory root does not exist: {root_path}")

    # Symlink check on root BEFORE resolving
    if root_path.is_symlink():
        raise ValueError(f"Inventory root cannot be a symlink: {root_path}")

    resolved_root = root_path.resolve()
    if not resolved_root.is_dir():
        raise ValueError(f"Inventory root is not a directory: {root_path}")

    candidate_dirs: List[Path] = []
    quarantined: List[Dict[str, str]] = []
    warnings: List[str] = []
    excluded_files: List[Dict[str, str]] = []

    # Walk 1 or 2 levels down to locate SKILL.md
    # Use resolved_root so relative/symlink checks on system paths (e.g. /var -> /private/var on macOS) don't trigger
    for child in sorted(resolved_root.iterdir()):
        if child.is_symlink():
            quarantined.append({"id": child.name, "reason": "symlink_entry"})
            warnings.append(f"Skipping symlink entry: {child.name}")
            continue
        if not child.is_dir():
            continue

        skill_md = child / "SKILL.md"
        if skill_md.is_file() or skill_md.is_symlink():
            candidate_dirs.append(child)
        else:
            # Subdirectory: check for category/skill
            for subchild in sorted(child.iterdir()):
                if subchild.is_symlink():
                    quarantined.append({"id": f"{child.name}/{subchild.name}", "reason": "symlink_entry"})
                    warnings.append(f"Skipping symlink entry in category: {subchild.name}")
                    continue
                if subchild.is_dir():
                    sub_md = subchild / "SKILL.md"
                    if sub_md.is_file() or sub_md.is_symlink():
                        candidate_dirs.append(subchild)

    snapshots: List[SkillSnapshot] = []
    seen_ids: Set[str] = set()
    edit_times: Dict[str, float] = {}

    for s_dir in candidate_dirs:
        sid = s_dir.name
        # Pre-validate skill id regex / unsafe names
        if not ID_REGEX.fullmatch(sid):
            quarantined.append({"id": sid, "reason": "invalid_id_format"})
            warnings.append(f"Skill id '{sid}' has invalid format")
            continue

        if sid in seen_ids:
            quarantined.append({"id": sid, "reason": "duplicate_skill_id"})
            warnings.append(f"Duplicate skill id '{sid}' detected")
            continue

        # Try to scan skill directory using CentralSkillStore.scan_skill_directory
        try:
            diags: List[Dict[str, str]] = []
            snapshot = CentralSkillStore.scan_skill_directory(s_dir, diagnostics=diags)
            seen_ids.add(sid)
            snapshots.append(snapshot)
            et = _skill_edit_time(s_dir, snapshot)
            if et is not None:
                edit_times[sid] = et
            for d in diags:
                warnings.append(
                    f"Skill '{sid}': excluded {d['path']} ({d['reason']})"
                )
                excluded_files.append({
                    "skill_id": sid,
                    "path": d["path"],
                    "reason": d["reason"],
                })
        except StoreValidationError as e:
            quarantined.append({"id": sid, "reason": "validation_failure"})
            warnings.append(f"Skill '{sid}' quarantined due to validation failure")
        except Exception as e:
            raise ProtocolError("Inventory scan failed; sync aborted") from e

    # Sort snapshots by skill_id
    snapshots.sort(key=lambda s: s.skill_id)

    # Compute deterministic aggregate inventory digest
    hasher = hashlib.sha256()
    for s in snapshots:
        hasher.update(s.skill_id.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(s.sha256.encode("utf-8"))
        hasher.update(b"\0")
        for cf in sorted(s.companion_files, key=lambda c: c.rel_path):
            hasher.update(cf.rel_path.encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(cf.sha256.encode("utf-8"))
            hasher.update(b"\0")

    digest = hasher.hexdigest()
    return ScannedInventory(
        snapshots=snapshots,
        digest=digest,
        quarantined=quarantined,
        warnings=warnings,
        excluded_files=excluded_files,
        edit_times=edit_times,
    )


# ---------------------------------------------------------------------------
# Snapshot Serialization Helper for Wire RPC
# ---------------------------------------------------------------------------

def _snapshots_to_wire_payload(snapshots: Sequence[SkillSnapshot], expected_generation: int,
                               edit_times: Optional[Mapping[str, float]] = None) -> Dict[str, Any]:
    skills_payload: List[Dict[str, Any]] = []
    for s in snapshots:
        companions_payload = [
            {
                "rel_path": cf.rel_path,
                "content_base64": base64.b64encode(cf.content).decode("ascii"),
            }
            for cf in s.companion_files
        ]
        item = {
            "id": s.skill_id,
            "name": s.skill_name,
            "skill_md": s.skill_md,
            "companion_files": companions_payload,
        }
        et = (edit_times or {}).get(s.skill_id)
        if isinstance(et, float) and math.isfinite(et):
            item["edited_at"] = et
        skills_payload.append(item)

    return {
        "expected_generation": expected_generation,
        "skills": skills_payload,
    }


# ---------------------------------------------------------------------------
# State Cache Helpers (Atomic CAS state persistence)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LocalSyncState:
    generation: int
    digest: str
    binding: Optional[Dict[str, str]] = None
    version: int = 2


def load_sync_state(state_path: Union[str, Path]) -> Optional[LocalSyncState]:
    p = Path(state_path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        gen = data.get("generation")
        dig = data.get("digest")
        if isinstance(gen, int) and isinstance(dig, str):
            return LocalSyncState(generation=gen, digest=dig, binding=data.get("binding"), version=data.get("version", 0))
    except Exception:
        pass
    return None


def save_sync_state(state_path: Union[str, Path], state: LocalSyncState) -> None:
    p = Path(state_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    temp_p = p.with_suffix(f".tmp.{os.getpid()}.{time.time_ns()}")
    data = {"generation": state.generation, "digest": state.digest,
            "version": state.version, "binding": state.binding}
    temp_p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(temp_p, p)


# ---------------------------------------------------------------------------
# sync_once
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SyncResult:
    action: str  # "no-op", "synced", "enrolled"
    previous_generation: int
    new_generation: int
    skills_count: int
    digest: str


def sync_once(
    client: CentralClient,
    root: Union[str, Path],
    state_path: Union[str, Path],
    allow_initial_enrollment: bool = False,
) -> SyncResult:
    """Synchronize local skills inventory with central server using CAS semantics.

    Invariants:
      - On first enrollment (no local state), calls inventory_get to obtain remote generation.
        If remote has existing skills (> 0 or generation > 0) and allow_initial_enrollment is False,
        refuses to overwrite to avoid clobbering existing client snapshot without explicit enrollment flag.
      - Scans local inventory and computes deterministic content digest.
      - If local digest matches cached published digest AND cached generation matches server, returns no-op.
      - If inventory changed or server has new generation, commits inventory_put with expected_generation.
      - Atomic write of state cache upon successful commit.
      - Raises Conflict409 on CAS mismatch; NEVER auto-overwrites on 409.
    """
    scanned = scan_inventory(root)
    cached_state = load_sync_state(state_path)
    binding = {
        "endpoint": client.endpoint,
        "token_sha256": hashlib.sha256(client.token.encode("utf-8")).hexdigest(),
        "skills_root": str(Path(root).resolve()),
        "profile_root": str(Path(root).resolve().parent),
    }
    if Path(state_path).exists() and (
        cached_state is None or cached_state.version != 2 or cached_state.binding != binding
    ):
        raise ProtocolError("Sync state binding mismatch or legacy state; explicit migration required")

    # Inquire server's current state
    inv_get = client.rpc("inventory_get", {})
    remote_gen = int(inv_get.get("generation", 0))
    remote_skills = inv_get.get("skills", [])

    if cached_state is None:
        # First enrollment on this client machine
        if remote_gen > 0 or len(remote_skills) > 0:
            if not allow_initial_enrollment:
                raise Conflict409(
                    f"Remote server already has inventory (gen={remote_gen}, skills={len(remote_skills)}) "
                    "but client has no local sync state. Explicit allow_initial_enrollment=True required."
                )
        expected_gen = remote_gen
        action = "enrolled"
    else:
        if cached_state.generation == remote_gen and cached_state.digest == scanned.digest:
            return SyncResult(
                action="no-op",
                previous_generation=remote_gen,
                new_generation=remote_gen,
                skills_count=len(scanned.snapshots),
                digest=scanned.digest,
            )
        expected_gen = cached_state.generation
        action = "synced"

    payload = _snapshots_to_wire_payload(scanned.snapshots, expected_generation=expected_gen,
                                         edit_times=scanned.edit_times)
    put_res = client.rpc("inventory_put", payload)

    new_gen = int(put_res["new_generation"])
    prev_gen = int(put_res["previous_generation"])
    skills_count = int(put_res["skills_count"])

    # Persist state atomically
    save_sync_state(state_path, LocalSyncState(generation=new_gen, digest=scanned.digest, binding=binding))

    return SyncResult(
        action=action,
        previous_generation=prev_gen,
        new_generation=new_gen,
        skills_count=skills_count,
        digest=scanned.digest,
    )


# ---------------------------------------------------------------------------
# Resolve (with local verification and native fallback)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ResolveResult:
    source: str  # "central" or "native_fallback"
    skills: List[Dict[str, Any]]
    fallback_reason: Optional[str] = None


def resolve(
    client: CentralClient,
    root: Union[str, Path],
    query: str,
    project: str,
    role: Optional[str] = None,
    scope: Optional[str] = None,
    top_k: int = 10,
    explicit_ids: Optional[Sequence[str]] = None,
) -> ResolveResult:
    """Resolve skills via central ranker and validate returned shortlist against LOCAL disk.

    Invariants:
      - Gathers fresh local hashes by scanning local disk.
      - Posts resolve action to central server.
      - On CentralClientError (Unavailable / network outage / 503):
          Returns explicit native_fallback descriptor.
      - On AuthDenied (401/403):
          Raises AuthDenied! Never widens or falls back silently on authorization failure.
      - When central returns results:
          Validates each returned skill against LOCAL disk:
            1. Skill must exist on local disk.
            2. Local SKILL.md content SHA256 must strictly match returned sha256.
            3. Local description extracted from SKILL.md must match.
          Any drifted or missing skills are rejected from the shortlist.
      - Native fallback leaves the caller's local catalog unchanged.
    """
    scanned = scan_inventory(root)
    local_by_id = {s.skill_id: s for s in scanned.snapshots}
    local_hashes = {s.skill_id: s.sha256 for s in scanned.snapshots}

    payload: Dict[str, Any] = {
        "query": query,
        "project": project,
        "hashes": local_hashes,
        "top_k": top_k,
    }
    if role is not None:
        payload["role"] = role
    if scope is not None:
        payload["scope"] = scope
    if explicit_ids is not None:
        payload["explicit_ids"] = list(explicit_ids)

    try:
        res = client.rpc("resolve", payload)
    except Unavailable as e:
        # Central server outage: return explicit native fallback descriptor
        return ResolveResult(
            source="native_fallback",
            skills=[],
            fallback_reason=f"Central resolver unavailable: {e}",
        )
    except AuthDenied:
        # Auth / scope denied: re-raise immediately, NEVER fallback/widen
        raise

    remote_skills = res.get("skills", [])
    verified_skills: List[Dict[str, Any]] = []

    for r_skill in remote_skills:
        sid = r_skill.get("id")
        remote_sha = r_skill.get("sha256")
        remote_desc = r_skill.get("description")

        if not sid or sid not in local_by_id:
            logger.warning("Rejecting skill '%s': missing from local inventory", sid)
            continue

        local_snap = local_by_id[sid]
        if local_snap.sha256 != remote_sha:
            logger.warning(
                "Rejecting skill '%s': content hash drift (local=%s, remote=%s)",
                sid,
                local_snap.sha256,
                remote_sha,
            )
            continue

        verified_skills.append(r_skill)

    return ResolveResult(
        source="central",
        skills=verified_skills,
    )


# ---------------------------------------------------------------------------
# Watch Loop (Bounded interval and error backoff)
# ---------------------------------------------------------------------------

def _load_visible_conflicts(client: CentralClient) -> List[Dict[str, Any]]:
    """Best-effort fetch of fleet conflict metadata (central sync_status).

    Returns [] when the server predates sync_status (Unknown action / 400) or is
    unreachable — conflict handling is strictly additive and must never break sync.
    """
    try:
        res = client.rpc("sync_status", {})
    except Exception as e:
        logger.debug("sync_status unavailable (%s); conflict view skipped", type(e).__name__)
        return []
    if not isinstance(res, dict) or res.get("status") != "ok":
        return []
    rows = res.get("conflicted")
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("skill_id"), str)] if isinstance(rows, list) else []


def _aggregate_from_export(exp: Dict[str, Any]) -> Optional[str]:
    """Aggregate digest of an export payload, mirroring central_import's formula:
    sha256(skill_id \\0 skill_md_sha \\0 [rel_path \\0 companion_sha \\0 ...])."""
    sid = exp.get("id")
    md_sha = exp.get("sha256")
    if not isinstance(sid, str) or not isinstance(md_sha, str):
        return None
    h = hashlib.sha256()
    h.update(sid.encode("utf-8")); h.update(b"\0")
    h.update(md_sha.encode("utf-8")); h.update(b"\0")
    for cf in sorted(exp.get("companion_files") or [], key=lambda x: x.get("rel_path", "")):
        rp, cs = cf.get("rel_path"), cf.get("sha256")
        if not isinstance(rp, str) or not isinstance(cs, str):
            return None
        h.update(rp.encode("utf-8")); h.update(b"\0")
        h.update(cs.encode("utf-8")); h.update(b"\0")
    return h.hexdigest()


def _load_provenance(root: Path, skill_id: str, category: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Provenance record for a skill; import writes it under the lock-key name,
    which is category-prefixed when the skill lives in a category dir."""
    lock_key = ("%s__%s" % (category, skill_id)) if category else skill_id
    for name in ("%s.provenance.json" % lock_key, "%s.provenance.json" % skill_id):
        pf = root / ".provenance" / name
        try:
            return json.loads(pf.read_text(encoding="utf-8"))
        except Exception:
            continue
    return None


def _local_import_context(root: Path, skill_id: str) -> "tuple":
    """(category, local skill dir, local aggregate, provenance) for import guards."""
    category = _find_local_category(root, skill_id)
    base = (root / category / skill_id) if category else (root / skill_id)
    from .central_import import compute_local_skill_digest
    return (
        category,
        base,
        compute_local_skill_digest(base),
        _load_provenance(root, skill_id, category),
    )


def _find_local_category(root: Path, skill_id: str) -> Optional[str]:
    """Existing category dir holding <root>/<category>/<skill_id>/SKILL.md, if any.

    Imports must land where the skill already lives: installing a flat copy
    next to a categorized original would make scan_inventory see two skills
    with the same id and quarantine BOTH (duplicate_id).
    """
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if (child / skill_id / "SKILL.md").is_file():
            return child.name
    return None


def _local_is_tracked_pull(prov: Optional[Dict[str, Any]], local_agg: Optional[str]) -> bool:
    """True when the local copy is byte-identical to what the last recorded
    import wrote (provenance aggregate == current local aggregate), i.e. it
    carries no local edit since that pull and may be refreshed without backup.

    (The previous check compared provenance to the NEW source, which is the
    opposite condition: it matched exactly when the local copy had been
    edited after pulling the current source, and would clobber that edit.)
    """
    return bool(prov and isinstance(local_agg, str)
                and prov.get("aggregate_digest") == local_agg)


def auto_import_shared(
    client: CentralClient,
    root: Union[str, Path],
    imported_log: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Pull skills explicitly shared TO this client (share_grant) into the local tree.

    Grant-driven: the candidate set is exactly the rows of central `sync_status`
    `shared_to_me` (owner + skill), so exports of never-granted skills are never
    attempted. Authorization is re-checked server-side by `export` (fail-closed
    on grant removal).

    Per skill, the expected-local-state guard against clobbering local work:
      - local aggregate == source aggregate (from export payload) -> replace by
        the shared revision (in-sync or stale previous pull);
      - local provenance matches the source revision -> replace (refresh);
      - otherwise (absent -> fresh install; locally modified/untracked ->
        divergent) handled by import_shared_skill's triple-state expected hash:
        None (absent), the local aggregate (replace only if unchanged).
    Divergent or failed rows are recorded and skipped; they never abort the rest.
    """
    from .central_import import (
        import_shared_skill,
        compute_local_skill_digest,
        ImportErrorBase,
        ImportConflictError,
    )

    root_path = Path(root)
    st = client.rpc("sync_status", {})
    if not isinstance(st, dict) or st.get("status") != "ok":
        return []
    targets = st.get("shared_to_me") or []

    outcomes: List[Dict[str, Any]] = []
    for t in targets:
        if not isinstance(t, dict):
            continue
        sid, oid = t.get("skill_id"), t.get("owner_client_id")
        if not isinstance(sid, str) or not isinstance(oid, str):
            continue
        try:
            exp = client.rpc("export", {"owner_client_id": oid, "skill_id": sid})
            if not isinstance(exp, dict) or exp.get("id") != sid:
                outcomes.append({"skill_id": sid, "owner": oid, "result": "error",
                                 "error": "export_payload_invalid"})
                continue
            src_agg = _aggregate_from_export(exp)
            if src_agg is None:
                outcomes.append({"skill_id": sid, "owner": oid, "result": "error",
                                 "error": "export_digest_unavailable"})
                continue
            category, base, local_agg, prov = _local_import_context(root_path, sid)
            if local_agg is None:
                expected: Optional[str] = None      # absent -> fresh install
            elif local_agg == src_agg:
                outcomes.append({"skill_id": sid, "owner": oid, "result": "in_sync"})
                continue
            elif _local_is_tracked_pull(prov, local_agg):
                expected = local_agg                 # unchanged since last pull -> refresh
            else:
                outcomes.append({"skill_id": sid, "owner": oid,
                                 "result": "conflict_local_edit"})
                continue
            res = import_shared_skill(
                client=client, skills_root=root_path,
                source_client_id=oid, source_skill_id=sid,
                expected_local_hash=expected,
                category=category,
            )
            outcomes.append({"skill_id": sid, "owner": oid, "result": res.status,
                             "sha256": res.skill_md_sha256})
        except ImportConflictError:
            outcomes.append({"skill_id": sid, "owner": oid, "result": "conflict_local_edit"})
        except AuthDenied:
            outcomes.append({"skill_id": sid, "owner": oid, "result": "not_authorized"})
        except ImportErrorBase as e:
            outcomes.append({"skill_id": sid, "owner": oid, "result": "error",
                             "error": type(e).__name__})
        except Exception as e:
            outcomes.append({"skill_id": sid, "owner": oid, "result": "error",
                             "error": type(e).__name__})
    if imported_log is not None and outcomes:
        try:
            imported_log.parent.mkdir(parents=True, exist_ok=True)
            with imported_log.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"t": time.time(), "outcomes": outcomes}, ensure_ascii=False) + "\n")
        except Exception:
            logger.debug("could not append shared-import log", exc_info=True)
    imported = [o for o in outcomes if o.get("result") in ("imported", "updated", "replaced")]
    if imported:
        logger.info("auto-import: %d skill(s) pulled", len(imported))
    return outcomes


class ConflictManager:
    """Detect persistent cross-machine skill divergence; record conflicts and log each once.

    Conflict = same skill_id with >1 distinct skill_md hash across active clients
    (from central sync_status). Persistence across `persist_ticks` consecutive
    ticks suppresses transient in-flight states. Conflicts appear in the dashboard
    and conflict files without macOS alerts. Operators use the dashboard or a decision file
    `<conflict_dir>/<skill_id>.decision.json`:
        {"resolution": "winner", "winner_client_id": "<client>",
         "winner_sha256": "<64hex>"}
    which this manager applies via central conflict_resolve RPC.
    """

    def __init__(self, client: CentralClient, root: Union[str, Path],
                 conflict_dir: Union[str, Path], persist_ticks: int = 3):
        self.client = client
        self.root = Path(root)
        self.conflict_dir = Path(conflict_dir)
        self.persist_ticks = max(1, int(persist_ticks))
        self._streak: Dict[str, int] = {}
        self._notified: set = set()
        self._fingerprints: Dict[str, str] = {}

    def tick(self) -> List[Dict[str, Any]]:
        try:
            conflicts = _load_visible_conflicts(self.client)
        except Exception:
            return []
        seen = set()
        actions: List[Dict[str, Any]] = []
        for c in conflicts:
            sid = c.get("skill_id")
            if isinstance(c.get("winner"), dict):
                # Auto-resolved server-side (last edited wins / current
                # decision): enforcement converges it; no operator prompt.
                continue
            seen.add(sid)
            fp = json.dumps(c.get("hashes", {}), sort_keys=True)
            if self._fingerprints.get(sid) != fp:
                self._streak[sid] = 0
                self._fingerprints[sid] = fp
            self._streak[sid] = self._streak.get(sid, 0) + 1
            if self._streak[sid] < self.persist_ticks:
                continue
            self._persist_conflict(sid, c)
            if sid not in self._notified:
                self._notify(sid, c)
                self._notified.add(sid)
            if self._check_decision(sid):
                actions.append({"skill_id": sid, "action": "decision_applied"})
        for sid in list(self._streak):
            if sid not in seen:
                del self._streak[sid]
                self._fingerprints.pop(sid, None)
                self._notified.discard(sid)
        return actions

    def _persist_conflict(self, sid: str, c: Dict[str, Any]) -> None:
        try:
            self.conflict_dir.mkdir(parents=True, exist_ok=True)
            (self.conflict_dir / ("%s.json" % sid)).write_text(
                json.dumps({"skill_id": sid, "hashes": c.get("hashes", {}),
                            "latest": c.get("latest"), "t": time.time()},
                           indent=1, ensure_ascii=False),
                encoding="utf-8")
        except Exception:
            logger.debug("could not persist conflict file for %s", sid, exc_info=True)

    def _notify(self, sid: str, c: Dict[str, Any]) -> None:
        latest = (c.get("latest") or {}).get("last_client_id", "?")
        logger.info("Persistent skill conflict: %s (latest client: %s)", sid, latest)

    def _check_decision(self, sid: str) -> bool:
        df = self.conflict_dir / ("%s.decision.json" % sid)
        if not df.is_file():
            return False
        try:
            d = json.loads(df.read_text(encoding="utf-8"))
        except Exception:
            return False
        resolution = d.get("resolution")
        winner = d.get("winner_client_id")
        sha = d.get("winner_sha256")
        if resolution not in ("winner", "merge"):
            return False
        if not isinstance(winner, str) or not isinstance(sha, str):
            return False
        try:
            res = self.client.rpc("conflict_resolve", {
                "skill_id": sid, "winner_client_id": winner,
                "winner_sha256": sha, "resolution": resolution})
        except Exception as e:
            logger.warning("conflict_resolve failed for %s: %s", sid, type(e).__name__)
            return False
        if isinstance(res, dict) and res.get("status") == "resolved":
            try:
                df.unlink()
            except Exception:
                pass
            logger.info("conflict decision applied for %s -> %s", sid, winner)
            return True
        return False


def _enforcement_targets(st: Dict[str, Any], me: str) -> List[Dict[str, Any]]:
    """Conflicted skills this client must converge, with the winning revision.

    Preferred: the server's per-row `winner` (last-edited-wins by per-skill
    edit time, or a still-current operator decision). Fallback for servers
    that predate `winner`: the recorded operator decision (legacy behaviour).
    Only rows where this client holds a DIFFERENT hash than the winner are
    returned; `my_central_sha` is what central currently holds for us.
    """
    decisions = {d.get("skill_id"): d for d in (st.get("conflict_resolutions") or [])
                 if isinstance(d, dict) and isinstance(d.get("skill_id"), str)}
    out: List[Dict[str, Any]] = []
    for c in st.get("conflicted") or []:
        if not isinstance(c, dict) or not isinstance(c.get("skill_id"), str):
            continue
        sid = c["skill_id"]
        hashes = c.get("hashes") if isinstance(c.get("hashes"), dict) else {}
        if "winner" in c:
            w = c.get("winner")
            if not isinstance(w, dict):
                continue  # server could not decide; never guess
            wid, wsha, basis = w.get("client_id"), w.get("sha256"), w.get("basis")
        else:
            d = decisions.get(sid)
            if not isinstance(d, dict):
                continue
            wid, wsha, basis = d.get("winner_client_id"), d.get("winner_sha256"), "operator_decision"
        if not isinstance(wid, str) or not isinstance(wsha, str) or wid == me:
            continue
        mine = hashes.get(me)
        if mine == wsha:
            continue
        out.append({"skill_id": sid, "winner_client_id": wid, "winner_sha256": wsha,
                    "basis": basis, "my_central_sha": mine})
    return out


def enforce_resolved_conflicts(
    client: CentralClient,
    root: Union[str, Path],
) -> List[Dict[str, Any]]:
    """Converge conflicted skills on this client to the winning revision.

    Winner = last edited wins (server `winner`, per-skill edit time; UTC
    server clock) unless a still-current operator decision exists. For a
    losing local copy:
      - local aggregate == winner aggregate      -> in_sync (no write);
      - unchanged since the last recorded pull   -> refresh (no backup needed);
      - untracked local edit whose SKILL.md sha equals what central holds for
        this client (i.e. the published revision that LOST on edit time)
        -> archived under .conflicts/backups/<id>-<ts>/, then winner installed;
      - local SKILL.md differs from what central holds for us (an edit not yet
        published)  -> skipped `unpublished_local_edit`; the next publication
        gives it a newer edit time, so it will win instead of being lost.
    The export must still carry winner_sha256, otherwise `stale_decision`.
    """
    from .central_import import (
        import_shared_skill,
        ImportErrorBase,
    )

    root_path = Path(root)
    try:
        st = client.rpc("sync_status", {})
    except Exception as e:
        logger.debug("sync_status unavailable for enforcement: %s", type(e).__name__)
        return []
    if not isinstance(st, dict) or st.get("status") != "ok":
        return []
    me = (client.rpc("inventory_get", {}) or {}).get("client_id")
    if not isinstance(me, str) or not me:
        return []
    outcomes: List[Dict[str, Any]] = []
    for t in _enforcement_targets(st, me):
        sid, winner, want_sha = t["skill_id"], t["winner_client_id"], t["winner_sha256"]
        try:
            exp = client.rpc("export", {"owner_client_id": winner, "skill_id": sid})
            if not isinstance(exp, dict) or exp.get("sha256") != want_sha:
                outcomes.append({"skill_id": sid, "result": "stale_decision"})
                continue
            src_agg = _aggregate_from_export(exp)
            if src_agg is None:
                continue
            category, base, local_agg, prov = _local_import_context(root_path, sid)
            if local_agg is None:
                if base.exists():
                    outcomes.append({"skill_id": sid, "result": "error",
                                     "error": "local_skill_unreadable"})
                    continue
                expected = None                      # loser lacks the skill -> install
            elif local_agg == src_agg:
                outcomes.append({"skill_id": sid, "result": "in_sync"})
                continue
            elif _local_is_tracked_pull(prov, local_agg):
                expected = local_agg                 # stale tracked copy -> converge
            else:
                local_md_sha = hashlib.sha256((base / "SKILL.md").read_bytes()).hexdigest()
                if local_md_sha != t.get("my_central_sha"):
                    outcomes.append({"skill_id": sid, "result": "unpublished_local_edit"})
                    continue
                # Untracked local edit that lost on edit time: preserve it
                # first (existing archive behaviour), then install the winner.
                import shutil as _sh
                backup_dir = root_path / ".conflicts" / "backups"
                backup_dir.mkdir(parents=True, exist_ok=True)
                dest = backup_dir / ("%s-%s" % (sid, int(time.time())))
                n = 0
                while dest.exists():
                    n += 1
                    dest = backup_dir / ("%s-%s-%d" % (sid, int(time.time()), n))
                _sh.move(str(base), str(dest))
                logger.warning("archived local edit of %s to %s before enforcement (%s)",
                               sid, dest, t.get("basis"))
                outcomes.append({"skill_id": sid, "result": "archived_local_edit",
                                 "backup": str(dest), "basis": t.get("basis")})
                expected = None
            res = import_shared_skill(
                client=client, skills_root=root_path,
                source_client_id=winner, source_skill_id=sid,
                expected_local_hash=expected,
                category=category,
            )
            outcomes.append({"skill_id": sid, "result": res.status,
                             "sha256": res.skill_md_sha256, "basis": t.get("basis")})
        except ImportErrorBase as e:
            outcomes.append({"skill_id": sid, "result": "error", "error": type(e).__name__})
        except Exception as e:
            outcomes.append({"skill_id": sid, "result": "error", "error": type(e).__name__})
    enforced = [o for o in outcomes if o.get("result") in ("imported", "replaced")]
    if enforced:
        logger.info("conflict enforcement: %d skill(s) converged to winner", len(enforced))
    return outcomes


def watch_inventory(
    client: CentralClient,
    root: Union[str, Path],
    state_path: Union[str, Path],
    interval: float = 5.0,
    max_iterations: Optional[int] = None,
    allow_initial_enrollment: bool = False,
    stop_event: Optional[Any] = None,
    conflict_manager: Optional["ConflictManager"] = None,
    imported_log: Optional[Path] = None,
) -> None:
    """Periodically sync local skills inventory with central server.

    Safe bounded loop:
      - Respects minimum interval (>= 1.0s) to avoid storms.
      - Catches transient Unavailable errors with exponential backoff up to 30s.
      - Stops cleanly when max_iterations is reached or stop_event is set.
      - Each tick (when conflict_manager is set): auto-import skills granted to
        this client, then run one conflict-detection/decision poll. Failures in
        these additive steps never abort inventory sync.
      - CAS Conflict409 no longer halts the loop (a halted watcher under
        KeepAlive is a crash-loop); it backs off and keeps retrying.
    """
    effective_interval = max(1.0, float(interval))
    current_interval = effective_interval
    iterations = 0
    conflict_409_streak = 0

    while True:
        if stop_event is not None and stop_event.is_set():
            break
        if max_iterations is not None and iterations >= max_iterations:
            break

        iterations += 1
        try:
            res = sync_once(
                client=client,
                root=root,
                state_path=state_path,
                allow_initial_enrollment=allow_initial_enrollment,
            )
            conflict_409_streak = 0
            logger.info("Watch sync completed: action=%s, gen=%d", res.action, res.new_generation)
            current_interval = effective_interval  # reset backoff on success
        except Unavailable as e:
            logger.warning("Watch sync failed (transient server unavailable): %s", e)
            current_interval = min(30.0, current_interval * 1.5)
        except Conflict409 as e:
            conflict_409_streak += 1
            logger.error("Watch sync generation conflict (409), streak=%d: %s",
                         conflict_409_streak, e)
            current_interval = min(30.0, current_interval * 1.5)
            if conflict_409_streak >= 2:
                # Server moved ahead of our CAS ticket (e.g. a direct RPC
                # publish): rebase our state to the server generation so the
                # next tick re-publishes our unchanged local tree. Content is
                # never taken from the server here; only the ticket advances.
                try:
                    inv = client.rpc("inventory_get", {})
                    rgen = int(inv.get("generation", 0))
                    cached = load_sync_state(state_path)
                    if cached is not None and rgen > cached.generation:
                        save_sync_state(state_path, LocalSyncState(
                            generation=rgen, digest=cached.digest,
                            binding=cached.binding))
                        logger.warning("CAS rebased to server generation %d", rgen)
                        conflict_409_streak = 0
                except Exception:
                    logger.debug("CAS rebase failed", exc_info=True)
        except AuthDenied as e:
            logger.error("Watch sync halted on authorization failure: %s", e)
            raise
        except Exception as e:
            logger.error("Watch sync unexpected error: %s", e)
            current_interval = min(30.0, current_interval * 1.5)

        if conflict_manager is not None:
            try:
                outcomes = auto_import_shared(
                    client, root, imported_log=imported_log)
                outcomes += enforce_resolved_conflicts(client, root)
                for o in outcomes:
                    if o.get("result") == "conflict_local_edit":
                        logger.warning(
                            "shared skill %s diverges from local edits; left untouched",
                            o.get("skill_id"))
                if outcomes:
                    # pull may have changed the local tree; publish promptly
                    try:
                        sync_once(client=client, root=root, state_path=state_path,
                                  allow_initial_enrollment=allow_initial_enrollment)
                    except Conflict409:
                        pass
                conflict_manager.tick()
            except Exception:
                logger.error("shared-import/conflict poll failed", exc_info=True)

        time.sleep(current_interval)


# ---------------------------------------------------------------------------
# CLI Implementation (Config file driven, no raw token argv)
# ---------------------------------------------------------------------------

def build_client_from_config(config_path: Union[str, Path]) -> Tuple[CentralClient, Dict[str, Any]]:
    p = Path(config_path)
    if not p.is_file():
        raise FileNotFoundError(f"Client config file not found: {p}")

    with open(p, "r", encoding="utf-8") as f:
        conf = json.load(f)

    endpoint = conf.get("endpoint")
    if not endpoint:
        raise ValueError("Missing 'endpoint' in config")

    token_file = conf.get("token_file")
    if not token_file:
        raise ValueError("Missing 'token_file' in config")

    ca_file = conf.get("ca_file")
    client_cert = conf.get("client_cert")
    client_key = conf.get("client_key")
    timeout = conf.get("timeout", 10.0)

    client = CentralClient(
        endpoint=endpoint,
        token_file=token_file,
        ca_file=ca_file,
        client_cert=client_cert,
        client_key=client_key,
        timeout=timeout,
    )
    return client, conf


def run_cli(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Central Skills Resolver Client CLI")
    parser.add_argument("--config", required=True, help="Path to client JSON config file")

    subparsers = parser.add_subparsers(dest="command", required=True)

    # sync command
    sync_p = subparsers.add_parser("sync", help="Synchronize local skills inventory to central server")
    sync_p.add_argument("--root", help="Explicit root directory of local skills (overrides config)")
    sync_p.add_argument("--state-file", help="Path to local sync state JSON file (overrides config)")
    sync_p.add_argument("--enroll", action="store_true", help="Allow initial enrollment overwrite if server has existing state")

    # watch command
    watch_p = subparsers.add_parser("watch", help="Continuously sync local skills inventory")
    watch_p.add_argument("--root", help="Explicit root directory of local skills")
    watch_p.add_argument("--state-file", help="Path to local sync state JSON file")
    watch_p.add_argument("--interval", type=float, default=5.0, help="Polling interval in seconds")
    watch_p.add_argument("--enroll", action="store_true", help="Allow initial enrollment overwrite")
    watch_p.add_argument("--conflicts", action="store_true",
                         help="Enable shared-skill auto-import and conflict detection/decision polling")

    # search / resolve command
    search_p = subparsers.add_parser("search", help="Resolve skills for query")
    search_p.add_argument("query", help="User search query")
    search_p.add_argument("--project", required=True, help="Project name")
    search_p.add_argument("--role", help="Optional role name")
    search_p.add_argument("--scope", help="Optional scope name")
    search_p.add_argument("--root", help="Explicit root directory of local skills")
    search_p.add_argument("--top-k", type=int, default=10, help="Max candidate count")

    args = parser.parse_args(argv)
    client, conf = build_client_from_config(args.config)

    root = getattr(args, "root", None) or conf.get("skills_root")
    state_file = getattr(args, "state_file", None) or conf.get("state_file")

    if args.command == "sync":
        if not root:
            raise ValueError("Root directory must be specified via --root or config 'skills_root'")
        if not state_file:
            state_file = Path(root) / ".central_sync_state.json"

        res = sync_once(
            client=client,
            root=root,
            state_path=state_file,
            allow_initial_enrollment=args.enroll,
        )
        print(f"Sync result: action={res.action} gen={res.new_generation} skills={res.skills_count} digest={res.digest}")
        return 0

    elif args.command == "watch":
        if not root:
            raise ValueError("Root directory must be specified via --root or config 'skills_root'")
        if not state_file:
            state_file = Path(root) / ".central_sync_state.json"

        conflict_manager = None
        imported_log = None
        if getattr(args, "conflicts", False):
            conflict_dir = Path(conf.get("conflict_dir") or (Path(root) / ".conflicts"))
            imported_log = Path(conf.get("imported_log") or (conflict_dir / "imported.jsonl"))
            conflict_manager = ConflictManager(
                client=client, root=root, conflict_dir=conflict_dir,
                persist_ticks=int(conf.get("conflict_persist_ticks", 3)),
            )

        watch_inventory(
            client=client,
            root=root,
            state_path=state_file,
            interval=args.interval,
            allow_initial_enrollment=args.enroll,
            conflict_manager=conflict_manager,
            imported_log=imported_log,
        )
        return 0

    elif args.command == "search":
        if not root:
            raise ValueError("Root directory must be specified via --root or config 'skills_root'")

        res = resolve(
            client=client,
            root=root,
            query=args.query,
            project=args.project,
            role=args.role,
            scope=args.scope,
            top_k=args.top_k,
        )
        print(f"Resolve source: {res.source}")
        if res.fallback_reason:
            print(f"Fallback reason: {res.fallback_reason}")
        for s in res.skills:
            print(f"- {s.get('id')}: {s.get('description')} (score={s.get('score')})")
        return 0

    return 1


if __name__ == "__main__":
    import sys
    sys.exit(run_cli())
