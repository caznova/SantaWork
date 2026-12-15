"""One-command join: `agent_bus_provision.py join` / `po-info` / `po-add-host --no-replace` and
`scripts/agent_bus_join.sh`, exercised as REAL subprocesses. The "hub" is a temp HOME prepared by the
real `po-init` (with the repo's real provision script at the default ~/projects/SantaClaude path); the
ssh executable is a stub (SANTA_JOIN_SSH) that drops the ssh options and the destination and runs the
hub command locally with HOME=<hub home>. Key registration is proven with the real
dashboard/agent_bus_store.PostOffice. No real ssh, no launchd, no network beyond loopback."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shlex
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROVISION = ROOT / "scripts" / "agent_bus_provision.py"
JOIN_SH = ROOT / "scripts" / "agent_bus_join.sh"
DASH = ROOT / "dashboard"
if str(DASH) not in sys.path:
    sys.path.insert(0, str(DASH))

import agent_bus_store  # noqa: E402


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _env(home: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in
           ("HOME", "SANTA_JOIN_SSH", "SANTA_HUB", "SANTA_JOIN_NO_LAUNCHD", "SANTA_JOIN_WAIT",
            "SANTA_JOIN_STATUS_URL")}
    env["HOME"] = str(home)
    env.update(extra)
    return env


def write_ssh_stub(path: Path, hub_home: Path, *, exit_code: int | None = None) -> Path:
    """Stand-in for ssh: strip the '-o X' option pairs and the destination, expand a leading ~ in the
    provision path the way the remote login shell would, then exec the rest as the hub user."""
    lines = ["#!/bin/sh", "# stub ssh: drop '-o X' pairs and the destination, run the hub command locally",
             f"HUB={shlex.quote(str(hub_home))}"]
    if exit_code is not None:
        lines.append(f"exit {exit_code}")
    lines += ['while [ "$1" = "-o" ]; do shift 2; done',
              '[ $# -gt 0 ] && shift',
              'prog=$1',
              'shift',
              't=\'~\'',  # an unquoted ~ in a pattern is tilde-expanded by /bin/sh, never matching
              'case ${1-} in "$t"*) first="$HUB${1#"$t"}"; shift; set -- "$first" "$@" ;; esac',
              'exec env HOME="$HUB" "$prog" "$@"']
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class Hub:
    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "hub"
        self.home.mkdir()
        self.dest = "master"  # the stub ignores the destination
        self.port = free_port()
        self.prov("po-init", "--listen", f"127.0.0.1:{self.port}").check_returncode()
        # the default --hub-provision path, as if the repo were cloned at ~/projects/SantaClaude
        repo = self.home / "projects" / "SantaClaude" / "scripts"
        repo.mkdir(parents=True)
        (repo / "agent_bus_provision.py").symlink_to(PROVISION)
        self.ssh = write_ssh_stub(tmp_path / "ssh-stub", self.home)

    def prov(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(PROVISION), *args], input=stdin, capture_output=True,
                              text=True, env=_env(self.home), timeout=120, check=False)

    @property
    def keys(self) -> dict:
        return json.loads((self.home / ".santaclaude" / "agent-bus" / "po-keys.json").read_text())["hosts"]

    def post_office(self, db: Path) -> agent_bus_store.PostOffice:
        return agent_bus_store.PostOffice(db, keys_path=self.home / ".santaclaude" / "agent-bus" / "po-keys.json")


def client_key(client_home: Path) -> str:
    return json.loads((client_home / ".santaclaude" / "agent-bus" / "client.json").read_text())["key"]


def run_join(client_home: Path, ssh: Path, host: str, *extra: str, dest: str = "master",
             env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = _env(client_home, SANTA_JOIN_SSH=str(ssh), **(env_extra or {}))
    cmd = [sys.executable, str(PROVISION), "join", "--host", host, "--hub", dest, *extra]
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120, check=False)


@pytest.fixture
def hub(tmp_path) -> Hub:
    return Hub(tmp_path)


def test_po_info_reports_first_listener_and_fails_without_one(tmp_path, hub):
    r = hub.prov("po-info")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {"po_url": f"http://127.0.0.1:{hub.port}/api/agents/po"}
    empty = tmp_path / "empty"
    empty.mkdir()
    r = subprocess.run([sys.executable, str(PROVISION), "po-info"], capture_output=True, text=True,
                       env=_env(empty), timeout=120, check=False)
    assert r.returncode != 0 and "no po.json" in r.stderr


def test_po_add_host_no_replace_fails_without_writing(tmp_path, hub):
    k1 = secrets.token_urlsafe(32)
    hub.prov("po-add-host", "phone", stdin=k1).check_returncode()
    r = hub.prov("po-add-host", "phone", "--no-replace", stdin=secrets.token_urlsafe(32))
    assert r.returncode == 2 and "already has a key" in r.stderr
    assert hub.keys == {"phone": hashlib.sha256(k1.encode()).hexdigest()}  # nothing written
    k2 = secrets.token_urlsafe(32)  # default behaviour unchanged: replaces
    hub.prov("po-add-host", "phone", stdin=k2).check_returncode()
    assert hub.keys == {"phone": hashlib.sha256(k2.encode()).hexdigest()}


def test_join_success_discovers_po_url_and_registers_key(hub, tmp_path):
    client = tmp_path / "client"
    client.mkdir()
    r = run_join(client, hub.ssh, "phone")
    assert r.returncode == 0, r.stderr
    cfg_path = client / ".santaclaude" / "agent-bus" / "client.json"
    cfg = json.loads(cfg_path.read_text())
    assert cfg["key"] not in r.stdout + r.stderr
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    assert stat.S_IMODE((client / ".santaclaude" / "agent-bus").stat().st_mode) == 0o700
    assert cfg["enabled"] is True and cfg["host"] == "phone" and cfg["accept_requests"] is True
    assert cfg["po_url"] == f"http://127.0.0.1:{hub.port}/api/agents/po"  # discovered via po-info
    assert cfg["dashboard_url"] == "http://127.0.0.1:19888" and cfg["projects_root"] == "~/projects"
    assert hub.keys == {"phone": hashlib.sha256(cfg["key"].encode()).hexdigest()}


def test_joined_key_authenticates_at_the_real_post_office(hub, tmp_path):
    client = tmp_path / "client"
    client.mkdir()
    run_join(client, hub.ssh, "phone").check_returncode()
    key = client_key(client)
    po = hub.post_office(tmp_path / "po.db")
    try:
        assert po.authenticate("Bearer " + key) == "phone"
        assert po.authenticate("Bearer " + secrets.token_urlsafe(32)) is None  # unregistered key
        code, body = po.dispatch("GET", "status", "intruder")
        assert code == 401 and body == {"error": "unauthorized"}
    finally:
        po.close()


def test_rerun_refuses_and_rotate_replaces_the_key_on_both_sides(hub, tmp_path):
    client = tmp_path / "client"
    client.mkdir()
    run_join(client, hub.ssh, "phone").check_returncode()
    cfg_path = client / ".santaclaude" / "agent-bus" / "client.json"
    old_cfg = cfg_path.read_text()
    old_key = client_key(client)
    r = run_join(client, hub.ssh, "phone")
    assert r.returncode != 0 and "already exists" in r.stderr
    assert cfg_path.read_text() == old_cfg and hub.keys["phone"] == hashlib.sha256(old_key.encode()).hexdigest()

    r = run_join(client, hub.ssh, "phone", "--rotate")
    assert r.returncode == 0, r.stderr
    new_key = client_key(client)
    assert new_key != old_key and old_key not in r.stdout + r.stderr and new_key not in r.stdout + r.stderr
    assert hub.keys == {"phone": hashlib.sha256(new_key.encode()).hexdigest()}
    po = hub.post_office(tmp_path / "po.db")
    try:
        assert po.authenticate("Bearer " + new_key) == "phone"
        assert po.authenticate("Bearer " + old_key) is None  # the old key is dead
    finally:
        po.close()


def test_join_refuses_when_hub_already_has_the_host(hub, tmp_path):
    existing = secrets.token_urlsafe(32)
    hub.prov("po-add-host", "phone", stdin=existing).check_returncode()
    client = tmp_path / "client"
    client.mkdir()
    r = run_join(client, hub.ssh, "phone")
    assert r.returncode != 0 and "already has a key" in r.stderr
    assert not (client / ".santaclaude" / "agent-bus" / "client.json").exists()
    assert hub.keys == {"phone": hashlib.sha256(existing.encode()).hexdigest()}  # hub untouched


def test_unreachable_hub_writes_nothing_locally(tmp_path):
    dead = write_ssh_stub(tmp_path / "ssh-dead", tmp_path / "hub", exit_code=255)
    client = tmp_path / "client"
    client.mkdir()
    r = run_join(client, dead, "phone", "--po-url", "http://127.0.0.1:9/api/agents/po")
    assert r.returncode != 0 and "po-add-host" in r.stderr
    assert not (client / ".santaclaude" / "agent-bus" / "client.json").exists()
    r = run_join(client, dead, "phone")  # without --po-url it fails one step earlier, at po-info
    assert r.returncode != 0 and "po-info" in r.stderr
    assert not (client / ".santaclaude" / "agent-bus" / "client.json").exists()


def test_invalid_host_is_refused_before_touching_the_hub(hub, tmp_path):
    client = tmp_path / "client"
    client.mkdir()
    r = run_join(client, hub.ssh, "Big Host", "--po-url", "http://127.0.0.1:9/api/agents/po")
    assert r.returncode != 0 and "host must match" in r.stderr
    assert not (client / ".santaclaude" / "agent-bus").exists() and hub.keys == {}


@pytest.mark.parametrize("status", [
    {"authenticated_mail": True, "delivery_ready": True}, {"authenticated_mail": True}, {},
    {"authenticated_mail": False, "mail_error": "po_capability_missing:handoff"},
    {"authenticated_mail": False, "mail_error": "migration_incomplete"},
    {"authenticated_mail": False, "mail_error": "Missing or invalid independent mail key"},
    {"authenticated_mail": False, "mail_error": "Missing or mismatched PO mail key"},
    {"authenticated_mail": False, "mail_error": "Incompatible PO: authenticated mail readiness unsupported"},
    {"authenticated_mail": False, "mail_error": "mismatched mail key private-signing"},
])
def test_join_requires_proven_mail_readiness(tmp_path, hub, status):
    client = tmp_path / "client"
    client.mkdir()
    response = tmp_path / "status.json"
    response.write_text(json.dumps(dict(status, enabled=True, host="phone", po_reachable=True,
                                        key="private-bearer", mail_key="private-signing")))
    env = _env(client, SANTA_JOIN_SSH=str(hub.ssh), SANTA_JOIN_NO_LAUNCHD="1", SANTA_JOIN_WAIT="0",
               SANTA_JOIN_STATUS_URL=response.as_uri())
    result = subprocess.run([str(JOIN_SH), "phone"], capture_output=True, text=True, env=env, timeout=30)
    output = result.stdout + result.stderr
    config = json.loads((client / ".santaclaude/agent-bus/client.json").read_text())
    assert all(secret not in output for secret in ["private-", config["key"], config["mail_key"]])
    if status.get("delivery_ready"):
        assert result.returncode == 0 and "authenticated_mail=True" in result.stdout
    else:
        assert result.returncode != 0 and "authenticated_mail=False" in result.stderr and "mail_error" in result.stderr
        if status.get("mail_error") and "private-" not in status["mail_error"]:
            assert status["mail_error"] in result.stderr


def test_join_shell_script_joins_then_fails_fast_on_closed_status_port(tmp_path, hub):
    client = tmp_path / "client"
    client.mkdir()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    env_extra = {"SANTA_JOIN_NO_LAUNCHD": "1",
                 "SANTA_JOIN_STATUS_URL": f"http://127.0.0.1:{closed}/api/agents/status",
                 "SANTA_JOIN_WAIT": "2"}
    t0 = time.monotonic()
    r = subprocess.run([str(JOIN_SH), "phone"], capture_output=True, text=True,
                       env=_env(client, SANTA_JOIN_SSH=str(hub.ssh), **env_extra), timeout=120, check=False)
    took = time.monotonic() - t0
    assert r.returncode != 0
    assert hub.keys == {"phone": hashlib.sha256(client_key(client).encode()).hexdigest()}  # the join half worked
    assert took < 20  # failed fast at the status check instead of hanging
    assert "not ready" in r.stderr and f"http://127.0.0.1:{closed}" in r.stderr
    assert not (client / "Library" / "LaunchAgents").exists()  # launchd never touched
    assert "enabled=true po_reachable=true" not in r.stdout  # the dashboard never came up
