"""Regression tests for the in-service admin purge_stale endpoint.

Drives the REAL App.purge_stale through the REAL HTTP Handler (auth and
routing included); fakes sit only at the Qdrant/Ollama boundaries. Covers
the review's must-fix items:
  #2 semantic-head READ ERROR -> refuse (never fall back to ready_generation)
  #3 unreadable state file    -> refuse (never an empty protected set)
  #4 stale-deletion TOCTOU    -> impossible: the whole operation runs under
     the same per-project lock the publish path takes before any upsert.
"""
from __future__ import annotations

import http.client
import importlib.util
import json
import sqlite3
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1] / "services" / "code-index" / "app"
spec = importlib.util.spec_from_file_location(
    "codeindex_purge_stale_app", APP_DIR / "app.py")
app_module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = app_module
spec.loader.exec_module(app_module)

# Reuse the real sync helpers / embedder double from the sibling suite.
from test_codeindex_generation_purge import (  # noqa: E402
    BIG_TEXT, ScriptedEmbedder, sync, wait_workers)


# --------------------------------------------------------------------------
# Qdrant boundary double: real filter semantics, facet/count/delete/patch
# --------------------------------------------------------------------------
class EndpointQdrant:
    def __init__(self) -> None:
        self.points: dict[str, dict[str, dict]] = {}
        self.deletes: list[tuple[str, dict]] = []
        self.patches: list[tuple[str, dict]] = []
        self.facet_entered = threading.Event()
        self._facet_release = threading.Event()
        self._facet_release.set()

    # -- filter semantics (same as RecordingQdrant) ------------------------
    @staticmethod
    def _match(payload: dict, cond: dict) -> bool:
        match = cond.get("match") or {}
        value = payload.get(cond.get("key"))
        if "value" in match:
            return value == match["value"]
        if "any" in match:
            return value in match["any"]
        return False

    def _drops(self, payload: dict, flt: dict) -> bool:
        must = flt.get("must") or []
        must_not = flt.get("must_not") or []
        if not all(self._match(payload, c) for c in must):
            return False
        if any(self._match(payload, c) for c in must_not):
            return False
        return True

    # -- client-shaped API -------------------------------------------------
    def version(self) -> str:
        return "fixture"

    def ensure_collection(self, name: str) -> None:
        self.points.setdefault(name, {})

    def upsert(self, name: str, points: list[dict]) -> None:
        store = self.points.setdefault(name, {})
        for p in points:
            store[p["id"]] = p["payload"]

    def count(self, name: str, flt: dict | None = None) -> int:
        store = self.points.get(name, {})
        if not flt:
            return len(store)
        return sum(1 for pl in store.values() if self._drops(pl, flt))

    def delete_by_filter(self, name: str, flt: dict) -> None:
        self.deletes.append((name, flt))
        store = self.points.setdefault(name, {})
        for pid in [pid for pid, pl in store.items() if self._drops(pl, flt)]:
            del store[pid]

    def facet(self, name: str, key: str, limit: int = 1000,
              exact: bool = True) -> list[dict]:
        self.facet_entered.set()
        if not self._facet_release.is_set():
            assert self._facet_release.wait(10), "test did not release facet"
        return [{"value": g, "count": n}
                for g, n in sorted(self.gens(name).items())]

    def patch_collection(self, name: str, body: dict) -> None:
        self.patches.append((name, body))

    def vectors_by_hashes(self, name: str, hashes: list[str]) -> dict:
        return {}

    def drop_collection(self, name: str) -> None:
        self.points.pop(name, None)

    def gens(self, name: str) -> dict[str, int]:
        out: dict[str, int] = {}
        for pl in self.points.get(name, {}).values():
            g = pl.get("generation")
            if g is not None:
                out[g] = out.get(g, 0) + 1
        return out

    def arm_facet_block(self) -> None:
        """Make the next facet() call block until release_facet()."""
        self.facet_entered.clear()
        self._facet_release.clear()

    def release_facet(self) -> None:
        self._facet_release.set()


