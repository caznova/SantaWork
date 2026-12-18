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
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PORT = 19898
DEFAULT_HOST = "127.0.0.1"
# Windows process creation flags (subprocess only defines the constants on Windows).
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
LOG_MAX_BYTES = 1_000_000
BACKOFF_MAX = 30.0
STARTUP_TIMEOUT = 30.0
ZOOM_LEVELS = (0.5, 0.67, 0.75, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0)
TEXT_SCALE_LEVELS = (0.75, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0)
SECTIONS = (("Overview", "overview"), ("Swarm", "swarm"), ("Chat", "chat"), ("Agents", "agents"),
            ("Model Pools", "pool"), ("Proxy Pool", "proxies"), ("Memory", "memory"), ("Skills", "skills"),
            ("Code Index", "codeindex"), ("Network & Master", "mesh"), ("Settings", "settings"))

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


def normalized_level(value, levels) -> float:
    """Nearest stop in `levels`; anything non-numeric or out of range resets to 1.0 (same as Steps.normalized in apps/macos)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not levels[0] <= value <= levels[-1]:
        return 1.0
    return min(levels, key=lambda level: abs(level - value))


def step_level(value, levels, delta: int) -> float:
    index = levels.index(normalized_level(value, levels)) + delta
    return levels[max(0, min(len(levels) - 1, index))]


def view_script(zoom: float, text_scale: float) -> str:
    """Applies CSS zoom + root text scale and installs (once per page) the Ctrl/Cmd [+Alt] +/-/0 shortcuts.
    Shortcuts call back into window.pywebview.api when present so desktop.json stays the source of truth."""
    # ponytail: text scale = root font-size % + --sw-text-scale; px-sized text ignores it (no native textZoom in WebView2/WebKitGTK).
    return ("(function(z,t,Z,T){var w=window,d=document.documentElement;w.__swView={z:z,t:t};"
            "function apply(){var v=w.__swView;d.style.zoom=v.z===1?'':String(v.z);"
            "d.style.fontSize=v.t===1?'':(v.t*100)+'%';d.style.setProperty('--sw-text-scale',String(v.t));}"
            "apply();if(w.__swKeys)return;w.__swKeys=true;"
            "function step(l,v,s){var i=0;for(var j=0;j<l.length;j++)if(Math.abs(l[j]-v)<Math.abs(l[i]-v))i=j;"
            "return l[Math.max(0,Math.min(l.length-1,i+s))];}"
            "w.addEventListener('keydown',function(e){if(!(e.ctrlKey||e.metaKey))return;var c=e.code;"
            "var s=(c==='Equal'||c==='NumpadAdd')?1:(c==='Minus'||c==='NumpadSubtract')?-1:(c==='Digit0'||c==='Numpad0')?0:null;"
            "if(s===null)return;e.preventDefault();"
            "var n=(e.altKey?['reset_text_size','text_larger','text_smaller']:['reset_zoom','zoom_in','zoom_out'])[s<0?2:s];"
            "var api=w.pywebview&&w.pywebview.api;if(api&&api[n]){api[n]();return;}"
            "var v=w.__swView;if(e.altKey)v.t=s?step(T,v.t,s):1;else v.z=s?step(Z,v.z,s):1;apply();},true);"
            f"}})({zoom},{text_scale},{list(ZOOM_LEVELS)},{list(TEXT_SCALE_LEVELS)});")


def target_dashboard_url(base_url: str, viewed_node_id: str | None, self_node_id: str | None = None, route_hash: str = "") -> str:
    """Loopback URL for the local dashboard (`/`) or a proxied mesh peer (`/mesh-node/<id>/`), keeping the `#/...` route."""
    parts = urllib.parse.urlsplit(base_url)
    node = (viewed_node_id or "").strip()
    path = f"/mesh-node/{urllib.parse.quote(node, safe='._-')}/" if node and node != self_node_id else "/"
    return urllib.parse.urlunsplit((parts.scheme or "http", parts.netloc or f"127.0.0.1:{DEFAULT_PORT}", path, "",
                                    route_hash.strip().lstrip("#")))


def viewed_node_from_url(url: str, self_node_id: str | None = None) -> str | None:
    """Remote node id when the URL path is `/mesh-node/<id>[/...]`, None for the local machine."""
    parts = [p for p in urllib.parse.urlsplit(url or "").path.split("/") if p]
    if len(parts) >= 2 and parts[0] == "mesh-node":
        node = urllib.parse.unquote(parts[1])
        return None if node == self_node_id else node
    return None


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
            "page_zoom": normalized_level(raw.get("page_zoom", 1.0), ZOOM_LEVELS),
            "text_scale": normalized_level(raw.get("text_scale", 1.0), TEXT_SCALE_LEVELS),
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


def role_kind(role) -> str:
    role = str(role or "").lower()
    if "master" in role or "primary" in role:
        return "Master"
    if "peer" in role or "replica" in role:
        return "Peer"
    return "Standalone"


@dataclass
class MeshNode:
    node_id: str
    node_name: str
    role: str  # Master | Peer | Standalone
    is_self: bool = False
    healthy: bool | None = None
    latency_ms: float | None = None


@dataclass
class MeshTopology:
    node_id: str = ""
    node_name: str = ""
    role: str = "Standalone"
    nodes: list = field(default_factory=list)


def parse_mesh(data) -> MeshTopology:
    """/api/mesh/nodes payload, or /api/mesh/status (self + `peers`) when the nodes list is absent."""
    if not isinstance(data, dict):
        return MeshTopology()
    text = lambda d, k: str(d.get(k) or "").strip()  # noqa: E731
    self_id = text(data, "node_id")
    topo = MeshTopology(self_id, text(data, "node_name") or self_id, role_kind(data.get("role") or data.get("mode")))
    raw = data.get("nodes") if isinstance(data.get("nodes"), list) and data.get("nodes") else None
    if raw is None and self_id:
        raw = [{"node_id": self_id, "node_name": topo.node_name, "role": data.get("role") or data.get("mode"), "is_self": True, "healthy": True}]
        master = text(data, "master_node_id")
        for peer in data.get("peers") or []:
            if isinstance(peer, dict) and master and peer.get("node_id") == master:
                peer = {"role": "master", "healthy": data.get("master_healthy"), "latency_ms": data.get("master_latency_ms"), **peer}
            raw.append(peer)
    seen = set()
    for entry in raw or []:
        nid = text(entry, "node_id") if isinstance(entry, dict) else ""
        if not nid or nid in seen:
            continue
        seen.add(nid)
        is_self = entry["is_self"] if isinstance(entry.get("is_self"), bool) else nid == self_id
        latency = entry.get("latency_ms")
        topo.nodes.append(MeshNode(nid, text(entry, "node_name") or nid, role_kind(entry.get("role")), is_self,
                                   True if is_self else entry.get("healthy") if isinstance(entry.get("healthy"), bool) else None,
                                   float(latency) if isinstance(latency, (int, float)) and not isinstance(latency, bool) else None))
    return topo


def mesh_topology(port: int) -> MeshTopology:
    status, data = fetch_json(port, "/api/mesh/nodes", 2.0)
    if status != 200 or not isinstance(data, dict):
        status, data = fetch_json(port, "/api/mesh/status", 2.0)
    return parse_mesh(data if status == 200 else None)


def mesh_role(port: int) -> str:
    return mesh_topology(port).role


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
        self.topology = MeshTopology()
        self.viewed_node: str | None = None  # None = this machine
        self.current_url = self.base_url

    @property
    def port(self) -> int:
        return self.supervisor.port

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def status_text(self) -> str:
        return f"SantaWork: {self.supervisor.state.title()} (:{self.port})"

    def mesh_text(self) -> str:
        return f"Network: {self.mesh}"

    def active_machine_text(self) -> str:
        if self.viewed_node is None:
            return f"Viewing: This Machine{f' ({self.topology.node_name})' if self.topology.node_name else ''}"
        node = next((n for n in self.topology.nodes if n.node_id == self.viewed_node), None)
        return f"Viewing: {node.node_name if node else self.viewed_node}"

    # -- mesh machine switcher / section jump

    def _load(self, url: str) -> str:
        self.current_url = url
        self.viewed_node = viewed_node_from_url(url, self.topology.node_id or None)
        if self.window is not None:
            self.window.load_url(url)
        elif self.browser_fallback:
            webbrowser.open(url)
        self._refresh_menu()
        return url

    def _current_hash(self) -> str:
        url = self.current_url
        if self.window is not None:
            try:
                url = self.window.get_current_url() or url
            except Exception:
                pass
        fragment = urllib.parse.urlsplit(url).fragment
        return f"#{fragment}" if fragment else ""

    def switch_machine(self, node_id: str | None = None) -> str:
        return self._load(target_dashboard_url(self.base_url, node_id, self.topology.node_id or None, self._current_hash()))

    def jump_to(self, tab: str) -> str:
        return self._load(target_dashboard_url(self.base_url, self.viewed_node, self.topology.node_id or None, f"#/{tab}"))

    # -- page zoom / text scale (persisted in desktop.json)

    page_zoom = property(lambda self: self.config.stored.get("page_zoom", 1.0))
    text_scale = property(lambda self: self.config.stored.get("text_scale", 1.0))

    def _set_view(self, key: str, value: float) -> float:
        self.config.save({**self.config.stored, key: value})
        self.apply_view()
        self._refresh_menu()
        return value

    def zoom_in(self, *_args): return self._set_view("page_zoom", step_level(self.page_zoom, ZOOM_LEVELS, 1))
    def zoom_out(self, *_args): return self._set_view("page_zoom", step_level(self.page_zoom, ZOOM_LEVELS, -1))
    def reset_zoom(self, *_args): return self._set_view("page_zoom", 1.0)
    def text_larger(self, *_args): return self._set_view("text_scale", step_level(self.text_scale, TEXT_SCALE_LEVELS, 1))
    def text_smaller(self, *_args): return self._set_view("text_scale", step_level(self.text_scale, TEXT_SCALE_LEVELS, -1))
    def reset_text_size(self, *_args): return self._set_view("text_scale", 1.0)

    def apply_view(self, *_args) -> None:
        if self.window is not None:
            try:
                self.window.evaluate_js(view_script(self.page_zoom, self.text_scale))
            except Exception:  # page still loading; `loaded` re-applies
                pass

    def _on_loaded(self, *_args) -> None:
        try:
            self.current_url = self.window.get_current_url() or self.current_url
            self.viewed_node = viewed_node_from_url(self.current_url, self.topology.node_id or None)
        except Exception:
            pass
        self.apply_view()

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
        webbrowser.open(self.current_url)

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

    def machine_items(self):
        items = []
        for node in self.topology.nodes:
            tag = "[LOCAL]" if node.is_self else "[MASTER]" if node.role == "Master" else "[PEER]"
            extra = "" if node.is_self else " (offline)" if node.healthy is False else \
                f" ({node.latency_ms:.0f} ms)" if node.latency_ms is not None else ""
            active = node.node_id == self.viewed_node or (node.is_self and self.viewed_node is None)
            target = None if node.is_self else node.node_id
            items.append((f"{tag} {node.node_name}{extra}", lambda t=target: self.switch_machine(t), active))
        if not items:
            items.append(("No mesh nodes discovered", None))
        if self.viewed_node is not None:
            items += [("-", None), ("Return to This Machine", lambda: self.switch_machine(None))]
        return items

    def menu_items(self):
        """(label, action | None | [submenu], checked?) in tray order; "-" is a separator. Rebuilt on every update_menu()."""
        return [
            (self.status_text(), None),
            (self.active_machine_text(), None),
            (self.mesh_text(), None),
            ("-", None),
            ("Open Mission Control", self.open_dashboard),
            ("Machines in Network", self.machine_items()),
            ("Jump to Section", [(label, lambda t=tab: self.jump_to(t)) for label, tab in SECTIONS]),
            (f"View & Text Size (Zoom {self.page_zoom:.0%}, Text {self.text_scale:.0%})", [
                ("Zoom In", self.zoom_in), ("Zoom Out", self.zoom_out), ("Actual Size (100%)", self.reset_zoom), ("-", None),
                ("Text Larger", self.text_larger), ("Text Smaller", self.text_smaller),
                ("Actual Text Size (100%)", self.reset_text_size)]),
            ("-", None),
            ("Open WebView in Browser", self.open_in_browser),
            ("Copy Mod Connect URL", self.copy_connect_url),
            ("Copy Remote / Funnel URL", self.copy_remote_url),
            ("Restart Background Server", self.restart_server),
            ("-", None),
            ("Quit SantaWork", self.quit_app),
        ]

    # -- native GUI binding

    @staticmethod
    def _pystray_items(pystray, entries):
        # pystray dispatches by co_argcount, so every callback is wrapped as a zero-arg closure.
        def call(action):
            return lambda: action()

        def fixed(value):
            return lambda _item: value

        items = []
        for label, action, *checked in entries:
            if label == "-":
                items.append(pystray.Menu.SEPARATOR)
            elif isinstance(action, list):
                items.append(pystray.MenuItem(label, pystray.Menu(*DesktopShellController._pystray_items(pystray, action))))
            else:
                items.append(pystray.MenuItem(label, call(action) if action else None, enabled=action is not None,
                                              checked=fixed(True) if checked and checked[0] else None,
                                              default=label == "Open Mission Control"))
        return items

    def _make_tray(self):
        try:
            import pystray
            image = tray_image()
        except Exception:  # pystray/Pillow missing or no tray backend (headless Linux)
            return None
        return pystray.Icon("SantaWork", image, "SantaWork", pystray.Menu(lambda: self._pystray_items(pystray, self.menu_items())))

    def _refresh_menu(self) -> None:
        if self.icon is not None:
            try:
                self.icon.update_menu()
            except Exception:
                pass

    def _poll_mesh(self) -> None:
        while not self.is_quitting:
            self.topology = mesh_topology(self.port)
            self.mesh = self.topology.role
            self._refresh_menu()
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
                self.window = webview.create_window("SantaWork", self.current_url, width=1280, height=840, min_size=(900, 600),
                                                    js_api=ViewApi(self))
                self.window.events.closing += self.on_window_close_requested
                self.window.events.loaded += self._on_loaded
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


class ViewApi:
    """Only the zoom/text-size actions are exposed to page JS (window.pywebview.api), never quit/restart."""

    def __init__(self, shell: DesktopShellController):
        self._shell = shell

    def zoom_in(self): self._shell.zoom_in()
    def zoom_out(self): self._shell.zoom_out()
    def reset_zoom(self): self._shell.reset_zoom()
    def text_larger(self): self._shell.text_larger()
    def text_smaller(self): self._shell.text_smaller()
    def reset_text_size(self): self._shell.reset_text_size()


# ---------------------------------------------------------------- headless self-test

FAKE_SERVER = r'''
import http.server, json, os
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        ok = path in ("/", "/api/status", "/api/mesh/status", "/api/mesh/nodes")
        data = {"ok": ok, "role": "peer"}
        if path == "/api/mesh/nodes":
            data.update(node_id="self-1", node_name="Local Box", nodes=[
                {"node_id": "self-1", "node_name": "Local Box", "role": "peer", "is_self": True, "healthy": True},
                {"node_id": "peer-2", "node_name": "Studio", "role": "master", "is_self": False, "healthy": True, "latency_ms": 12.4},
                {"node_id": "peer-3", "node_name": "Laptop", "role": "peer", "is_self": False, "healthy": False}])
        body = json.dumps(data).encode()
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
        topo = mesh_topology(port)
        check("mesh-nodes-parse", topo.node_id == "self-1" and [(n.node_id, n.role, n.is_self, n.healthy, n.latency_ms) for n in topo.nodes]
              == [("self-1", "Peer", True, True, None), ("peer-2", "Master", False, True, 12.4), ("peer-3", "Peer", False, False, None)], topo)
        status_topo = parse_mesh({"node_id": "a", "role": "peer", "master_node_id": "m", "master_latency_ms": 5,
                                  "peers": [{"node_id": "m", "node_name": "Main"}]})
        check("mesh-status-fallback", [(n.node_id, n.role, n.is_self, n.latency_ms) for n in status_topo.nodes]
              == [("a", "Peer", True, None), ("m", "Master", False, 5.0)], status_topo)
        base = f"http://127.0.0.1:{port}/"
        check("target-url-remote", target_dashboard_url(base, "peer-2", "self-1", "#/swarm") == f"{base}mesh-node/peer-2/#/swarm")
        check("target-url-self", target_dashboard_url(base, "self-1", "self-1", "#/chat") == f"{base}#/chat"
              and target_dashboard_url(base, None) == base)
        check("viewed-node-from-url", viewed_node_from_url(f"{base}mesh-node/peer-2/#/swarm") == "peer-2"
              and viewed_node_from_url(f"{base}mesh-node/self-1/", "self-1") is None and viewed_node_from_url(f"{base}#/swarm") is None)
        shell.topology, shell.current_url = topo, f"{base}#/swarm"
        check("switch-machine-remote", shell.switch_machine("peer-2") == f"{base}mesh-node/peer-2/#/swarm" and shell.viewed_node == "peer-2",
              shell.current_url)
        check("jump-to-section", shell.jump_to("memory") == f"{base}mesh-node/peer-2/#/memory", shell.current_url)
        labels = [entry[0] for entry in shell.machine_items()]
        check("tray-machines", labels[:3] == ["[LOCAL] Local Box", "[MASTER] Studio (12 ms)", "[PEER] Laptop (offline)"]
              and labels[-1] == "Return to This Machine" and shell.machine_items()[1][2] is True, labels)
        check("switch-machine-return", shell.switch_machine(None) == f"{base}#/memory" and shell.viewed_node is None, shell.current_url)
        top = [entry[0] for entry in shell.menu_items()]
        check("tray-submenus", {"Machines in Network", "Jump to Section", "Quit SantaWork"} <= set(top)
              and any(label.startswith("View & Text Size") for label in top), top)

        stored = lambda: json.loads(cfg.path.read_text(encoding="utf-8"))  # noqa: E731
        check("zoom-in-persist", shell.zoom_in() == 1.1 and stored()["page_zoom"] == 1.1, stored())
        shell.zoom_out(), shell.zoom_out()
        check("zoom-out-persist", stored()["page_zoom"] == 0.9 and DesktopConfig(cfg.path, env={}).stored["page_zoom"] == 0.9, stored())
        check("text-larger-persist", shell.text_larger() == 1.1 and stored()["text_scale"] == 1.1, stored())
        shell.text_smaller(), shell.text_smaller()
        check("text-smaller-persist", stored()["text_scale"] == 0.9, stored())
        shell.reset_zoom(), shell.reset_text_size()
        check("view-reset", stored()["page_zoom"] == 1.0 and stored()["text_scale"] == 1.0, stored())
        check("zoom-clamp", step_level(2.0, ZOOM_LEVELS, 1) == 2.0 and step_level(0.75, TEXT_SCALE_LEVELS, -1) == 0.75
              and normalized_level("x", ZOOM_LEVELS) == 1.0 and normalized_level(0.68, ZOOM_LEVELS) == 0.67)
        check("view-script", "d.style.zoom" in view_script(1.25, 1.1) and "(1.25,1.1," in view_script(1.25, 1.1))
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
