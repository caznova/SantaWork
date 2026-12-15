"""Real mem0 OSS as the SUBORDINATE retrieval engine.

Authority model (unchanged and non-negotiable):
  SQLite (app.db) is the sole authority for what exists, what is approved and
  what may be returned. mem0 + Qdrant are an INDEX. Anything mem0 returns is a
  CANDIDATE that app.store re-validates against SQLite before it reaches a
  caller, so a rogue mem0 record, a stale vector or a direct Qdrant write can
  never publish an unapproved memory.

Runtime constraints this file exists to satisfy:
  * The gateway process runs on python3.10 (the ALF-allowlisted framework
    interpreter). MLX needs 3.11, so `app.embedder` MUST NOT be imported here.
    The embedder below is an HTTP adapter to the loopback MLX service on
    127.0.0.1:19640 -- real model vectors, no fallback.
  * mem0 always constructs an LLM at init even when every write uses
    infer=False. NullLLM makes any accidental generation crash instead of
    silently reaching a cloud provider.
  * Telemetry kill-switches are set BEFORE mem0 is imported (mem0 reads them at
    import time; setting them afterwards is too late).
  * Even with MEM0_TELEMETRY=False, mem0 0.1.118 LEAKS 2 OS threads per mem0
    call: `mem0.memory.telemetry` builds a module-level `client_telemetry =
    AnonymousTelemetry()` at import, and every `Memory.search/add/get/delete`
    calls `capture_event(...)`, which constructs a BRAND-NEW `AnonymousTelemetry`
    whose `Posthog(...)` spawns 2 daemon threads BEFORE the kill-switch is read
    -- and is never closed (observed live: 8 -> 3,736 threads in 5 days).
    `_disable_mem0_telemetry()` below shuts the import-time client down and
    stubs every capture entry point with a no-op.

mem0 call path actually used: Memory.add(..., infer=False) -> search -> delete.
"""

from __future__ import annotations

import importlib
import os
import threading
from typing import Any, Dict, List, Optional

# ---- must precede the mem0 import ------------------------------------------
os.environ.setdefault("MEM0_TELEMETRY", "False")
os.environ.setdefault("MEM0_TELEMETRY_ENABLED", "False")
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
os.environ.setdefault("POSTHOG_DISABLED", "1")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("OPENAI_API_KEY", "")   # no cloud fallback is possible

from mem0 import Memory  # noqa: E402
from mem0.configs.base import MemoryConfig  # noqa: E402
from mem0.configs.embeddings.base import BaseEmbedderConfig  # noqa: E402
from mem0.embeddings.base import EmbeddingBase  # noqa: E402
from mem0.llms.base import LLMBase  # noqa: E402
from mem0.utils.factory import EmbedderFactory, LlmFactory  # noqa: E402

# ---- mem0 telemetry OS-thread leak kill switch -------------------------------

def _noop_capture(*args, **kwargs):
    """Telemetry black hole: every mem0 capture call is dropped here."""
    return None


def _disable_mem0_telemetry(
    telemetry_module: Any = None, main_module: Any = None
) -> bool:
    """Neutralise mem0's AnonymousTelemetry machinery. Import-time, idempotent.

    Why this exists (mem0 0.1.118): `mem0.memory.telemetry` constructs a
    module-level `client_telemetry = AnonymousTelemetry()` at import, and every
    `Memory.search/add/get/delete/...` calls `capture_event(...)`, which builds a
    BRAND-NEW `AnonymousTelemetry`. Its `Posthog(...)` constructor spawns two
    background daemon threads BEFORE `MEM0_TELEMETRY` is consulted, and the
    instance is never closed -- so `MEM0_TELEMETRY=False` still leaks 2 OS
    threads per mem0 call (observed live: 8 -> 3,736 threads in 5 days).

    So: shut the module-level client down and replace every capture entry point
    with a no-op before any Memory instance can be built. Every attribute
    access is guarded so a future mem0 that renames or drops these names
    degrades to "nothing to patch" instead of crashing the import.

    Does nothing (returns False) when the operator explicitly enabled telemetry
    via MEM0_TELEMETRY=True/1/yes -- mem0's own opt-in is left untouched.

    `telemetry_module` / `main_module` are injectable for tests; when omitted,
    the real `mem0.memory.telemetry` / `mem0.memory.main` are imported
    defensively. Returns True when the telemetry path was disabled here.
    """
    if os.environ.get("MEM0_TELEMETRY", "False").lower() in ("true", "1", "yes"):
        return False  # explicit opt-in: leave mem0's telemetry alone

    if telemetry_module is None:
        try:
            telemetry_module = importlib.import_module("mem0.memory.telemetry")
        except Exception:
            telemetry_module = None
    if main_module is None:
        try:
            main_module = importlib.import_module("mem0.memory.main")
        except Exception:
            main_module = None
    if telemetry_module is None and main_module is None:
        return False  # mem0 layout unrecognisable: nothing to patch

    # 1. Shut down the module-level client (its two PostHog threads were
    #    already spawned at import). close() if present, else posthog.shutdown().
    client = getattr(telemetry_module, "client_telemetry", None)
    if client is not None:
        shut_down = False
        try:
            close = getattr(client, "close", None)
            if callable(close):
                close()
                shut_down = True
        except Exception:
            pass  # shutdown is best-effort; it must never break the import
        if not shut_down:
            try:
                shutdown = getattr(getattr(client, "posthog", None), "shutdown", None)
                if callable(shutdown):
                    shutdown()
            except Exception:
                pass

    # 2. Replace every capture entry point with the no-op. `mem0.memory.main`
    #    binds `capture_event` via `from mem0.memory.telemetry import ...`, so
    #    both namespaces must be stubbed to stop the per-call construction.
    for module, names in (
        (telemetry_module, ("capture_event", "capture_client_event")),
        (main_module, ("capture_event",)),
    ):
        if module is None:
            continue
        for name in names:
            try:
                setattr(module, name, _noop_capture)
            except Exception:
                pass

    # 3. Neutralise the method itself, covering `capture_client_event` and any
    #    stale `from ... import capture_event` binding that still holds a
    #    reference to the old function object.
    anon = getattr(telemetry_module, "AnonymousTelemetry", None)
    if anon is not None and hasattr(anon, "capture_event"):
        try:
            anon.capture_event = _noop_capture
        except Exception:
            pass
    return True


