"""Generation-purge, oversize-embed and collection-storage regressions.

Every test here drives the REAL app/embedder/qdrant code; fakes sit only at
the HTTP/service boundaries (Ollama = ScriptedEmbedder, Qdrant =
RecordingQdrant which implements real filter semantics). Each F2/F3/F4/F9
test FAILS on the pre-fix code — see the report in the task log.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

APP_DIR = Path(__file__).resolve().parents[1] / "services" / "code-index" / "app"
spec = importlib.util.spec_from_file_location("codeindex_purge_app", APP_DIR / "app.py")
app_module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = app_module
spec.loader.exec_module(app_module)
import indexer  # noqa: E402  (app.py put APP_DIR on sys.path)


# --------------------------------------------------------------------------
# doubles
# --------------------------------------------------------------------------
class RecordingQdrant:
    """Point store with real Qdrant filter semantics, no HTTP."""

    def __init__(self) -> None:
        self.points: dict[str, dict[str, dict]] = {}
        self.deletes: list[tuple[str, dict]] = []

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

    def ensure_collection(self, name: str) -> None:
        self.points.setdefault(name, {})

    def upsert(self, name: str, points: list[dict]) -> None:
        store = self.points.setdefault(name, {})
        for p in points:
            store[p["id"]] = p["payload"]

    def delete_by_filter(self, name: str, flt: dict) -> None:
        self.deletes.append((name, flt))
        store = self.points.setdefault(name, {})
        for pid in [pid for pid, pl in store.items() if self._drops(pl, flt)]:
            del store[pid]

    def count(self, name: str, flt: dict | None = None) -> int:
        store = self.points.get(name, {})
        if not flt:
            return len(store)
        return sum(1 for pl in store.values() if self._drops(pl, flt))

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


class ScriptedEmbedder:
    """Ollama stand-in: verify() gates like backend latency, embed() is
    scriptable per call via on_embed(texts)."""

    def __init__(self, dim: int = 4) -> None:
        self.dim = dim
        self.verify_enter = threading.Event()
        self.verify_release = threading.Event()
        self.verify_release.set()
        self.on_embed = None
        self.embed_calls: list[list[str]] = []
        self.verified = 0

    def verify(self) -> None:
        self.verified += 1
        self.verify_enter.set()
        assert self.verify_release.wait(10), "test did not release verify()"

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls.append(list(texts))
        if self.on_embed is not None:
            out = self.on_embed(texts)
            if out is not None:
                return out
        return [[0.5] * self.dim for _ in texts]


# --------------------------------------------------------------------------
# fixture
# --------------------------------------------------------------------------
BIG_TEXT = "def big():\n" + "\n".join(f"    x{i} = {i}" for i in range(3000))


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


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
    emb = ScriptedEmbedder()
    apps: list = []

    def make_app():
        app = app_module.App(cfg, tmp_path, test_emb=emb, test_qd=RecordingQdrant())
        apps.append(app)
        return app

    yield make_app, cfg.projects["scratch::main"], emb, tmp_path
    emb.verify_release.set()
    for app in apps:
        wait_workers(app)


def wait_workers(app) -> None:
    with app._embed_guard:
        threads = list(app._embed_threads.values())
    for thread in threads:
        thread.join(15)
        assert not thread.is_alive(), "embedding worker did not exit"


def sync(app, generation: str, *, asynchronous: bool = True, files=None,
         instance: str = "test-mac") -> dict:
    body = {"project_id": "scratch", "worktree_id": "main",
            "generation": generation, "source_instance": instance}
    # `files=None` means "default payload"; an explicit empty dict is a
    # legitimate empty-manifest commit and must NOT fall back to the default.
    payload = {"big.py": BIG_TEXT} if files is None else files
    batch = []
    for rel, text in payload.items():
        raw = text.encode()
        batch.append({"path": rel, "sha256": hashlib.sha256(raw).hexdigest(),
                      "content_b64": base64.b64encode(raw).decode()})
    app.sync_begin(body)
    app.sync_files(dict(body, files=batch))
    manifest = {"files": {b["path"]: b["sha256"] for b in batch}}
    return app.sync_commit(dict(body, manifest=manifest,
                                async_embed=asynchronous))


# --------------------------------------------------------------------------
# F2: the async embed path must purge dead generations from Qdrant
# --------------------------------------------------------------------------
def test_async_publish_purges_everything_but_serving(setup):
    """A successful async semantic publication must leave exactly one
    generation's points in the collection."""
    make_app, pr, _, _ = setup
    app = make_app()
    sync(app, "A")
    wait_workers(app)
    assert app.qd.gens("scratch__main").get("A", 0) > 0
    sync(app, "B")
    wait_workers(app)
    assert app.structural.head("scratch|main", "main",
                               "semantic")["generation"] == "B"
    gens = app.qd.gens("scratch__main")
    assert gens == {"B": gens.get("B", 0)}, \
        f"stale generations survived publish: {gens}"


