"""M7: Windows/Linux desktop shell (apps/desktop), Tauri app (apps/tauri) and the desktop build workflow."""
import configparser
import json
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "desktop"))
import santawork_desktop as sd  # noqa: E402


def test_config_defaults_and_env_overrides(tmp_path):
    path = tmp_path / "desktop.json"
    cfg = sd.DesktopConfig(path, env={})
    stored = json.loads(path.read_text())
    assert stored["port"] == 19898 and stored["host"] == "127.0.0.1"
    assert stored["auto_start_server"] is True and stored["remote_url"] == ""
    assert cfg.dashboard_url == "http://127.0.0.1:19898/"
    over = sd.DesktopConfig(path, env={"SANTAWORK_PORT": "20001", "SANTAWORK_HOST": "0.0.0.0"})
    assert (over.port, over.host) == (20001, "0.0.0.0")
    assert sd.DesktopConfig(path, env={"SANTAWORK_PORT": "0"}).port == 19898
    assert sd.DesktopConfig(env={"SANTAWORK_HOME": str(tmp_path / "h")}).path == tmp_path / "h" / "desktop.json"


def test_windows_spawn_flags_and_python(tmp_path):
    assert sd.popen_kwargs("nt")["creationflags"] & 0x08000000 == 0x08000000
    assert "creationflags" not in sd.popen_kwargs("posix")
    (tmp_path / ".venv" / "Scripts").mkdir(parents=True)
    (tmp_path / ".venv" / "Scripts" / "python.exe").write_text("")
    assert sd.python_for(tmp_path, "nt").replace("\\", "/").endswith(".venv/Scripts/python.exe")
    assert sd.python_for(tmp_path, "posix") == sys.executable


def test_shell_close_to_tray_restart_and_quit(tmp_path):
    server = tmp_path / "fake_server.py"
    server.write_text(sd.FAKE_SERVER)
    port = sd.free_port()
    sup = sd.BackgroundServerSupervisor([sys.executable, str(server)], port, log_dir=tmp_path / "logs", poll_interval=0.2)
    shell = sd.DesktopShellController(sd.DesktopConfig(tmp_path / "desktop.json", env={}), sup)
    try:
        sup.start()
        assert sup.wait_until_ready(20) and not sup.attached
        assert sd.wait_for(lambda: shell.status_text() == f"SantaWork: Running (:{port})", 5)

        shell.window_visible = True
        assert shell.on_window_close_requested() is False
        assert shell.window_visible is False and not shell.is_quitting
        assert sd.is_healthy(port) and sup.process.poll() is None
        shell.open_dashboard()
        assert shell.window_visible is True

        first = sup.pid
        sup.process.kill()
        assert sd.wait_for(lambda: sup.pid not in (None, first) and sd.is_healthy(port), 20)

        child = sup.process
        shell.quit_app()
        assert shell.is_quitting and sup.process is None and child.poll() is not None
        assert sd.wait_for(lambda: not sd.is_healthy(port), 5)
        assert shell.on_window_close_requested() is True
    finally:
        sup.stop()
    labels = [label if isinstance(label, str) else label() for label, _ in shell.menu_items()]
    assert labels[2:] == ["Open Mission Control", "Open WebView in Browser", "Copy Mod Connect URL",
                          "Copy Remote / Funnel URL", "Restart Background Server", "Quit SantaWork"]
    assert labels[1].startswith("Network: ")


def test_self_test_cli():
    result = subprocess.run([sys.executable, str(ROOT / "apps/desktop/santawork_desktop.py"), "--self-test"],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "self-test: OK" in result.stdout


def test_linux_desktop_entry_and_launchers():
    entry = configparser.ConfigParser(interpolation=None)
    entry.optionxform = str
    entry.read(ROOT / "apps/desktop/io.santawork.app.desktop")
    section = entry["Desktop Entry"]
    assert section["StartupWMClass"] == "SantaWork" and section["Type"] == "Application"
    assert "pythonw" in (ROOT / "apps/desktop/santawork-windows.vbs").read_text()
    assert "pythonw" in (ROOT / "apps/desktop/santawork-windows.bat").read_text()
    reqs = (ROOT / "apps/desktop/requirements-desktop.txt").read_text()
    assert all(name in reqs for name in ("pywebview", "pystray", "pillow"))


def test_tauri_project_close_to_tray():
    conf = json.loads((ROOT / "apps/tauri/tauri.conf.json").read_text())
    assert conf["identifier"] and conf["app"]["windows"][0]["label"] == "main"
    assert "19898" in conf["app"]["windows"][0]["url"]
    cargo = (ROOT / "apps/tauri/Cargo.toml").read_text()
    assert 'tauri = { version = "2"' in cargo and "tray-icon" in cargo
    main = (ROOT / "apps/tauri/src/main.rs").read_text()
    for needle in ("TrayIconBuilder", "WindowEvent::CloseRequested", "api.prevent_close()", "window.hide()",
                   "RunEvent::Exit", "0x0800_0000", 'cfg(target_os = "windows")', "dashboard", "server.py",
                   "Open Mission Control", "Open WebView in Browser", "Copy Mod Connect URL",
                   "Restart Background Server", "Quit SantaWork"):
        assert needle in main, needle
    caps = json.loads((ROOT / "apps/tauri/capabilities/default.json").read_text())
    assert "main" in caps["windows"]


def test_build_workflow_matrix():
    wf_path = ROOT / ".github/workflows/build-desktop.yml"
    if not wf_path.exists():
        wf_path = ROOT / "apps/ci/build-desktop.yml"
    wf = yaml.safe_load(wf_path.read_text())
    jobs = wf["jobs"]
    assert jobs["macos"]["runs-on"] == "macos-latest"
    assert jobs["windows"]["runs-on"] == "windows-latest"
    assert jobs["linux"]["runs-on"] == "ubuntu-22.04"
    runs = {name: "\n".join(step.get("run", "") for step in job["steps"]) for name, job in jobs.items()}
    assert "apps/macos/build-app.sh" in runs["macos"] and "--self-test" in runs["macos"]
    assert "python apps/desktop/santawork_desktop.py --self-test" in runs["windows"] and "msi" in runs["windows"]
    assert "python3 apps/desktop/santawork_desktop.py --self-test" in runs["linux"] and "appimage" in runs["linux"]
    assert "libwebkit2gtk-4.1-dev" in runs["linux"] and "libayatana-appindicator3-dev" in runs["linux"]
    for job in jobs.values():
        assert any(step.get("uses", "").startswith("actions/upload-artifact") for step in job["steps"])
