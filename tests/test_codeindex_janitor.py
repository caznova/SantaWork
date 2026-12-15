"""Tests for the daily retrieval janitor: the real janitor and the real
purge client code over real HTTP — only the code-index service side and
the filesystem are faked (tmp dirs, tmp plist). The janitor must send
dry_run=false through the in-service endpoint resolved from the
service's real bind config (bin/run-server.sh, not loopback), validate
the 200 schema, treat ONLY never-published refusals as warnings (any
other refusal or per-collection error fails the run), treat a client
timeout as "possibly still running" (fail-closed read-only verification,
never re-issue a concurrent purge), trim the Ollama logs in place
without losing bytes written during the trim, keep the trim running
when the purge fails, guard itself with the flock, never leak an
invalid token, and write status.json on success and failure."""
from __future__ import annotations

import fcntl
import gzip
import importlib.util
import json
import os
import plistlib
import subprocess
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

APP_DIR = Path(__file__).resolve().parents[1] / "services" / "code-index" / "app"
REPO = Path(__file__).resolve().parents[1]

spec = importlib.util.spec_from_file_location(
    "codeindex_janitor", APP_DIR / "janitor.py")
janitor = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = janitor
spec.loader.exec_module(janitor)

TOKEN = "super-secret-janitor-token-do-not-print"
MB = 1024 * 1024


class FakeCodeIndex:
    """Fake service: records every POST (body + auth header) and answers
    with canned JSON. `responses` entries are consumed in order; the last
    one repeats. `delay` stalls every response to trigger client timeouts."""

    def __init__(self, responses: List[Dict[str, Any]], status: int = 200,
                 delay: float = 0.0, raw: Optional[bytes] = None) -> None:
        self.responses = responses
        self.status = status
        self.delay = delay
        self.raw = raw
        self.requests: List[Dict[str, Any]] = []
        handler = self._handler()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def _handler(self):
        rec = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):    # silence test noise
                pass

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                rec.requests.append({"path": self.path, "body": body,
                                     "auth": self.headers.get("Authorization", "")})
                if rec.delay:
                    import time
                    time.sleep(rec.delay)
                try:
                    if rec.raw is not None:
                        data, code = rec.raw, rec.status
                    else:
                        resp = (rec.responses.pop(0)
                                if len(rec.responses) > 1 else rec.responses[0])
                        data, code = json.dumps(resp).encode("utf-8"), rec.status
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass        # client (timeout test) is already gone

        return Handler

    def apply_posts(self) -> List[Dict[str, Any]]:
        return [r for r in self.requests if r["body"].get("dry_run") is False]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def env(tmp_path):
    """server.json (under etc/, mirroring the repo layout so the
    bin/run-server.sh bind-config derivation applies) pointing at a
    secrets_file with the admin token, an Ollama-style launchd plist,
    and a janitor state dir — all in tmp."""
    secrets = tmp_path / "private" / "secrets.json"
    secrets.parent.mkdir()
    secrets.write_text(json.dumps({
        "qdrant_api_key": "q" * 64, "query_token": "u" * 64,
        "admin_token": TOKEN}), encoding="utf-8")
    server_json = tmp_path / "etc" / "server.json"
    server_json.parent.mkdir()
    server_json.write_text(json.dumps({
        "port": 19631,
        "qdrant_url": "http://127.0.0.1:1",   # must never be contacted
        "secrets_file": str(secrets),
        "projects": [
            {"project_id": "alpha", "worktree_id": "main",
             "collection": "alpha__main"},
            {"project_id": "no-project", "worktree_id": "main",
             "collection": "no_project__main"},
        ]}), encoding="utf-8")
    out_log = tmp_path / "logs" / "ollama.out.log"
    err_log = tmp_path / "logs" / "ollama.err.log"
    out_log.parent.mkdir()
    out_log.write_bytes(b"")
    err_log.write_bytes(b"")
    plist = tmp_path / "io.santawork.retrieval.ollama.plist"
    plist.write_bytes(plistlib.dumps({
        "Label": "io.santawork.retrieval.ollama",
        "StandardOutPath": str(out_log),
        "StandardErrorPath": str(err_log)}))
    return {"tmp": tmp_path, "server_json": server_json, "plist": plist,
            "out_log": out_log, "err_log": err_log,
            "state": tmp_path / "state"}


