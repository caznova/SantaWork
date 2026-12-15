#!/bin/bash
set -euo pipefail
cd "$(cd "$(dirname "$0")/.." && pwd)"
export QDRANT__TELEMETRY_DISABLED=true
exec ./bin/qdrant --config-path ./etc/qdrant.yaml
