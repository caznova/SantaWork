#!/usr/bin/env bash
set -euo pipefail

# dev-dashboard.sh - Foreground launcher for SantaWork Mission Control Dashboard
# Strictly binds to 127.0.0.1 (loopback only)
# Port configurable via SANTAWORK_PORT (default 19898)

export SANTAWORK_PORT="${SANTAWORK_PORT:-${SANTA_DASHBOARD_PORT:-19898}}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

cd "$PROJECT_ROOT"

echo "Starting SantaWork dev dashboard on 127.0.0.1:${SANTAWORK_PORT}..."

exec python3 - <<'EOF'
import os, sys, socketserver

from dashboard.server import SantaDashboardHandler

port = int(os.environ["SANTAWORK_PORT"])
host = "127.0.0.1"

socketserver.TCPServer.allow_reuse_address = True
with socketserver.TCPServer((host, port), SantaDashboardHandler) as httpd:
    print(f"🎅 SantaWork Dev Dashboard listening on http://{host}:{port}")
    sys.stdout.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nDev dashboard stopped.")
EOF
