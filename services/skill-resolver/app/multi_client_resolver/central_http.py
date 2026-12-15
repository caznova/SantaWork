"""Central HTTP server and CLI for CentralResolverCore.

Provides ThreadingHTTPServer with:
  GET  /health -> {"status": "ok"} (no secrets)
  POST /rpc    -> JSON {"action": str, "payload": dict} authenticated with Bearer token

Security & Invariants:
  - Strict input limits: bounds request bytes before read.
  - Rejects:
      * Missing, negative, non-integer, or malformed Content-Length
      * Duplicate / conflicting Content-Length headers
      * chunked Transfer-Encoding
      * Unknown paths
      * Malformed UTF-8 / JSON / types
  - Socket read timeout to prevent hanging Slowloris attacks.
  - Generic errors only; request logging never includes query, token, body, or raw exceptions.
  - Non-loopback host binding strictly requires TLS context.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import ssl
import sys
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from typing import Any, Dict, Optional, Tuple

from multi_client_resolver.central_core import CentralResolverCore, CoreError
from multi_client_resolver.central_ranker import FullBodyRanker
from multi_client_resolver.central_store import CentralSkillStore
from multi_client_resolver.embedding_identity import (
    embedder_config, verify_embedding_identity,
)
from multi_client_resolver.jev_choice import from_config as jev_from_config

logger = logging.getLogger("central_http")

_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def is_loopback_host(host: Optional[str]) -> bool:
    """Return True if host is localhost, loopback, or tailnet IP address."""
    if not host:
        return False
    h = str(host).strip().lower().strip("[]")
    if h in ("localhost", "127.0.0.1"):
        return True
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_loopback or ip.is_private or str(ip).startswith("100.")
    except ValueError:
        return False


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    # listen backlog (default 5): a JIT pull exports a skill and every skill it links to at once, and past
    # the backlog macOS resets the extra connections (ECONNRESET), dropping skills from the staged group
    request_queue_size = 128


class CentralHTTPRequestHandler(BaseHTTPRequestHandler):
    server_version = "CentralResolverHTTP/1.0"

    # Default timeout for socket reads
    timeout = 10.0

    def log_message(self, format: str, *args: Any) -> None:
        """Sanitized logging: Never log query, token, body, or raw exceptions."""
        # Generic access log only
        if args and len(args) >= 2:
            code = args[1]
            logger.info("HTTP request completed with status %s", code)
        else:
            logger.info("HTTP request processed")

    def _send_json_response(self, status_code: int, data: Dict[str, Any]) -> None:
        try:
            body = json.dumps(data).encode("utf-8")
        except Exception:
            body = b'{"error":"InternalServerError","message":"Failed to serialize response","status_code":500}'
            status_code = 500

        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_error_json(self, status_code: int, error: str, message: str) -> None:
        self._send_json_response(status_code, {
            "error": error,
            "message": message,
            "status_code": status_code,
        })

    def do_GET(self) -> None:
        # Generic routing
        path = self.path.split("?")[0]
        if path == "/health":
            # GET /health: return 200 with no secrets
            self._send_json_response(200, {"status": "ok"})
            return

        self._send_error_json(404, "NotFound", "Unknown endpoint")

    def do_POST(self) -> None:
        path = self.path.split("?")[0]
        if path != "/rpc":
            self._send_error_json(404, "NotFound", "Unknown endpoint")
            return

        # 1. Reject chunked Transfer-Encoding
        transfer_encoding = self.headers.get("Transfer-Encoding")
        if transfer_encoding:
            self._send_error_json(400, "BadRequest", "Transfer-Encoding not supported")
            return

        # 2. Check Content-Length headers for absence, duplication, malformed values
        cl_headers = self.headers.get_all("Content-Length", [])
        if not cl_headers:
            self._send_error_json(411, "LengthRequired", "Content-Length header is required")
            return

        # Reject duplicate Content-Length headers (even if matching, to be strictly unambiguous)
        if len(cl_headers) > 1:
            self._send_error_json(400, "BadRequest", "Duplicate Content-Length header")
            return

        raw_cl = cl_headers[0].strip()
        try:
            content_length = int(raw_cl)
            if content_length < 0 or str(content_length) != raw_cl:
                self._send_error_json(400, "BadRequest", "Invalid Content-Length header")
                return
        except ValueError:
            self._send_error_json(400, "BadRequest", "Malformed Content-Length header")
            return

        # 3. Bound request bytes before read
        max_bytes = getattr(self.server, "max_body_bytes", 120 * 1024 * 1024)
        if content_length > max_bytes:
            self._send_error_json(413, "PayloadTooLarge", "Request body exceeds size limit")
            return

        # Set socket read timeout to prevent hanging
        if self.timeout and self.connection:
            self.connection.settimeout(self.timeout)

        # Read exact content_length bytes
        try:
            body_bytes = self.rfile.read(content_length)
            if len(body_bytes) < content_length:
                self._send_error_json(400, "BadRequest", "Unexpected end of request body")
                return
        except Exception:
            self._send_error_json(400, "BadRequest", "Failed to read request body")
            return

        # 4. Decode UTF-8
        try:
            body_str = body_bytes.decode("utf-8")
        except UnicodeDecodeError:
            self._send_error_json(400, "BadRequest", "Malformed UTF-8 encoding")
            return

        # 5. Parse JSON
        try:
            req_data = json.loads(body_str)
        except json.JSONDecodeError:
            self._send_error_json(400, "BadRequest", "Malformed JSON")
            return

        if not isinstance(req_data, dict):
            self._send_error_json(400, "BadRequest", "Request body must be a JSON object")
            return

        action = req_data.get("action")
        if not isinstance(action, str):
            self._send_error_json(400, "BadRequest", "Field 'action' must be a string")
            return

        if "payload" not in req_data:
            self._send_error_json(400, "BadRequest", "Field 'payload' is required")
            return

        payload = req_data.get("payload")
        if not isinstance(payload, dict):
            self._send_error_json(400, "BadRequest", "Field 'payload' must be a dictionary")
            return

        # 6. Extract Bearer token from Authorization header
        auth_header = self.headers.get("Authorization", "")
        token = None
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()

        # Pass ONLY token to core.handle
        core: CentralResolverCore = getattr(self.server, "core")
        res = core.handle(token=token, action=action, payload=payload)

        # Derive HTTP code from CoreError otherwise 200
        if isinstance(res, CoreError):
            self._send_error_json(res.status_code, res.error, res.message)
        else:
            self._send_json_response(200, res)


def make_server(
    core: CentralResolverCore,
    host: str,
    port: int,
    tls_context: Optional[ssl.SSLContext] = None,
    max_body_bytes: int = 120 * 1024 * 1024,
) -> ThreadingHTTPServer:
    """Create and configure ThreadingHTTPServer.
    
    Invariants:
      - Non-loopback host binding strictly requires tls_context.
      - Attaches core and max_body_bytes to the server instance.
    """
    if not is_loopback_host(host) and tls_context is None:
        raise ValueError(f"Non-loopback binding to '{host}' strictly requires a valid TLS context")

    server = ThreadingHTTPServer((host, port), CentralHTTPRequestHandler)
    server.core = core
    server.max_body_bytes = max_body_bytes

    if tls_context is not None:
        server.socket = tls_context.wrap_socket(server.socket, server_side=True)

    return server


def load_registry_file(registry_path: str) -> Dict[str, Any]:
    """Load client token registry from JSON file. Enforces 0600 permissions."""
    if not os.path.isfile(registry_path):
        raise FileNotFoundError(f"Registry file not found: {registry_path}")

    st = os.stat(registry_path)
    # Check permissions on Unix/POSIX systems: must not be group/other readable/writable
    mode = st.st_mode & 0o777
    if mode & 0o077 != 0:
        raise PermissionError(
            f"Registry token file {registry_path} has permissions {oct(mode)}, expected 0600 (no group/world access)"
        )

    with open(registry_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        raise ValueError("Registry file must contain a JSON object mapping tokens to client records")
    return data


def create_tls_context(certfile: str, keyfile: str) -> ssl.SSLContext:
    """Create server SSLContext with modern TLS configuration."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
    return ctx


