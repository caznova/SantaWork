#!/bin/bash
set -u
export CODEINDEX_ROOT="${CODEINDEX_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"
export CODEINDEX_HOST="${CODEINDEX_HOST:-127.0.0.1}"
export CODEINDEX_PORT="${CODEINDEX_PORT:-19631}"
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
export PYTHONUNBUFFERED=1
export CODEINDEX_LSP_CONFIG="${CODEINDEX_LSP_CONFIG:-$CODEINDEX_ROOT/etc/lsp-operator.json}"
mkdir -p "$CODEINDEX_ROOT/logs" "$CODEINDEX_ROOT/mirror"
cd "$CODEINDEX_ROOT/app"
exec "${PYTHON:-python3}" "$CODEINDEX_ROOT/app/app.py"
