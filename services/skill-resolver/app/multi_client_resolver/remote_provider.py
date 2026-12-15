"""Stage D: client-side remote provider.

Mirrors the stdout-JSON contract of deploy/shortlist_provider.py (version /
profile_root / generation / query_id / status / rows), but rows come from the
authenticated central resolver: logical ids + hashes only (no server absolute
paths). The client re-verifies local hashes for builtin/hub/local entries and
loads full originals locally; shared entries are fetched via the verified
client cache. On network failure: deterministic LOCAL inventory fallback with
the same grant/OS filters — auth errors NEVER fall back.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import List, Optional, Dict, Any

from .client_cache import CacheError, ClientCache
from .compatibility import ClientRegistration, check_compatibility, SkillManifest
from .source_inventory import SourceInventory, logical_id

LOG = logging.getLogger("multi_client_resolver.remote_provider")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


BLOCKING_REASONS = frozenset({"mandatory_missing", "mandatory_incompatible",
                              "scope_denied", "auth_failed"})
GRANTS_FILE = "multi-client-last-grants.json"


def _local_fallback_rows_with_meta(profile_root: Path, inv: dict, reg_payload: dict,
                                   cache: Optional["ClientCache"]) -> tuple[List[dict], Dict[str, dict], Optional[float]]:
    """Deterministic LOCAL eligible inventory used during an outage.

    Returns (rows, provenance, validated_pin_expiry). If validated cached pin was accepted,
    validated_pin_expiry is the pin's finite future expires_at. Otherwise None.
    """
    try:
        reg = ClientRegistration.validate({"schema_version": 1, **reg_payload,
                                           "catalog_generation": inv["catalog_generation"]})
    except Exception:
        return [], {}, None
    allowed: Optional[set] = None
    validated_pin_expiry: Optional[float] = None
    if cache is not None:
        try:
            pinned = json.loads((cache.root / GRANTS_FILE).read_text(encoding="utf-8"))
            if isinstance(pinned, dict):
                # Strict required binding keys
                # client_id / profile_id / project / role / catalog_generation
                # plus group / scope / remote_target matching current context
                client_id = reg.client_id
                profile_id = reg.profile_id
                project = reg_payload.get("project")
                role = reg_payload.get("role")
                cat_gen = inv.get("catalog_generation")
                group = reg_payload.get("group")
                scope = reg_payload.get("scope")
                remote_target = reg_payload.get("remote_target")

                # Validate strict presence of required keys
                runtime_fields = ('client_os', 'runtime_os', 'runtime_kind', 'arch')
                runtime_matches = all(pinned.get(k) == getattr(reg, k) for k in runtime_fields)
                caps = pinned.get('capabilities')
                runtime_matches = runtime_matches and isinstance(caps, list) and all(isinstance(c, str) for c in caps) and sorted(caps) == sorted(reg.capabilities)
                required_keys = ("client_id", "profile_id", "project", "role", "catalog_generation", "remote_target", "capabilities") + runtime_fields
                if runtime_matches and all(k in pinned for k in required_keys):
                    # Check matching of required keys
                    matches = (
                        pinned.get("client_id") == client_id and
                        pinned.get("profile_id") == profile_id and
                        pinned.get("project") == project and
                        pinned.get("role") == role and
                        pinned.get("catalog_generation") == cat_gen
                    )
                    # Check matching of group / scope / remote_target if present in pinned or registration
                    if "group" in pinned or group is not None:
                        matches = matches and (pinned.get("group") == group)
                    if "scope" in pinned or scope is not None:
                        matches = matches and (pinned.get("scope") == scope)
                    if "remote_target" in pinned or remote_target is not None:
                        matches = matches and (pinned.get("remote_target") == remote_target)

                    # Validate expires_at: numeric non-bool finite future
                    expiry = pinned.get("expires_at")
                    valid_expiry = False
                    if expiry is not None and not isinstance(expiry, bool) and isinstance(expiry, (int, float)):
                        if math.isfinite(expiry) and expiry > time.time():
                            valid_expiry = True

                    # Allowed list must be valid string list
                    raw_allowed = pinned.get("allowed")
                    valid_allowed = (isinstance(raw_allowed, list) and
                                     all(isinstance(x, str) for x in raw_allowed))

                    if matches and valid_expiry and valid_allowed:
                        allowed = set(raw_allowed)
                        validated_pin_expiry = float(expiry)
                    else:
                        allowed = None
                else:
                    allowed = None
        except (OSError, ValueError):
            allowed = None
    rows = []
    provenance = {}
    for e in inv["entries"]:
        lid = logical_id(e["source"], e["id"])
        if allowed is None:
            if e["source"] != "builtin":
                continue
        elif lid not in allowed and e["id"] not in allowed:
            continue
        m = SkillManifest.from_mapping({"id": lid, "source": e["source"],
                                        "platforms": e.get("platforms", [])})
        ok, _ = check_compatibility(m, reg)
        if not ok:
            continue
        body = _local_body(profile_root, e["id"])
        if hashlib.sha256(body).hexdigest() != e["sha256"]:
            continue
        row_id = e["id"]
        rows.append({"id": row_id, "name": e.get("name", e["id"]),
                     "description": e.get("description", ""),
                     "source_sha256": e["sha256"]})
        provenance[row_id] = {"source": e["source"]}
    return rows, provenance, validated_pin_expiry


def _local_fallback_rows(profile_root: Path, inv: dict, reg_payload: dict,
                         cache: Optional["ClientCache"]) -> List[dict]:
    """Deterministic LOCAL eligible inventory used during an outage.

    Same OS/runtime filter as online (client registration vs SKILL.md
    platforms) and the same grant filter: the last server-issued allowed set
    pinned in the cache root (never widened locally). With no pinned grants
    or an invalid/expired/mismatched pin, only builtin entries remain (builtin-only
    operation under local policy). Shared packages are NOT offered here: their
    grants/leases are server-side.
    """
    rows, _, _ = _local_fallback_rows_with_meta(profile_root, inv, reg_payload, cache)
    return rows


def _fallback(profile_root: Path, generation: str, query_id: str, reason: str,
              rows: Optional[List[dict]] = None,
              provenance: Optional[Dict[str, dict]] = None,
              expires_at: Optional[float] = None) -> dict:
    LOG.warning("remote provider fallback: %s", reason)
    res = {"version": 1, "profile_root": str(profile_root), "generation": generation,
           "query_id": query_id, "status": "fallback", "rows": rows or [],
           "fallback_reason": reason}
    if provenance is not None:
        res["provenance"] = provenance
    if expires_at is not None:
        if not isinstance(expires_at, bool) and isinstance(expires_at, (int, float)):
            if math.isfinite(expires_at):
                res["expires_at"] = math.floor(expires_at)
    return res


def _blocked(profile_root: Path, generation: str, query_id: str, reason: str,
             detail: str = "") -> dict:
    return {"version": 1, "profile_root": str(profile_root), "generation": generation,
            "query_id": query_id, "status": "error", "reason": reason,
            "detail": detail[:200], "rows": []}


class RemoteClient:
    def __init__(self, *, base_url: str, token: str, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: Optional[dict] = None,
                  *, raw: bool = False):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method,
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            body = r.read()
            return body if raw else json.loads(body)

    def status(self): return self._request("GET", "/v1/status")
    def put_inventory(self, payload): return self._request("PUT", "/v1/clients/me/inventory", payload)
    def resolve(self, payload): return self._request("POST", "/v1/resolve", payload)
    def shared_manifest(self, after: int = 0, *, context: Optional[dict] = None):
        params: Dict[str, Any] = {"after": after}
        if context:
            for k, v in context.items():
                if v is not None:
                    params[k] = v
        qs = urllib.parse.urlencode(params)
        return self._request("GET", f"/v1/shared/manifest?{qs}")

    def fetch_file(self, sha: str, *, context: Optional[dict] = None) -> bytes:
        qs = ""
        if context:
            params = {k: v for k, v in context.items() if v is not None}
            if params:
                qs = "?" + urllib.parse.urlencode(params)
        return self._request("GET", f"/v1/shared/packages/{sha}{qs}", raw=True)


class _AuthFailure(Exception):
    pass


def _is_auth_error(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403):
        return True
    return False


def build_local_inventory(profile_root: Path) -> dict:
    return SourceInventory(profile_root).scan()


def provider_main(argv=None, *, stdout=None) -> int:
    stdout = stdout or sys.stdout
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True)
    ap.add_argument("--token", required=True, help="path to a token FILE (never inline)")
    ap.add_argument("--profile-root", required=True)
    ap.add_argument("--generation", required=True)
    ap.add_argument("--query-id", required=True)
    ap.add_argument("--prompt-file", required=True)
    ap.add_argument("--mandatory", action="append", default=[])
    ap.add_argument("--cache-root", default=None)
    ap.add_argument("--install-root", default=None)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr,
                        format="%(name)s: %(levelname)s: %(message)s")
    profile_root = Path(args.profile_root).resolve()
    token = Path(args.token).read_text(encoding="utf-8").strip()
    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    cache = ClientCache(Path(args.cache_root)) if args.cache_root else None
    client = RemoteClient(base_url=args.server, token=token)
    inv: dict = {"entries": [], "catalog_generation": ""}
    reg_payload: dict = {}

    def fallback(reason: str) -> int:
        rows, prov, validated_pin_expiry = _local_fallback_rows_with_meta(profile_root, inv, reg_payload, cache)
        has_custom = any(prov.get(r["id"], {}).get("source") != "builtin" for r in rows)
        if has_custom:
            if validated_pin_expiry is not None:
                expires_at = validated_pin_expiry
            else:
                # Should not happen since custom rows only emitted when pin is validated,
                # but defensively cap at now if no validated pin
                expires_at = time.time()
        else:
            expires_at = time.time() + 60.0
        stdout.write(json.dumps(_fallback(profile_root, args.generation, args.query_id,
                                          reason, rows, provenance=prov, expires_at=expires_at)) + "\n")
        return 0
    try:
        inv = build_local_inventory(profile_root)
        reg_payload = json.loads(
            (profile_root / "multi-client-registration.json").read_text(encoding="utf-8"))
        client.put_inventory({
            "registration": {"schema_version": 1, **reg_payload,
                             "catalog_generation": inv["catalog_generation"]},
            "entries": inv["entries"],
            "catalog_generation": inv["catalog_generation"],
        })
        client_context = {
            "group": reg_payload.get("group"),
            "profile": reg_payload.get("profile_id", "default"),
            "project": reg_payload.get("project"),
            "role": reg_payload.get("role"),
            "scope": reg_payload.get("scope"),
            "remote_target": reg_payload.get("remote_target"),
        }
        resolve_payload = {
            "query": prompt,
            "catalog_generation": inv["catalog_generation"],
            "mandatory_hint": args.mandatory,
            **{k: v for k, v in client_context.items() if v is not None},
        }
        result = client.resolve(resolve_payload)
        if result.get("status") != "ok":
            reason = str(result.get("reason", "resolve-error"))
            if reason in BLOCKING_REASONS:
                # missing/incompatible mandatory or denied scope BLOCKS dispatch
                stdout.write(json.dumps(_blocked(profile_root, args.generation, args.query_id,
                                                 reason, str(result.get("detail", "")))) + "\n")
                return 1
            return fallback(reason)
        # pin the server-issued grant set for outage fallback (never widened)
        lease = result.get("lease") if isinstance(result.get("lease"), dict) else {}
        lease_expiry = lease.get("expires_at")
        valid_lease_expiry = (
            lease_expiry is not None
            and not isinstance(lease_expiry, bool)
            and isinstance(lease_expiry, (int, float))
            and math.isfinite(lease_expiry)
            and lease_expiry > time.time()
        )

        # Check if any resolved skill is shared or non-builtin (custom/shared)
        resolved_skills = result.get("skills", [])
        has_custom_or_shared = False
        for s in resolved_skills:
            lid = s.get("id", "")
            src = lid.split(":", 1)[0] if ":" in lid else "local"
            if src != "builtin":
                has_custom_or_shared = True
                break

        if has_custom_or_shared and not valid_lease_expiry:
            stdout.write(json.dumps(_blocked(profile_root, args.generation, args.query_id,
                                             "invalid_lease_expiry",
                                             "Missing, non-future, or invalid numeric lease expires_at for custom/shared skills")) + "\n")
            return 1

        if valid_lease_expiry:
            descriptor_expires_at = lease_expiry
        else:
            # Builtin-only may use short documented local TTL (e.g. 60s), never assign that TTL to custom grants.
            descriptor_expires_at = time.time() + 60.0

        if cache is not None:
            allowed_now = [s["id"] for s in result.get("skills", [])]
            if lease.get("allowed"):
                # Use server-authorized allowed set from lease if available
                allowed_now = sorted(set(lease["allowed"]))
            else:
                allowed_now = sorted(set(allowed_now))

            pin_data = {
                "client_id": lease.get("client_id", reg_payload.get("client_id")),
                "profile_id": lease.get("profile", reg_payload.get("profile_id", "default")),
                "project": lease.get("project", reg_payload.get("project")),
                "role": lease.get("role", reg_payload.get("role")),
                "scope": lease.get("scope", reg_payload.get("scope")),
                "group": lease.get("group", reg_payload.get("group")),
                "remote_target": lease.get("remote_target"),
                **{k: lease[k] for k in ('client_os', 'runtime_os', 'runtime_kind', 'arch', 'capabilities') if k in lease},
                "catalog_generation": lease.get("catalog_generation", inv.get("catalog_generation")),
                "shared_generation": lease.get("shared_generation", result.get("shared_generation")),
                "environment_key": lease.get("environment_key", result.get("environment_key")),
                "policy_revision": lease.get("policy_revision", result.get("policy_revision")),
                "expires_at": lease.get("expires_at"),
                "allowed": allowed_now,
            }
            tmp = cache.root / (GRANTS_FILE + ".tmp")
            tmp.write_text(json.dumps(pin_data), encoding="utf-8")
            import os
            os.replace(tmp, cache.root / GRANTS_FILE)
        # local hash recheck for local-origin rows
        by_local_id = {e["id"]: e for e in inv["entries"]}
        rows = []
        provenance = {}
        man = None
        for s in result.get("skills", []):
            lid = s["id"]
            src, name = (lid.split(":", 1) + [""])[:2] if ":" in lid else ("local", lid)
            if src in ("builtin", "hub", "local"):
                e = by_local_id.get(name) or by_local_id.get(lid)
                if not e:
                    raise ValueError(f"resolved local skill {lid} absent from local inventory")
                if e["source"] != src:
                    raise ValueError(f"provenance drift for {lid}: local says {e['source']}")
                body = _local_body(profile_root, name)
                if hashlib.sha256(body).hexdigest() != e["sha256"]:
                    raise ValueError(f"local hash drift for {lid}")
                row_id = name
                rows.append({"id": row_id, "name": name, "description": e.get("description", ""),
                             "source_sha256": e["sha256"]})
                provenance[row_id] = {"source": e["source"]}
            else:  # shared
                if cache is None:
                    raise ValueError("shared skill selected but no --cache-root given")
                man = man or client.shared_manifest(context=client_context)
                pkg = next((p for p in man["packages"] if p["id"] == lid), None)
                if not pkg:
                    raise ValueError(f"shared skill {lid} not in manifest")
                if pkg["digest"] != s.get("sha256"):
                    raise ValueError(f"shared digest drift for {lid}")
                install_dir = cache.fetch_and_promote(
                    pkg["digest"], pkg["files"],
                    lambda sha: client.fetch_file(sha, context=client_context))
                if args.install_root:
                    cache.promote_into_profile(pkg["digest"], Path(args.install_root))
                body = (install_dir / "SKILL.md").read_bytes()
                row_id = pkg["manifest"].get("id", lid)
                rows.append({"id": row_id,
                             "name": pkg["manifest"].get("name", name.rsplit("/", 1)[-1]),
                             "description": pkg["manifest"].get("description", ""),
                             "source_sha256": hashlib.sha256(body).hexdigest()})
                provenance[row_id] = {"source": "shared", "install_dir": str(install_dir)}
        withdrawn: List[dict] = []
        if cache is not None and args.install_root:
            # apply owner tombstones to OUR managed ledger only (local edits
            # are preserved as conflicts; unrelated files never touched)
            man = man or client.shared_manifest(context=client_context)
            ledger_digests = {e.get("digest") for e in cache._load_ledger()["entries"]}
            for t in man.get("withdrawn", []):
                if t.get("digest") in ledger_digests:
                    res = cache.apply_tombstone(
                        t["id"], t["digest"], Path(args.install_root),
                        local_hash_check=lambda p: hashlib.sha256(p.read_bytes()).hexdigest())
                    withdrawn.append({"id": t["id"], **res})
        payload = {"version": 1, "profile_root": str(profile_root),
                   "generation": args.generation, "query_id": args.query_id,
                   "status": "ok", "rows": rows,
                   "provenance": provenance,
                   "expires_at": math.floor(descriptor_expires_at),
                   "catalog_generation": result.get("catalog_generation"),
                   "shared_generation": result.get("shared_generation"),
                   "policy_revision": result.get("policy_revision"),
                   "ranker": result.get("ranker"),
                   "withdrawn": withdrawn}
        stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return 0
    except urllib.error.HTTPError as exc:
        if _is_auth_error(exc):
            # NEVER fall back past an auth failure
            stdout.write(json.dumps({
                "version": 1, "profile_root": str(profile_root),
                "generation": args.generation, "query_id": args.query_id,
                "status": "error", "reason": "auth_failed",
                "detail": f"http_{exc.code}", "rows": []}) + "\n")
            return 1
        if exc.code == 422:
            # server refused the resolve for a policy reason: honour blocks
            try:
                body = json.loads(exc.read() or b"{}")
            except ValueError:
                body = {}
            reason = str(body.get("reason", "http_422"))
            if reason in BLOCKING_REASONS:
                stdout.write(json.dumps(_blocked(profile_root, args.generation, args.query_id,
                                                 reason, str(body.get("detail", "")))) + "\n")
                return 1
            return fallback(reason)
        return fallback(f"http_{exc.code}")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        return fallback(type(exc).__name__)
    except (ValueError, CacheError) as exc:
        return fallback(type(exc).__name__)


def _local_body(profile_root: Path, name: str) -> bytes:
    p = profile_root / "skills" / name / "SKILL.md"
    return p.read_bytes()


if __name__ == "__main__":
    raise SystemExit(provider_main())
