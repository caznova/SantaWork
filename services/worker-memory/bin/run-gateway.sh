#!/bin/bash
set -euo pipefail
cd "$(cd "$(dirname "$0")/.." && pwd)"
set -a; . ./etc/gateway.env; set +a
ready() {
  curl -fsS -m 3 -H "api-key: ${WM_QDRANT_API_KEY}" http://127.0.0.1:16343/readyz >/dev/null 2>&1   && curl -fsS -m 3 http://127.0.0.1:19640/healthz >/dev/null 2>&1
}
for i in $(seq 1 90); do
  ready && break
  sleep 2
  if [ "$i" -eq 90 ]; then echo "backends not ready after 180s" >&2; exit 75; fi
done
PY="${WM_GATEWAY_PYTHON:-python3}"
exec "$PY" -m uvicorn app.main:app --host "${WM_HOST:-127.0.0.1}" --port "${WM_PORT:-19642}" --timeout-keep-alive 30 --limit-concurrency 64 --no-server-header --log-level info
