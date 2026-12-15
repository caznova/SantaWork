"""macOS native app (apps/macos -> SantaWork.app): bundle build, Info.plist, codesign, headless --self-test lifecycle."""
import http.server
import json
import os
import pathlib
import plistlib
import shutil
import subprocess
import sys
import threading

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
MACOS = ROOT / "apps" / "macos"
APP = MACOS / "dist" / "SantaWork.app"
BIN = APP / "Contents" / "MacOS" / "SantaWork"
REQUIRED_CHECKS = {
    "config-defaults", "config-env-overrides", "config-roundtrip", "config-corrupt-file-kept",
    "repo-root-env-venv-python", "url-status", "url-dashboard", "close-policy",
    "spawn-child", "probe-ready", "log-captured", "close-to-tray-keeps-server",
    "crash-detected", "auto-restart", "quit-stops-server", "stop-idempotent",
    "attach-no-spawn", "attach-stop-keeps-external", "autostart-off-idle",
}

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("swift") is None, reason="requires macOS + Swift toolchain"
)


@pytest.fixture(scope="module")
def app():
    if not BIN.exists():
        subprocess.run(["bash", str(MACOS / "build-app.sh")], check=True, capture_output=True, text=True, timeout=900)
    return APP


def test_info_plist(app):
    with open(app / "Contents" / "Info.plist", "rb") as handle:
        info = plistlib.load(handle)
    assert info["CFBundleExecutable"] == "SantaWork" and BIN.is_file()
    assert info["CFBundlePackageType"] == "APPL"
    assert info["CFBundleIconFile"] == "AppIcon"
    assert (app / "Contents" / "Resources" / "AppIcon.icns").is_file()
    # Launches as .regular (window + Dock icon); close-to-tray switches to .accessory at runtime.
    assert info["LSUIElement"] is False


def test_codesign(app):
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True, capture_output=True)


def test_build_outputs_are_ignored():
    result = subprocess.run(
        ["git", "check-ignore", "apps/macos/.build/release", "apps/macos/dist/SantaWork.app"],
        cwd=ROOT, check=True, capture_output=True, text=True,
    )
    assert set(result.stdout.split()) == {"apps/macos/.build/release", "apps/macos/dist/SantaWork.app"}


class _Mock(http.server.BaseHTTPRequestHandler):
    """Stand-in for an already running dashboard/server.py (any GET -> 200)."""

    def do_GET(self):
        body = b'{"status":"ok","mock":"pytest"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_self_test(app, tmp_path):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Mock)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = tmp_path / "home" / ".santawork" / "desktop.json"
    env = {key: value for key, value in os.environ.items() if not key.startswith("SANTAWORK_")}
    env["HOME"] = str(tmp_path / "home")  # isolated from the real ~/.santawork
    try:
        result = subprocess.run(
            [str(BIN), "--self-test", "--config", str(config), "--attach", str(server.server_address[1])],
            capture_output=True, text=True, timeout=180, env=env,
        )
    finally:
        server.shutdown()

    assert result.returncode == 0, f"self-test failed:\n{result.stdout}\n{result.stderr}"
    assert "self-test: OK" in result.stdout and "FAIL" not in result.stdout
    passed = {line.split()[1] for line in result.stdout.splitlines() if line.startswith("PASS ")}
    assert REQUIRED_CHECKS <= passed, f"missing checks: {sorted(REQUIRED_CHECKS - passed)}"
    # Defaults were created inside the isolated config dir; the real home is untouched.
    assert json.loads(config.read_text())["port"] == 19898
