"""Automatic public tunnels: Tailscale Funnel + Cloudflare Tunnel (quick / token / account).

State: ~/.santawork/tunnel.json (0o600). Active public URLs sync into remote_access
(server-auth.json public_url) and ~/.santawork/desktop.json remote_url.
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.request
from pathlib import Path

import remote_access
import svc_common

TS_PATHS = ("/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale",
            "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
            r"C:\Program Files\Tailscale\tailscale.exe")
CF_PATHS = ("~/.local/bin/cloudflared", "/opt/homebrew/bin/cloudflared", "/usr/local/bin/cloudflared",
            "~/.santawork/bin/cloudflared")
TRYCLOUDFLARE_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
FUNNEL_URL_RE = re.compile(r"https://login\.tailscale\.com/f/funnel\S*")
CF_LOGIN_RE = re.compile(r"https://dash\.cloudflare\.com/argotunnel\S*")


def _state_path() -> Path:
    return svc_common.santawork_home() / "tunnel.json"


def _load() -> dict:
    data = svc_common.read_json(_state_path())
    return data if isinstance(data, dict) else {}


def _save(state: dict) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    svc_common.write_json(path, state)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _find_binary(which_name: str, paths: tuple) -> str:
    found = shutil.which(which_name)
    if found:
        return found
    for cand in paths:
        p = Path(cand).expanduser()
        if p.is_file():
            return str(p)
    return ""


def find_tailscale() -> str:
    return _find_binary("tailscale", TS_PATHS)


def find_cloudflared() -> str:
    return _find_binary("cloudflared", CF_PATHS)


def extract_trycloudflare(text: str) -> str:
    m = TRYCLOUDFLARE_RE.search(text or "")
    return m.group(0) if m else ""


def _sync_public_url(url: str) -> None:
    if not url:
        return
    try:
        remote_access.configure({"public_url": url})
    except ValueError:
        return
    desktop = svc_common.santawork_home() / "desktop.json"
    data = svc_common.read_json(desktop)
    if not isinstance(data, dict):
        data = {}
    data["remote_url"] = url
    svc_common.write_json(desktop, data)
    state = _load()
    state["public_url"] = url
    _save(state)


class TunnelManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None      # managed cloudflared Popen
        self._reader = None
        self._quick_url = ""

    # ── Tailscale Funnel ──

    def tailscale_status(self) -> dict:
        binary = find_tailscale()
        out = {"installed": bool(binary), "binary": binary, "backend_state": "", "account": "",
               "dns_name": "", "funnel_url": "", "auth_url": ""}
        if not binary:
            return out
        try:
            raw = subprocess.run([binary, "status", "--json"], capture_output=True, text=True, timeout=10)
            data = json.loads(raw.stdout or "{}")
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            out["error"] = str(e)
            return out
        self_node = data.get("Self") if isinstance(data.get("Self"), dict) else {}
        user = (data.get("User") or {}).get(str(self_node.get("UserID"))) or {}
        out["backend_state"] = str(data.get("BackendState") or "")
        out["account"] = str(user.get("LoginName") or "")
        out["dns_name"] = str(self_node.get("DNSName") or "").rstrip(".")
        out["funnel_url"] = "https://" + out["dns_name"] if out["dns_name"] else ""
        out["auth_url"] = str(data.get("AuthURL") or "")
        return out

    def tailscale_login(self) -> dict:
        binary = find_tailscale()
        if not binary:
            return {"auth_url": "", "error": "tailscale binary not found"}
        try:
            subprocess.Popen([binary, "login"], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            return {"auth_url": "", "error": str(e)}
        deadline = time.time() + 3.0
        auth_url = ""
        while time.time() < deadline:
            info = self.tailscale_status()
            auth_url = info.get("auth_url") or ""
            if auth_url:
                break
            time.sleep(0.3)
        return {"auth_url": auth_url,
                "error": "" if auth_url else "no auth url yet — open the Tailscale app and retry"}

    def start_tailscale(self, port: int) -> dict:
        binary = find_tailscale()
        if not binary:
            raise ValueError("tailscale binary not found")
        state = _load()
        try:
            raw = subprocess.run([binary, "funnel", "--bg", str(int(port))],
                                 capture_output=True, text=True, timeout=12)
        except subprocess.SubprocessError as e:
            state.update(last_error=str(e))
            _save(state)
            raise ValueError(f"tailscale funnel failed: {e}")
        output = (raw.stdout or "") + "\n" + (raw.stderr or "")
        enable = FUNNEL_URL_RE.search(output)
        enable_url = enable.group(0) if enable else ""
        if raw.returncode != 0 or enable_url:
            state.update(enable_url=enable_url,
                         last_error=enable_url or output.strip()[-400:] or f"tailscale funnel exit {raw.returncode}")
            _save(state)
            return {"ok": False, "enable_url": enable_url, "error": state["last_error"]}
        url = self.tailscale_status().get("funnel_url") or ""
        state.update(provider="tailscale", public_url=url, enable_url="", last_error="")
        _save(state)
        _sync_public_url(url)
        return {"ok": True, "public_url": url}

    def stop_tailscale(self) -> dict:
        binary = find_tailscale()
        if not binary:
            return {"ok": False, "error": "tailscale binary not found"}
        try:
            subprocess.run([binary, "funnel", "reset"], capture_output=True, text=True, timeout=12)
        except (OSError, subprocess.SubprocessError) as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True}

    # ── Cloudflare Tunnel ──

    def cloudflare_status(self) -> dict:
        binary = find_cloudflared()
        return {"installed": bool(binary), "binary": binary,
                "account_bound": (Path.home() / ".cloudflared" / "cert.pem").is_file(),
                "quick_url": self._quick_url,
                "running": self._proc is not None and self._proc.poll() is None,
                "pid": getattr(self._proc, "pid", None)}

    def _read_output(self) -> None:
        proc = self._proc
        try:
            for raw in proc.stdout or ():
                line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
                url = extract_trycloudflare(line)
                if url and url != self._quick_url:
                    self._quick_url = url
                    _sync_public_url(url)
        except (OSError, ValueError):
            pass

    def start_cloudflare(self, local_port: int, body: dict | None = None) -> dict:
        body = body if isinstance(body, dict) else {}
        binary = find_cloudflared()
        if not binary:
            raise ValueError("cloudflared binary not found — install it first")
        state = _load()
        mode = str(body.get("cloudflare_mode") or state.get("cloudflare_mode") or "quick")
        if mode == "token":
            token = str(body.get("cloudflare_token") or state.get("cloudflare_token") or "").strip()
            if not token:
                raise ValueError("Zero-Trust token required for token mode")
            state["cloudflare_token"] = token
            argv = [binary, "tunnel", "--no-autoupdate", "run", "--token", token]
        elif mode == "account":
            name = str(body.get("tunnel_name") or state.get("tunnel_name") or "").strip()
            if not name:
                raise ValueError("tunnel_name required for account mode")
            argv = [binary, "tunnel", "--no-autoupdate", "run", name]
        else:
            mode = "quick"
            argv = [binary, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{int(local_port)}"]
        self.stop_cloudflare()
        try:
            self._proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as e:
            raise ValueError(f"cloudflared failed to start: {e}")
        state.update(provider="cloudflare", cloudflare_mode=mode,
                     public_hostname=str(body.get("public_hostname") or state.get("public_url") or ""),
                     last_error="")
        _save(state)
        self._reader = threading.Thread(target=self._read_output, daemon=True)
        self._reader.start()
        return {"ok": True, "mode": mode}

    def cloudflare_login(self) -> dict:
        binary = find_cloudflared()
        if not binary:
            raise ValueError("cloudflared binary not found — install it first")
        try:
            proc = subprocess.Popen([binary, "tunnel", "login"],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as e:
            raise ValueError(f"cloudflared login failed: {e}")
        auth_url = ""
        try:
            out, _ = proc.communicate(timeout=8)
            m = CF_LOGIN_RE.search(out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out))
            if m:
                auth_url = m.group(0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        return {"auth_url": auth_url,
                "account_bound": (Path.home() / ".cloudflared" / "cert.pem").is_file()}

    def stop_cloudflare(self) -> dict:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.SubprocessError:
                proc.kill()
        return {"ok": True}

    def install_cloudflared(self) -> dict:
        system = platform.system().lower()
        machine = platform.machine().lower()
        arch = "arm64" if machine in ("arm64", "aarch64") else "amd64"
        asset = (f"cloudflared-windows-{arch}.exe" if system == "windows"
                 else f"cloudflared-darwin-{arch}.tgz" if system == "darwin"
                 else f"cloudflared-linux-{arch}")
        url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/{asset}"
        dest = Path.home() / ".santawork" / "bin" / ("cloudflared.exe" if system == "windows" else "cloudflared")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        try:
            with urllib.request.urlopen(url, timeout=120) as res, open(tmp, "wb") as fh:
                shutil.copyfileobj(res, fh)
            if asset.endswith(".tgz"):
                with tarfile.open(tmp) as tar:
                    member = next((m for m in tar.getmembers() if Path(m.name).name == "cloudflared"), None)
                    if member is None:
                        raise ValueError("cloudflared binary missing from release archive")
                    src = tar.extractfile(member)
                    with open(dest, "wb") as out:
                        shutil.copyfileobj(src, out)
                tmp.unlink()
            else:
                os.replace(tmp, dest)
        except (OSError, ValueError) as e:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise ValueError(f"cloudflared download failed: {e}")
        dest.chmod(0o755)
        return {"ok": True, "path": str(dest)}

    # ── Unified API ──

    def status(self, local_port: int) -> dict:
        state = _load()
        return {"provider": state.get("provider") or "none",
                "auto_start": bool(state.get("auto_start")),
                "cloudflare_mode": state.get("cloudflare_mode") or "quick",
                "public_hostname": str(state.get("public_hostname") or ""),
                "tunnel_name": str(state.get("tunnel_name") or ""),
                "local_url": f"http://127.0.0.1:{int(local_port)}",
                "public_url": str(state.get("public_url") or ""),
                "enable_url": str(state.get("enable_url") or ""),
                "last_error": str(state.get("last_error") or ""),
                "running": self._proc is not None and self._proc.poll() is None,
                "tailscale": self.tailscale_status(),
                "cloudflare": self.cloudflare_status()}

    def configure(self, body: dict) -> dict:
        body = body if isinstance(body, dict) else {}
        state = _load()
        if "provider" in body:
            provider = str(body["provider"])
            if provider not in ("none", "tailscale", "cloudflare"):
                raise ValueError("provider must be tailscale, cloudflare or none")
            state["provider"] = provider
        if "auto_start" in body:
            if not isinstance(body["auto_start"], bool):
                raise ValueError("auto_start must be a boolean")
            state["auto_start"] = body["auto_start"]
        if "cloudflare_mode" in body:
            mode = str(body["cloudflare_mode"])
            if mode not in ("quick", "token", "account"):
                raise ValueError("cloudflare_mode must be quick, token or account")
            state["cloudflare_mode"] = mode
        for key in ("cloudflare_token", "public_hostname", "tunnel_name"):
            if key in body:
                state[key] = str(body[key] or "")[:2048]
        _save(state)
        return state

    def start(self, local_port: int, body: dict | None = None) -> dict:
        if body:
            self.configure(body)
        state = _load()
        provider = state.get("provider")
        with self._lock:
            if provider == "cloudflare":
                return self.start_cloudflare(local_port, body or {})
            if provider == "tailscale":
                return self.start_tailscale(local_port)
        raise ValueError("no tunnel provider configured")

    def stop(self) -> dict:
        state = _load()
        out = self.stop_cloudflare() if state.get("provider") == "cloudflare" else self.stop_tailscale()
        state = _load()
        state["public_url"] = ""
        _save(state)
        return out

    def auto_start_if_enabled(self, local_port: int) -> dict:
        state = _load()
        if not state.get("auto_start") or state.get("provider") not in ("tailscale", "cloudflare"):
            return {"ok": False, "skipped": True}
        try:
            return self.start(local_port, {})
        except ValueError as e:
            state = _load()
            state["last_error"] = str(e)
            _save(state)
            return {"ok": False, "error": str(e)}

    def shutdown(self) -> None:
        self.stop_cloudflare()


_manager: TunnelManager | None = None
_manager_lock = threading.Lock()


def get_manager() -> TunnelManager:
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = TunnelManager()
        return _manager