def test_superseded_completion_purges_its_own_points(setup):
    """A job that finishes after a newer commit took the structural head is
    dropped — its fully embedded points must not linger."""
    make_app, pr, emb, _ = setup
    app = make_app()
    hold_a = threading.Event()
    a_entered = threading.Event()

    def hook(texts):
        if len(emb.embed_calls) == 1:
            a_entered.set()
            assert hold_a.wait(10), "test did not release generation A"
        return [[0.5] * emb.dim for _ in texts]

    emb.on_embed = hook
    sync(app, "A")                      # single chunk -> single batch
    assert a_entered.wait(5)
    sync(app, "B")                      # newer structural head while A runs
    hold_a.set()
    wait_workers(app)
    assert app.state.read(pr)["embedding"]["status"] == "ready"
    assert (pr.mirror_dir / "gen-B").is_dir()
    deletes = [flt for _, flt in app.qd.deletes
               if any(c.get("key") == "generation"
                      and c.get("match", {}).get("value") == "A"
                      for c in flt.get("must") or [])]
    assert deletes, "superseded generation A was never purged"
    gens = app.qd.gens("scratch__main")
    assert gens == {"B": gens.get("B", 0)}, \
        f"superseded generation A survived: {gens}"


def test_cancelled_job_purges_partial_points(setup):
    """Cooperative cancellation must not leave flushed partial points of the
    dead generation in Qdrant (F7)."""
    make_app, pr, emb, _ = setup
    app = make_app()
    first_batch = threading.Event()
    commit_newer = threading.Event()

    def hook(texts):
        if len(emb.embed_calls) == 1:
            first_batch.set()
            assert commit_newer.wait(10), "test did not commit newer gen"
        return [[0.5] * emb.dim for _ in texts]

    emb.on_embed = hook
    sync(app, "A")
    assert first_batch.wait(5)
    sync(app, "B")
    commit_newer.set()
    wait_workers(app)
    assert app.state.read(pr)["embedding"]["status"] == "ready"
    gens = app.qd.gens("scratch__main")
    assert gens.get("A", 0) == 0, \
        f"cancelled generation's partial points survived: {gens}"
    assert gens == {"B": gens.get("B", 0)}


def test_errored_job_purges_its_generation(setup):
    """A failed async job must issue a delete for its own generation."""
    make_app, pr, emb, _ = setup
    app = make_app()

    def hook(texts):
        if len(emb.embed_calls) > 1:
            raise RuntimeError("ollama exploded mid-generation")
        return [[0.5] * emb.dim for _ in texts]

    emb.on_embed = hook
    sync(app, "A")
    wait_workers(app)
    assert app.state.read(pr)["embedding"]["status"] == "error"
    deletes = [flt for _, flt in app.qd.deletes
               if any(c.get("key") == "generation"
                      and c.get("match", {}).get("value") == "A"
                      for c in flt.get("must") or [])]
    assert deletes, "errored generation A was never purged"


def test_purge_protects_newer_in_flight_generations(setup):
    """The purge deletes every dead generation but never the serving one and
    never a NEWER pending/embedding generation (seq guard)."""
    make_app, pr, _, _ = setup
    app = make_app()
    qd = app.qd
    qd.ensure_collection(pr.collection)
    for gen, n in (("S", 3), ("OLD", 7), ("NEWER", 5)):
        for i in range(n):
            qd.upsert(pr.collection, [{"id": f"{gen}-{i}",
                                       "vector": [0.1] * 4,
                                       "payload": {"generation": gen}}])
    app.structural.publish_semantic("scratch|main", "main", "S", 5)
    app.state.write(pr, {
        "ready_generation": {"generation": "S", "seq": 5,
                             "mirror": str(pr.mirror_dir / "gen-S")},
        "pending": {"generation": "NEWER", "status": "indexing", "seq": 9,
                    "stage": str(app.staging / "s")},
        "embedding": {"generation": "QUEUED", "status": "queued", "seq": 9},
    })
    # Head-derived protected set: the REAL semantic head (S) plus every
    # generation newer than it — caller arguments are not consulted.
    app._purge_superseded_generations(pr)
    gens = qd.gens(pr.collection)
    assert gens == {"S": 3, "NEWER": 5}, \
        f"purge hit serving/newer generations: {gens}"


