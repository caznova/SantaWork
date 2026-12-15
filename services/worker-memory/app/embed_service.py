"""MLX embedding microservice — loopback only, no auth surface beyond 127.0.0.1.

Why it is a separate process (not a library import in the gateway):
  The gateway must run on the Developer-ID-signed framework python3.10, because
  the macOS Application Firewall on this host drops inbound connections to
  non-allowlisted binaries and we have no sudo to add one. MLX requires 3.11+
  (its 3.10 dependency chain pulls a scipy wheel that fails to dlopen on
  macOS 27). Splitting the runtimes satisfies both constraints and keeps the
  model listener on loopback, as required.

Real model vectors only. No deterministic or demo fallback exists in this file:
  if the model cannot load, requests fail loudly.
"""

from __future__ import annotations

import errno
import hmac
import http.client
import json
import os
import socket
from pathlib import Path
from typing import List, Optional, Tuple

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

from fastapi import FastAPI, Header, HTTPException  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from .embedder import DEVICE, EMBED_DIMS, FAMILY, MODEL_ID, embed_texts  # noqa: E402

SHARED_KEY = os.environ.get("WM_EMBED_KEY", "")
GPU_BROKER_SOCKET = os.environ.get("WM_EMBED_GPU_BROKER_SOCKET", "").strip()
GPU_BROKER_CLIENT = os.environ.get("WM_EMBED_GPU_BROKER_CLIENT", "embed").strip() or "embed"
GPU_BROKER_CONNECT_TIMEOUT_S = float(os.environ.get("WM_EMBED_GPU_BROKER_CONNECT_TIMEOUT_S", "0.5"))
GPU_BROKER_READ_TIMEOUT_S = float(os.environ.get("WM_EMBED_GPU_BROKER_READ_TIMEOUT_S", "65.0"))


class _UnixBrokerHTTP(http.client.HTTPConnection):
    """HTTP over Unix domain socket with distinct connect vs read timeouts."""

    def __init__(self, sock_path: str, connect_timeout: float, read_timeout: float):
        super().__init__("localhost", timeout=read_timeout)
        self._sock_path = sock_path
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self._connect_timeout)
        try:
            sock.connect(self._sock_path)
        except Exception:
            sock.close()
            raise
        sock.settimeout(self._read_timeout)
        self.sock = sock


_CONNECT_FAIL_OPEN_ERRNOS = (errno.ENOENT, errno.ECONNREFUSED, errno.ENOTSOCK, errno.EACCES)


def _gpu_broker_acquire(n_texts: int) -> Tuple[bool, Optional[str], str]:
    """Acquire an optional GPU broker lease.

    Fail-open ONLY when the broker Unix socket is absent/not listening during
    connect (ENOENT/ECONNREFUSED/ENOTSOCK/EACCES). Connect timeouts, read
    timeouts, or mid-flight errors are treated as denied (never silently
    bypass admission control).
    """
    if not GPU_BROKER_SOCKET:
        return True, None, "disabled"

    conn = _UnixBrokerHTTP(
        GPU_BROKER_SOCKET,
        connect_timeout=GPU_BROKER_CONNECT_TIMEOUT_S,
        read_timeout=GPU_BROKER_READ_TIMEOUT_S,
    )
    try:
        try:
            conn.connect()
        except (FileNotFoundError, ConnectionRefusedError):
            return True, None, "fail_open_connect"
        except (TimeoutError, socket.timeout):
            return False, None, "broker_connect_timeout"
        except OSError as exc:
            if exc.errno in _CONNECT_FAIL_OPEN_ERRNOS:
                return True, None, "fail_open_connect"
            return False, None, f"broker_connect_error:{exc.errno}"

        body = json.dumps({
            "client": GPU_BROKER_CLIENT,
            "owner": f"workermem-embed:{os.getpid()}",
            "meta": {"texts": n_texts, "device": DEVICE},
        }).encode("utf-8")
        conn.request("POST", "/acquire", body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        data = json.loads(raw) if raw else {}
        if resp.status == 200 and data.get("granted") and data.get("lease_id"):
            return True, str(data["lease_id"]), "granted"
        return False, None, str(data.get("reason") or f"http_{resp.status}")
    except socket.timeout:
        return False, None, "broker_read_timeout"
    except Exception as exc:
        return False, None, f"broker_error:{type(exc).__name__}"
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _gpu_broker_release(lease_id: Optional[str]) -> None:
    if not lease_id or not GPU_BROKER_SOCKET:
        return
    conn = _UnixBrokerHTTP(GPU_BROKER_SOCKET, connect_timeout=0.5, read_timeout=2.0)
    try:
        conn.connect()
        body = json.dumps({"lease_id": lease_id}).encode("utf-8")
        conn.request("POST", "/release", body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        resp.read()
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass

app = FastAPI(title="worker-memory embed", docs_url=None, redoc_url=None,
              openapi_url=None)


class EmbedIn(BaseModel):
    texts: List[str] = Field(min_length=1, max_length=64)
    kind: str = Field(default="query", pattern="^(query|passage)$")


def model_cache_dir() -> Path:
    """Resolve the offline hub cache without importing Hugging Face or MLX."""
    home = Path(os.environ.get("HF_HOME", "~/.cache/huggingface")).expanduser()
    return Path(os.environ.get("HF_HUB_CACHE", str(home / "hub"))).expanduser()


def model_cache_present(cache: Path) -> bool:
    """Check snapshot file metadata only; broken blob symlinks do not count."""
    snapshots = cache / ("models--" + MODEL_ID.replace("/", "--")) / "snapshots"
    try:
        return any(rev.is_dir() and any(p.is_file() for p in rev.iterdir())
                   for rev in snapshots.iterdir())
    except OSError:
        return False


@app.get("/healthz")
async def healthz():
    cache = model_cache_dir()
    if not model_cache_present(cache):
        return JSONResponse(status_code=503, content={
            "ok": False, "model": MODEL_ID, "family": FAMILY,
            "error": "model cache missing", "cache": str(cache),
        })
    return {"ok": True, "model": MODEL_ID, "family": FAMILY, "dims": EMBED_DIMS}


@app.post("/embed")
def embed(body: EmbedIn, x_embed_key: Optional[str] = Header(default=None)):
    # Sync route (runs in FastAPI's worker threadpool) so blocking MLX inference
    # and optional broker waits never stall /healthz on the asyncio event loop.
    # Defence in depth: loopback bind is the primary control, the key stops
    # another local process from trivially using the model runtime.
    # compare_digest, not ==: the raw key is compared byte-for-byte here (it is
    # not hashed), so a naive comparison leaks a timing oracle for it.
    if SHARED_KEY and not hmac.compare_digest(x_embed_key or "", SHARED_KEY):
        raise HTTPException(401, "unauthorized")
    for t in body.texts:
        if len(t) > 16384:
            raise HTTPException(413, "text too long")
    granted, lease_id, reason = _gpu_broker_acquire(len(body.texts))
    if not granted:
        raise HTTPException(503, f"gpu broker busy: {reason}")
    try:
        vecs = embed_texts(body.texts, kind=body.kind)
    finally:
        _gpu_broker_release(lease_id)
    return {"vectors": [v.tolist() for v in vecs], "dims": EMBED_DIMS,
            "model": MODEL_ID}
