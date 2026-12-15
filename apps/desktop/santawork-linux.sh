#!/usr/bin/env bash
# SantaWork desktop launcher for Linux (GNOME/KDE/XFCE): tray + Mission Control window.
set -euo pipefail
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
export SANTAWORK_ROOT="${SANTAWORK_ROOT:-$ROOT}"
PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
exec "$PY" "$HERE/santawork_desktop.py" "$@"