_disable_mem0_telemetry()

from .embed_client import EMBED_DIMS, embed_texts  # noqa: E402
from .paths import SERVICE_ROOT  # noqa: E402

COLLECTION = os.environ.get("WM_MEM0_COLLECTION", "worker_memory_mem0")
QDRANT_URL = os.environ.get("WM_QDRANT_URL", "http://127.0.0.1:6343")
QDRANT_API_KEY = os.environ.get("WM_QDRANT_API_KEY") or None
HISTORY_DB = os.environ.get(
    "WM_MEM0_HISTORY_DB",
    str(SERVICE_ROOT / "var/mem0_history.db"),
)
# Owner of every point this service writes. Any mem0 record carrying a
# different owner is foreign and is refused at read time.
OWNER = os.environ.get("WM_MEM0_OWNER", "worker-memory-authority")


class HTTPEmbedder(EmbeddingBase):
    """mem0 embedder that calls the loopback MLX service over HTTP.

    Registered as provider 'wm_http'. Raises on any transport/model failure --
    there is deliberately no deterministic or demo fallback, because fake
    vectors would corrupt the index and fabricate 'semantic' results.
    """

    def __init__(self, config: Optional[BaseEmbedderConfig] = None):
        super().__init__(config)
        self.config.embedding_dims = EMBED_DIMS

    def embed(self, text, memory_action: Optional[str] = None):
        kind = "passage" if memory_action in ("add", "update") else "query"
        return embed_texts([text or ""], kind=kind)[0].tolist()


class NullLLM(LLMBase):
    """Fail-closed LLM slot: generation is disabled on this deployment."""

    def __init__(self, config: Any = None):
        self.config = config

    def generate_response(self, *args, **kwargs):
        raise RuntimeError(
            "NullLLM: generation is disabled. All writes must use infer=False."
        )


def register_providers() -> None:
    """Idempotent. Must run before the Memory instance is built."""
    EmbedderFactory.provider_to_class["wm_http"] = f"{__name__}.HTTPEmbedder"
    LlmFactory.register_provider("wm_null", f"{__name__}.NullLLM")


def _build_config() -> MemoryConfig:
    """Build a MemoryConfig that uses our custom providers.

    mem0 0.1.118 validates provider NAMES against a hard-coded allow-list in
    `mem0.configs.base.EmbedderConfig/LlmConfig.validate_config`, which is
    separate from the factory registry that actually instantiates them. A
    custom provider therefore cannot be passed through `Memory.from_config`
    directly -- it fails validation before the factory is ever consulted.

    So: construct the config with placeholder allow-listed provider names, then
    rewrite the two provider fields afterwards. MemoryConfig does not enable
    `validate_assignment`, so this is a plain attribute set, and the factories
    (which DO know about wm_http / wm_null) resolve our classes. Nothing about
    the placeholder providers is ever used -- no OpenAI client is constructed,
    because the provider string is replaced before Memory() reads it.
    """
    cfg = MemoryConfig(
        vector_store={
            "provider": "qdrant",
            "config": {
                "collection_name": COLLECTION,
                "embedding_model_dims": EMBED_DIMS,
                "url": QDRANT_URL,
                "api_key": QDRANT_API_KEY,
            },
        },
        embedder={"provider": "openai", "config": {"embedding_dims": EMBED_DIMS}},
        llm={"provider": "openai", "config": {}},
        history_db_path=HISTORY_DB,
    )
    cfg.embedder.provider = "wm_http"
    cfg.llm.provider = "wm_null"
    return cfg


