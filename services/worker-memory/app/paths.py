"""Service-local defaults that follow the checkout, not a retired home path."""
from __future__ import annotations

import os
from pathlib import Path

SERVICE_ROOT = Path(os.environ.get("WM_ROOT") or Path(__file__).resolve().parents[1])
