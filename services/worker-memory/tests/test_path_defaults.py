"""Exercise real path defaults without opening databases or reading credentials."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("root_state", ["unset", "empty", "override"])
@pytest.mark.parametrize("db_override", [None, "explicit", ""])
def test_service_path_defaults(tmp_path, monkeypatch, root_state, db_override):
    monkeypatch.delenv("WM_ROOT", raising=False)
    expected_root = ROOT
    if root_state != "unset":
        value = str(tmp_path / "service") if root_state == "override" else ""
        monkeypatch.setenv("WM_ROOT", value)
        if value:
            expected_root = Path(value)
    for name in ("WM_DB_PATH", "WM_MEM0_HISTORY_DB"):
        monkeypatch.delenv(name, raising=False)
        if db_override is not None:
            value = str(tmp_path / f"{name}.db") if db_override else ""
            monkeypatch.setenv(name, value)

    # A child keeps reloads from resetting another test's live module state.
    result = subprocess.run(
        [sys.executable, "-c", '''
import importlib
import importlib.util
import os
from pathlib import Path
import sys
from unittest.mock import patch

if importlib.util.find_spec("app.paths") is not None:
    importlib.reload(importlib.import_module("app.paths"))
from app import bootstrap, db, mem0_engine
for module in (db, mem0_engine, bootstrap):
    importlib.reload(module)
root = Path(sys.argv[1])
for name, actual, relative in (
    ("WM_DB_PATH", db.DB_PATH, "var/authority.db"),
    ("WM_MEM0_HISTORY_DB", mem0_engine.HISTORY_DB, "var/mem0_history.db"),
):
    assert actual == os.environ.get(name, str(root / relative)), (name, actual)
    assert str(Path.home() / "services/worker-memory") not in actual
if mem0_engine.HISTORY_DB:
    assert mem0_engine._build_config().history_db_path == mem0_engine.HISTORY_DB

# Stop before any key file is opened; exercise main's default and CLI override.
for args, expected in (([], root / "etc/admin.key"), (["custom/admin.key"], Path("custom/admin.key"))):
    with patch.object(sys, "argv", ["bootstrap", *args]), patch.object(db, "tx"), \\
         patch.object(os, "makedirs"), patch.object(os, "open", side_effect=OSError("probe")) as opened:
        try:
            bootstrap.main()
        except OSError as exc:
            assert str(exc) == "probe"
        else:
            raise AssertionError("bootstrap unexpectedly completed")
        assert Path(opened.call_args.args[0]) == expected
''', str(expected_root)],
        cwd=ROOT, env=os.environ.copy(), capture_output=True, text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
