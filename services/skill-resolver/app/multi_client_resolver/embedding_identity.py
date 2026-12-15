"""Embedding identity/timeout config and the fail-closed identity gate (audit MF-2).

Shared by both server entrypoints (deploy run_server and central_http.run_cli): the
model NAME does not identify the vector space, so every entrypoint that serves
embedding ranking must verify the pinned manifest digest before serving — and keep
verifying while running, because a tag re-pull (same name, same dim, new weights)
happens mid-uptime, not only between restarts.

Review item 2 (round-2): the periodic rechecker is installed EVEN WHEN the embedder
is unreachable at startup, and embedding ranking stays GATED until a first
successful identity check. Previously an initial outage returned before the
watcher was created, so recovery to a different same-dimensional model was never
checked for that process lifetime — the exact drift the module exists to catch.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, Mapping

logger = logging.getLogger(__name__)

#: Injectable so tests can observe the fail-closed exit without killing the runner.
_exit = os._exit


class EmbeddingIdentityGate:
    """Whether embedding ranking may run, per the latest verified identity.

    * ``unverified`` — embedder never answered a ping (down at startup, or the
      periodic check has not succeeded yet). Embedding ranking MUST NOT run: the
      vector space of a never-verified model is unknown.
    * ``verified`` — the serving model matched the configured identity at the last
      check; ranking may run.
    * ``failed`` — the serving model contradicts the configured identity; the
      process is exiting (fail closed), the state only records why.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._state = "unverified"
        self._digest: Any = None

    def mark_verified(self, digest: Any) -> None:
        with self._cond:
            self._state = "verified"
            self._digest = digest
            self._cond.notify_all()

    def mark_failed(self) -> None:
        with self._cond:
            self._state = "failed"
            self._cond.notify_all()

    def allow(self) -> bool:
        """True only while the serving identity is verified (gate OPEN)."""
        with self._cond:
            return self._state == "verified"

    @property
    def state(self) -> str:
        with self._cond:
            return self._state

    @property
    def digest(self) -> Any:
        with self._cond:
            return self._digest

    def wait_for_verification(self, timeout: float) -> bool:
        """Block until verified (or timeout); for warm-up coordination in tests."""
        with self._cond:
            return self._cond.wait_for(lambda: self._state == "verified", timeout)


def embedder_config(config: Mapping[str, Any]) -> dict:
    """Embedder identity/timeout settings from the server config.

    * ``embedding_timeout`` (audit SF-6): bounds each embed HTTP call. The old hard
      120 s default let a wedged Ollama hold a handler thread for minutes against a
      1.5 s prompt-hook budget, stacking threads on the ThreadingHTTPServer.
    * ``embedding_digest`` (audit MF-2): pins the exact model manifest; identity is
      verified against it at startup and periodically, failing closed on mismatch.
    """
    raw_num_gpu = config.get("embedding_num_gpu")
    if raw_num_gpu is None:
        num_gpu = None
    elif isinstance(raw_num_gpu, bool) or not isinstance(raw_num_gpu, int) or raw_num_gpu < 0:
        raise ValueError(f"embedding_num_gpu must be a non-negative integer, got {raw_num_gpu!r}")
    else:
        num_gpu = raw_num_gpu
    return {
        "timeout": float(config.get("embedding_timeout", 120.0)),
        "expected_digest": config.get("embedding_digest"),
        "num_gpu": num_gpu,
    }


def verify_embedding_identity(embedder, *, recheck_seconds: float = 0.0,
                              on_mismatch: Callable[[], None] = None,
                              on_verified: Callable[[], None] = None,
                              ) -> EmbeddingIdentityGate:
    """Verify the embedding model identity NOW, and keep rechecking while running.

    Returns the :class:`EmbeddingIdentityGate` every embedding-ranking entrypoint
    must consult (``gate.allow()``) before scoring with vectors.

    * Identity mismatch / unresolvable digest (``ValueError``): FAIL CLOSED. At
      startup that exits the process (launchd KeepAlive then retries into the same
      closed state until config or Ollama is fixed); at runtime the ranker cache is
      dropped via ``on_mismatch`` and the process exits — serving wrong rankings is
      worse than downtime for a resolver with an MD-catalog fallback.
    * Embedder unreachable at startup: an availability problem, not an identity
      one — the server starts, but the returned gate is CLOSED: embedding ranking
      is disabled (resolvers degrade exactly as with a down ranker) until the
      periodic check verifies identity after recovery. The watcher is installed
      regardless of the initial outcome (review item 2): an outage at start must
      not disable rechecking for the whole process lifetime.
    """
    gate = EmbeddingIdentityGate()
    if recheck_seconds and recheck_seconds > 0:
        # Installed BEFORE the first ping, so even a down-at-start embedder gets a
        # periodic recheck; the gate stays closed until one ping succeeds.
        def _watch():
            while True:
                time.sleep(recheck_seconds)
                try:
                    ident = embedder.ping()
                except ValueError as exc:
                    logger.critical(
                        "embedding identity mismatch (%s); clearing ranker cache and"
                        " exiting to avoid serving a mixed embedding space", exc)
                    gate.mark_failed()
                    try:
                        if on_mismatch:
                            on_mismatch()
                    finally:
                        _exit(1)
                    return  # _exit never returns; explicit for testable control flow
                except Exception as exc:
                    logger.warning("embedding identity re-check unreachable (%s: %s);"
                                   " gate stays closed until a successful check",
                                   type(exc).__name__, exc)
                    continue
                if not gate.allow():
                    gate.mark_verified((ident or {}).get("digest"))
                    logger.info("embedding identity verified after recovery: "
                                "model=%s digest=%s", getattr(embedder, "model", "?"),
                                (ident or {}).get("digest"))
                    if on_verified:
                        try:
                            on_verified()
                        except Exception:
                            logger.exception("on_verified callback failed")
        threading.Thread(target=_watch, name="embedding-identity-watch",
                         daemon=True).start()

    try:
        ident = embedder.ping()
    except ValueError as exc:  # dim/digest mismatch or digest unavailable
        gate.mark_failed()
        logger.error("embedding identity verification FAILED: %s — refusing to serve"
                     " a mixed embedding space", exc)
        raise SystemExit(1)
    except Exception as exc:  # unreachable: availability, not identity
        logger.warning("embedding identity check skipped (embedder unreachable: "
                       "%s: %s); embedding ranking stays gated until the periodic"
                       " check verifies identity", type(exc).__name__, exc)
        return gate
    gate.mark_verified((ident or {}).get("digest"))
    logger.info("embedding identity verified: model=%s digest=%s dim=%s",
                embedder.model, (ident or {}).get("digest"), (ident or {}).get("dim"))
    return gate