def test_dead_purge_never_touches_serving_generation(setup):
    """A replayed job for an already-serving generation (crash between
    publish and status update) must not wipe the serving vectors."""
    make_app, pr, _, _ = setup
    app = make_app()
    qd = app.qd
    qd.ensure_collection(pr.collection)
    qd.upsert(pr.collection, [{"id": "s1", "vector": [0.1] * 4,
                               "payload": {"generation": "S"}}])
    app.structural.publish_semantic("scratch|main", "main", "S", 5)
    result = app._purge_dead_generation(pr, "S")
    assert result["purged"] is False
    assert qd.gens(pr.collection) == {"S": 1}


# --------------------------------------------------------------------------
# review-ci #1: a not-published (superseded) completion must never delete
# the generation that is STILL the semantic head. Real sync_begin/sync_files/
# sync_commit + the real async worker; fakes only at Qdrant/Ollama.
# --------------------------------------------------------------------------
def test_superseded_completion_never_deletes_serving_generation(setup):
    """Reviewer's repro: publish S and wait; block A's first embed; commit
    structurally newer B; release A. A's completion is superseded (it never
    publishes), so it may delete ONLY its own points — S is the semantic
    head the whole time until B actually publishes."""
    make_app, pr, emb, _ = setup
    app = make_app()
    sync(app, "S")
    wait_workers(app)
    assert app.structural.head("scratch|main", "main",
                               "semantic")["generation"] == "S"
    assert app.qd.gens("scratch__main").get("S", 0) > 0

    a_entered = threading.Event()
    release_a = threading.Event()
    release_b = threading.Event()

    def hook(texts):
        # A and B each have exactly one uncached chunk and it carries the
        # per-generation marker line (verified: 13/13 prefix hashes shared
        # with S), so this blocks precisely that generation's embed call.
        joined = "\n".join(texts)
        if "# new A" in joined:
            a_entered.set()
            assert release_a.wait(10), "test did not release generation A"
        elif "# new B" in joined:
            assert release_b.wait(10), "test did not release generation B"
        return [[0.5] * emb.dim for _ in texts]

    emb.on_embed = hook

    violations: list = []
    orig = app.qd.delete_by_filter

    def delete(name, flt):
        # Record any delete that zeroes the generation CURRENTLY serving.
        head = app.structural.head("scratch|main", "main", "semantic")
        before = app.qd.gens(name)
        orig(name, flt)
        after = app.qd.gens(name)
        if head and before.get(head["generation"], 0) > 0 and \
                after.get(head["generation"], 0) == 0:
            violations.append((head["generation"], before, after, flt))

    app.qd.delete_by_filter = delete
    try:
        sync(app, "A", files={"a.py": BIG_TEXT + "\n# new A"})
        assert a_entered.wait(5), "generation A never reached its embed"
        sync(app, "B", files={"b.py": BIG_TEXT + "\n# new B"})
        release_a.set()
        # Wait until A's completion has issued its own-generation purge —
        # the only delete a superseded completion is allowed to make.
        deadline = time.time() + 10
        while time.time() < deadline:
            if any(any(c.get("key") == "generation" and
                       c.get("match", {}).get("value") == "A"
                       for c in flt.get("must") or [])
                   for _, flt in app.qd.deletes):
                break
            time.sleep(0.05)
        else:
            raise AssertionError(
                "superseded completion never purged its own generation")
        # THE regression assertion: B has not published yet (its embed is
        # still blocked), so S must still be the semantic head AND still
        # have its points after A's completion ran.
        head = app.structural.head("scratch|main", "main", "semantic")
        assert head["generation"] == "S", head
        gens = app.qd.gens("scratch__main")
        assert gens.get("S", 0) > 0, \
            f"serving generation S was deleted while it still served: {gens}"
    finally:
        release_b.set()
    wait_workers(app)
    assert violations == [], \
        f"a purge deleted the generation serving queries: {violations}"
    assert app.structural.head("scratch|main", "main",
                               "semantic")["generation"] == "B"
    gens = app.qd.gens("scratch__main")
    assert set(gens) == {"B"}, f"final generations wrong: {gens}"


