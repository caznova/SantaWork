"""Stage C: authenticated HTTP API + exact eligible candidate ranking.

stdlib-only ThreadingHTTPServer; per-device bearer tokens (operator-issued via
config; never generated to chat); auth failures never downgrade to fallback.
Ranking uses the real existing metadata-embedding integration
(MetadataShortlistService-compatible embedder) when reachable, else an
explicitly-marked deterministic test fallback (lexical score) — never fake
semantic output presented as embeddings.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .compatibility import (
    ClientRegistration, SkillManifest, check_compatibility,
)
from .shared_ingest import SharedIngestService


class AuthError(Exception):
    """Authentication/authorization failure — ALWAYS fail closed."""


class ClientRegistry:
    """client_id -> registry record. Identity = per-device token, never IP/UA."""

    def __init__(self, records: Mapping[str, dict]):
        # records: {client_id: {token, groups:[...], profiles:[...], projects:{...}, revoked:bool}}
        # deep copy: the registry owns its state; callers' dicts (config,
        # test fixtures) must not be able to mutate policy after construction
        self._records = {k: copy.deepcopy(dict(v)) for k, v in records.items()}

    def authenticate(self, token: str) -> dict:
        for cid, rec in self._records.items():
            if hmac.compare_digest(str(rec.get("token", "")), token or ""):
                if rec.get("revoked"):
                    raise AuthError("credential_revoked")
                return {"client_id": cid, **{k: v for k, v in rec.items() if k != "token"}}
        raise AuthError("unknown_credential")

    def authorize(self, rec: dict, *, group: str, profile: str, project: Optional[str] = None) -> None:
        if group not in rec.get("groups", []):
            raise AuthError("group_not_authorized")
        if profile not in rec.get("profiles", []):
            raise AuthError("profile_not_authorized")
        if project is not None:
            projects = rec.get("projects", {})
            if project not in projects:
                raise AuthError("project_not_authorized")


REASON_CODES = frozenset({
    "resolve_ok", "auth_failed", "scope_denied", "mandatory_missing",
    "mandatory_incompatible", "no_candidates", "embeddings_unavailable",
    "query_malformed", "inventory_stale", "internal_error",
})


class ExactCandidateRanker:
    """Ranks ONLY the exact eligible candidate set handed to it.

    Unauthorized IDs never enter the scoring universe: eligibility is computed
    from (authorization ∩ inventory ∩ compatibility ∪ mandatory) BEFORE this
    class sees anything.
    """

    def __init__(self, embedder: Optional[Callable[[str], Dict[str, float]]] = None):
        self.embedder = embedder

    def rank(self, query: str, candidates: Sequence[dict], top_k: int = 10) -> List[dict]:
        if not candidates:
            return []
        if self.embedder is None:
            # deterministic test fallback: lexical overlap, explicitly not semantic
            q = set(re.findall(r"[a-z0-9]+", query.lower()))
            scored = []
            for c in candidates:
                text = f"{c['id']}\n{c.get('description','')}".lower()
                words = set(re.findall(r"[a-z0-9]+", text))
                scored.append((len(q & words) / (len(q) or 1), c))
            scored.sort(key=lambda t: (-t[0], t[1]["id"]))
            out = [dict(c, _score=round(s, 4)) for s, c in scored[:top_k]]
            for c in out:
                c["ranker"] = "deterministic_lexical_fallback"
            return out
        # real embedding path: embedder(list[str]) -> list of float vectors
        # (same doc law as skill_resolver.shortlist_service.metadata_doc)
        docs = [f"{c['id']}\n{c.get('description','')}\n" for c in candidates]
        vecs = self.embedder([query] + docs)
        qv = vecs[0]
        scored = []
        for c, cv in zip(candidates, vecs[1:]):
            scored.append((_cosine(qv, cv), c))
        scored.sort(key=lambda t: (-t[0], t[1]["id"]))
        out = [dict(c, _score=round(s, 6)) for s, c in scored[:top_k]]
        for c in out:
            c["ranker"] = "metadata_embedding"
        return out


def _cosine(a, b) -> float:
    import math
    dot = sum(float(x) * float(y) for x, y in zip(a, b))
    na = math.sqrt(sum(float(x) * float(x) for x in a))
    nb = math.sqrt(sum(float(y) * float(y) for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def policy_revision_for(rec: Mapping) -> str:
    """Stable digest of the registry record's authorization-relevant fields
    (never the token) so clients can pin a session catalog to a policy."""
    material = {k: v for k, v in rec.items() if k not in ("token", "client_id")}
    return hashlib.sha256(json.dumps(material, sort_keys=True, default=sorted).encode()).hexdigest()


class ResolverCore:
    """Central resolve logic (transport-agnostic; used by HTTP + CLI)."""

    def __init__(self, *, registry: ClientRegistry, ingest: SharedIngestService,
                 ranker: ExactCandidateRanker, policy_hook: Optional[Callable] = None):
        self.registry = registry
        self.ingest = ingest
        self.ranker = ranker
        self.policy_hook = policy_hook  # callable(auth_rec, project, role, scope) -> Authorization-like
        self._inventories: Dict[str, dict] = {}

    def put_inventory(self, auth_token: str, payload: Mapping) -> dict:
        rec = self.registry.authenticate(auth_token)
        reg = ClientRegistration.validate(payload.get("registration", {}))
        if reg.client_id != rec["client_id"]:
            raise AuthError("client_id_mismatch")
        if reg.profile_id not in rec.get("profiles", []):
            raise AuthError("profile_not_authorized")
        entries = payload.get("entries", [])
        if not isinstance(entries, list):
            raise ValueError("entries must be a list")
        # reject absolute server-unsafe junk: entries are metadata only (no bodies)
        clean = []
        for e in entries:
            if not isinstance(e, dict) or not e.get("id") or not re.fullmatch(r"[0-9a-f]{64}", str(e.get("sha256", ""))):
                raise ValueError("inventory entry malformed")
            if (e.get("source") not in ("builtin", "hub", "local")
                    or not isinstance(e["id"], str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", e["id"])):
                raise ValueError("inventory provenance rejected")
            clean.append(copy.deepcopy({k: e[k] for k in ("id", "source", "name", "description", "sha256", "platforms") if k in e}))
        self._inventories[(rec["client_id"], reg.profile_id)] = {
            "registration": reg, "entries": clean,
            "catalog_generation": payload.get("catalog_generation", ""),
            "received_at": time.time(),
        }
        return {"status": "ok", "inventory_generation": payload.get("catalog_generation", "")}

    def _inventory(self, client_id: str, profile: str) -> dict:
        inv = self._inventories.get((client_id, profile))
        if not inv:
            raise AuthError("inventory_missing")
        return inv

    def _grant(self, rec: dict, context: Mapping):
        """One trusted grant for ranking AND every content read."""
        for field in ("group", "profile", "project", "role"):
            if not isinstance(context.get(field), str) or not context[field]:
                raise AuthError("context_required:" + field)
        self.registry.authorize(rec, group=context["group"], profile=context["profile"],
                                project=context["project"])
        if self.policy_hook is None:
            raise AuthError("policy_missing")
        grant = self.policy_hook(rec, context["project"], context["role"], context.get("scope"))
        allowed = set(grant.allowed_skills)
        # Only an authorized source can activate its operator-defined fork.
        forks = {src: dst for src, dst in grant.forks.items() if src in allowed}
        allowed.update(forks.values())
        return allowed, list(grant.mandatory_skills), forks

    def shared_manifest(self, token: str, context: Mapping) -> dict:
        rec = self.registry.authenticate(token)
        allowed, _, _ = self._grant(rec, context)
        manifest = self.ingest.manifest_for(context["group"], rec["client_id"])
        manifest["packages"] = [p for p in manifest["packages"] if p["id"] in allowed]
        withdrawn = [t for t in self.ingest.tombstones() if t["id"] in allowed
                     and t["id"].startswith("shared:" + context["group"] + "/")]
        manifest["withdrawn"] = withdrawn
        manifest["tombstones"] = [t["id"] for t in withdrawn]
        return manifest

    def resolve(self, auth_token: str, payload: Mapping) -> dict:
        try:
            rec = self.registry.authenticate(auth_token)
        except AuthError as exc:
            return self._fail("auth_failed", str(exc))
        try:
            group = payload.get("group")
            allowed, mandatory, forks = self._grant(rec, payload)
            target = payload.get("remote_target")
            if target is not None and target not in rec.get("authorized_remote_targets", []):
                raise AuthError("remote_target_not_authorized")
            inv = self._inventory(rec["client_id"], payload.get("profile", ""))
            reg: ClientRegistration = inv["registration"]
            if payload.get("catalog_generation") not in (None, "", inv["catalog_generation"]):
                return self._fail("inventory_stale", "refresh inventory and retry")

            # 1) local inventory entries (metadata only) -> logical ids
            candidates: Dict[str, dict] = {}
            rejections: List[dict] = []
            for e in inv["entries"]:
                lid = e["id"] if ":" in e["id"] else f"{e['source']}:{e['id']}"
                if allowed is not None and lid not in allowed and e["id"] not in allowed:
                    rejections.append({"id": lid, "reason": "not_authorized"})
                    continue
                m = SkillManifest.from_mapping({
                    "id": lid, "source": e.get("source", "local"),
                    "platforms": e.get("platforms", []),
                })
                ok, reason = check_compatibility(m, reg, remote_target=payload.get("remote_target"))
                if not ok:
                    rejections.append({"id": lid, "reason": reason})
                    continue
                candidates[lid] = {"id": lid, "description": e.get("description", ""),
                                   "source": e.get("source", "local"), "sha256": e["sha256"],
                                   "origin": "local"}

            # 2) approved shared packages visible to this group
            gen = self.ingest.active_generation()
            for pkg in self.ingest.manifest_for(group, rec["client_id"])["packages"]:
                if pkg["id"] in self.ingest.tombstoned_ids():
                    continue
                if allowed is not None and pkg["id"] not in allowed:
                    rejections.append({"id": pkg["id"], "reason": "not_authorized"})
                    continue
                m = SkillManifest.from_mapping(pkg["manifest"])
                ok, reason = check_compatibility(m, reg, remote_target=payload.get("remote_target"))
                if not ok:
                    rejections.append({"id": pkg["id"], "reason": reason})
                    continue
                candidates[pkg["id"]] = {"id": pkg["id"],
                                         "description": m.__dict__.get("description", ""),
                                         "source": "shared", "sha256": pkg["digest"],
                                         "origin": "shared", "digest": pkg["digest"]}

            # forks: apply approved explicit mappings BEFORE ranking. The
            # original is always withheld; the target is only offered when it
            # is itself an eligible candidate (authorized + compatible +
            # present). A record is never relabelled to impersonate the target.
            for src, dst in forks.items():
                if src not in candidates:
                    continue
                del candidates[src]
                if dst in candidates:
                    rejections.append({"id": src, "reason": "forked_to", "target": dst})
                else:
                    rej = next((r for r in rejections if r["id"] == dst), None)
                    rejections.append({"id": src, "reason": "fork_target_unavailable",
                                       "target": dst,
                                       "target_reason": rej["reason"] if rej else "absent"})
            # a mandatory id that was forked is satisfied only by its target
            mandatory = [forks.get(m, m) for m in mandatory]

            # mandatory retention (independent of top-k)
            ranked = self.ranker.rank(str(payload.get("query", "")), list(candidates.values()),
                                      top_k=int(payload.get("top_k", 10)))
            ranked_ids = [c["id"] for c in ranked]
            for mid in mandatory:
                if mid not in ranked_ids:
                    if mid not in candidates:
                        # missing mandatory: is it authorized-but-incompatible or absent?
                        rej = next((r for r in rejections if r["id"] == mid), None)
                        if rej:
                            return self._fail("mandatory_incompatible",
                                              f"{mid}: {rej['reason']}")
                        return self._fail("mandatory_missing", mid)
                    ranked_ids.append(mid)

            skills = []
            for lid in ranked_ids:
                c = candidates[lid]
                skills.append({"id": lid, "source": c["source"], "sha256": c["sha256"],
                               "reason": "selected"})
            return {
                "status": "ok", "reason": "resolve_ok",
                "catalog_generation": inv["catalog_generation"],
                "inventory_generation": inv["catalog_generation"],
                "shared_generation": gen,
                "policy_revision": policy_revision_for(rec),
                "environment_key": reg.environment_key(),
                # Delivered only over an authenticated channel. Client-side
                # binding/expiry enforcement is a separate required gate.
                "lease": {"client_id": rec["client_id"],
                          **{k: payload.get(k) for k in ("group", "profile", "project", "role", "scope")},
                          "catalog_generation": inv["catalog_generation"],
                          "shared_generation": gen,
                          "environment_key": reg.environment_key(),
                          "policy_revision": policy_revision_for(rec),
                          "expires_at": int(time.time()) + 900,
                          "allowed": sorted(candidates),
                          "client_os": reg.client_os,
                          "runtime_os": reg.runtime_os,
                          "runtime_kind": reg.runtime_kind,
                          "arch": reg.arch,
                          "capabilities": sorted(reg.capabilities),
                          "remote_target": target},
                "ranker": ranked[0]["ranker"] if ranked else "none",
                "skills": skills, "rejected": rejections,
            }
        except AuthError as exc:
            return self._fail("auth_failed", str(exc))
        except ValueError as exc:
            return self._fail("query_malformed", str(exc))

    @staticmethod
    def _fail(reason: str, detail: str = "") -> dict:
        return {"status": "error", "reason": reason,
                "detail": re.sub(r"[^\x20-\x7e]", "", detail)[:200],
                "skills": [], "rejected": []}


def make_embedding_adapter(base_url: str, model: str, *, dim: int = 1024,
                           expected_digest: Optional[str] = None):
    """Real existing metadata-embedding integration.

    Reuses ``skill_resolver.shortlist_service.LoopbackEmbedding`` (the exact
    loopback Ollama /api/embed client + model/dim/digest ping used by the live
    shortlist service; importing it has no side effects and touches no work
    dir). Returns an ExactCandidateRanker-compatible embedder
    (list[str] -> list[vector]) or None when the endpoint/model is not
    reachable, in which case the caller MUST use the explicitly-labelled
    deterministic lexical fallback — never fabricated vectors.
    """
    try:
        from skill_resolver.shortlist_service import LoopbackEmbedding
    except Exception:  # pragma: no cover - staging tree without skill_resolver
        return None
    emb = LoopbackEmbedding(base_url, model, expected_dim=dim,
                            expected_digest=expected_digest, timeout=60.0)
    try:
        emb.ping()
        probe = emb(["ping"])
        if getattr(probe, "shape", None) != (1, dim):
            return None
    except Exception:
        return None

    def embed(texts: Sequence[str]):
        return emb(list(texts)).tolist()
    embed.model = model  # type: ignore[attr-defined]
    return embed


class ResolverHTTPHandler(BaseHTTPRequestHandler):
    core: ResolverCore = None  # injected
    auth_header = "Authorization"

    def log_message(self, fmt, *args):  # no body logging
        pass

    def _json(self, code: int, payload: dict):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _token(self) -> Optional[str]:
        h = self.headers.get("Authorization", "")
        return h[7:] if h.startswith("Bearer ") else None

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise ValueError("body too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        token = self._token()
        if self.path == "/v1/status":
            try:
                rec = self.core.registry.authenticate(token)
            except AuthError as exc:
                return self._json(401, {"status": "error", "reason": "auth_failed",
                                        "detail": str(exc)})
            out = {"status": "ok", "client_id": rec["client_id"],
                   "shared_generation": self.core.ingest.active_generation(),
                   "ranker": "metadata_embedding" if self.core.ranker.embedder else
                             "deterministic_lexical_fallback"}
            if rec.get("is_admin"):
                out["members"] = [{"client_id": c} for c in
                                  (self.core.registry._records or {})]
            return self._json(200, out)
        from urllib.parse import urlsplit, parse_qs
        parsed = urlsplit(self.path)
        if parsed.path == "/v1/shared/manifest" or parsed.path.startswith("/v1/shared/packages/"):
            try:
                query = parse_qs(parsed.query, keep_blank_values=True)
                if any(len(values) != 1 for values in query.values()):
                    raise AuthError("ambiguous_context")
                context = {key: values[0] for key, values in query.items()}
                manifest = self.core.shared_manifest(token, context)
                if parsed.path == "/v1/shared/manifest":
                    return self._json(200, manifest)
                sha = parsed.path.rsplit("/", 1)[-1]
                visible = {f["sha256"] for pkg in manifest["packages"] for f in pkg["files"]}
                if not re.fullmatch(r"[0-9a-f]{64}", sha) or sha not in visible:
                    return self._json(404, {"status": "error", "reason": "not_found"})
                data = self.core.ingest.open_file(sha).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return None
            except AuthError as exc:
                return self._json(401, {"status": "error", "reason": "auth_failed", "detail": str(exc)})
            except (FileNotFoundError, KeyError):
                return self._json(404, {"status": "error", "reason": "not_found"})
        return self._json(404, {"status": "error", "reason": "not_found"})

    def do_POST(self):
        token = self._token()
        if self.path == "/v1/clients/register":
            # enrollment requires a server-side enrollment secret (config), not self-service
            return self._json(403, {"status": "error", "reason": "auth_failed",
                                    "detail": "enrollment is operator-issued in v1"})
        if self.path == "/v1/resolve":
            try:
                payload = self._body()
            except ValueError as exc:
                return self._json(400, {"status": "error", "reason": "query_malformed",
                                        "detail": str(exc)})
            out = self.core.resolve(token, payload)
            code = 200 if out["status"] == "ok" else status_for(out["reason"])
            return self._json(code, out)
        return self._json(404, {"status": "error", "reason": "not_found"})

    def do_PUT(self):
        token = self._token()
        if self.path == "/v1/clients/me/inventory":
            try:
                payload = self._body()
            except ValueError as exc:
                return self._json(400, {"status": "error", "reason": "query_malformed",
                                        "detail": str(exc)})
            try:
                out = self.core.put_inventory(token, payload)
            except AuthError as exc:
                return self._json(401, {"status": "error", "reason": "auth_failed",
                                        "detail": str(exc)})
            except ValueError as exc:
                return self._json(400, {"status": "error", "reason": "query_malformed",
                                        "detail": str(exc)})
            return self._json(200, out)
        return self._json(404, {"status": "error", "reason": "not_found"})


def status_for(reason: str) -> int:
    """HTTP status for a resolve failure reason (never a body downgrade)."""
    if reason == "auth_failed":
        return 401
    if reason in {"scope_denied", "project_not_authorized"}:
        return 403
    return 422


def build_server(core: ResolverCore, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (ResolverHTTPHandler,), {"core": core})
    return ThreadingHTTPServer((host, port), handler)