def run_janitor(env: Dict[str, Any], svc_url: Optional[str],
                extra: List[str]) -> int:
    argv = ["--server-json", str(env["server_json"]),
            "--ollama-plist", str(env["plist"]),
            "--state-dir", str(env["state"])]
    if svc_url:
        argv += ["--url", svc_url]
    argv += extra
    return janitor.main(argv)


def load_status(env: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads((env["state"] / "status.json").read_text(encoding="utf-8"))


def purged_alpha() -> Dict[str, Any]:
    return {"project_id": "alpha", "worktree_id": "main",
            "collection": "alpha__main", "status": "purged",
            "serving": "G1", "stale": {"G0-OLD": 10, "G0-OLDER": 3},
            "deleted_points": 13, "patched": True}


def refused_noproject() -> Dict[str, Any]:
    # The exact refusal reason the real server reports for a project with
    # no semantic head yet (app.py::_purge_stale_one).
    return {"project_id": "no-project", "worktree_id": "main",
            "collection": "no_project__main", "status": "refused",
            "reason": "semantic head unknown (never published)"}


# ---------------------------------------------------------------- purge


def test_purge_posts_dry_run_false_and_records_generations(env, capsys):
    svc = FakeCodeIndex([{"dry_run": False, "projects": [
        purged_alpha(), refused_noproject()]}])
    try:
        code = run_janitor(env, svc.url, [])
    finally:
        svc.close()
    assert code == 0
    assert len(svc.requests) == 1, svc.requests
    req = svc.requests[0]
    assert req["path"] == "/api/v1/admin/purge_stale"
    assert req["body"] == {"dry_run": False}
    assert req["auth"] == f"Bearer {TOKEN}"
    assert "q" * 64 not in json.dumps(svc.requests)

    status = load_status(env)
    assert status["ok"] is True
    rec = status["steps"]["purge"]["collections"][0]
    assert rec["kept_generation"] == "G1"
    assert rec["deleted_generations"] == ["G0-OLD", "G0-OLDER"]
    assert rec["stale_points_before"] == 13
    assert rec["deleted_points"] == 13
    assert rec["stale_points_after"] == 0
    # a never-published project is a warning, not an error
    ref = status["steps"]["purge"]["refused"][0]
    assert ref["collection"] == "no_project__main"
    assert status["steps"]["purge"]["collection_errors"] == []
    assert status["warnings"], "refusal must be surfaced as a warning"
    assert not status["errors"]
    out = capsys.readouterr().out
    assert TOKEN not in out and TOKEN not in (env["state"] / "status.json").read_text()


def test_all_refused_is_ok_with_warnings(env):
    svc = FakeCodeIndex([{"dry_run": False, "projects": [refused_noproject()]}])
    try:
        code = run_janitor(env, svc.url, [])
    finally:
        svc.close()
    assert code == 0
    status = load_status(env)
    assert status["ok"] is True
    assert status["steps"]["purge"]["collections"] == []
    assert len(status["steps"]["purge"]["refused"]) == 1
    assert not status["errors"]


def test_http_error_fails_run_and_writes_status(env, capsys):
    svc = FakeCodeIndex([], status=500, raw=b'{"error": "boom"}')
    try:
        code = run_janitor(env, svc.url, [])
    finally:
        svc.close()
    assert code == 1
    status = load_status(env)
    assert status["ok"] is False
    assert status["steps"]["purge"]["status"] == "http_error"
    assert "HTTP 500" in status["steps"]["purge"]["error"]
    assert status["errors"]
    assert TOKEN not in capsys.readouterr().out


def test_unreachable_service_fails_run(env):
    code = run_janitor(env, "http://127.0.0.1:1", [])
    assert code == 1
    status = load_status(env)
    assert status["ok"] is False
    assert status["steps"]["purge"]["status"] == "unreachable"


def test_missing_config_fails_and_writes_status(env):
    env["server_json"].unlink()
    code = run_janitor(env, None, [])
    assert code == 1
    status = load_status(env)
    assert status["ok"] is False
    assert any("server config" in e for e in status["errors"])


def test_timeout_is_still_running_verified_readonly(env):
    # apply POST stalls past the client timeout; the server "keeps
    # deleting"; the first dry_run poll then confirms zero stale points.
    svc = FakeCodeIndex([
        {"dry_run": False, "projects": [purged_alpha()]},
        {"dry_run": True, "projects": [
            {"project_id": "alpha", "worktree_id": "main",
             "collection": "alpha__main", "status": "dry_run",
             "serving": "G1", "stale": {}},
            refused_noproject()]},
    ], delay=0.6)
    try:
        code = run_janitor(env, svc.url, [
            "--purge-timeout", "0.3", "--poll-interval", "0",
            "--verify-polls", "3"])
    finally:
        svc.close()
    assert code == 0
    assert len(svc.apply_posts()) == 1, \
        "a timed-out purge must never be re-issued"
    assert svc.requests[-1]["body"] == {"dry_run": True}
    status = load_status(env)
    purge = status["steps"]["purge"]
    assert purge["status"] == "timeout_possibly_still_running"
    assert purge["verified_after_timeout"] is True
    assert status["ok"] is True


def test_timeout_with_stale_still_reported_fails_without_reissue(env):
    svc = FakeCodeIndex([
        {"dry_run": False, "projects": [purged_alpha()]},
        {"dry_run": True, "projects": [
            {"project_id": "alpha", "worktree_id": "main",
             "collection": "alpha__main", "status": "dry_run",
             "serving": "G1", "stale": {"G0-OLD": 5}}]},
    ], delay=0.6)
    try:
        code = run_janitor(env, svc.url, [
            "--purge-timeout", "0.3", "--poll-interval", "0",
            "--verify-polls", "2"])
    finally:
        svc.close()
    assert code == 1
    assert len(svc.apply_posts()) == 1, \
        "stale still reported: still exactly one apply POST, no concurrent purge"
    status = load_status(env)
    purge = status["steps"]["purge"]
    assert purge["status"] == "timeout_unverified"
    assert purge["ok"] is False
    assert status["ok"] is False
    assert status["errors"], "unverified timeout must be an error"


# ---------------------------------------------------------------- log trim


def write_big_log(path: Path) -> bytes:
    data = b"A" * MB + b"B" * (MB // 2) + b"C" * (MB // 2)   # 2 MB
    path.write_bytes(data)
    return data


def test_log_trim_archives_tail_truncates_in_place_and_rotates(env):
    data_out = write_big_log(env["out_log"])
    data_err = write_big_log(env["err_log"])
    archives = env["state"] / "ollama-archives"
    archives.mkdir(parents=True)
    old_names = []
    for i in range(7):                       # 7 pre-existing archives
        name = f"ollama.err.log.20250101T0000{i}.gz"
        with gzip.open(archives / name, "wb") as g:
            g.write(b"old")
        old_names.append(name)

    svc = FakeCodeIndex([{"dry_run": False, "projects": [refused_noproject()]}])
    hold_out = os.open(str(env["out_log"]), os.O_WRONLY | os.O_APPEND)
    try:
        code = run_janitor(env, svc.url, [
            "--cap-mb", "1", "--tail-mb", "0.5"])
        # the launchd-style O_APPEND holder must survive the trim and keep
        # writing at the new (zero) EOF — the file was truncated in place
        os.write(hold_out, b"after-trim")
    finally:
        os.close(hold_out)
        svc.close()
    assert code == 0

    assert env["out_log"].read_bytes() == b"after-trim"
    assert env["err_log"].stat().st_size == 0

    new_err = sorted(archives.glob("ollama.err.log.*.gz"))
    assert len(new_err) == 7, "archives must rotate to the newest 7"
    assert old_names[0] not in {p.name for p in new_err}, \
        "oldest pre-existing archive must be removed"
    newest = new_err[-1]
    with gzip.open(newest, "rb") as g:
        assert g.read() == data_err[-(MB // 2):], \
            "archive must hold exactly the last 0.5 MB of the log"

    new_out = sorted(archives.glob("ollama.out.log.*.gz"))
    assert len(new_out) == 1
    with gzip.open(new_out[0], "rb") as g:
        assert g.read() == data_out[-(MB // 2):]

    status = load_status(env)
    trim = status["steps"]["log_trim"]
    assert trim["ok"] is True
    by_path = {f["path"]: f for f in trim["files"]}
    assert by_path[str(env["out_log"])]["action"] == "trimmed"
    assert by_path[str(env["out_log"])]["archived_bytes"] == MB // 2


def test_log_trim_noop_under_cap(env):
    env["out_log"].write_bytes(b"tiny log line\n")
    env["err_log"].write_bytes(b"tiny err line\n")
    svc = FakeCodeIndex([{"dry_run": False, "projects": [refused_noproject()]}])
    try:
        code = run_janitor(env, svc.url, ["--cap-mb", "1"])
    finally:
        svc.close()
    assert code == 0
    assert env["out_log"].read_bytes() == b"tiny log line\n"
    assert env["err_log"].read_bytes() == b"tiny err line\n"
    trim = load_status(env)["steps"]["log_trim"]
    assert trim["ok"] is True
    assert all(f["action"] == "noop" for f in trim["files"])
    assert not (env["state"] / "ollama-archives").exists()


def test_log_trim_missing_log_file_is_warning_not_failure(env):
    env["err_log"].unlink()
    svc = FakeCodeIndex([{"dry_run": False, "projects": [refused_noproject()]}])
    try:
        code = run_janitor(env, svc.url, ["--cap-mb", "1"])
    finally:
        svc.close()
    assert code == 0
    trim = load_status(env)["steps"]["log_trim"]
    assert trim["ok"] is True
    rec = {f["path"]: f for f in trim["files"]}[str(env["err_log"])]
    assert rec["action"] == "missing"


# ---------------------------------------------------------------- lock


def test_lock_blocks_concurrent_run_without_touching_status(env):
    lock_path = env["state"] / "janitor.lock"
    env["state"].mkdir(parents=True)
    holder = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code = run_janitor(env, None, [])
    finally:
        os.close(holder)
    assert code == 0, "a busy lock is not a failure"
    assert not (env["state"] / "status.json").exists(), \
        "the second instance must not touch the status file"


def test_status_file_layout_for_doctor(env):
    svc = FakeCodeIndex([{"dry_run": False, "projects": [refused_noproject()]}])
    try:
        run_janitor(env, svc.url, [])
    finally:
        svc.close()
    status = load_status(env)
    for key in ("last_run", "ok", "steps", "warnings", "errors"):
        assert key in status
    assert "purge" in status["steps"] and "log_trim" in status["steps"]


# ---------------------------------------------------------------- plist template


def test_launchd_template_daily_0430_with_placeholders():
    config = plistlib.loads(
        (REPO / "scripts" / "launchd"
         / "io.santaclaude.codeindex.janitor.plist").read_bytes())
    assert config["Label"] == "io.santaclaude.codeindex.janitor"
    assert config["StartCalendarInterval"] == {"Hour": 4, "Minute": 30}
    assert config["RunAtLoad"] is False
    args = config["ProgramArguments"]
    assert args[0] == "/usr/bin/python3"
    assert args[1] == "__REPO__/services/code-index/app/janitor.py"
    assert any("__REPO__/services/code-index/etc/server.json" in a
               for a in args)
    assert "__REPO__" in config["WorkingDirectory"]
    for key in ("StandardOutPath", "StandardErrorPath"):
        assert "__HOME__/Library/Logs/santaclaude/" in config[key]
    assert janitor.LABEL == config["Label"]


# ------------------------------------------------- MF-1: purge URL target


def test_bind_url_resolution_uses_run_server_host_not_loopback(tmp_path):
    """The URL must come from the bind config the SERVICE reads at startup
    (bin/run-server.sh CODEINDEX_HOST/CODEINDEX_PORT), not loopback."""
    etc = tmp_path / "etc"
    etc.mkdir()
    server_json = etc / "server.json"
    server_json.write_text(json.dumps({"port": 19631}), encoding="utf-8")
    launcher = tmp_path / "bin" / "run-server.sh"
    launcher.parent.mkdir()
    launcher.write_text(
        "#!/bin/bash\nset -u\n"
        "export CODEINDEX_ROOT=/x\n"
        "export CODEINDEX_HOST=198.51.100.10\n"
        "export CODEINDEX_PORT=19631\n"
        "exec python app.py\n", encoding="utf-8")
    args = janitor.parse_args(["--server-json", str(server_json)])
    cfg = janitor.load_server_config(server_json)
    bind = janitor.resolve_service_base(args, cfg)
    assert bind["url"] == "http://198.51.100.10:19631"
    assert "127.0.0.1" not in bind["url"], \
        "remote host listener is the tailscale IP, never loopback"
    assert "run-server.sh" in bind["source"]
    # a bind-all host is dialed as loopback (bind-all always covers it)
    launcher.write_text("export CODEINDEX_HOST=0.0.0.0\n"
                        "export CODEINDEX_PORT=19631\n", encoding="utf-8")
    assert janitor.resolve_service_base(args, cfg)["url"] == \
        "http://127.0.0.1:19631"
    # an explicit --url override still wins
    args_url = janitor.parse_args(["--server-json", str(server_json),
                                   "--url", "http://example.invalid:9"])
    assert janitor.resolve_service_base(args_url, cfg)["url"] == \
        "http://example.invalid:9"


def test_purge_url_comes_from_run_server_bind_config(env, monkeypatch):
    """End-to-end through main(): with the launcher pointing at the fake
    service and server.json's client port pointing nowhere, the purge must
    still reach the launcher's bind target."""
    for var in ("CODEINDEX_URL", "CODEINDEX_HOST", "CODEINDEX_PORT"):
        monkeypatch.delenv(var, raising=False)
    svc = FakeCodeIndex([{"dry_run": False, "projects": [refused_noproject()]}])
    expected = f"http://127.0.0.1:{svc.server.server_port}"
    launcher = env["tmp"] / "bin" / "run-server.sh"
    launcher.parent.mkdir()
    launcher.write_text(
        "#!/bin/bash\nset -u\n"
        "export CODEINDEX_ROOT=/x\n"
        "export CODEINDEX_HOST=127.0.0.1\n"
        f"export CODEINDEX_PORT={svc.server.server_port}\n"
        "exec python app.py\n", encoding="utf-8")
    cfg = json.loads(env["server_json"].read_text(encoding="utf-8"))
    cfg["port"] = 1          # old default target: deliberately unreachable
    env["server_json"].write_text(json.dumps(cfg), encoding="utf-8")
    try:
        code = run_janitor(env, None, [])
    finally:
        svc.close()
    assert code == 0, "the purge must target the launcher's bind config"
    assert len(svc.apply_posts()) == 1, svc.requests
    purge = load_status(env)["steps"]["purge"]
    assert purge["service_url"] == expected
    assert "run-server.sh" in purge["bind_source"]


# --------------------------------------- MF-2: service-doctor integration


DOCTOR_ENTRY = (REPO / "services" / "code-index" / "etc" / "service-doctor"
                / "codeindex-janitor.json")
INSTALLER = REPO / "scripts" / "install-codeindex-janitor.sh"


def test_service_doctor_entry_shipped_and_valid():
    cfg = json.loads(DOCTOR_ENTRY.read_text(encoding="utf-8"))
    assert cfg["launchd"] == "io.santaclaude.codeindex.janitor"
    assert cfg["fails_before_repair"] >= 1
    assert cfg["repair"] == {"kind": "none"}, \
        "never kick-start a destructive purge into re-running"
    probes = {p["type"]: p for p in cfg["probes"]}
    exit_probe = probes["launchd_last_exit"]
    assert exit_probe["label"] == "io.santaclaude.codeindex.janitor"
    assert datetime.fromisoformat(exit_probe["first_run_due"])
    assert exit_probe["first_run_grace_s"] >= 1800
    fa = probes["file_age"]
    assert fa["max_age_s"] >= 25 * 3600, "missed daily run must alert"
    assert fa["path"].endswith(
        "services/code-index/var/janitor/status.json")


def _run_installer(tmp_path, doctor_loaded: bool, extra: List[str]):
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    stub = stub_dir / "launchctl"
    stub.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> \"{tmp_path}/launchctl.log\"\n"
        f"case \"$1\" in print) exit {0 if doctor_loaded else 1};; esac\n"
        "exit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    home = tmp_path / "home"
    run_env = dict(os.environ)
    run_env["PATH"] = f"{stub_dir}:{run_env.get('PATH', '')}"
    run_env["HOME"] = str(home)
    proc = subprocess.run(["/bin/sh", str(INSTALLER), *extra], env=run_env,
                          capture_output=True, text=True, timeout=120)
    log = tmp_path / "launchctl.log"
    return proc, home, (log.read_text(encoding="utf-8") if log.exists()
                        else "")


def test_installer_fails_without_loaded_doctor_monitor(tmp_path):
    proc, home, ctl_log = _run_installer(tmp_path, doctor_loaded=False,
                                         extra=[])
    assert proc.returncode != 0, \
        "an unmonitored install must fail the installer"
    assert "doctor-codeindex-janitor" in proc.stderr
    assert "install.py hosts/remote.json --only codeindex-janitor" \
        in proc.stderr, "the exact service-doctor steps must be printed"
    plist = home / "Library" / "LaunchAgents" / \
        "io.santaclaude.codeindex.janitor.plist"
    assert plist.exists()
    plist_text = plist.read_text(encoding="utf-8")
    assert "__REPO__" not in plist_text and "__HOME__" not in plist_text
    assert f"bootstrap gui/{os.getuid()}" in ctl_log
    assert plistlib.loads(plist.read_bytes())["Label"] == \
        "io.santaclaude.codeindex.janitor"


def test_installer_passes_with_doctor_monitor_loaded(tmp_path):
    proc, home, ctl_log = _run_installer(tmp_path, doctor_loaded=True,
                                         extra=[])
    assert proc.returncode == 0, proc.stderr
    assert "installed and loaded" in proc.stdout


def test_installer_skip_doctor_flag_bypasses_check(tmp_path):
    proc, home, ctl_log = _run_installer(tmp_path, doctor_loaded=False,
                                         extra=["--skip-doctor"])
    assert proc.returncode == 0, proc.stderr
    assert "SKIPPED" in proc.stdout


def test_installer_rejects_unknown_option(tmp_path):
    proc, _, _ = _run_installer(tmp_path, doctor_loaded=True,
                                extra=["--wat"])
    assert proc.returncode == 2


def test_installer_rerun_is_idempotent_and_gate_is_reachable(tmp_path):
    # first run: installs and passes the doctor gate
    proc, home, ctl_log = _run_installer(tmp_path, doctor_loaded=True,
                                         extra=[])
    assert proc.returncode == 0, proc.stderr
    # second run: identical plist must NOT hit the refuse-overwrite path,
    # so a failed doctor gate can be fixed and the installer re-run
    proc2, _, ctl_log2 = _run_installer(tmp_path, doctor_loaded=True,
                                        extra=[])
    assert proc2.returncode == 0, proc2.stderr
    assert "already installed (identical)" in proc2.stdout
    assert "wrote " not in proc2.stdout, "must not rewrite the plist"


def test_installer_refuses_to_clobber_modified_plist(tmp_path):
    proc, home, _ = _run_installer(tmp_path, doctor_loaded=True, extra=[])
    assert proc.returncode == 0, proc.stderr
    plist = home / "Library" / "LaunchAgents" / \
        "io.santaclaude.codeindex.janitor.plist"
    plist.write_text(plist.read_text(encoding="utf-8").replace("4", "5"),
                     encoding="utf-8")
    proc2, _, _ = _run_installer(tmp_path, doctor_loaded=True, extra=[])
    assert proc2.returncode != 0, "a modified plist must never be clobbered"
    assert "Refusing to overwrite" in proc2.stderr


# ----------------------------- MF-3: per-collection outcome classification


def test_unreadable_state_refusal_fails_run(env):
    svc = FakeCodeIndex([{"dry_run": False, "projects": [
        purged_alpha(),
        {"project_id": "beta", "worktree_id": "main",
         "collection": "beta__main", "status": "refused",
         "reason": "cannot read state: OSError: state.json vanished"}]}])
    try:
        code = run_janitor(env, svc.url, [])
    finally:
        svc.close()
    assert code == 1, "an unreadable-state refusal is a failure, not a warning"
    status = load_status(env)
    assert status["ok"] is False
    purge = status["steps"]["purge"]
    assert purge["status"] == "collection_failures"
    assert purge["ok"] is False
    assert [e["collection"] for e in purge["collection_errors"]] == \
        ["beta__main"]
    assert "cannot read state" in purge["error"]
    assert purge["collections"][0]["collection"] == "alpha__main", \
        "the healthy collection is still recorded"
    assert status["errors"]


def test_collection_error_fails_run(env):
    svc = FakeCodeIndex([{"dry_run": False, "projects": [
        purged_alpha(),
        {"project_id": "beta", "worktree_id": "main",
         "collection": "beta__main", "status": "error",
         "deleted_points": 3, "patched": False,
         "reason": "QdrantError: delete_by_filter failed"}]}])
    try:
        code = run_janitor(env, svc.url, [])
    finally:
        svc.close()
    assert code == 1, "a partial delete / failed PATCH must fail the run"
    status = load_status(env)
    assert status["ok"] is False
    purge = status["steps"]["purge"]
    assert purge["status"] == "collection_failures"
    assert purge["collection_errors"][0]["status"] == "error"
    assert "delete_by_filter" in purge["error"]
    assert status["errors"]


def test_timeout_verification_fails_when_collection_unreadable(env):
    # apply POST stalls; polls show one clean collection plus one
    # unreadable (refused) collection — the clean one must NOT certify
    # the run: verification fails closed.
    svc = FakeCodeIndex([
        {"dry_run": False, "projects": [purged_alpha()]},
        {"dry_run": True, "projects": [
            {"project_id": "alpha", "worktree_id": "main",
             "collection": "alpha__main", "status": "dry_run",
             "serving": "G1", "stale": {}},
            {"project_id": "beta", "worktree_id": "main",
             "collection": "beta__main", "status": "refused",
             "reason": "cannot enumerate generations: "
                       "QdrantError: facet failed"}]},
    ], delay=0.6)
    try:
        code = run_janitor(env, svc.url, [
            "--purge-timeout", "0.3", "--poll-interval", "0",
            "--verify-polls", "2", "--poll-timeout", "5"])
    finally:
        svc.close()
    assert code == 1
    assert len(svc.apply_posts()) == 1, "never re-issue a timed-out purge"
    status = load_status(env)
    purge = status["steps"]["purge"]
    assert purge["status"] == "timeout_unverified"
    assert purge["verified_after_timeout"] is False
    assert "beta__main" in purge["verify_note"]
    assert status["ok"] is False


# ------------------------------------- MF-4: success response schema gate


def test_empty_200_body_is_invalid_response(env):
    svc = FakeCodeIndex([], raw=b"")     # client decodes empty 200 as {}
    try:
        code = run_janitor(env, svc.url, [])
    finally:
        svc.close()
    assert code == 1
    purge = load_status(env)["steps"]["purge"]
    assert purge["status"] == "invalid_response"
    assert "dry_run" in purge["error"]
    assert purge["collections"] == []


def test_success_without_projects_is_invalid_response(env):
    svc = FakeCodeIndex([], raw=json.dumps(
        {"dry_run": False, "refused": 0}).encode("utf-8"))
    try:
        code = run_janitor(env, svc.url, [])
    finally:
        svc.close()
    assert code == 1
    purge = load_status(env)["steps"]["purge"]
    assert purge["status"] == "invalid_response"
    assert "projects" in purge["error"]


def test_success_without_explicit_dry_run_false_is_invalid(env):
    for body in ({"projects": [purged_alpha()]},
                 {"dry_run": None, "projects": [purged_alpha()]},
                 {"dry_run": True, "projects": [purged_alpha()]}):
        svc = FakeCodeIndex([], raw=json.dumps(body).encode("utf-8"))
        try:
            code = run_janitor(env, svc.url, [])
        finally:
            svc.close()
        assert code == 1, f"body without dry_run=false must fail: {body}"
        assert load_status(env)["steps"]["purge"]["status"] == \
            "invalid_response"


def test_project_entry_without_status_is_invalid_response(env):
    svc = FakeCodeIndex([], raw=json.dumps(
        {"dry_run": False,
         "projects": [{"collection": "x", "stale": {}}]}).encode("utf-8"))
    try:
        code = run_janitor(env, svc.url, [])
    finally:
        svc.close()
    assert code == 1
    assert load_status(env)["steps"]["purge"]["status"] == "invalid_response"


def test_wellformed_apply_response_is_accepted(env):
    svc = FakeCodeIndex([], raw=json.dumps(
        {"dry_run": False, "projects": [purged_alpha(), refused_noproject()],
         "refused": 1}).encode("utf-8"))
    try:
        code = run_janitor(env, svc.url, [])
    finally:
        svc.close()
    assert code == 0
    status = load_status(env)
    assert status["ok"] is True
    assert status["steps"]["purge"]["status"] == "purged"


# ----------------------------------------------- MF-5: token hygiene

BAD_TOKEN = "tok-abc\nINJECTED-NEWLINE-TAIL"


def test_validate_token_strips_and_rejects_unsafe_values():
    assert janitor.validate_token("  abc123  ") == "abc123"
    with pytest.raises(janitor.ConfigError) as ei:
        janitor.validate_token(BAD_TOKEN)
    msg = str(ei.value)
    assert "tok-abc" not in msg and "INJECTED" not in msg
    assert "admin token rejected" in msg
    for bad in ("", "   ", None, "has space", "tab\there", 42):
        with pytest.raises(janitor.ConfigError):
            janitor.validate_token(bad)


def test_newline_token_rejected_without_leaking(env, capsys, monkeypatch):
    monkeypatch.delenv("CODEINDEX_URL", raising=False)
    (env["tmp"] / "private" / "secrets.json").write_text(
        json.dumps({"admin_token": BAD_TOKEN}), encoding="utf-8")
    svc = FakeCodeIndex([{"dry_run": False, "projects": [purged_alpha()]}])
    try:
        code = run_janitor(env, svc.url, [])
    finally:
        svc.close()
    assert code == 1
    assert svc.requests == [], "an invalid token must never reach the wire"
    captured = capsys.readouterr()
    status_text = (env["state"] / "status.json").read_text(encoding="utf-8")
    for needle in ("tok-abc", "INJECTED-NEWLINE-TAIL", "Bearer"):
        assert needle not in status_text, f"{needle!r} leaked into status.json"
        assert needle not in captured.out, f"{needle!r} leaked into stdout"
        assert needle not in captured.err, f"{needle!r} leaked into stderr"
    status = json.loads(status_text)
    assert status["ok"] is False
    errors = json.dumps(status["errors"])
    assert "admin token rejected" in errors
    assert "tok-abc" not in errors
    # step isolation: the trim still ran despite the config failure
    assert status["steps"]["log_trim"]["ok"] is True


# ----------------------------------- MF-6: lossless trim under live writes


def test_log_trim_archives_bytes_written_during_trim(env):
    head = b"H" * 300
    env["err_log"].write_bytes(head)
    late = b"LATE-WRITE-DURING-TRIM\n"
    fd = os.open(str(env["err_log"]), os.O_WRONLY | os.O_APPEND)

    def inject_write():
        os.write(fd, late)      # lands past the snapshot, before truncate

    try:
        rec = janitor.trim_one_log(env["err_log"], cap_bytes=100,
                                   tail_bytes=200,
                                   archive_dir=env["state"] / "ollama-archives",
                                   keep=7, before_catchup=inject_write)
    finally:
        os.close(fd)
    assert rec["ok"] is True and rec["action"] == "trimmed"
    assert rec["late_bytes_saved"] == len(late)
    assert env["err_log"].stat().st_size == 0, "truncated in place"
    with gzip.open(rec["archive"], "rb") as g:
        archived = g.read()
    assert archived == b"H" * 200 + late, \
        "bytes written during the trim must be in the archive, not lost"


# --------------------------- should-fix: steps isolated (trim always runs)


def test_config_failure_does_not_skip_log_trim(env):
    env["err_log"].write_bytes(b"E" * (2 * MB))
    env["server_json"].unlink()
    code = run_janitor(env, None, ["--cap-mb", "1", "--tail-mb", "1"])
    assert code == 1
    status = load_status(env)
    assert status["ok"] is False
    assert status["steps"]["purge"]["status"] == "config_error"
    trim = status["steps"]["log_trim"]
    assert trim["ok"] is True and trim["status"] == "trimmed"
    archives = list((env["state"] / "ollama-archives")
                    .glob("ollama.err.log.*.gz"))
    assert archives, "the trim must run despite the purge config failure"
    assert env["err_log"].stat().st_size == 0