# --------------------------------------------------------------------------
# review should-fix: sync-path / empty-manifest purges run only AFTER a
# successful semantic publication — a failed publish must leave the old
# head's points intact.
# --------------------------------------------------------------------------
def test_sync_purge_waits_for_successful_publication(setup):
    """Publication fails (injected at publish_semantic): the generation
    still serving must keep its points. On the round-2 tip the sync purge
    runs BEFORE publication and wipes them."""
    make_app, pr, emb, _ = setup
    app = make_app()
    sync(app, "S", asynchronous=False)
    assert app.qd.gens("scratch__main").get("S", 0) > 0
    assert app.structural.head("scratch|main", "main",
                               "semantic")["generation"] == "S"

    def boom(*a, **k):
        raise app_module.Fail(502, "semantic publish refused (injected)")

    app.structural.publish_semantic = boom
    with pytest.raises(app_module.Fail):
        sync(app, "A", asynchronous=False,
             files={"a.py": BIG_TEXT + "\n# new A"})
    gens = app.qd.gens("scratch__main")
    assert gens.get("S", 0) > 0, \
        f"sync purge deleted the serving generation before publication: {gens}"
    assert app.structural.head("scratch|main", "main",
                               "semantic")["generation"] == "S"


def test_empty_manifest_purge_waits_for_successful_publication(setup):
    """Same ordering guarantee for the empty-manifest ('delete-all')
    publication path inside _index."""
    make_app, pr, emb, _ = setup
    app = make_app()
    sync(app, "S", asynchronous=False)
    assert app.qd.gens("scratch__main").get("S", 0) > 0
    assert app.structural.head("scratch|main", "main",
                               "semantic")["generation"] == "S"

    def boom(*a, **k):
        raise app_module.Fail(502, "semantic publish refused (injected)")

    app.structural.publish_semantic = boom
    body = {"project_id": "scratch", "worktree_id": "main",
            "generation": "E", "source_instance": "test-mac"}
    app.sync_begin(body)
    app.sync_files(dict(body, files=[]))
    with pytest.raises(app_module.Fail):
        app.sync_commit(dict(body, manifest={"files": {}},
                             async_embed=False))
    gens = app.qd.gens("scratch__main")
    assert gens.get("S", 0) > 0, \
        f"empty-manifest purge deleted the serving generation before " \
        f"publication: {gens}"
    assert app.structural.head("scratch|main", "main",
                               "semantic")["generation"] == "S"


# --------------------------------------------------------------------------
# F3: bisection holds the embedder lock and preserves paid embeddings
# --------------------------------------------------------------------------
class CountingLock:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.acquires = 0
        self.releases = 0

    def acquire(self, *a, **k):
        got = self._lock.acquire(*a, **k)
        if got:
            self.acquires += 1
        return got

    def release(self) -> None:
        self._lock.release()
        self.releases += 1

    def locked(self) -> bool:
        return self._lock.locked()


