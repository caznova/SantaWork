from __future__ import annotations

import hmac
import ipaddress
import secrets
import threading
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

if __package__:
    from . import svc_common
else:
    import svc_common

_lock = threading.Lock()
COOKIE = "santawork_session"


def _path():
    return svc_common.santawork_home() / "server-auth.json"


def load_auth() -> dict:
    with _lock:
        path = _path()
        data = svc_common.read_json(path)
        if not path.exists():
            data = {"access_token": secrets.token_urlsafe(32), "require_token_remote": True,
                    "allowed_origins": [], "public_url": ""}
            svc_common.write_json(path, data)
        else:
            path.chmod(0o600)
        return data


def forwarded(headers) -> bool:
    return any(name in headers for name in ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host",
                                             "X-Forwarded-Proto", "X-Real-IP", "Tailscale-User-Login",
                                             "CF-Connecting-IP"))


def is_loopback(ip: str, headers) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
        return (getattr(addr, "ipv4_mapped", None) or addr).is_loopback and not forwarded(headers)
    except ValueError:
        return False


def _authority(host):
    try:
        url = urlsplit("//" + host)
        if url.hostname and url.netloc == host and url.username is None and url.password is None:
            return url.hostname.lower(), url.port
    except (TypeError, ValueError):
        pass
    return None


def local_host(host: str | None) -> bool:
    authority = _authority(host)
    return bool(authority and (authority[0] == "localhost" or is_loopback(authority[0], {})))


def _origin(value):
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value):
        return None
    try:
        url = urlsplit(value)
        authority = _authority(url.netloc)
        if (url.scheme in ("http", "https") and authority and url.path in ("", "/")
                and not url.query and not url.fragment):
            host, port = authority
            return url.scheme, host, port if port is not None else (443 if url.scheme == "https" else 80)
    except ValueError:
        pass
    return None


def is_same_origin(origin, host, *, local=True, headers=None, auth=None) -> bool:
    if origin is None:
        return True
    value = _origin(origin)
    if value is None:
        return False
    scheme, name, port = value
    default_port = 443 if scheme == "https" else 80
    if local and not local_host(host):
        return False
    for candidate in (host, (headers or {}).get("X-Forwarded-Host")):
        authority = _authority(candidate)
        if authority and (authority[0], authority[1] if authority[1] is not None else default_port) == (name, port):
            return True
    if local:
        return False
    config = auth or {}
    return value == _origin(config.get("public_url")) or any(
        value == _origin(item) for item in (config.get("allowed_origins") or []))


def bearer(headers) -> str:
    scheme, _, token = headers.get("Authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def matches(candidate, token) -> bool:
    return (isinstance(candidate, str) and isinstance(token, str) and bool(token)
            and hmac.compare_digest(candidate.encode("utf-8"), token.encode("utf-8")))


def session(token: str) -> str:
    return hmac.digest(token.encode(), b"SantaWork dashboard session", "sha256").hex()


def authenticated_cookie(headers, token) -> bool:
    if not isinstance(token, str) or not token:
        return False
    try:
        cookie = SimpleCookie(headers.get("Cookie", "")).get(COOKIE)
    except CookieError:
        return False
    return cookie is not None and matches(cookie.value, session(token))


def status(headers, host, port, config) -> dict:
    authorities = [_authority(headers.get(name)) for name in ("Host", "X-Forwarded-Host")]
    token = config.get("access_token")
    return {"listen_host": host, "listen_port": port, "local_url": svc_common.local_url(host, port),
            "public_url": config.get("public_url", ""),
            "require_token_remote": config.get("require_token_remote") is not False,
            "token_preview": "…" + token[-4:] if isinstance(token, str) and len(token) >= 16 else "",
            "funnel_detected": "Tailscale-User-Login" in headers or any(
                authority and authority[0].endswith(".ts.net") for authority in authorities)}


def configure(body: dict) -> dict:
    load_auth()
    with _lock:
        config = svc_common.read_json(_path())
        for field in ("rotate", "rotate_token", "require_token_remote"):
            if field in body and not isinstance(body[field], bool):
                raise ValueError(f"{field} must be a boolean")
        if body.get("rotate") or body.get("rotate_token"):
            config["access_token"] = secrets.token_urlsafe(32)
        if "public_url" in body:
            if body["public_url"] != "" and not _origin(body["public_url"]):
                raise ValueError("public_url must be an HTTP(S) origin")
            config["public_url"] = body["public_url"]
        if "allowed_origins" in body:
            origins = body["allowed_origins"]
            if not isinstance(origins, list) or not all(_origin(origin) for origin in origins):
                raise ValueError("allowed_origins must be a list of HTTP(S) origins")
            config["allowed_origins"] = origins
        if "require_token_remote" in body:
            config["require_token_remote"] = body["require_token_remote"]
        if body:
            svc_common.write_json(_path(), config)
        return config


LOGIN_PAGE = b'''<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>SantaWork Token Login</title>
<style>
  :root { color-scheme: dark; font: 1rem system-ui; }
  body { background: #111827; color: #f9fafb; display: grid; place-items: center; min-height: 96vh; }
  form { width: min(85vw, 28rem); padding: 1.25rem; }
  input, button { display: block; box-sizing: border-box; width: 100%; padding: .65rem; margin: .6rem 0; font: inherit; }
</style>
<form id="login"><h1>SantaWork Token Login</h1>
  <label for="token">Access token</label><input id="token" type="password" required autocomplete="current-password">
  <button>Sign in</button><p id="status" role="status"></p>
</form>
<script>
  const form = document.getElementById('login');
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    try {
      const res = await fetch('/api/app/auth', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({token: document.getElementById('token').value})});
      if (res.ok) return location.replace('/');
      document.getElementById('status').textContent = 'Sign-in failed. Check the access token.';
    } catch {
      document.getElementById('status').textContent = 'Could not reach SantaWork.';
    }
  });
</script></html>'''
