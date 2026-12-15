"""Bounded offloading of blocking work.

Everything expensive in this service is synchronous C/IO code: PBKDF2
(120k iterations), the SQLite driver, urllib calls to the embedding service and
the Qdrant HTTP client. Running any of them inline in an `async def` blocks the
single event loop thread and stalls every other in-flight request, including
/healthz. They are therefore executed in Starlette's worker thread pool via
`run_in_threadpool`, behind small semaphores so a burst of requests cannot
open an unbounded number of model/DB calls at once.

Thread affinity note: app.db keeps ONE sqlite3 connection created with
check_same_thread=False and serialises every use through a module-level RLock,
so handing DB work to arbitrary pool threads is safe. Do not add a second
connection without re-checking that invariant.
"""

from __future__ import annotations

import contextlib
import os
from typing import AsyncIterator

import anyio

# Auth is CPU-bound (PBKDF2); keep it well under the thread-pool size so a
# flood of bad credentials cannot starve real work.
_AUTH_LIMIT = int(os.environ.get("WM_AUTH_CONCURRENCY", "8"))
# The embedding model runtime is a single MLX process; more parallel calls
# only queue inside it.
_EMBED_LIMIT = int(os.environ.get("WM_EMBED_CONCURRENCY", "4"))

_auth_sem = anyio.Semaphore(_AUTH_LIMIT)
_embed_sem = anyio.Semaphore(_EMBED_LIMIT)


@contextlib.asynccontextmanager
async def auth_slot() -> AsyncIterator[None]:
    async with _auth_sem:
        yield


@contextlib.asynccontextmanager
async def embed_slot() -> AsyncIterator[None]:
    async with _embed_sem:
        yield


def limits() -> dict:
    return {"auth_concurrency": _AUTH_LIMIT, "embed_concurrency": _EMBED_LIMIT}
