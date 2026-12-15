#!/usr/bin/env python3
"""SantaWork desktop shell for Windows, Linux (and macOS without the Swift app).

Mirrors apps/macos: reads ~/.santawork/desktop.json, attaches to or spawns dashboard/server.py in the
background, shows Mission Control in a native web view (pywebview) with a system tray icon (pystray),
and keeps the server running when the window is closed (close-to-tray). Only "Quit SantaWork" stops it.

    python apps/desktop/santawork_desktop.py [--config PATH] [--headless-tray] [--self-test]
"""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

DEFAULT_PORT = 19898
DEFAULT_HOST = "127.0.0.1"
# Windows process creation flags (subprocess only defines the constants on Windows).
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
LOG_MAX_BYTES = 1_000_000
BACKOFF_MAX = 30.0
STARTUP_TIMEOUT = 30.0

# Loopback only: never route the health probe through an HTTP(S)_PROXY.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------- configuration

def valid_port(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


LEAKY_ENV = ("SANTACLAUDE_ROOT", "SANTA_STUDIO_HOST", "NINEROUTER_URL", "NINEROUTER_KEY")


def santawork_home(env) -> Path:
    return Path(env.get("SANTAWORK_HOME") or (Path.home() / ".santawork"))


def resolve_repo_root(env, configured: str = "") -> Path | None:
    """First directory containing dashboard/server.py: SANTAWORK_ROOT, this file's ancestors, repo_root, ~/projects/SantaWork."""
    candidates = []
    if env.get("SANTAWORK_ROOT"):
        candidates.append(Path(env["SANTAWORK_ROOT"]))
    candidates.extend(Path(__file__).resolve().parents)
    if configured:
        candidates.append(Path(configured))
    candidates.append(Path.home() / "projects" / "SantaWork")
    return next((c for c in candidates if (c / "dashboard" / "server.py").is_file()), None)


def python_for(root: Path | None, os_name: str = os.name) -> str:
    """The checkout's venv interpreter (Scripts\\python.exe on Windows, bin/python elsewhere), else this interpreter."""
    if root is not None:
        venv = root / ".venv" / ("Scripts/python.exe" if os_name == "nt" else "bin/python")
        if venv.is_file():
            return str(venv)
    return sys.executable


def popen_kwargs(os_name: str = os.name) -> dict:
    """Windows: no console window for the child (no cmd.exe pop-up). POSIX: own session, detached from the terminal."""
    if os_name == "nt":
        return {"creationflags": CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


class DesktopConfig:
    """~/.santawork/desktop.json plus SANTAWORK_PORT / SANTAWORK_HOST overrides (same contract as AppConfiguration.swift)."""

    def __init__(self, path: str | Path | None = None, env=None):
        self.env = dict(os.environ if env is None else env)
        self.path = Path(path) if path else santawork_home(self.env) / "desktop.json"
        existing = self._load()
        self.repo_root = resolve_repo_root(self.env, (existing or {}).get("repo_root") or "")
        if existing is None:
            self.stored = self.normalize({"repo_root": str(self.repo_root or "")})
            # Only a missing file is written; an unparseable one is left for the user to inspect.
            if not self.path.exists():
                self.save(self.stored)
        else:
            self.stored = self.normalize(existing)

    @staticmethod
    def normalize(raw: dict) -> dict:
        def text(key):
            return raw.get(key) if isinstance(raw.get(key), str) else ""
        return {
            "port": valid_port(raw.get("port")) or DEFAULT_PORT,
            "host": text("host") or DEFAULT_HOST,
            "remote_url": text("remote_url"),
            "auto_start_server": raw.get("auto_start_server") if isinstance(raw.get("auto_start_server"), bool) else True,
            "repo_root": text("repo_root"),
        }

    def _load(self) -> dict | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def save(self, values: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(values, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)
        self.stored = dict(values)

    @property
    def effective(self) -> dict:
        value = dict(self.stored)
        port = valid_port(self.env.get("SANTAWORK_PORT"))
        if port:
            value["port"] = port
        if self.env.get("SANTAWORK_HOST"):
            value["host"] = self.env["SANTAWORK_HOST"]
        return value

    port = property(lambda self: self.effective["port"])
    host = property(lambda self: self.effective["host"])
    logs_dir = property(lambda self: self.path.parent / "logs")
    # The web view always talks to loopback, even when the server binds 0.0.0.0 for LAN/Funnel.
    dashboard_url = property(lambda self: f"http://127.0.0.1:{self.port}/")

    @property
    def server_command(self) -> list[str]:
        if self.repo_root is None:
            return []
        return [python_for(self.repo_root), str(self.repo_root / "dashboard" / "server.py")]


# ---------------------------------------------------------------- background server

def fetch_json(port: int, path: str, timeout: float = 1.5):
    """(status, parsed JSON or None); status 0 when nothing answers."""
    try:
        with _opener.open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as response:
            body = response.read()
            try:
                return response.status, json.loads(body or b"null")
            except ValueError:
                return response.status, None
    except (OSError, ValueError):
        return 0, None


def is_healthy(port: int, timeout: float = 1.5) -> bool:
    return fetch_json(port, "/api/status", timeout)[0] == 200


def mesh_role(port: int) -> str:
    status, data = fetch_json(port, "/api/mesh/status", 2.0)
    role = str((data or {}).get("role") or (data or {}).get("mode") or "").lower() if status == 200 and isinstance(data, dict) else ""
    if "master" in role or "primary" in role:
        return "Master"
    if "peer" in role or "replica" in role:
        return "Peer"
    return "Standalone"


class BackgroundServerSupervisor:
    """Attach-or-spawn dashboard/server.py, restart on unexpected exit (1s..30s backoff), stop only on quit."""

    def __init__(self, command, port, host=DEFAULT_HOST, log_dir=None, auto_start=True, env=None,
                 os_name=os.name, poll_interval=1.0, startup_timeout=STARTUP_TIMEOUT):
        self.command = list(command)
        self.port, self.host, self.auto_start, self.os_name = port, host, auto_start, os_name
        self.env = dict(os.environ if env is None else env)
        self.log_path = Path(log_dir or santawork_home(self.env) / "logs") / "desktop-server.log"
        self.poll_interval, self.startup_timeout = poll_interval, startup_timeout
        self.state = "idle"  # idle | starting | running | crashed | stopping
        self.process: subprocess.Popen | None = None
        self.attached = False  # answering server was started by somebody else: never killed
        self.restarts = 0
        self._launched_at = 0.0
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.log = logging.getLogger(f"santawork.desktop.server.{id(self)}")
        self.log.propagate = False
        self.log.setLevel(logging.INFO)

    @classmethod
    def from_config(cls, config: DesktopConfig, **kwargs):
        return cls(config.server_command, config.port, config.host, config.logs_dir,
                   config.effective["auto_start_server"], config.env, **kwargs)

    @property
    def pid(self):
        return self.process.pid if self.process else None

    def is_healthy(self) -> bool:
        return is_healthy(self.port)

    def start(self) -> None:
        with self._lock:
            self._stop.clear()
            if self._thread and self._thread.is_alive():
                return
            if self.is_healthy():
                self.attached, self.state = True, "running"
            elif self.auto_start and self.command:
                self._launch()
            self._thread = threading.Thread(target=self._watch, name="santawork-supervisor", daemon=True)
            self._thread.start()

    def wait_until_ready(self, timeout: float = STARTUP_TIMEOUT) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.is_healthy():
                return True
            time.sleep(0.1)
        return False

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        with self._lock:
            proc, self.process = self.process, None
            self.state = "stopping" if proc else self.state
        if proc:
            self._terminate(proc, timeout)
            self.log.info("server stopped (pid %s)", proc.pid)
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)
        self._thread = None
        self.state, self.attached = "idle", False
        for handler in list(self.log.handlers):
            handler.close()
            self.log.removeHandler(handler)

    def restart(self) -> None:
        self.stop()
        self.start()

    # -- internals

    def _ensure_log(self) -> None:
        if not self.log.handlers:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            handler = logging.handlers.RotatingFileHandler(self.log_path, maxBytes=LOG_MAX_BYTES, backupCount=1, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            self.log.addHandler(handler)

    def _launch(self) -> None:
        self._ensure_log()
        env = {k: v for k, v in self.env.items() if k not in LEAKY_ENV}
        env.update({"SANTAWORK_HOME": str(santawork_home(env)), "SANTAWORK_PORT": str(self.port),
                    "SANTA_DASHBOARD_PORT": str(self.port), "SANTAWORK_HOST": self.host, "PYTHONUNBUFFERED": "1"})
        cwd = Path(self.command[-1]).parent.parent if self.command[-1].endswith("server.py") else None
        try:
            proc = subprocess.Popen(self.command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, env=env, cwd=cwd, **popen_kwargs(self.os_name))
        except OSError as exc:
            self.state = "crashed"
            self.log.error("could not start server %s: %s", self.command, exc)
            return
        self.process, self.attached, self.state, self._launched_at = proc, False, "starting", time.monotonic()
        self.log.info("server started pid %s: %s (port %s)", proc.pid, " ".join(self.command), self.port)
        threading.Thread(target=self._pump, args=(proc,), daemon=True).start()

    def _pump(self, proc) -> None:
        for line in proc.stdout:
            self.log.info("%s", line.decode("utf-8", "replace").rstrip())

    @staticmethod
    def _terminate(proc, timeout: float = 5.0) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def _watch(self) -> None:
        backoff = 1.0
        while not self._stop.wait(self.poll_interval):
            with self._lock:
                if self._stop.is_set():
                    return
                proc = self.process
                if proc is None:
                    # Attached (or nothing to run): take over only when the outside server disappears.
                    if self.is_healthy():
                        self.state = "running"
                    elif self.auto_start and self.command:
                        self._launch()
                    continue
                code = proc.poll()
                if code is None:
                    if self.state == "starting":
                        if self.is_healthy():
                            self.state, backoff = "running", 1.0
                        elif time.monotonic() - self._launched_at > self.startup_timeout:
                            self.log.error("no answer on port %s within %ss; killing", self.port, self.startup_timeout)
                            self._terminate(proc)
                    continue
                self.process, self.state = None, "crashed"
                self.restarts += 1
                self.log.error("server exited unexpectedly (code %s); restarting in %.0fs", code, backoff)
            delay, backoff = backoff, min(backoff * 2, BACKOFF_MAX)
            if self._stop.wait(delay):
                return
            with self._lock:
                if not self._stop.is_set() and self.process is None and not self.is_healthy():
                    self._launch()


# ---------------------------------------------------------------- shell

ASSETS = Path(__file__).resolve().parent / "assets"
ICON_PNG = ASSETS / "santawork.png"
ICON_ICO = ASSETS / "santawork.ico"

def copy_to_clipboard(text: str) -> bool:
    """Native clipboard tools, no extra dependency: clip (Windows), pbcopy (macOS), wl-copy / xclip / xsel (Linux)."""
    if not text:
        return False
    if os.name == "nt":
        commands = [["clip"]]
    elif sys.platform == "darwin":
        commands = [["pbcopy"]]
    else:
        commands = [["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]]
    for cmd in commands:
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text.encode("utf-16le" if os.name == "nt" else "utf-8"), check=True, timeout=5,
                               **({"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}))
                return True
            except (OSError, subprocess.SubprocessError):
                continue
    return False


def tray_image():
    from PIL import Image, ImageDraw
    icon_path = ICON_ICO if os.name == "nt" else ICON_PNG
    if icon_path.is_file():
        return Image.open(icon_path).convert("RGBA")
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((4, 4, 60, 60), fill=(200, 30, 45, 255))
    draw.text((26, 22), "S", fill=(255, 255, 255, 255))
    return image


class DesktopShellController:
    """Window / tray / server state machine. Closing the window hides it; only quit_app() stops the server."""

    def __init__(self, config: DesktopConfig, supervisor: BackgroundServerSupervisor | None = None):
        self.config = config
        self.supervisor = supervisor or BackgroundServerSupervisor.from_config(config)
        self.window = None  # pywebview window
        self.icon = None  # pystray icon
        self.window_visible = False
        self.is_quitting = False
        self.tray_available = True  # without a tray, closing the window has to quit (nothing could reopen it)
        self.browser_fallback = False
        self.mesh = "Standalone"

    @property
    def port(self) -> int:
        return self.supervisor.port

    def status_text(self) -> str:
        return f"SantaWork: {self.supervisor.state.title()} (:{self.port})"

    def mesh_text(self) -> str:
        return f"Network: {self.mesh}"

    # -- window contract

    def on_window_close_requested(self, *_args) -> bool:
        """pywebview `closing` handler: False cancels the close. Hides to tray; the server keeps its port."""
        if self.is_quitting:
            return True
        if not self.tray_available:
            self.is_quitting = True
            self.supervisor.stop()
            return True
        self.window_visible = False
        if self.window is not None:
            self.window.hide()
        return False

    def open_dashboard(self, *_args) -> None:
        self.window_visible = True
        if self.window is not None:
            self.window.show()
            self.window.restore()
        elif self.browser_fallback:
            webbrowser.open(self.config.dashboard_url)

    def open_in_browser(self, *_args) -> None:
        webbrowser.open(self.config.dashboard_url)

    def copy_connect_url(self, *_args) -> bool:
        return copy_to_clipboard(f"http://127.0.0.1:{self.port}")

    def copy_remote_url(self, *_args) -> bool:
        return copy_to_clipboard(self.config.stored["remote_url"])

    def restart_server(self, *_args) -> None:
        threading.Thread(target=self.supervisor.restart, daemon=True).start()

    def quit_app(self, *_args) -> None:
        if self.is_quitting and self.supervisor.state == "idle":
            return
        self.is_quitting = True
        self.window_visible = False
        self.supervisor.stop()
        if self.icon is not None:
            self.icon.stop()
        if self.window is not None:
            self.window.destroy()

    def menu_items(self):
        """(label or label-callable, action or None) in tray order."""
        return [
            (lambda *_: self.status_text(), None),
            (lambda *_: self.mesh_text(), None),
            ("Open Mission Control", self.open_dashboard),
            ("Open WebView in Browser", self.open_in_browser),
            ("Copy Mod Connect URL", self.copy_connect_url),
            ("Copy Remote / Funnel URL", self.copy_remote_url),
            ("Restart Background Server", self.restart_server),
            ("Quit SantaWork", self.quit_app),
        ]

    # -- native GUI binding

    def _make_tray(self):
        try:
            import pystray
            image = tray_image()
        except Exception:  # pystray/Pillow missing or no tray backend (headless Linux)
            return None
        items = []
        for label, action in self.menu_items():
            if label == "Open Mission Control":
                items.append(pystray.Menu.SEPARATOR)
            if label == "Quit SantaWork":
                items.append(pystray.Menu.SEPARATOR)
            items.append(pystray.MenuItem(label, action, enabled=action is not None, default=label == "Open Mission Control"))
        return pystray.Icon("SantaWork", image, "SantaWork", pystray.Menu(*items))

    def _poll_mesh(self) -> None:
        while not self.is_quitting:
            self.mesh = mesh_role(self.port)
            if self.icon is not None:
                try:
                    self.icon.update_menu()
                except Exception:
                    pass
            time.sleep(15)

    def run(self, headless_tray: bool = False) -> int:
        if sys.platform.startswith("linux"):
            try:  # WM_CLASS for StartupWMClass=SantaWork in io.santawork.app.desktop
                from gi.repository import GLib
                GLib.set_prgname("SantaWork")
            except Exception:
                pass
        self.supervisor.start()
        webview = None
        if not headless_tray:
            try:
                import webview
            except ImportError:
                print("santawork: pywebview not installed; using the browser + tray (pip install -r apps/desktop/requirements-desktop.txt)", file=sys.stderr)
        self.icon = self._make_tray()
        self.tray_available = self.icon is not None
        threading.Thread(target=self._poll_mesh, daemon=True).start()
        try:
            if webview is not None:
                self.window = webview.create_window("SantaWork", self.config.dashboard_url, width=1280, height=840, min_size=(900, 600))
                self.window.events.closing += self.on_window_close_requested
                self.window_visible = True
                if self.icon is not None:
                    self.icon.run_detached()
                webview.start()  # returns once the window is destroyed (quit_app) or the OS closes us
            else:
                self.browser_fallback = True
                self.supervisor.wait_until_ready()
                self.open_dashboard()
                if self.icon is not None:
                    self.icon.run()  # returns after quit_app() -> icon.stop()
                else:
                    print(f"santawork: no system tray available; serving {self.config.dashboard_url} (Ctrl+C quits)", file=sys.stderr)
                    while not self.is_quitting:
                        time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            self.quit_app()
        return 0


# ---------------------------------------------------------------- headless self-test

FAKE_SERVER = r'''
import http.server, json, os
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.path.split("?")[0] in ("/", "/api/status", "/api/mesh/status")
        body = json.dumps({"ok": ok, "role": "peer"}).encode()
        self.send_response(200 if ok else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, fmt, *args):
        print(fmt % args, flush=True)
port = int(os.environ["SANTAWORK_PORT"])
print("fake santawork server on", port, flush=True)
http.server.ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
'''


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(condition, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return False


def self_test(config_path: str | None = None) -> int:
    failures = 0

    def check(name, ok, detail=""):
        nonlocal failures
        failures += not ok
        print(f"self-test: {'PASS' if ok else 'FAIL'} {name}{'' if ok else f' ({detail})'}", flush=True)

    scratch = Path(tempfile.mkdtemp(prefix="santawork-desktop-self-test-"))
    print(f"self-test: scratch {scratch}")
    try:
        # configuration
        path = Path(config_path) if config_path else scratch / "desktop.json"
        fresh = not path.exists()
        cfg = DesktopConfig(path, env={})
        if fresh:
            check("config-default-file", path.is_file() and cfg.port == DEFAULT_PORT and cfg.host == DEFAULT_HOST
                  and cfg.stored["auto_start_server"] is True and cfg.stored["remote_url"] == "", cfg.stored)
        else:
            check("config-load", valid_port(cfg.port) is not None, cfg.stored)
        over = DesktopConfig(path, env={"SANTAWORK_PORT": "20001", "SANTAWORK_HOST": "0.0.0.0"})
        check("config-env-override", over.port == 20001 and over.host == "0.0.0.0", over.effective)
        check("config-invalid-env-port", DesktopConfig(path, env={"SANTAWORK_PORT": "99999"}).port == cfg.port)
        home = DesktopConfig(env={"SANTAWORK_HOME": str(scratch / "home")})
        check("config-santawork-home", home.path == scratch / "home" / "desktop.json" and home.path.is_file(), home.path)

        # platform spawn details
        root = scratch / "root"
        (root / ".venv" / "Scripts").mkdir(parents=True)
        (root / ".venv" / "bin").mkdir(parents=True)
        (root / ".venv" / "Scripts" / "python.exe").write_text("")
        (root / ".venv" / "bin" / "python").write_text("")
        check("python-windows", python_for(root, "nt").replace("\\", "/").endswith(".venv/Scripts/python.exe"))
        check("python-posix", python_for(root, "posix").replace("\\", "/").endswith(".venv/bin/python"))
        check("python-fallback", python_for(scratch / "missing", "posix") == sys.executable)
        nt = popen_kwargs("nt")
        check("windows-create-no-window", nt.get("creationflags", 0) & CREATE_NO_WINDOW == CREATE_NO_WINDOW, nt)
        check("posix-detached-session", popen_kwargs("posix") == {"start_new_session": True})

        # supervision against a real loopback server
        server = scratch / "fake_server.py"
        server.write_text(FAKE_SERVER, encoding="utf-8")
        port = free_port()
        sup = BackgroundServerSupervisor([sys.executable, str(server)], port, log_dir=scratch / "logs", poll_interval=0.2)
        shell = DesktopShellController(cfg, sup)
        sup.start()
        check("spawn-ready", sup.wait_until_ready(20) and sup.process is not None and not sup.attached, sup.state)
        check("state-running", wait_for(lambda: sup.state == "running", 5), sup.state)
        check("status-menu", shell.status_text() == f"SantaWork: Running (:{port})", shell.status_text())
        check("mesh-role", mesh_role(port) == "Peer")
        other = BackgroundServerSupervisor([sys.executable, str(server)], port, log_dir=scratch / "logs2")
        other.start()
        check("attach-existing", other.attached and other.process is None)
        other.stop()
        check("attach-stop-leaves-server", is_healthy(port))

        shell.window_visible = True
        check("close-to-tray-prevents-close", shell.on_window_close_requested() is False)
        check("close-to-tray-hides-window", shell.window_visible is False and not shell.is_quitting)
        check("close-to-tray-port-open", is_healthy(port) and sup.process.poll() is None)
        shell.open_dashboard()
        check("tray-open-restores-window", shell.window_visible is True)

        first = sup.pid
        sup.process.kill()
        check("crash-auto-restart", wait_for(lambda: sup.pid not in (None, first) and is_healthy(port), 20), (first, sup.pid))
        check("crash-restart-count", sup.restarts >= 1)

        child = sup.process
        shell.quit_app()
        check("quit-stops-server", shell.is_quitting and sup.process is None and child.poll() is not None
              and wait_for(lambda: not is_healthy(port), 5))
        check("server-log", "fake santawork server" in (scratch / "logs" / "desktop-server.log").read_text(encoding="utf-8"))
    finally:
        logging.shutdown()
        shutil.rmtree(scratch, ignore_errors=True)
    print("self-test: OK" if failures == 0 else f"self-test: FAILED ({failures})")
    return 1 if failures else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="santawork-desktop", description="SantaWork desktop shell (tray + background server)")
    parser.add_argument("--config", help="desktop.json path (default: $SANTAWORK_HOME/desktop.json)")
    parser.add_argument("--headless-tray", action="store_true", help="no web view window: tray + browser only")
    parser.add_argument("--self-test", action="store_true", help="headless verification, exits 0 on success")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test(args.config)
    config = DesktopConfig(args.config)
    if not config.server_command:
        print("santawork: no checkout with dashboard/server.py found; set SANTAWORK_ROOT or repo_root", file=sys.stderr)
    return DesktopShellController(config).run(headless_tray=args.headless_tray)


if __name__ == "__main__":
    sys.exit(main())