def run_cli(args: Optional[list] = None) -> None:
    """CLI entry point. Loads config and runs server.
    
    Credentials and tokens are NEVER printed or passed on argv.
    """
    parser = argparse.ArgumentParser(description="Central Resolver HTTP Server")
    parser.add_argument("--config", required=True, help="Path to server JSON configuration file")
    parsed_args = parser.parse_args(args)

    config_path = parsed_args.config
    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    bind_host = config.get("host", "127.0.0.1")
    bind_port = int(config.get("port", 8320))
    db_path = config.get("db_path", "central_store.db")
    registry_path = config.get("registry_path")
    if not registry_path:
        raise ValueError("Configuration missing 'registry_path'")

    embedding_url = config.get("embedding_url", "http://127.0.0.1:11435")
    embedding_model = config.get("embedding_model", "qwen3-embedding:0.6b")
    expected_dim = int(config.get("embedding_dim", 1024))
    max_body_bytes = config.get("max_body_bytes", 120 * 1024 * 1024)
    embedder_cfg = embedder_config(config)
    expected_digest = embedder_cfg["expected_digest"]

    tls_cert = config.get("tls_cert")
    tls_key = config.get("tls_key")
    tls_context = None
    if tls_cert and tls_key:
        tls_context = create_tls_context(tls_cert, tls_key)

    registry = load_registry_file(registry_path)

    from skill_resolver.shortlist_service import LoopbackEmbedding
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
    # Audit MF-2: same fail-closed identity verification as the deploy entrypoint.
    # Down-at-start keeps the gate closed (review item 2); the watcher is installed
    # regardless and re-warms the ranker once identity is verified.
    recheck_seconds = float(config.get("embedding_identity_recheck_seconds", 300) or 0)
    identity_gate = verify_embedding_identity(
        embedder, recheck_seconds=recheck_seconds, on_mismatch=ranker.clear_cache)

    core = CentralResolverCore(
        store=store,
        ranker=ranker,
        registry=registry,
        max_payload_bytes=max_body_bytes,
        jev=jev_from_config(config),
        identity_gate=identity_gate,
    )
    if identity_gate.allow():
        threading.Thread(target=core.warm_ranker, name="ranker-warmup", daemon=True).start()
    else:
        logger.info("ranker warm-up deferred: embedding identity not yet verified")

    server = make_server(
        core=core,
        host=bind_host,
        port=bind_port,
        tls_context=tls_context,
        max_body_bytes=max_body_bytes,
    )
    logger.info("Central Resolver HTTP Server listening on %s:%d", bind_host, bind_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_cli()