_lock = threading.RLock()
_memory: Optional[Memory] = None


def memory() -> Memory:
    """Lazily build the real mem0.Memory. Thread-safe."""
    global _memory
    with _lock:
        if _memory is None:
            register_providers()
            os.makedirs(os.path.dirname(HISTORY_DB), exist_ok=True)
            mem = Memory(_build_config())
            # Assert we really got OUR providers: a silent fallback to a cloud
            # embedder/LLM would be a security incident, not a degradation.
            if not isinstance(mem.embedding_model, HTTPEmbedder):
                raise RuntimeError(
                    f"embedder is {type(mem.embedding_model).__name__}, expected HTTPEmbedder")
            if not isinstance(mem.llm, NullLLM):
                raise RuntimeError(
                    f"llm is {type(mem.llm).__name__}, expected NullLLM")
            _memory = mem
        return _memory


def reset_for_tests() -> None:
    global _memory
    with _lock:
        _memory = None


# --------------------------------------------------------------- operations

def add(*, mem_id: str, text: str, scope: str, project: Optional[str],
        revision: int, lineage_id: str) -> str:
    """Index one APPROVED revision. Returns the mem0 record id.

    infer=False is mandatory: it stores the approved text verbatim instead of
    letting an LLM rewrite or merge it. Raises on failure (caller fails closed).
    """
    res = memory().add(
        [{"role": "user", "content": text}],
        user_id=OWNER,
        infer=False,
        metadata={
            "wm_owner": OWNER,
            "wm_mem_id": mem_id,
            "wm_scope": scope,
            "wm_project": project,
            "wm_revision": revision,
            "wm_lineage_id": lineage_id,
        },
    )
    results = res.get("results") if isinstance(res, dict) else res
    if not results:
        raise RuntimeError("mem0.add returned no record")
    return results[0]["id"]


def search(query: str, scope: str, project: Optional[str],
           limit: int) -> List[Dict[str, Any]]:
    """Return CANDIDATES only: [{mem_id, score}]. SQLite decides the rest.

    The scope/project filter is a retrieval optimisation, never the security
    boundary -- app.store re-checks every candidate.
    """
    res = memory().search(query, user_id=OWNER, limit=limit)
    results = res.get("results") if isinstance(res, dict) else (res or [])
    out: List[Dict[str, Any]] = []
    for item in results:
        meta = item.get("metadata") or {}
        # Foreign / rogue records (no owner marker, or written by something
        # other than this service) are dropped before they are even proposed
        # as candidates.
        if meta.get("wm_owner") != OWNER:
            continue
        if meta.get("wm_scope") != scope:
            continue
        if scope == "project" and meta.get("wm_project") != project:
            continue
        mid = meta.get("wm_mem_id")
        if not mid:
            continue
        out.append({"mem_id": mid, "score": float(item.get("score") or 0.0),
                    "vector_id": item.get("id")})
    return out


def delete_vector(vector_id: str) -> None:
    """Delete one mem0 record. An already-absent record is success, not failure.

    Absence is decided ONLY by the backend's explicit answer: the installed
    mem0 (0.1.118) `Memory.get()` calls `vector_store.get()`, which returns
    None for a missing point and RAISES on a backend/transport failure. A
    transport error therefore propagates out of this function: swallowing it
    (the original B2 defect) made store.delete/reconcile report a successful
    purge during an outage, the retry pointer (vector_id) was cleared, and the
    stale vector survived silently.

    There is deliberately no exception handling around ``get`` or ``delete``.
    A malformed source ID, corrupt point payload, JSON decode failure, timeout,
    or HTTP error must propagate truthfully. Treating any ``ValueError`` as an
    absent point is unsafe: Pydantic validation and JSON decoding errors are
    also ValueError subclasses.
    """
    m = memory()
    existing = m.get(vector_id)
    if existing is None:
        return  # explicitly absent -> idempotent success
    m.delete(vector_id)


def health() -> Dict[str, Any]:
    m = memory()
    return {"collection": COLLECTION, "dims": EMBED_DIMS,
            "vector_store": type(m.vector_store).__name__,
            "embedder": type(m.embedding_model).__name__,
            "llm": type(m.llm).__name__}