# --------------------------------------------------------------------------
# fixture: real App + real Handler over loopback HTTP
# --------------------------------------------------------------------------
class Fixture:
    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.root = tmp_path
        (self.root / "etc").mkdir()
        (self.root / "mirror").mkdir()
        secrets = self.root / "etc" / "secrets.json"
        secrets.write_text(json.dumps({
            "query_token": "query", "admin_token": "admin",
            "qdrant_api_key": "fake"}), encoding="utf-8")
        (self.root / "etc" / "server.json").write_text(json.dumps({
            "secrets_file": str(secrets),
            "projects": [{
                "project_id": "scratch", "worktree_id": "main",
                "collection": "scratch__main",
                "mirror_dir": str(self.root / "mirror" / "scratch-main")}]},
        ), encoding="utf-8")
        monkeypatch.setitem(app_module.Config.resolve.__globals__,
                            "ROOT", self.root)
        self.cfg = app_module.Config.load(self.root / "etc" / "server.json")
        self.qd = EndpointQdrant()
        self.emb = ScriptedEmbedder()
        self.app = app_module.App(self.cfg, self.root, test_emb=self.emb,
                                  test_qd=self.qd)
        self.pr = self.cfg.projects["scratch::main"]
        app_module.APP = self.app
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          app_module.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        app_module.APP = None
        self.emb.verify_release.set()
        wait_workers(self.app)

    def post(self, body: dict, token: str | None = "admin",
             route: str = "/api/v1/admin/purge_stale") -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1",
                                          self.server.server_port, timeout=10)
        try:
            headers = {"Content-Type": "application/json"}
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
            conn.request("POST", route, json.dumps(body), headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def seed(self, serving: str, seq: int, stale: dict[str, int],
             state: dict | None = None) -> None:
        """Points + semantic head + state, exactly like a live service."""
        self.qd.ensure_collection(self.pr.collection)
        n = 0
        for gen, count in dict({serving: 50}, **stale).items():
            for i in range(count):
                self.qd.upsert(self.pr.collection, [{
                    "id": f"{gen}-{i}", "vector": [0.1] * 4,
                    "payload": {"generation": gen}}])
                n += 1
        self.app.structural.publish_semantic(
            "scratch|main", "main", serving, seq)
        if state is None:
            state = {
                "ready_generation": {"generation": serving, "seq": seq,
                                     "mirror": str(self.pr.mirror_dir /
                                                   f"gen-{serving}")},
                "pending": None, "embedding": None,
                "history": [serving],
            }
        self.app.state.write(self.pr, state)

    def deleted_gens(self) -> set[str]:
        out = set()
        for _, flt in self.qd.deletes:
            for cond in flt.get("must") or []:
                if cond.get("key") == "generation":
                    out.add(cond["match"]["value"])
        return out


@pytest.fixture
def svc(tmp_path, monkeypatch):
    fx = Fixture(tmp_path, monkeypatch)
    yield fx
    fx.close()


# --------------------------------------------------------------------------
# dry-run default + apply
# --------------------------------------------------------------------------
def test_purge_stale_defaults_to_dry_run_and_never_deletes(svc):
    svc.seed("G1", 12, {"G0-OLD": 40})
    status, res = svc.post({})                      # no dry_run key
    assert status == 200, res
    assert res["dry_run"] is True
    proj = res["projects"][0]
    assert proj["status"] == "dry_run"
    assert proj["serving"] == "G1"
    assert "G0-OLD" in proj["stale"]
    assert svc.qd.deletes == [] and svc.qd.patches == []
    assert svc.qd.gens("scratch__main") == {"G1": 50, "G0-OLD": 40}


def test_purge_stale_apply_deletes_stale_and_patches_on_disk(svc):
    svc.seed("G1", 12, {"G0-OLD": 40, "G0-OLDER": 30})
    status, res = svc.post({"dry_run": False})
    assert status == 200, res
    proj = res["projects"][0]
    assert proj["status"] == "purged", proj
    assert svc.deleted_gens() == {"G0-OLD", "G0-OLDER"}
    assert svc.qd.gens("scratch__main") == {"G1": 50}   # head survives
    assert svc.qd.patches == [("scratch__main",
                               {"vectors": {"": {"on_disk": True}},
                                "hnsw_config": {"on_disk": True}})]
    assert proj["deleted_points"] == 70 and proj["patched"] is True


def test_purge_stale_accepts_async_empty_manifest(svc):
    sync(svc.app, "EMPTY-ASYNC", asynchronous=True, files={})
    wait_workers(svc.app)
    status, res = svc.post({"dry_run": True})
    assert status == 200, res
    assert res["projects"][0]["status"] == "dry_run", res
    assert svc.qd.patches == []

    status, res = svc.post({"dry_run": False})
    assert status == 200, res
    proj = res["projects"][0]
    assert proj["status"] == "purged", proj
    assert proj["serving"] == "EMPTY-ASYNC"
    assert proj["stale"] == {}
    assert proj["deleted_points"] == proj["points_total"] == 0
    assert proj["patched"] is True

def test_purge_stale_reclaims_old_points_after_sync_empty_manifest(svc):
    sync(svc.app, "OLD", asynchronous=False, files={"old.py": "value = 1\n"})
    sync(svc.app, "EMPTY-SYNC", asynchronous=False, files={})
    # Simulate a point missed by the post-publication purge.
    svc.qd.upsert(svc.pr.collection, [{"id": "leftover", "payload": {"generation": "OLD"}}])
    status, res = svc.post({"dry_run": False})
    assert status == 200, res
    proj = res["projects"][0]
    assert proj["status"] == "purged", proj
    assert proj["serving"] == "EMPTY-SYNC"
    assert proj["stale"] == {"OLD": 1} and proj["deleted_points"] == 1
    assert svc.qd.count(svc.pr.collection) == 0
    assert svc.qd.patches == [(svc.pr.collection, app_module.ON_DISK_PATCH)]

@pytest.mark.parametrize("ready_changes,embedding_changes", [
    ({"stats": {"files_indexed": 0, "points_total": 1}}, None),
    ({}, {"status": "queued"}),
    ({"file_count": 1}, {}),
], ids=["nonzero-ready-points", "unfinished-embedding", "conflicting-file-count"])
def test_purge_stale_refuses_inconsistent_empty_head(svc, ready_changes, embedding_changes):
    stats = {"files_indexed": 0, "points_total": 0}
    ready = {"generation": "EMPTY", "file_count": 0, "stats": stats, **ready_changes}
    emb = None if embedding_changes is None else {
        "generation": "EMPTY", "status": "ready", "stats": stats,
        "manifest": {"files": {}}, **embedding_changes}
    svc.seed("EMPTY", 3, {"EMPTY": 0, "OLD": 1},
             state={"ready_generation": ready, "embedding": emb})
    status, res = svc.post({"dry_run": False})
    assert status == 200, res
    proj = res["projects"][0]
    assert proj["status"] == "refused", proj
    assert "0 points" in proj["reason"]
    assert svc.qd.deletes == [] and svc.qd.patches == []

def test_purge_stale_query_token_is_refused(svc):
    svc.seed("G1", 12, {"G0-OLD": 40})
    status, res = svc.post({"dry_run": False}, token="query")
    assert status == 403, res
    assert svc.qd.deletes == [] and svc.qd.patches == []


def test_purge_stale_missing_token_is_refused(svc):
    svc.seed("G1", 12, {"G0-OLD": 40})
    status, res = svc.post({"dry_run": False}, token=None)
    assert status == 401, res
    assert svc.qd.deletes == [] and svc.qd.patches == []


def test_purge_stale_unknown_project_404(svc):
    svc.seed("G1", 12, {"G0-OLD": 40})
    status, res = svc.post({"project_id": "nope", "worktree_id": "main",
                            "dry_run": False})
    assert status == 404, res
    assert svc.qd.deletes == []


# --------------------------------------------------------------------------
# review #2: a semantic-head READ ERROR must REFUSE, not fall back
# --------------------------------------------------------------------------
def test_purge_stale_refuses_when_semantic_head_read_fails(svc):
    svc.seed("G1", 12, {"G0-OLD": 40, "G2-READYISH": 30})
    real_head = svc.app.structural.head

    def boom(project, worktree, head="structural"):
        raise sqlite3.OperationalError("unable to open database file")

    svc.app.structural.head = boom
    try:
        status, res = svc.post({"dry_run": False})
    finally:
        svc.app.structural.head = real_head
    assert status == 200, res
    proj = res["projects"][0]
    assert proj["status"] == "refused", proj
    assert "cannot read semantic head" in proj["reason"]
    # NOTHING was deleted — above all not G1, the generation queries use.
    assert svc.qd.deletes == [] and svc.qd.patches == []
    assert svc.qd.gens("scratch__main") == {
        "G1": 50, "G0-OLD": 40, "G2-READYISH": 30}


# --------------------------------------------------------------------------
# review #3: an unreadable/unparseable state file must REFUSE — never an
# empty protected set that deletes the queued embedding generation.
# --------------------------------------------------------------------------
def test_purge_stale_refuses_when_state_is_unreadable(svc):
    svc.seed("G1", 12, {"G0-OLD": 40, "G2-QUEUED": 30},
             state={
                 "ready_generation": {"generation": "G2", "seq": 13},
                 "pending": None,
                 "embedding": {"generation": "G2", "seq": 13,
                               "status": "queued"},
                 "history": ["G1", "G2"],
             })
    state_path = svc.app.state.path(svc.pr)
    original = state_path.read_text(encoding="utf-8")
    state_path.write_text("{not valid json", encoding="utf-8")
    try:
        status, res = svc.post({"dry_run": False})
    finally:
        state_path.write_text(original, encoding="utf-8")
    assert status == 200, res
    proj = res["projects"][0]
    assert proj["status"] == "refused", proj
    assert "cannot read state" in proj["reason"]
    assert svc.qd.deletes == [] and svc.qd.patches == []
    # the queued G2 points — the ones a naive {} state would have lost —
    # are still there.
    assert svc.qd.gens("scratch__main") == {
        "G1": 50, "G0-OLD": 40, "G2-QUEUED": 30}


def test_purge_stale_falls_back_to_counts_when_facet_fails(svc):
    """Qdrant facet unavailable (older server): exact counts for every
    generation the state knows about — still serialized, still refuses
    nothing it can prove."""
    svc.seed("G1", 12, {"G0-OLD": 40},
             state={
                 "ready_generation": {"generation": "G1", "seq": 12,
                                      "mirror": str(svc.pr.mirror_dir /
                                                    "gen-G1")},
                 "pending": None, "embedding": None,
                 "history": ["G0-OLD", "G1"],
             })

    def no_facet(*a, **k):
        raise app_module.Fail(500, "qdrant facet: 404 unknown")

    svc.qd.facet = no_facet
    status, res = svc.post({"dry_run": False})
    assert status == 200, res
    proj = res["projects"][0]
    assert proj["status"] == "purged", proj
    assert svc.deleted_gens() == {"G0-OLD"}
    assert svc.qd.gens("scratch__main") == {"G1": 50}


def test_purge_stale_refuses_when_head_has_zero_points(svc):
    svc.seed("GHOST", 3, {"G0-OLD": 40})       # head published, never upserted
    # seed() upserts the serving generation; remove it to simulate the
    # state/Qdrant disagreement the tool must never guess through.
    for pid in [pid for pid, pl in svc.qd.points["scratch__main"].items()
                if pl.get("generation") == "GHOST"]:
        del svc.qd.points["scratch__main"][pid]
    status, res = svc.post({"dry_run": False})
    assert status == 200, res
    proj = res["projects"][0]
    assert proj["status"] == "refused", proj
    assert "0 points" in proj["reason"]
    assert svc.qd.deletes == [] and svc.qd.patches == []
    assert svc.qd.gens("scratch__main") == {"G0-OLD": 40}


# --------------------------------------------------------------------------
# review #4: the operation is serialized with the publish path through
# plock — a generation that becomes newer/serving concurrently cannot be
# born inside the snapshot→delete window, so it is never deleted.
# --------------------------------------------------------------------------
def test_purge_stale_is_serialized_with_publish(svc):
    svc.seed("S", 1, {"G0-OLD": 40})

    # Block the endpoint INSIDE its plock section (facet runs there).
    svc.qd.arm_facet_block()
    result: dict = {}

    def run_endpoint():
        result["status"], result["res"] = svc.post({"dry_run": False})

    endpoint_thread = threading.Thread(target=run_endpoint, daemon=True)
    endpoint_thread.start()
    assert svc.qd.facet_entered.wait(5), "endpoint never reached facet"
    # The endpoint now HOLDS the per-project lock. A live commit of a newer
    # generation must block on that lock — it cannot write its pending
    # record, upsert points, or publish between the endpoint's snapshot
    # and its deletes.
    sync_result: dict = {}
    sync_done = threading.Event()

    def run_sync():
        try:
            sync_result["res"] = sync(svc.app, "G2", asynchronous=False,
                                      files={"g2.py": "def g2():\n"
                                                      "    return 2\n"})
        except BaseException as e:               # noqa: BLE001 - recorded
            sync_result["error"] = e
        finally:
            sync_done.set()

    sync_thread = threading.Thread(target=run_sync, daemon=True)
    sync_thread.start()
    try:
        time.sleep(0.3)
        assert not sync_done.is_set(), \
            "a live commit ran while the purge held the project lock"
        # ... and it certainly has not published anything yet.
        assert svc.app.structural.head("scratch|main", "main",
                                       "semantic")["generation"] == "S"
    finally:
        svc.qd.release_facet()
    endpoint_thread.join(15)
    sync_thread.join(15)
    assert not endpoint_thread.is_alive() and not sync_thread.is_alive()
    assert "error" not in sync_result, sync_result.get("error")

    assert result["status"] == 200, result
    proj = result["res"]["projects"][0]
    assert proj["status"] == "purged", proj
    # The endpoint's plan covered exactly the stale generation: S was the
    # head throughout (protected), and G2 did not exist at snapshot time —
    # plock made sure it could not be born before the deletes finished.
    assert set(proj["stale"]) == {"G0-OLD"}, proj["stale"]
    assert "S" not in proj["stale"] and "G2" not in proj["stale"]
    # The concurrent commit then completed normally and serves; nobody
    # deleted its points.
    assert sync_result["res"]["status"] in ("ready", "structural_ready")
    assert svc.app.structural.head("scratch|main", "main",
                                   "semantic")["generation"] == "G2"
    assert "G2" not in svc.deleted_gens(), \
        f"the concurrently-published generation was deleted: {svc.deleted_gens()}"
    gens = svc.qd.gens("scratch__main")
    assert gens.get("G2", 0) > 0, f"G2 points were deleted: {gens}"
    assert "G0-OLD" not in gens
