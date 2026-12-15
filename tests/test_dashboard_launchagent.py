"""The HTTP dashboard must not be starved by launchd's Background QoS.

On a loaded Mac, Background left Python runnable at priority 4 for minutes
before it could compile server.py and bind the port. Pin the deployed plist,
not a copy of its configuration in a test double.
"""
from __future__ import annotations

import plistlib
from pathlib import Path


PLIST = Path(__file__).resolve().parents[1] / "scripts" / "io.santaclaude.dashboard.plist"


def test_dashboard_launchagent_is_interactive() -> None:
    config = plistlib.loads(PLIST.read_bytes())
    assert config["Label"] == "io.santaclaude.dashboard"
    assert config["ProcessType"] == "Interactive"
    assert not config.get("LowPriorityIO", False)
    assert config.get("Nice", 0) == 0


def test_dashboard_launchagent_runs_main_checkout() -> None:
    config = plistlib.loads(PLIST.read_bytes())
    root = Path("/Users/alice/projects/SantaClaude")
    assert config["ProgramArguments"] == ["/usr/bin/python3", str(root / "dashboard" / "server.py")]
    assert config["WorkingDirectory"] == str(root)
    assert config["RunAtLoad"] is True
    assert config["KeepAlive"] == {"SuccessfulExit": False}
    assert config["ThrottleInterval"] >= 10
