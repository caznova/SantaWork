#!/bin/bash
set -euo pipefail
cd "$(cd "$(dirname "$0")/.." && pwd)"
set -a; . ./etc/embed.env; set +a
# Interpreter comes from WM_EMBED_PYTHON so the e5 and gemma-2 venvs can be
# swapped without editing this script; default is python3.
PY="${WM_EMBED_PYTHON:-python3}"
exec "$PY" -m uvicorn app.embed_service:app --host 127.0.0.1 --port 19640 --timeout-keep-alive 30 --log-level info
