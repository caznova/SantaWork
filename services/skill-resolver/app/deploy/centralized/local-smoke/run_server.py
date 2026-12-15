#!/usr/bin/env python3
"""Run central server with optional TLS and mTLS support."""
from __future__ import annotations

import argparse
import json
import logging
import os
import ssl
import sys
import threading
from pathlib import Path

# Add project root to sys.path
SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from multi_client_resolver.central_core import CentralResolverCore
from multi_client_resolver.central_ranker import FullBodyRanker
from multi_client_resolver.central_store import CentralSkillStore
from multi_client_resolver.central_http import make_server, load_registry_file
from multi_client_resolver.embedding_identity import (  # re-exported for entrypoints
    embedder_config,
    verify_embedding_identity,
)
from skill_resolver.shortlist_service import LoopbackEmbedding
from multi_client_resolver.jev_choice import from_config as jev_from_config

logger = logging.getLogger("smoke_server")


def create_server_tls_context(
    certfile: str,
    keyfile: str,
    ca_cert: str | None = None,
    verify_client: bool = False,
) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
    if verify_client and ca_cert:
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cafile=ca_cert)
    return ctx


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Central Smoke HTTP Server")
    parser.add_argument("--config", required=True, help="Path to config JSON")
    args = parser.parse_args()

    with open(args.config, "r", encoding="utf-8") as f:
        config = json.load(f)

    bind_host = config.get("host", "127.0.0.1")
    bind_port = int(config.get("port", 9752))
    db_path = config.get("db_path", "central_store.db")
    registry_path = config.get("registry_path", "client_registry.json")
    embedding_url = config.get("embedding_url", "http://127.0.0.1:11435")
    embedding_model = config.get("embedding_model", "qwen3-embedding:0.6b")
    expected_dim = int(config.get("embedding_dim", 1024))
    max_body_bytes = int(config.get("max_body_bytes", 120 * 1024 * 1024))
    embedder_cfg = embedder_config(config)
    expected_digest = embedder_cfg["expected_digest"]

    tls_cert = config.get("tls_cert")
    tls_key = config.get("tls_key")
    ca_cert = config.get("ca_cert")
    verify_client = bool(config.get("verify_client", False))

    tls_context = None
    if tls_cert and tls_key:
        tls_context = create_server_tls_context(tls_cert, tls_key, ca_cert, verify_client)

    registry = load_registry_file(registry_path)

    embedder = LoopbackEmbedding(
        base_url=embedding_url,
        model=embedding_model,
        timeout=embedder_cfg["timeout"],
        expected_dim=expected_dim,
        expected_digest=expected_digest,
        num_gpu=embedder_cfg["num_gpu"],
    )

    store = CentralSkillStore(db_path)
    ranker = FullBodyRanker(embedder=embedder, model_identity=embedding_model,
                            max_candidates=1000, embedding_digest=expected_digest)
    core = None  # assigned below; the identity watcher may fire earlier

    def _warm():
        if core is not None:  # on_verified may fire before the core is constructed
            core.warm_ranker()

    # Audit MF-2: fail closed BEFORE serving when the embedding model is not the
    # pinned identity — a re-pulled tag or config switch otherwise mixes embedding
    # spaces with no dim error. launchd KeepAlive restarts into the same mismatch
    # until the operator fixes config or Ollama, which is the intended closed state.
    # An embedder DOWN at start does not block startup, but the returned gate stays
    # CLOSED (review item 2): no embedding ranking until the periodic check verifies
    # identity after recovery — and the watcher IS installed despite the outage.
    recheck_seconds = float(config.get("embedding_identity_recheck_seconds", 300) or 0)
    identity_gate = verify_embedding_identity(
        embedder, recheck_seconds=recheck_seconds, on_mismatch=ranker.clear_cache,
        on_verified=lambda: threading.Thread(
            target=_warm, name="ranker-warmup-recovery", daemon=True).start())

    core = CentralResolverCore(
        store=store,
        ranker=ranker,
        registry=registry,
        max_payload_bytes=max_body_bytes,
        jev=jev_from_config(config),
        identity_gate=identity_gate,
    )

    if identity_gate.allow():
        threading.Thread(target=_warm, name="ranker-warmup", daemon=True).start()
    else:
        logger.info("ranker warm-up deferred: embedding identity not yet verified;"
                    " it runs automatically once the identity check succeeds")

    server = make_server(
        core=core,
        host=bind_host,
        port=bind_port,
        tls_context=tls_context,
        max_body_bytes=max_body_bytes,
    )

    logger.info("Server started on %s:%d (TLS: %s, mTLS: %s)", bind_host, bind_port, bool(tls_context), verify_client)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    main()
