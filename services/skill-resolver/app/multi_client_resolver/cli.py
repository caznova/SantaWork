#!/usr/bin/env python3
"""Multi-client resolver staging CLI (server + ingest + client provider).

Stdlib-only; runs entirely inside this staging tree. Examples:

  ingest  --checkout <dir> --revision <git-sha> [--config deploy/multi_client/config.json]
  serve   [--config deploy/multi_client/config.json] [--host/--port overrides]
  client  ... (forwards to remote_provider.provider_main; see --help)
  gen-token                      -> prints ONE fresh per-device token to stdout

config.json (template: deploy/multi_client/config.template.json) holds NO
secrets. clients.json (template: clients.template.json) holds per-device
tokens generated out-of-band with `gen-token`; keep it 0600 and outside sync.
"""
from __future__ import annotations

import argparse
import json
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from multi_client_resolver.service_api import (  # noqa: E402
    ClientRegistry, ExactCandidateRanker, ResolverCore, build_server,
    make_embedding_adapter, AuthError,
)
from multi_client_resolver.shared_ingest import SharedIngestService  # noqa: E402

MC_DIR = ROOT / "deploy" / "multi_client"
DEFAULT_CONFIG = MC_DIR / "config.json"


def load_config(path: Path) -> dict:
    cfg = {
        "host": "127.0.0.1", "port": 9751,
        "state_dir": str(MC_DIR / "state"),
        "clients_file": str(MC_DIR / "clients.json"),
        "embedding_url": None,
        "embedding_model": "qwen3-embedding:0.6b",
        "embedding_dim": 1024,
        "embedding_digest": None,
        "top_k": 10,
    }
    if path.is_file():
        raw = json.loads(path.read_text(encoding="utf-8"))
        cfg.update({k: v for k, v in raw.items() if not k.startswith("_")})
    return cfg


def registry_policy_hook(rec, project, role, scope):
    """Policy from the registry record: policy["<project>/<role>"] =
    {allowed:[ids], mandatory:[ids], forks:{src:dst}}. Absent -> denied."""
    pol = (rec.get("policy") or {}).get(f"{project}/{role}")
    if pol is None:
        raise AuthError("project_not_authorized")

    if not isinstance(pol, dict):
        raise AuthError("project_not_authorized")

    # Validate scoped and unscoped grants through one policy contract.
    from skill_resolver.policy import TrustedPolicy, PolicyError
    if scope is not None and (not isinstance(scope, str) or not scope):
        raise AuthError("scope_not_authorized")
    try:
        return TrustedPolicy({
            "schema_version": 1,
            "permitted_roots": [],
            "projects": {project: {"roles": {role: {
                "allowed_skills": pol.get("allowed", []),
                "mandatory_skills": pol.get("mandatory", []),
                "forks": pol.get("forks", {}),
                "scopes": pol.get("scopes", {}),
            }}}},
        }).authorize(project, role, scope)
    except PolicyError as exc:
        raise AuthError("scope_not_authorized") from exc



def build_core(cfg: dict, *, want_embedding: bool = True) -> ResolverCore:
    clients_path = Path(cfg["clients_file"])
    records = json.loads(clients_path.read_text(encoding="utf-8"))["clients"]
    state = Path(cfg["state_dir"])
    ingest = SharedIngestService(store_dir=state / "shared-store",
                                 state_path=state / "ingest.sqlite3")
    emb = None
    if want_embedding and cfg.get("embedding_url"):
        emb = make_embedding_adapter(cfg["embedding_url"], cfg["embedding_model"],
                                     dim=int(cfg["embedding_dim"]),
                                     expected_digest=cfg.get("embedding_digest"))
    return ResolverCore(registry=ClientRegistry(records), ingest=ingest,
                        ranker=ExactCandidateRanker(embedder=emb),
                        policy_hook=registry_policy_hook)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="multi_client_resolver")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ing = sub.add_parser("ingest")
    p_ing.add_argument("--checkout", required=True)
    p_ing.add_argument("--revision", required=True)
    p_ing.add_argument("--config", default=str(DEFAULT_CONFIG))
    p_ing.add_argument("--store", default=None, help="override <state_dir>/shared-store")
    p_ing.add_argument("--state", default=None, help="override <state_dir>/ingest.sqlite3")

    p_srv = sub.add_parser("serve")
    p_srv.add_argument("--config", default=str(DEFAULT_CONFIG))
    p_srv.add_argument("--host", default=None)
    p_srv.add_argument("--port", type=int, default=None)
    p_srv.add_argument("--clients", default=None)
    p_srv.add_argument("--embedding-url", default=None,
                       help="loopback Ollama base URL; omit (and leave config null) for the "
                            "explicit deterministic lexical fallback ranker")
    p_srv.add_argument("--ready-file", default=None,
                       help="write '<host>:<port>\\n' here once listening (for smoke scripts)")

    sub.add_parser("gen-token", help="generate a per-device token (stdout)")
    p_cli = sub.add_parser("client", help="run the client provider (args forwarded)")
    p_cli.add_argument("rest", nargs=argparse.REMAINDER)

    args = ap.parse_args(argv)

    if args.cmd == "gen-token":
        print(secrets.token_urlsafe(32))
        return 0

    if args.cmd == "client":
        from multi_client_resolver.remote_provider import provider_main
        return provider_main(args.rest)

    cfg = load_config(Path(args.config))

    if args.cmd == "ingest":
        state = Path(cfg["state_dir"])
        svc = SharedIngestService(
            store_dir=Path(args.store) if args.store else state / "shared-store",
            state_path=Path(args.state) if args.state else state / "ingest.sqlite3")
        out = svc.ingest_checkout(Path(args.checkout), args.revision)
        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "serve":
        if args.clients:
            cfg["clients_file"] = args.clients
        if args.embedding_url:
            cfg["embedding_url"] = args.embedding_url
        host = args.host or cfg["host"]
        port = args.port if args.port is not None else int(cfg["port"])
        core = build_core(cfg)
        httpd = build_server(core, host, port)
        bound = httpd.server_address
        ranker = "metadata_embedding" if core.ranker.embedder else "deterministic_lexical_fallback"
        print(f"multi-client resolver listening on {bound[0]}:{bound[1]} (ranker={ranker})",
              file=sys.stderr)
        if args.ready_file:
            Path(args.ready_file).write_text(f"{bound[0]}:{bound[1]}\n", encoding="utf-8")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