class _Resp:
    def __init__(self, status: int, body: dict, text: str | None = None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else json.dumps(body)

    def json(self) -> dict:
        return self._body


class ScriptedHTTP:
    """Ollama /api/embed: oversize for batches, per-text for singles."""

    def __init__(self, oversize_marker: str = "OVER"):
        self.calls: list[int] = []
        self.oversize_marker = oversize_marker

    def post(self, url, json=None, timeout=None):
        payload = (json or {}).get("input") or []
        self.calls.append(len(payload))
        if len(payload) > 1:
            return _Resp(400, {"error": "too long"},
                         "input too long: context length exceeded")
        if payload and self.oversize_marker in payload[0]:
            return _Resp(400, {"error": "too long"},
                         "input too long: context length exceeded")
        return _Resp(200, {"embeddings": [[0.5] * indexer.EMBED_DIM
                                          for _ in payload]})

    def get(self, url, headers=None, timeout=None):
        return _Resp(200, {"models": [{"name": indexer.EMBED_MODEL,
                                       "digest": indexer.EMBED_DIGEST}]})


def test_embed_bisection_holds_lock_exactly_once():
    emb = indexer.Embedder("http://ollama-fake")
    emb._lock = CountingLock()
    http = ScriptedHTTP()
    with patch.object(indexer, "requests", http):
        done = threading.Event()
        result: dict = {}

        def run():
            try:
                result["vecs"] = emb.embed(["short one", "short two"])
            except BaseException as e:          # noqa: BLE001 - recorded
                result["error"] = e
            done.set()

        worker = threading.Thread(target=run)
        worker.start()
        assert done.wait(15)
        worker.join(15)
        assert not worker.is_alive(), "embed() hung unwinding the bisection"
    assert "error" not in result, result.get("error")
    assert len(result["vecs"]) == 2
    assert http.calls == [2, 1, 1]
    # The old code released and re-acquired the lock around every recursive
    # half (4 acquires for a 2-item bisection), leaving a steal window and
    # an unbounded `finally: acquire()`. Holding it across the bisection
    # means exactly one acquire/release pair for the whole call.
    assert emb._lock.acquires == 1, \
        f"lock was taken {emb._lock.acquires}x during one embed() call"
    assert emb._lock.releases == 1


def test_embed_oversize_carries_paid_prefix():
    emb = indexer.Embedder("http://ollama-fake")
    http = ScriptedHTTP()
    with patch.object(indexer, "requests", http):
        with pytest.raises(indexer.Oversize) as ei:
            emb.embed(["good one", "good two", "OVER-length text"])
    assert http.calls == [3, 1, 2, 1, 1]   # 3 -> left(1)+right(2) -> left(1)+right(1)
    prefix = getattr(ei.value, "embedded_prefix", None)
    assert prefix is not None and len(prefix) == 2, \
        "Oversize lost the embeddings already paid for by bisection"
    for v in prefix:
        assert len(v) == indexer.EMBED_DIM


# --------------------------------------------------------------------------
# F1: new collections are created with on-disk vectors and HNSW
# --------------------------------------------------------------------------
def test_ensure_collection_uses_on_disk(monkeypatch):
    qd = indexer.Qdrant("http://qdrant-fake", "key")
    puts: list[dict] = []

    class FakeResp:
        def __init__(self, status, body):
            self.status_code = status
            self.text = json.dumps(body)
            self._body = body

        def json(self):
            return self._body

    class FakeQdrantRequests:
        def get(self, url, headers=None, timeout=None):
            return FakeResp(404, {"result": None})

        def request(self, method, url, headers=None, timeout=None, **kw):
            assert method == "PUT", (method, url)
            puts.append(kw.get("json"))
            return FakeResp(200, {"result": {"operation": "created"}})

    monkeypatch.setattr(indexer, "requests", FakeQdrantRequests())
    qd.ensure_collection("scratch__main")
    assert len(puts) == 5                    # collection + 4 payload indexes
    body = puts[0]
    assert body["vectors"]["on_disk"] is True, \
        "new collections must store vectors on disk"
    assert body["vectors"]["size"] == indexer.EMBED_DIM
    assert body["hnsw_config"]["on_disk"] is True, \
        "new collections must store the HNSW graph on disk"
    assert "quantization_config" not in body
    assert body["on_disk_payload"] is True


# --------------------------------------------------------------------------
# F4: oversize splits persist paid embeddings as they complete
# --------------------------------------------------------------------------
def test_embed_oversize_caches_parts_before_failure(setup):
    make_app, pr, emb, _ = setup
    app = make_app()
    text = "A" * 500 + "\n" + "B" * 500

    def hook(texts):
        if len(emb.embed_calls) == 1:
            return [[0.5] * emb.dim for _ in texts]     # first half OK
        raise indexer.Oversize("context length exceeded")  # second half dies

    emb.on_embed = hook
    pl = {"path": "big.py", "start_line": 1, "start_col": 0,
          "kind": "FunctionDef", "name": "big"}
    with pytest.raises(app_module.Fail):
        app._embed_oversize(pr, "G", "pid", pl, text)
    first_hash = indexer.sha256_text("A" * 500 + "\n")
    cached = app.cache.get_many([first_hash])
    assert first_hash in cached, \
        "paid embedding of the successful split part was not persisted"


# --------------------------------------------------------------------------
# F9: per-project state history is bounded
# --------------------------------------------------------------------------
def test_state_history_is_capped(setup):
    make_app, pr, _, _ = setup
    app = make_app()
    text = "def one():\n    return 1\n"
    for i in range(53):
        sync(app, f"g{i:03d}", asynchronous=False, files={"m.py": text})
    history = app.state.read(pr).get("history") or []
    assert len(history) <= 50, f"history grew to {len(history)} entries"
    assert history[-1] == "g052"
