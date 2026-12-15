"""Mirror lifecycle regressions through the real sync and embedding paths."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

APP_DIR = Path(__file__).resolve().parents[1] / "services" / "code-index" / "app"
spec = importlib.util.spec_from_file_location("codeindex_mirror_gc_app", APP_DIR / "app.py")
app_module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = app_module
spec.loader.exec_module(app_module)


class FakeEmbedder:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()

    def verify(self) -> None:
        self.entered.set()
        assert self.release.wait(10), "test did not release embedding worker"

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * 4 for _ in texts]


class FakeQdrant:
    def ensure_collection(self, name: str) -> None:
        pass

    def delete_by_filter(self, name: str, flt: dict) -> None:
        pass

    def vectors_by_hashes(self, name: str, hashes: list[str]) -> dict:
        return {}

    def upsert(self, name: str, points: list[dict]) -> None:
        pass

    def count(self, name: str, flt: dict | None = None) -> int:
        return 0


@pytest.fixture
def setup(tmp_path, monkeypatch):
    mirror = tmp_path / "mirror" / "scratch-main"
    mirror.mkdir(parents=True)
    secrets = tmp_path / "secrets.json"
    secrets.write_text(json.dumps({"query_token": "query", "admin_token": "admin",
                                   "qdrant_api_key": "fake"}))
    config = tmp_path / "server.json"
    config.write_text(json.dumps({"secrets_file": str(secrets), "projects": [{
        "project_id": "scratch", "worktree_id": "main", "collection": "scratch__main",
        "mirror_dir": str(mirror)}]}))
    monkeypatch.setitem(app_module.Config.resolve.__globals__, "ROOT", tmp_path)
    cfg = app_module.Config.load(config)
    emb = FakeEmbedder()
    apps = []

    def make_app():
        app = app_module.App(cfg, tmp_path, test_emb=emb, test_qd=FakeQdrant())
        apps.append(app)
        return app

    yield make_app, cfg.projects["scratch::main"], emb, tmp_path
    emb.release.set()
    for app in apps:
        wait_workers(app)


def wait_workers(app) -> None:
    with app._embed_guard:
        threads = list(app._embed_threads.values())
    for thread in threads:
        thread.join(10)
        assert not thread.is_alive(), "embedding worker did not exit"


def sync(app, generation: str, *, asynchronous: bool = True) -> dict:
    body = {"project_id": "scratch", "worktree_id": "main", "generation": generation}
    raw = f"def value():\n    return {generation!r}\n".encode()
    digest = hashlib.sha256(raw).hexdigest()
    app.sync_begin(body)
    app.sync_files(dict(body, files=[{"path": "value.py", "sha256": digest,
                                    "content_b64": base64.b64encode(raw).decode()}]))
    return app.sync_commit(dict(body, manifest={"files": {"value.py": digest}},
                                async_embed=asynchronous))


def test_structural_first_reclaims_previous_generation(setup):
    make_app, pr, _, _ = setup
    app = make_app()
    assert sync(app, "A")["status"] == "structural_ready"
    wait_workers(app)
    assert app.state.read(pr)["embedding"]["status"] == "ready"
    assert sync(app, "B")["status"] == "structural_ready"
    wait_workers(app)
    assert app.state.read(pr)["embedding"]["status"] == "ready"
    assert not (pr.mirror_dir / "gen-A").exists()
    assert (pr.mirror_dir / "gen-B" / "value.py").is_file()


def test_running_job_survives_supersession_then_is_collected(setup):
    make_app, pr, emb, _ = setup
    app = make_app()
    emb.release.clear()
    sync(app, "A")
    assert emb.entered.wait(5)
    sync(app, "B")
    sync(app, "C")
    assert app.state.read(pr)["embedding"]["generation"] == "C"
    assert (pr.mirror_dir / "gen-A" / "value.py").is_file()
    assert not (pr.mirror_dir / "gen-B").exists()  # replaced queued job never runs
    emb.release.set()
    wait_workers(app)
    assert not (pr.mirror_dir / "gen-A").exists()
    assert (pr.mirror_dir / "gen-C").is_dir()
    assert app.state.read(pr)["embedding"]["status"] == "ready"


def test_direct_inflight_job_is_pinned_without_scheduler_record(setup):
    make_app, pr, emb, _ = setup
    app = make_app()
    sync(app, "A", asynchronous=False)
    old = app.state.read(pr)["ready_generation"]
    job = dict(old, stage=old["mirror"])
    manifest = {"files": {"value.py": hashlib.sha256(
        (pr.mirror_dir / "gen-A" / "value.py").read_bytes()).hexdigest()}}
    emb.entered.clear()
    emb.release.clear()
    worker = threading.Thread(target=app._run_embed_job, args=(pr, job, manifest))
    worker.start()
    try:
        assert emb.entered.wait(5)
        sync(app, "B")
        assert (pr.mirror_dir / "gen-A").is_dir()
        with app._embed_guard:
            assert all(j["generation"] != "A" for j in app._durable_jobs.values())
    finally:
        emb.release.set()
        worker.join(10)
    assert not worker.is_alive()
    wait_workers(app)
    assert not (pr.mirror_dir / "gen-A").exists()
    assert (pr.mirror_dir / "gen-B").is_dir()


def test_startup_gc_preserves_all_state_references_and_unsafe_entries(setup):
    make_app, pr, _, root = setup
    names = ("gen-ready", "gen-embedding", "gen-job", "gen-served", "gen-old", "notes")
    for name in names:
        (pr.mirror_dir / name).mkdir()
    outside = root / "outside"
    outside.mkdir()
    (outside / "sentinel").write_text("keep")
    (pr.mirror_dir / "gen-link").symlink_to(outside, target_is_directory=True)
    (pr.mirror_dir / "gen-file").write_text("not a directory")
    state_dir = root / "state"
    state_dir.mkdir()
    state = {"ready_generation": {"mirror": str(pr.mirror_dir / "gen-ready")},
             "embedding": {"status": "ready", "mirror": str(pr.mirror_dir / "gen-embedding")},
             "pending": {"jobs": [{"stage": str(pr.mirror_dir / "gen-job")}]},
             "semantic": {"served": {"mirror": str(pr.mirror_dir / "gen-served")}}}
    (state_dir / "scratch__main.json").write_text(json.dumps(state))
    make_app()
    assert not (pr.mirror_dir / "gen-old").exists()
    for name in names:
        if name != "gen-old":
            assert (pr.mirror_dir / name).is_dir()
    assert (pr.mirror_dir / "gen-link").is_symlink()
    assert (outside / "sentinel").read_text() == "keep"
    assert (pr.mirror_dir / "gen-file").is_file()


def test_startup_gc_is_bounded_and_next_publish_drains_backlog(setup, caplog):
    make_app, pr, _, _ = setup
    for i in range(1025):
        (pr.mirror_dir / f"gen-orphan-{i}").mkdir()
    with caplog.at_level("INFO"):
        app = make_app()
    assert len(list(pr.mirror_dir.iterdir())) == 1
    assert "deleted=1024 deferred=1 errors=0" in caplog.text
    sync(app, "A", asynchronous=False)
    assert [p.name for p in pr.mirror_dir.iterdir()] == ["gen-A"]


def test_synchronous_publish_still_reclaims_previous_generation(setup):
    make_app, pr, _, _ = setup
    app = make_app()
    sync(app, "A", asynchronous=False)
    sync(app, "B", asynchronous=False)
    assert not (pr.mirror_dir / "gen-A").exists()
    assert (pr.mirror_dir / "gen-B" / "value.py").is_file()


def test_gc_errors_are_collected_not_raised_into_publish(setup, caplog):
    make_app, pr, _, _ = setup
    app = make_app()
    orphan = pr.mirror_dir / "gen-orphan"
    orphan.mkdir()
    with patch.object(app_module.shutil, "rmtree", side_effect=OSError("denied")):
        result = app._gc_mirrors(pr)
        assert result["deleted"] == 0
        assert len(result["errors"]) == 1
        sync(app, "A", asynchronous=False)
    assert "mirror GC failed" in caplog.text
    assert orphan.exists()
    assert app.state.read(pr)["ready_generation"]["generation"] == "A"


@pytest.mark.parametrize("failure", [RuntimeError("backend down"),
                                     app_module.SemanticCancelled("superseded", 0, 0)])
def test_failed_or_cancelled_superseded_job_releases_snapshot(setup, failure):
    make_app, pr, emb, _ = setup
    app = make_app()
    entered = threading.Event()
    release = threading.Event()
    original_verify = emb.verify

    def fail_first_verify():
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
            raise failure
        original_verify()

    with patch.object(emb, "verify", side_effect=fail_first_verify):
        try:
            sync(app, "A")
            assert entered.wait(5)
            sync(app, "B")
            assert (pr.mirror_dir / "gen-A").exists()
        finally:
            release.set()
        wait_workers(app)
    assert not (pr.mirror_dir / "gen-A").exists()
    assert (pr.mirror_dir / "gen-B").exists()
    assert not app._inflight_mirrors[pr.key]
    assert app.state.read(pr)["embedding"]["status"] == "ready"


def test_gc_refuses_symlinked_project_root_and_corrupt_state(setup):
    make_app, pr, _, root = setup
    app = make_app()
    orphan = pr.mirror_dir / "gen-orphan"
    orphan.mkdir()
    app.state.path(pr).write_text("not json")
    assert app._gc_mirrors(pr)["errors"]
    assert orphan.is_dir()
    app.state.write(pr, {})
    original = pr.mirror_dir
    moved = root / "mirror" / "moved"
    original.rename(moved)
    original.symlink_to(moved, target_is_directory=True)
    assert app._gc_mirrors(pr)["errors"]
    assert (moved / "gen-orphan").is_dir()
    assert original.is_symlink()


def test_gc_requires_project_lock_and_startup_budget_is_observable(setup):
    make_app, pr, _, _ = setup
    app = make_app()
    for name in ("gen-one", "gen-two"):
        (pr.mirror_dir / name).mkdir()
    real_delete = app_module.shutil.rmtree

    def checked_delete(path):
        assert app.state.plock(pr)._is_owned()
        real_delete(path)

    with patch.object(app_module.shutil, "rmtree", side_effect=checked_delete):
        result = app._gc_mirrors(pr, limit=1)
    assert result == {"deleted": 1, "deferred": 1, "errors": []}
    assert app._gc_mirrors(pr)["deleted"] == 1
