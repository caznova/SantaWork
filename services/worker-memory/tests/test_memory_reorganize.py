#!/usr/bin/env python3
"""scripts/memory_reorganize.py against the REAL gateway (FastAPI app) through a TestClient transport.

Nothing live is touched:
  * the gateway is the real app.main / app.store / app.db / app.auth code on an ISOLATED temporary SQLite
    DB, with a synthetic admin key created in that DB;
  * the vector index (mem0/Qdrant) is replaced by a fake with controllable similarity scores -- the I/O
    boundary, exactly as in tests/test_http_regressions.py;
  * 9router (the LLM) is replaced by a scripted fake reached through the script's injectable `Transport`
    (Deps.router_transport); the gateway is reached through the script's own `testclient_transport`;
  * no token file, keychain, network or live host is read (Deps gets an explicit environ and keychain).

Snapshot layout under test: the snapshot is the real file <out>/snapshots/<UTC ts>.json; each run dir only
holds a relative symlink runs/<run id>/snapshot.json pointing at it.

If the `mem0` package is not installed (it is only in the gateway runtime venv), app.mem0_engine is replaced
by an empty stub module for the duration of each test; every other gateway module is the real one.

Run:  <python with fastapi+pytest> -m pytest tests/test_memory_reorganize.py -q
"""

from __future__ import annotations

import glob
import importlib
import importlib.util
import itertools
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import types
import urllib.parse
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SCRIPT = ROOT / "scripts" / "memory_reorganize.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("memory_reorganize", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["memory_reorganize"] = mod
    spec.loader.exec_module(mod)
    return mod


mr = _load_script()

ROUTER_URL = "http://router.invalid"
ROUTER_KEY = "router-key-for-tests-only"
FILE_KEY = "filekey-9f3a1c-synthetic"          # deliberately NOT a substring-sibling of ROUTER_KEY
KEYCHAIN_KEY = "keychain-4d7e2b-synthetic"
ALIAS_KEY = "aliaskey-77c0de-synthetic"


# ---------------------------------------------------------------------------------- fake index (I/O)

class FakeIndex:
    """Vector index double. Similarity is a function of the two TEXTS: `pair()` sets it, `default` is the rest.
    A query equal to a stored text scores 1.0 (the row itself); the script removes self hits."""

    COLLECTION = "fake"

    def __init__(self) -> None:
        self.vectors: dict = {}
        self.sim: dict = {}
        self.default = 0.1
        self.adds = 0
        self.deletes = 0

    def pair(self, a: str, b: str, score: float) -> None:
        self.sim[frozenset((a, b))] = score

    def add(self, *, mem_id, text, scope, project, revision, lineage_id):
        self.adds += 1
        vid = str(uuid.uuid4())
        self.vectors[vid] = {"mem_id": mem_id, "text": text, "scope": scope, "project": project}
        return vid

    def search(self, query, scope, project, limit):
        hits = []
        for vid, p in self.vectors.items():
            if p["scope"] != scope or (scope == "project" and p["project"] != project):
                continue
            score = 1.0 if p["text"] == query else self.sim.get(frozenset((query, p["text"])), self.default)
            hits.append({"mem_id": p["mem_id"], "score": score, "vector_id": vid})
        hits.sort(key=lambda h: (-h["score"], h["mem_id"]))
        return hits[:limit]

    def delete_vector(self, vector_id):
        self.deletes += 1
        self.vectors.pop(vector_id, None)

    def register_providers(self):
        pass

    def memory(self):
        return object()


# ---------------------------------------------------------------------------------- fake 9router (I/O)

class FakeRouter:
    """Scripted /v1/models + /v1/chat/completions. judge(groups, call_no) returns the reply text, or a
    (status, raw_bytes) tuple, or raises mr.TransportError."""

    def __init__(self, models=("cx/gpt-5",), judge=None) -> None:
        self.models = list(models)
        self.judge = judge or (lambda groups, n: keep_all_reply(groups))
        self.calls: list = []          # parsed chat payloads
        self.model_listings = 0
        self.auth_headers: list = []
        self.snapshot_seen_at_chat: list = []
        self.out_dir = ""

    def transport(self, method, url, headers, body, timeout):
        path = urllib.parse.urlsplit(url).path
        self.auth_headers.append(headers.get("Authorization"))
        if method == "GET" and path == "/v1/models":
            self.model_listings += 1
            return 200, json.dumps({"data": [{"id": m} for m in self.models]}).encode()
        assert method == "POST" and path == "/v1/chat/completions", (method, path)
        payload = json.loads(body)
        self.calls.append(payload)
        self.snapshot_seen_at_chat.append(bool(glob.glob(os.path.join(self.out_dir, "snapshots", "*.json"))))
        groups = json.loads(payload["messages"][1]["content"])["groups"]
        reply = self.judge(groups, len(self.calls))
        if isinstance(reply, tuple):
            return reply
        return 200, json.dumps({"choices": [{"message": {"content": reply}}]}).encode()

    def chat_groups(self) -> list:
        """Every group the judge saw, as lists of member texts."""
        out = []
        for payload in self.calls:
            for g in json.loads(payload["messages"][1]["content"])["groups"]:
                out.append([m["text"] for m in g["members"]])
        return out


def keep_all_reply(groups) -> str:
    ops = [{"op": "keep", "ids": [m["id"]], "confidence": 0.5, "reason": "ok"} for g in groups for m in g["members"]]
    return json.dumps({"ops": ops})


def scripted_judge(decisions: dict, hook=None):
    """decisions: text -> ("delete", conf) | ("rewrite", new_text, conf);
    (text, text, ...) -> ("merge", merged_text, conf). Everything else is kept."""

    def judge(groups, n):
        if hook:
            hook(groups)
        ops = []
        for g in groups:
            by_text = {m["text"]: m["id"] for m in g["members"]}
            used = set()
            for key, spec in decisions.items():
                if isinstance(key, tuple) and spec[0] == "merge" and all(t in by_text for t in key):
                    ids = [by_text[t] for t in key]
                    used.update(ids)
                    ops.append({"op": "merge", "ids": ids, "text": spec[1], "confidence": spec[2], "reason": "near duplicate"})
            for m in g["members"]:
                if m["id"] in used:
                    continue
                spec = decisions.get(m["text"])
                if spec is None:
                    ops.append({"op": "keep", "ids": [m["id"]], "confidence": 0.5, "reason": "ok"})
                elif spec[0] == "delete":
                    ops.append({"op": "delete", "ids": [m["id"]], "confidence": spec[1], "reason": "vague"})
                elif spec[0] == "rewrite":
                    ops.append({"op": "rewrite", "ids": [m["id"]], "text": spec[1], "confidence": spec[2], "reason": "timeline"})
        return json.dumps({"ops": ops})

    return judge


# ---------------------------------------------------------------------------------- the gateway world

class World:
    """Real gateway + fake index + fake router, plus request bookkeeping."""

    def __init__(self, client, admin_token, db, store, index, tmp: str, router: FakeRouter) -> None:
        self.client = client
        self.admin = admin_token
        self.db = db
        self.store = store
        self.index = index
        self.tmp = tmp
        self.router = router
        self.out_dir = os.path.join(tmp, "out")
        self.router.out_dir = self.out_dir
        self.token_file = os.path.join(tmp, "worker-memory.token")
        self.set_token(admin_token)
        self.gw_log: list = []
        self.gw_fault = None
        self._tc = mr.testclient_transport(client)
        self._clock = itertools.count(1_700_000_000, 60)
        self._deps = None

    # -- wiring
    def set_token(self, token: str) -> None:
        fd = os.open(self.token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(token + "\n")

    def gateway_transport(self, method, url, headers, body, timeout):
        parts = urllib.parse.urlsplit(url)
        self.gw_log.append({"method": method, "path": parts.path, "query": parts.query,
                            "body": json.loads(body) if body else None,
                            "snapshot_exists": bool(glob.glob(os.path.join(self.out_dir, "snapshots", "*.json")))})
        if self.gw_fault is not None:
            fault = self.gw_fault(method, parts.path, parts.query)
            if isinstance(fault, Exception):
                raise fault
            if fault is not None:
                return fault
        return self._tc(method, url, headers, body, timeout)

    def deps(self):
        if self._deps is None:
            self._deps = mr.Deps(gateway_transport=self.gateway_transport, router_transport=self.router.transport,
                                 environ={"NINEROUTER_URL": ROUTER_URL, "NINEROUTER_KEY": ROUTER_KEY},
                                 keychain=lambda args: None, clock=lambda: float(next(self._clock)))
        return self._deps

    # -- CLI
    def run(self, *extra, apply=False, projects="", model="cx/gpt-5", frac=None) -> int:
        argv = ["run", "--gateway", "http://testserver", "--token-file", self.token_file, "--out-dir", self.out_dir,
                "--projects", projects]
        if apply:
            argv.append("--apply")
        if model:
            argv += ["--model", model]
        if frac is not None:
            argv += ["--max-remove-frac", str(frac)]
        return mr.main(argv + list(extra), self.deps())

    def restore(self, snapshot: str, apply=False, gateway="http://testserver") -> int:
        argv = ["restore", snapshot, "--gateway", gateway, "--token-file", self.token_file,
                "--out-dir", self.out_dir]
        if apply:
            argv.append("--apply")
        return mr.main(argv, self.deps())

    def check_recall(self, *extra, project="santaclaude") -> int:
        argv = ["check-recall", "--gateway", "http://testserver", "--token-file", self.token_file,
                "--out-dir", self.out_dir, "--project", project]
        return mr.main(argv + list(extra), self.deps())

    def recall_bodies(self) -> list:
        return [e["body"] for e in self.gw_log if e["path"] == "/v1/santa/recall"]

    # -- data
    def H(self):
        return {"Authorization": f"Bearer {self.admin}"}

    def seed(self, texts, scope="shared", project=None, kinds=None, first_updated=1000.0) -> dict:
        """Approved + indexed rows, oldest first (updated_at strictly increasing). Returns text -> mem_id."""
        ids = {}
        for i, text in enumerate(texts):
            body = {"scope": scope, "text": text, "kind": (kinds or {}).get(text, "fact")}
            if project:
                body["project"] = project
            made = self.client.post("/v1/memories/propose", headers=self.H(), json=body)
            assert made.status_code == 200, made.text
            mem_id = made.json()["mem_id"]
            ap = self.client.post("/v1/admin/approve", headers=self.H(), json={"mem_id": mem_id})
            assert ap.status_code == 200 and ap.json()["published"] is True, ap.text
            with self.db.tx() as conn:
                conn.execute("UPDATE memories SET updated_at=? WHERE mem_id=?", (first_updated + i, mem_id))
            ids[text] = mem_id
        return ids

    def live(self, scope="shared", project=None) -> dict:
        q = f"/v1/export?scope={scope}" + (f"&project={project}" if project else "")
        r = self.client.get(q, headers=self.H())
        assert r.status_code == 200, r.text
        return {row["text"]: row for row in r.json()["results"]}

    def live_texts(self, scope="shared", project=None) -> list:
        return sorted(self.live(scope, project))

    def table(self) -> list:
        return [dict(r) for r in self.db.query_all("SELECT * FROM memories ORDER BY mem_id")]

    def mutations(self) -> list:
        return [e for e in self.gw_log if e["method"] in ("PUT", "PATCH", "DELETE")
                or (e["method"] == "POST" and e["path"] != "/v1/memories/search")]

    def run_dir(self) -> str:
        dirs = sorted(glob.glob(os.path.join(self.out_dir, "runs", "*")))
        assert dirs, "no run directory was created"
        return dirs[-1]

    def report(self) -> dict:
        with open(os.path.join(self.run_dir(), "report.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def snapshot_path(self) -> str:
        """The REAL snapshot file (<out>/snapshots/<ts>.json), newest first."""
        files = sorted(glob.glob(os.path.join(self.out_dir, "snapshots", "*.json")))
        assert files, "no snapshot was written"
        return files[-1]

    def snapshot_alias(self) -> str:
        """runs/<run id>/snapshot.json, the back-compat symlink."""
        return os.path.join(self.run_dir(), "snapshot.json")

    def applied_lines(self) -> list:
        with open(os.path.join(self.run_dir(), "applied.jsonl"), encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]


@pytest.fixture()
def W(monkeypatch):
    from fastapi.testclient import TestClient

    tmp = tempfile.mkdtemp(prefix="wm-reorg-")
    monkeypatch.setenv("WM_DB_PATH", os.path.join(tmp, "authority.db"))
    monkeypatch.setenv("WM_INDEX_ATTEMPTS", "1")

    stubbed = importlib.util.find_spec("mem0") is None
    if stubbed:
        import app as app_pkg
        stub = types.ModuleType("app.mem0_engine")
        stub.COLLECTION = "stub"
        stub.register_providers = lambda: None
        stub.memory = lambda: object()
        monkeypatch.setitem(sys.modules, "app.mem0_engine", stub)
        monkeypatch.setattr(app_pkg, "mem0_engine", stub, raising=False)

    import app.db as db
    importlib.reload(db)
    import app.store as store
    importlib.reload(store)
    import app.auth as auth
    importlib.reload(auth)
    import app.main as main
    importlib.reload(main)

    index = FakeIndex()
    monkeypatch.setattr(store, "mem0_engine", index)
    monkeypatch.setattr(main, "mem0_engine", index)
    import app.gate.retrieval as retrieval
    monkeypatch.setattr(retrieval, "mem0_engine", index)

    kid = db.new_id("adm")
    secret, salt = db.new_secret(), db.new_secret()
    with db.tx() as conn:
        conn.execute("INSERT INTO admin_keys (key_id, key_salt, key_hash, label, created_at) VALUES (?,?,?,?,?)",
                     (kid, salt, db.hash_secret(secret, salt), "test", time.time()))
    world_holder = {}
    with TestClient(main.app) as client:
        w = World(client, f"{kid}.{secret}", db, store, index, tmp, FakeRouter())
        world_holder["w"] = w
        w.admin_secret = secret
        yield w
    db._conn = None
    shutil.rmtree(tmp, ignore_errors=True)
    if stubbed:
        for name in [n for n in sys.modules if n == "app" or n.startswith("app.")]:
            if name != "app":
                sys.modules.pop(name, None)


# ---------------------------------------------------------------------------------- scenarios

def texts_of(prefix: str, n: int) -> list:
    return [f"{prefix} entry {i}: unrelated durable note about subsystem {i}" for i in range(n)]


T = {
    "M1": "Run the nightly backup with scripts/backup.sh before deploys",
    "M2": "Always run scripts/backup.sh nightly and before every deploy",
    "R": "On the fourth try we fixed the cache by raising the TTL to 300 seconds",
    "D": "things are going fine",
    "K": "The gateway listens on port 19642",
    "F1": "Filler fact one about the build cache",
    "F2": "Filler fact two about linting",
    "F3": "Filler fact three about the release train",
    "F4": "Filler fact four about log rotation",
    "F5": "Filler fact five about the metrics endpoint",
}
MERGED = "Run scripts/backup.sh nightly and before every deploy."
REWRITTEN = "Raise the cache TTL to 300 seconds to stop stale reads."


def scenario_ten(W, hook=None):
    """10 shared rows: M1+M2 near-duplicates, R mixed durable/timeline, D vague, K and F1-5 fine.
    cap = floor(0.2 * 10) = 2 removals, and the judge asks for exactly 2 (1 delete + 1 merged-away)."""
    ids = W.seed(list(T.values()), kinds={T["D"]: "decision"})
    W.index.default = 0.80
    W.index.pair(T["M1"], T["M2"], 0.83)
    W.router.judge = scripted_judge({
        (T["M1"], T["M2"]): ("merge", MERGED, 0.95),
        T["R"]: ("rewrite", REWRITTEN, 0.90),
        T["D"]: ("delete", 0.85),
    }, hook=hook)
    return {k: ids[v] for k, v in T.items()}


# ================================================================ 1. compressed band, mutual top-3 + z-score

@pytest.mark.parametrize("lo,hi", [(0.80, 0.83), (0.30, 0.33)], ids=["band_0.80_0.83", "band_0.30_0.33"])
def test_pair_inside_a_compressed_score_band_is_grouped_by_zscore_not_by_cutoff(W, lo, hi):
    """Eight rows whose every cross-score sits in a 3-point band. A-B (hi) stands out only relative to each
    row's own neighbour scores: z(A->B) ~ 2.4. An absolute cutoff (e.g. >= 0.85, or any fixed number placed
    above the band) can never see this pair, so it would end with 0 groups, no merge, and this test failing.
    The 0.30-0.33 band proves there is no absolute threshold at all."""
    names = [f"band row {c}: distinct statement about topic {c}" for c in "ABCDEFGH"]
    W.seed(names)
    W.index.default = lo
    W.index.pair(names[0], names[1], hi)
    W.router.judge = scripted_judge({(names[0], names[1]): ("merge", "Merged A and B statement.", 0.9)})

    assert W.run() == 0
    rep = W.report()
    assert rep["groups"] == 1 and rep["singletons"] == 6
    groups = W.router.chat_groups()
    assert sorted(next(g for g in groups if len(g) == 2)) == sorted(names[:2])
    assert all(len(g) == 1 for g in groups if set(g) != set(names[:2]))
    merges = [o for o in rep["ops"] if o["type"] == "merge"]
    assert len(merges) == 1 and len(merges[0]["ids"]) == 2


def test_flat_scores_produce_no_groups_because_zscore_is_undefined(W):
    names = [f"flat row {i}: distinct statement {i}" for i in range(8)]
    W.seed(names)
    W.index.default = 0.80            # every pair identical: sd == 0 -> z == 0 -> no edge
    W.router.judge = scripted_judge({})
    assert W.run() == 0
    rep = W.report()
    assert rep["groups"] == 0 and rep["singletons"] == 8
    assert all(len(g) == 1 for g in W.router.chat_groups())


def test_one_sided_neighbour_is_not_a_mutual_top3_edge(W):
    """A's best neighbour is B, but B's own top 3 are C, D, E: the edge needs BOTH directions in the top 3."""
    names = [f"asym row {c}: distinct statement about {c}" for c in "ABCDEFGH"]
    a, b, c, d, e = names[:5]
    W.seed(names)
    W.index.default = 0.80
    W.index.pair(a, b, 0.83)            # A: B is the clear outlier (z >> 1)
    for x in (c, d, e):
        W.index.pair(b, x, 0.84)        # scores are symmetric: B ranks C, D, E (0.84) above A (0.83)
    W.router.judge = scripted_judge({(a, b): ("merge", "must never be produced", 0.99)})

    assert W.run() == 0
    assert not any(a in g and b in g for g in W.router.chat_groups())
    assert [o for o in W.report()["ops"] if o["type"] == "merge"] == []


# ================================================================ 2. judge reply validation

def _bad_reply_for_group(kind):
    def judge(groups, n):
        if len(groups[0]["members"]) < 2:
            return keep_all_reply(groups)
        ids = [m["id"] for m in groups[0]["members"]]
        if kind == "missing_id":
            ops = [{"op": "keep", "ids": [ids[0]], "confidence": 0.5, "reason": "x"}]
        elif kind == "duplicate_id":
            ops = [{"op": "merge", "ids": ids, "text": "merged", "confidence": 0.9, "reason": "x"},
                   {"op": "keep", "ids": [ids[0]], "confidence": 0.5, "reason": "x"}]
        elif kind == "unknown_id":
            ops = [{"op": "keep", "ids": ids, "confidence": 0.5, "reason": "x"},
                   {"op": "delete", "ids": ["mem_doesnotexist"], "confidence": 0.9, "reason": "x"}]
        elif kind == "garbage":
            return "I think you should merge these two, sorry no JSON."
        elif kind == "bad_confidence":
            ops = [{"op": "merge", "ids": ids, "text": "merged", "confidence": 7, "reason": "x"}]
        else:
            raise AssertionError(kind)
        return json.dumps({"ops": ops})
    return judge


@pytest.mark.parametrize("kind", ["missing_id", "duplicate_id", "unknown_id", "garbage", "bad_confidence"])
def test_invalid_judge_reply_is_retried_once_then_the_whole_unit_is_kept(W, kind, capsys):
    names = [f"val row {c}: distinct statement about {c}" for c in "ABCDEFGH"]
    ids = W.seed(names)
    W.index.default = 0.80
    W.index.pair(names[0], names[1], 0.83)
    W.router.judge = _bad_reply_for_group(kind)
    before = W.table()

    # A failed judge unit makes the run incomplete: exit 1 (not 0) and --apply is blocked.
    assert W.run(apply=True) == 1
    assert "--apply refused" in capsys.readouterr().err
    rep = W.report()
    assert rep["apply_blocked"] is True
    pair_calls = [p for p in W.router.calls
                  if len(json.loads(p["messages"][1]["content"])["groups"][0]["members"]) == 2]
    assert len(pair_calls) == 2                     # first attempt + exactly one retry
    assert len(rep["judge_errors"]) == 1
    assert set(rep["judge_errors"][0]["ids"]) == {ids[names[0]], ids[names[1]]}
    assert "invalid_reply" in rep["judge_errors"][0]["error"]
    assert rep["ops"] == []
    assert W.mutations() == []                      # not even a reconcile call or a whoami-less write
    assert W.table() == before                      # nothing merged, deleted or rewritten


def test_invalid_first_reply_then_valid_second_reply_is_accepted(W):
    names = [f"retry row {c}: distinct statement about {c}" for c in "ABCDEFGH"]
    W.seed(names)
    W.index.default = 0.80
    W.index.pair(names[0], names[1], 0.83)
    good = scripted_judge({(names[0], names[1]): ("merge", "Merged retry statement.", 0.9)})
    state = {"bad_sent": False}

    def judge(groups, n):
        if len(groups[0]["members"]) == 2 and not state["bad_sent"]:
            state["bad_sent"] = True
            return "not json"
        return good(groups, n)

    W.router.judge = judge
    assert W.run() == 0
    rep = W.report()
    assert rep["judge_errors"] == []
    assert [o["type"] for o in rep["ops"]] == ["merge"]


@pytest.mark.parametrize("why,new_text", [
    ("iso_date_in_text", "The cache TTL is 300 seconds, fixed on 2026-10-07 after review."),
    ("iso_date_in_text", "Raise the TTL to 300 seconds (changed 2026-10-07T10:30:00Z)."),
    ("secret_in_text", "Use the key sk-" + "a1b2c3d4e5f6a7b8c9d0e1f2" + " for the cache client."),
    ("rewrite_changes_nothing", None),
], ids=["dated", "dated_timestamp", "secret", "noop"])
def test_rewrite_that_still_carries_a_date_or_secret_is_downgraded_to_keep(W, why, new_text):
    r_text = "We fixed the cache TTL after a long debugging session"
    names = [r_text] + texts_of("dated", 7)
    W.seed(names)
    W.index.default = 0.80
    W.router.judge = scripted_judge({r_text: ("rewrite", new_text if new_text is not None else r_text, 0.95)})
    before = W.table()

    assert W.run(apply=True) == 0
    rep = W.report()
    assert rep["ops"] == []
    assert [(d["from"], d["why"]) for d in rep["downgrades"]] == [("rewrite", why)]
    assert W.table() == before
    assert W.live()[r_text]["revision"] == 1


def test_clean_undated_rewrite_is_not_downgraded(W):
    r_text = "We fixed the cache TTL after a long debugging session"
    W.seed([r_text] + texts_of("clean", 7))
    W.index.default = 0.80
    W.router.judge = scripted_judge({r_text: ("rewrite", "Set the cache TTL to 300 seconds.", 0.95)})
    assert W.run() == 0
    rep = W.report()
    assert rep["downgrades"] == [] and [o["type"] for o in rep["ops"]] == ["rewrite"]


def test_secret_like_memory_is_held_back_and_never_sent_to_the_judge(W):
    secret_text = "deploy with api_key=Zx9Qm2LpR7vT4wN8 on the build host"
    W.seed([secret_text] + texts_of("held", 7))
    W.index.default = 0.80
    W.router.judge = scripted_judge({})
    assert W.run() == 0
    assert W.report()["held_back_secret_like"] != []
    assert all(secret_text not in json.dumps(p) and "Zx9Qm2LpR7vT4wN8" not in json.dumps(p) for p in W.router.calls)


# ================================================================ 3. judge failure keeps

def _transport_down(groups, n):
    raise mr.TransportError("ConnectionError")


@pytest.mark.parametrize("failure", [
    lambda groups, n: (500, b'{"error":"upstream"}'),
    lambda groups, n: (200, json.dumps({"choices": []}).encode()),
    lambda groups, n: (200, b"<html>gateway timeout</html>"),
    _transport_down,
    lambda groups, n: "Sure! I deleted everything for you.",
], ids=["http500", "no_choices", "html", "transport_error", "prose"])
def test_judge_failure_exits_nonzero_keeps_every_memory_and_blocks_apply(W, failure, capsys):
    """Pre-safety-fix code returned 0 here and (with --apply) went on to act on a partial judge picture."""
    ids = scenario_ten(W)
    W.router.judge = failure
    before = W.table()

    assert W.run(apply=True) == 1
    out = capsys.readouterr()
    assert "APPLY_BLOCKED" in out.out and "--apply refused" in out.err
    rep = W.report()
    assert rep["apply_blocked"] is True and rep["applied_log"] is None and rep["reconcile"] is None
    judged = {i for e in rep["judge_errors"] for i in e["ids"]}
    assert judged == set(ids.values())              # every unit failed and said so
    assert rep["ops"] == [] and rep["deferred"] == []
    assert W.table() == before
    assert sorted(W.live()) == sorted(T.values())
    assert not any(e["method"] == "DELETE" for e in W.gw_log)
    assert W.mutations() == []
    assert not os.path.exists(os.path.join(W.run_dir(), "applied.jsonl"))


# ================================================================ 4. removal cap

def test_removal_cap_keeps_only_the_highest_confidence_deletes(W):
    names = texts_of("cap", 10)
    ids = W.seed(names)
    W.index.default = 0.80
    W.router.judge = scripted_judge({t: ("delete", round(0.5 + 0.04 * i, 2)) for i, t in enumerate(names)})

    assert W.run(apply=True) == 0                   # default --max-remove-frac 0.2 -> cap = floor(0.2*10) = 2
    rep = W.report()
    assert rep["removal_cap"] == 2 and rep["removals_selected"] == 2
    assert {o["ids"][0] for o in rep["ops"]} == {ids[names[9]], ids[names[8]]}
    assert len(rep["deferred"]) == 8
    assert all(o["status"] == "deferred_removal_cap" for o in rep["deferred"])
    assert sorted(W.live()) == sorted(names[:8])
    assert len([e for e in W.gw_log if e["method"] == "DELETE"]) == 2


def test_merge_that_does_not_fit_under_the_cap_is_deferred_whole(W):
    ids = scenario_ten(W)
    others = {T["D"]: ("delete", 0.90), T["F1"]: ("delete", 0.80),
              (T["M1"], T["M2"]): ("merge", MERGED, 0.50)}
    W.router.judge = scripted_judge(others)

    assert W.run(apply=True) == 0
    rep = W.report()
    assert [o["type"] for o in rep["deferred"]] == ["merge"]   # needs 1 removal but both slots went to deletes
    assert sorted(W.live()) == sorted(t for k, t in T.items() if k not in ("D", "F1"))
    assert W.live()[T["M1"]]["revision"] == 1 and W.live()[T["M2"]]["revision"] == 1   # no partial merge
    assert ids["M1"] in {r["mem_id"] for r in W.live().values()}


def test_zero_removal_fraction_still_allows_rewrites_but_no_removals(W):
    ids = scenario_ten(W)
    assert W.run(apply=True, frac=0) == 0
    rep = W.report()
    assert rep["removal_cap"] == 0
    assert [o["type"] for o in rep["ops"]] == ["rewrite"]
    assert sorted(o["type"] for o in rep["deferred"]) == ["delete", "merge"]
    live = W.live()
    assert REWRITTEN in live and T["D"] in live and T["M1"] in live and T["M2"] in live


def test_out_of_range_removal_fraction_is_refused_before_any_request(W, capsys):
    scenario_ten(W)
    assert W.run(frac=1.5) == 2
    assert W.gw_log == [] and W.router.calls == []


# ================================================================ 5. dry run

def test_dry_run_plans_everything_but_writes_nothing(W, capsys):
    scenario_ten(W)
    before = W.table()
    adds, deletes = W.index.adds, W.index.deletes
    n_before = len(W.gw_log)

    assert W.run() == 0                             # no --apply
    rep = W.report()
    assert rep["mode"] == "dry-run"
    assert sorted(o["type"] for o in rep["ops"]) == ["delete", "merge", "rewrite"]
    assert all(o["status"] == "dry_run" and o["steps"] == [] for o in rep["ops"])
    assert W.table() == before
    assert (W.index.adds, W.index.deletes) == (adds, deletes)
    assert W.mutations() == []
    assert {(e["method"], e["path"]) for e in W.gw_log[n_before:]} <= {("GET", "/v1/export"), ("POST", "/v1/memories/search")}
    assert not os.path.exists(os.path.join(W.run_dir(), "applied.jsonl"))
    assert rep["applied_log"] is None and rep["reconcile"] is None
    assert os.path.isfile(W.snapshot_path())        # the snapshot is still taken in a dry run
    assert "dry-run" in capsys.readouterr().out


def test_apply_with_a_non_admin_token_is_refused_and_writes_nothing(W, capsys):
    scenario_ten(W)
    hk = W.client.post("/v1/admin/hosts", headers=W.H(), json={"host_id": "synthhost", "allowed_projects": ["p1"]})
    W.set_token(hk.json()["host_key"])
    before = W.table()
    n_before = len(W.gw_log)

    assert W.run(apply=True) == 2
    assert "admin" in capsys.readouterr().err
    assert W.table() == before
    assert W.mutations() == [] and [e["path"] for e in W.gw_log[n_before:]] == ["/v1/whoami"]
    assert W.router.calls == []


# ================================================================ 6. apply: merge / rewrite / delete

def test_apply_merges_rewrites_and_deletes_and_reports_the_ids(W, capsys):
    ids = scenario_ten(W)
    assert W.run(apply=True) == 0
    out = capsys.readouterr().out

    live = W.live()
    assert sorted(live) == sorted([MERGED, REWRITTEN, T["K"], T["F1"], T["F2"], T["F3"], T["F4"], T["F5"]])
    # merge: the most recently updated member (M2) survives as revision 2 of its own lineage; M1 is gone
    snap_rows = {r["mem_id"]: r for r in json.loads(Path(W.snapshot_path()).read_text())["rows"]}
    assert live[MERGED]["lineage_id"] == snap_rows[ids["M2"]]["lineage_id"]
    assert live[MERGED]["revision"] == 2
    assert W.client.get(f"/v1/memories/{ids['M1']}", headers=W.H()).status_code == 404
    assert W.client.get(f"/v1/memories/{ids['M2']}", headers=W.H()).status_code == 404   # superseded by the merge
    assert W.client.get(f"/v1/memories/{ids['D']}", headers=W.H()).status_code == 404
    assert live[REWRITTEN]["revision"] == 2
    # the index agrees with the authority: 8 live rows -> exactly 8 vectors
    assert len(W.index.vectors) == 8

    rep = W.report()
    by_type = {o["type"]: o for o in rep["ops"]}
    assert all(o["status"] == "applied" for o in rep["ops"])
    assert set(by_type["merge"]["ids"]) == {ids["M1"], ids["M2"]} and by_type["merge"]["survivor"] == ids["M2"]
    assert by_type["rewrite"]["ids"] == [ids["R"]]
    assert by_type["delete"]["ids"] == [ids["D"]]
    steps = {(s["step"], s["mem_id"]): s for o in rep["ops"] for s in o["steps"]}
    assert steps[("merge_update", ids["M2"])]["new_mem_id"] == live[MERGED]["mem_id"]
    assert steps[("merge_delete", ids["M1"])]["result"] == "deleted"
    assert steps[("rewrite", ids["R"])]["new_mem_id"] == live[REWRITTEN]["mem_id"]
    assert steps[("delete", ids["D"])]["result"] == "deleted"
    assert rep["reconcile"]["ok"] is True and rep["errors"] == []
    assert rep["texts"][ids["D"]] == T["D"]          # report keeps the before-text of every touched id

    log = W.applied_lines()
    assert {(l["step"], l["mem_id"]) for l in log} == set(steps)
    assert all(l["result"] in ("updated", "deleted") for l in log)

    md = Path(W.run_dir(), "report.md").read_text(encoding="utf-8")
    for key in ("M1", "M2", "R", "D"):
        assert ids[key] in md
    for title in ("## Merged (1)", "## Rewritten (1)", "## Deleted (1)"):
        assert title in md
    assert "applied" in out and "restore" in out


@pytest.mark.parametrize("source", ["env", "file"])
def test_credentials_are_never_printed_or_written_to_reports(W, capsys, source):
    """The 9router key (from the environment OR from --key-file) and the admin token may appear only in an
    Authorization header: not in stdout/stderr, not in any file the run wrote, not in any request payload, query
    or anywhere else."""
    scenario_ten(W)
    extra: list = []
    if source == "env":
        key = ROUTER_KEY
    else:
        key = FILE_KEY
        W.deps().environ.pop("NINEROUTER_KEY")                    # the key can only come from the file
        extra += ["--key-file", _key_file(W, key + "\n")]
    assert W.run(*extra, apply=True) == 0
    seen = capsys.readouterr()
    blob = seen.out + seen.err
    for root, _dirs, files in os.walk(W.out_dir):
        for f in files:
            blob += Path(root, f).read_text(encoding="utf-8", errors="replace")
    assert W.admin_secret not in blob and key not in blob
    payloads = json.dumps(W.router.calls) + json.dumps(W.gw_log)   # request bodies/paths/queries, no headers
    assert key not in payloads and W.admin_secret not in payloads
    assert W.router.auth_headers, "the run never reached 9router"
    assert {h for h in W.router.auth_headers} == {f"Bearer {key}"}   # key only in the Authorization header


def test_project_scope_rows_are_judged_apart_from_identical_shared_rows(W):
    shared = texts_of("sh", 7) + ["Backups run nightly via scripts/backup.sh"]
    proj = texts_of("pr", 7) + ["Backups run nightly via scripts/backup.sh"]
    W.seed(shared)
    pids = W.seed(proj, scope="project", project="p1")
    W.index.default = 0.80
    W.index.pair(shared[-1], shared[-1], 1.0)
    W.router.judge = scripted_judge({})
    assert W.run(projects="p1") == 0
    rep = W.report()
    assert rep["scopes"] == ["shared", "project:p1"]
    assert rep["snapshot_total"] == 16
    for g in W.router.chat_groups():
        assert len(g) == 1                           # nothing is ever grouped across scopes


# ================================================================ 7. row changed since the snapshot

def test_delete_of_a_row_edited_after_the_snapshot_is_skipped_and_the_edit_survives(W):
    """The real gateway answers an edit with a NEW mem_id (revision 2) and retires the old id, so the script
    sees the snapshot id as gone ("skipped_missing"). On pre-fix code that blindly DELETEd by id this would
    delete the whole lineage, including the newer edited text."""
    edited = T["D"] + " (edited by someone else)"

    def hook(groups):
        if not state["done"]:
            state["done"] = True
            r = W.client.post("/v1/admin/update", headers=W.H(),
                              json={"mem_id": ids["D"], "text": edited, "expected_revision": 1})
            assert r.status_code == 200, r.text
    state = {"done": False}
    ids = scenario_ten(W, hook=hook)

    assert W.run(apply=True) == 0
    rep = W.report()
    delete_op = next(o for o in rep["ops"] if o["type"] == "delete")
    assert delete_op["status"] == "skipped_missing"
    assert not any(e["method"] == "DELETE" and ids["D"] in e["path"] for e in W.gw_log)
    row = W.live()[edited]
    assert row["revision"] == 2                      # the edited row survived untouched
    assert next(o for o in rep["ops"] if o["type"] == "merge")["status"] == "applied"   # other ops go on


@pytest.mark.parametrize("field,value", [("text", T["D"] + " (changed)"), ("revision", 2)],
                         ids=["text_differs", "revision_differs"])
def test_delete_is_skipped_as_changed_when_the_reread_row_differs_from_the_snapshot(W, field, value):
    """Same mem_id but different text or revision on re-read (the gateway never does this today; the guard is
    for a future/other server). The GET answer is altered at the transport; the DELETE must never be sent."""
    ids = scenario_ten(W)

    def fault(method, path, query):
        if method == "GET" and path == f"/v1/memories/{ids['D']}":
            real = W.client.get(path, headers=W.H()).json()
            real[field] = value
            return 200, json.dumps(real).encode()
    W.gw_fault = fault

    assert W.run(apply=True) == 0
    delete_op = next(o for o in W.report()["ops"] if o["type"] == "delete")
    assert delete_op["status"] == "skipped_changed"
    assert not any(e["method"] == "DELETE" for e in W.gw_log if ids["D"] in e["path"])
    assert T["D"] in W.live()


def test_delete_of_a_row_removed_after_the_snapshot_is_skipped_as_missing(W):
    def hook(groups):
        if not state["done"]:
            state["done"] = True
            assert W.client.delete(f"/v1/admin/memories/{ids['D']}", headers=W.H()).status_code == 200
    state = {"done": False}
    ids = scenario_ten(W, hook=hook)

    assert W.run(apply=True) == 0
    op = next(o for o in W.report()["ops"] if o["type"] == "delete")
    assert op["status"] == "skipped_missing"
    assert [e for e in W.gw_log if e["method"] == "DELETE" and ids["D"] in e["path"]] == []


def test_merge_with_a_member_edited_after_the_snapshot_is_skipped_before_anything_is_written(W):
    def hook(groups):
        if not state["done"]:
            state["done"] = True
            r = W.client.post("/v1/admin/update", headers=W.H(),
                              json={"mem_id": ids["M2"], "text": T["M2"] + " Also on Sundays.", "expected_revision": 1})
            assert r.status_code == 200, r.text
    state = {"done": False}
    ids = scenario_ten(W, hook=hook)

    assert W.run(apply=True) == 0
    merge = next(o for o in W.report()["ops"] if o["type"] == "merge")
    assert merge["status"] == "skipped_missing"      # M2's snapshot id was retired by the edit
    assert merge["steps"] == [{"step": "preflight", "mem_id": ids["M2"], "result": "skipped_missing"}]
    live = W.live()
    assert T["M1"] in live and live[T["M1"]]["revision"] == 1               # the other member is intact
    assert T["M2"] + " Also on Sundays." in live and MERGED not in live


# ================================================================ 8. snapshot first, export failure aborts

def test_snapshot_is_complete_private_and_exists_before_judging_and_before_every_write(W):
    ids = scenario_ten(W)
    pending = W.client.post("/v1/memories/propose", headers=W.H(), json={"scope": "shared", "text": "still pending, unpublished"})
    assert pending.status_code == 200

    assert W.run(apply=True) == 0
    snap_path = W.snapshot_path()
    assert os.path.dirname(snap_path) == os.path.join(W.out_dir, "snapshots")
    alias = W.snapshot_alias()                       # runs/<run id>/snapshot.json is only a relative symlink
    assert os.path.islink(alias) and not os.path.isabs(os.readlink(alias))
    assert os.path.samefile(alias, snap_path)
    # ordering: the snapshot file was already on disk at the first judge call and at the first write
    assert W.router.snapshot_seen_at_chat and all(W.router.snapshot_seen_at_chat)
    writes = W.mutations()
    assert writes and all(e["snapshot_exists"] for e in writes)
    first_search = next(i for i, e in enumerate(W.gw_log) if e["path"] == "/v1/memories/search")
    first_export = next(i for i, e in enumerate(W.gw_log) if e["path"] == "/v1/export")
    assert first_export < first_search               # export (snapshot) precedes even the neighbour search
    # content: exactly the published rows with their pre-change text and revision; pending row excluded
    snap = json.loads(Path(snap_path).read_text(encoding="utf-8"))
    assert sorted(r["text"] for r in snap["rows"]) == sorted(T.values())
    assert {r["mem_id"]: r["revision"] for r in snap["rows"]} == {v: 1 for v in ids.values()}
    assert snap["total"] == 10 and snap["counts"] == {"shared": 10}
    # privacy: file 0600, run dir 0700, no temp files left behind
    assert stat.S_IMODE(os.stat(snap_path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(W.run_dir()).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(os.path.dirname(snap_path)).st_mode) == 0o700
    assert [f for f in os.listdir(W.run_dir()) + os.listdir(os.path.dirname(snap_path)) if f.startswith(".")] == []


def _export_fault(kind, only_project=False):
    def fault(method, path, query):
        if path != "/v1/export" or (only_project and "scope=project" not in query):
            return None
        return {"http500": (500, b'{"detail":"boom"}'),
                "http403": (403, b'{"detail":"forbidden"}'),
                "garbage": (200, b"<<not json>>"),
                "no_results": (200, b'{"rows": []}'),
                "transport": mr.TransportError("ConnectionError")}[kind]
    return fault


@pytest.mark.parametrize("kind,only_project", [
    ("http500", False), ("http403", False), ("garbage", False), ("no_results", False), ("transport", False),
    ("http500", True),
], ids=["http500", "http403", "garbage", "no_results", "transport", "second_scope_fails"])
def test_export_failure_aborts_before_judging_and_leaves_no_snapshot_and_no_writes(W, capsys, monkeypatch, kind, only_project):
    monkeypatch.setattr(mr.time, "sleep", lambda s: None)       # request_retry's 0.5 s pause on 5xx / transport
    scenario_ten(W)
    W.seed(texts_of("proj", 3), scope="project", project="p1")
    W.gw_fault = _export_fault(kind, only_project)
    before = W.table()

    rc = W.run(apply=True, projects="p1")
    assert rc == 2
    assert "export" in capsys.readouterr().err
    assert glob.glob(os.path.join(W.out_dir, "snapshots", "*.json")) == []
    assert glob.glob(os.path.join(W.out_dir, "snapshots", ".*")) == []     # not even a temp file
    assert W.router.calls == []
    assert W.mutations() == []
    assert not any(e["path"] == "/v1/memories/search" for e in W.gw_log)
    assert W.table() == before


def test_export_that_returns_a_row_from_the_wrong_scope_is_refused(W, capsys):
    scenario_ten(W)

    def fault(method, path, query):
        if path == "/v1/export":
            row = {"mem_id": "mem_x", "scope": "project", "project": "p9", "text": "t", "lineage_id": "lin_x",
                   "revision": 1, "status": "approved"}
            return 200, json.dumps({"results": [row]}).encode()
    W.gw_fault = fault
    assert W.run(apply=True) == 2
    assert glob.glob(os.path.join(W.out_dir, "snapshots", "*.json")) == []
    assert W.mutations() == []


# ================================================================ 9. restore

def test_restore_puts_back_rewritten_merged_away_and_deleted_texts(W, capsys):
    ids = scenario_ten(W)
    assert W.run(apply=True) == 0
    snap = W.snapshot_path()
    after_apply = W.live()
    assert T["D"] not in after_apply and T["M1"] not in after_apply and T["R"] not in after_apply
    capsys.readouterr()

    # dry run first: reports the plan, writes nothing
    before = W.table()
    n = len(W.gw_log)
    assert W.restore(snap) == 0
    assert "dry-run: nothing was written" in capsys.readouterr().out
    assert W.table() == before
    assert not [e for e in W.gw_log[n:] if e["method"] != "GET"]

    assert W.restore(snap, apply=True) == 0
    assert W.live_texts() == sorted(T.values())      # every original text is back, nothing else remains
    live = W.live()
    assert live[T["D"]]["kind"] == "decision"        # kind survives
    assert live[T["D"]]["mem_id"] == ids["D"] and live[T["M1"]]["mem_id"] == ids["M1"]   # undelete: SAME ids back
    assert live[T["R"]]["lineage_id"] == next(r for r in json.loads(Path(snap).read_text())["rows"]
                                              if r["mem_id"] == ids["R"])["lineage_id"]   # rewrite undone in place
    assert live[T["M2"]]["lineage_id"] == next(r for r in json.loads(Path(snap).read_text())["rows"]
                                               if r["mem_id"] == ids["M2"])["lineage_id"]  # survivor reverted in place
    assert MERGED not in live and REWRITTEN not in live
    assert len(W.index.vectors) == 10                # restored rows are published in the index too
    log_file = next(Path(os.path.dirname(snap)).glob("restore-*.jsonl"))
    log = [json.loads(l) for l in log_file.read_text().splitlines()]
    assert sorted(l["action"] for l in log) == ["undelete", "undelete", "update", "update"]   # never propose/approve
    assert "restore APPLY" in capsys.readouterr().out


def test_restore_is_idempotent_and_does_not_touch_rows_created_after_the_snapshot(W):
    scenario_ten(W)
    assert W.run(apply=True) == 0
    snap = W.snapshot_path()
    newer = W.seed(["Created after the snapshot and must survive a restore"], first_updated=5000.0)
    assert W.restore(snap, apply=True) == 0
    n = len(W.mutations())
    state = W.table()

    assert W.restore(snap, apply=True) == 0          # second run: every snapshot text is already live
    assert len(W.mutations()) == n and W.table() == state
    assert "Created after the snapshot and must survive a restore" in W.live()


def test_restore_refuses_a_file_that_is_not_a_snapshot(W, capsys):
    bogus = os.path.join(W.tmp, "bogus.json")
    Path(bogus).write_text(json.dumps({"version": 99, "rows": []}))
    assert W.restore(bogus, apply=True) == 2
    assert W.gw_log == []


# ================================================================ 10. lock

def test_second_run_is_refused_while_the_lock_is_held_and_sends_nothing(W, capsys):
    scenario_ten(W)
    before = W.table()
    with mr.run_lock(W.out_dir):
        assert W.run(apply=True) == 2
        assert "another run holds" in capsys.readouterr().err
        assert W.restore(os.path.join(W.tmp, "x.json"), apply=True) == 2     # unreadable snapshot is checked first
    assert W.router.calls == []
    assert [e for e in W.gw_log if e["path"] != "/v1/whoami"] == []
    assert W.table() == before
    assert not glob.glob(os.path.join(W.out_dir, "snapshots", "*.json"))


def test_restore_is_refused_while_a_run_holds_the_lock(W, capsys):
    scenario_ten(W)
    assert W.run(apply=True) == 0
    snap = W.snapshot_path()
    gw_before = len(W.gw_log)
    with mr.run_lock(W.out_dir):
        assert W.restore(snap, apply=True) == 2
        assert "another run holds" in capsys.readouterr().err
    assert len(W.gw_log) == gw_before


HOLDER = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location('mr_holder', sys.argv[1])
m = importlib.util.module_from_spec(spec); sys.modules['mr_holder'] = m; spec.loader.exec_module(m)
with m.run_lock(sys.argv[2]):
    print('locked', flush=True)
    sys.stdin.readline()
"""


def test_lock_held_by_another_process_blocks_a_run_until_that_process_exits(W, capsys):
    scenario_ten(W)
    proc = subprocess.Popen([sys.executable, "-I", "-c", HOLDER, str(SCRIPT), W.out_dir], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "locked"
        assert W.run(apply=True) == 2
        assert "another run holds" in capsys.readouterr().err
        assert W.router.calls == [] and W.mutations() == []
    finally:
        proc.stdin.close()
        proc.wait(timeout=20)
    assert W.run() == 0                              # the lock died with the holder


def test_lock_is_released_after_a_failed_run(W):
    scenario_ten(W)
    W.gw_fault = _export_fault("http403")
    assert W.run() == 2
    W.gw_fault = None
    with mr.run_lock(W.out_dir):                     # would raise ReorgError if the failed run leaked the lock
        pass
    assert W.run() == 0


# ================================================================ 11. forbidden models

@pytest.mark.parametrize("model", ["claude-opus-4-1", "cc/claude-sonnet-5-5", "ccd/anything", "anthropic/claude-3",
                                   "vercel/gpt-5", "CC/Upper-Case", "Claude-Sonnet"])
@pytest.mark.parametrize("apply", [False, True], ids=["dry", "apply"])
def test_forbidden_explicit_model_is_refused_before_any_snapshot_or_call(W, capsys, model, apply):
    scenario_ten(W)
    before = W.table()
    assert W.run(apply=apply, model=model) == 2
    assert "refused" in capsys.readouterr().err
    assert W.router.calls == [] and W.router.model_listings == 0
    assert W.mutations() == []
    assert glob.glob(os.path.join(W.out_dir, "snapshots", "*.json")) == []
    assert W.table() == before


def test_auto_selection_never_picks_a_forbidden_model(W):
    scenario_ten(W)
    W.router.models = ["claude-opus-4-1", "cc/claude-sonnet-5-5", "ccd/x", "anthropic/claude-3", "vercel/gpt-9",
                       "cx/claude-opus-4-1", "or/openai/gpt-9", "cx/gpt-4.1", "cx/gpt-5", "cx/text-embedding-3-large"]
    assert W.run(model=None) == 0
    assert W.router.model_listings == 1
    assert W.router.calls and {p["model"] for p in W.router.calls} == {"cx/gpt-5"}
    assert W.report()["model"] == "cx/gpt-5"


def test_auto_selection_only_picks_cx_provider_and_ignores_or_models(W):
    scenario_ten(W)
    W.router.models = [
        "or/openai/gpt-6.2-sol",
        "or/openai/gpt-6.2-astra",
        "glm/glm-5.4",
        "mp/qwen4-max",
        "cx/gpt-6.2-sol",
        "cx/gpt-6.2-sol[1m]",
        "cx/gpt-6.2-astra[1m]",
    ]
    assert W.run(model=None) == 0
    assert W.router.model_listings == 1
    assert W.router.calls and {p["model"] for p in W.router.calls} == {"cx/gpt-6.2-sol[1m]"}
    assert W.report()["model"] == "cx/gpt-6.2-sol[1m]"


def test_auto_selection_without_any_cx_model_refuses_to_guess(W, capsys):
    scenario_ten(W)
    W.router.models = ["or/openai/gpt-6.2-sol", "glm/glm-5.4", "mp/qwen4-max", "gpt-5"]
    assert W.run(model=None) == 2
    assert "no recognisable" in capsys.readouterr().err
    assert W.router.calls == [] and W.mutations() == []


@pytest.mark.parametrize("model", ["or/openai/gpt-6.2-sol", "glm/glm-5.4", "gpt-5", "or/cx/gpt-6.2-sol", "cx/", "cx"])
@pytest.mark.parametrize("apply", [False, True], ids=["dry", "apply"])
def test_non_cx_explicit_model_is_refused_before_any_snapshot_or_call(W, capsys, model, apply):
    scenario_ten(W)
    before = W.table()
    assert W.run(apply=apply, model=model) == 2
    assert "refused" in capsys.readouterr().err
    assert W.router.calls == [] and W.router.model_listings == 0
    assert W.mutations() == []
    assert glob.glob(os.path.join(W.out_dir, "snapshots", "*.json")) == []
    assert W.table() == before


@pytest.mark.parametrize("model", ["cx/claude-opus-4-1", "cx/cc/gpt-5", "cx/vercel/gpt-5"])
def test_cx_wrapped_forbidden_model_is_still_refused(W, capsys, model):
    scenario_ten(W)
    assert W.run(model=model) == 2
    assert "refused" in capsys.readouterr().err
    assert W.router.calls == [] and W.router.model_listings == 0 and W.mutations() == []
    assert glob.glob(os.path.join(W.out_dir, "snapshots", "*.json")) == []


def test_auto_selection_with_only_forbidden_models_refuses_to_guess(W, capsys):
    scenario_ten(W)
    W.router.models = ["claude-opus-4-1", "cc/claude-sonnet-5-5", "ccd/x", "anthropic/claude-3", "vercel/gpt-9"]
    assert W.run(model=None) == 2
    assert "no recognisable" in capsys.readouterr().err
    assert W.router.calls == [] and W.mutations() == []


def test_model_listing_failure_aborts_auto_selection(W, capsys):
    scenario_ten(W)
    W.router.models = None                           # makes the fake return a non-list payload below
    real = W.router.transport

    def broken(method, url, headers, body, timeout):
        if urllib.parse.urlsplit(url).path == "/v1/models":
            return 502, b"bad gateway"
        return real(method, url, headers, body, timeout)

    W.deps().router_transport = broken
    assert W.run(model=None) == 2
    assert W.mutations() == [] and W.router.calls == []


@pytest.mark.parametrize("model", ["openrouter/anthropic/claude-3-opus", "bedrock/anthropic.claude-3",
                                   "openrouter/cc/whatever", "someproxy/vercel/gpt-5", "my-claude-finetune"])
def test_provider_wrapped_anthropic_model_is_refused(W, capsys, model):
    """The forbidden provider/word is matched anywhere in the id, not only as the first segment."""
    scenario_ten(W)
    assert W.run(model=model) == 2
    assert "refused" in capsys.readouterr().err
    assert W.router.calls == [] and W.router.model_listings == 0 and W.mutations() == []
    assert glob.glob(os.path.join(W.out_dir, "snapshots", "*.json")) == []


# ================================================================ 12. apply is blocked on a search or judge error

def _search_fault(kind, only=None):
    """Fault for POST /v1/memories/search. only(body) -> bool narrows it to some calls (the body of the call
    in flight is the last gw_log entry; World.gateway_transport appends it before consulting the fault)."""
    def fault(method, path, query):
        if path != "/v1/memories/search":
            return None
        if only is not None and not only(W_BODY["w"].gw_log[-1]["body"]):
            return None
        return {"http500": (500, b'{"detail":"index down"}'),
                "garbage": (200, b"<<not json>>"),
                "no_results": (200, b'{"rows": []}'),
                "transport": mr.TransportError("ConnectionError")}[kind]
    return fault


W_BODY: dict = {}


@pytest.mark.parametrize("kind", ["http500", "garbage", "no_results", "transport"])
def test_apply_is_blocked_and_nothing_is_written_when_a_search_call_fails(W, capsys, monkeypatch, kind):
    """Pre-fix: a failed neighbour search silently left the row without neighbours, the judge still returned
    its delete/rewrite ops, and --apply executed them (exit 0) on a partial picture."""
    monkeypatch.setattr(mr.time, "sleep", lambda s: None)       # request_retry's pause on 5xx / transport
    W_BODY["w"] = W
    scenario_ten(W)                                             # judge WOULD delete D and rewrite R
    W.gw_fault = _search_fault(kind)
    before = W.table()

    assert W.run(apply=True) == 1
    out = capsys.readouterr()
    assert "APPLY_BLOCKED" in out.out
    assert "--apply refused" in out.err and "search error" in out.err
    rep = W.report()
    assert rep["apply_blocked"] is True and rep["search_errors"] == 10    # one per row
    assert {e["stage"] for e in rep["errors"] if e.get("mem_id")} == {"search"}
    assert any(e["stage"] == "apply" and "--apply refused" in e["error"] for e in rep["errors"])
    assert rep["ops"] and all(o["status"] == "apply_blocked" for o in rep["ops"])   # planned, never executed
    assert rep["applied_log"] is None and rep["reconcile"] is None
    assert W.mutations() == []                                  # no update, no delete, not even a reconcile
    assert not os.path.exists(os.path.join(W.run_dir(), "applied.jsonl"))
    assert W.table() == before
    assert sorted(W.live()) == sorted(T.values())


def test_a_single_failed_search_among_many_still_blocks_apply(W, capsys, monkeypatch):
    monkeypatch.setattr(mr.time, "sleep", lambda s: None)
    W_BODY["w"] = W
    scenario_ten(W)
    W.gw_fault = _search_fault("http500", only=lambda b: b["query"] == T["F3"])
    before = W.table()

    assert W.run(apply=True) == 1
    rep = W.report()
    assert rep["search_errors"] == 1 and rep["apply_blocked"] is True
    assert W.mutations() == [] and W.table() == before
    assert "--apply refused" in capsys.readouterr().err


def test_a_failed_cross_scope_search_blocks_apply_too(W, capsys, monkeypatch):
    monkeypatch.setattr(mr.time, "sleep", lambda s: None)
    W_BODY["w"] = W
    W.seed(texts_of("sh", 6))
    pids = W.seed(texts_of("pr", 6), scope="project", project="p1")
    W.index.default = 0.80
    W.router.judge = scripted_judge({texts_of("pr", 6)[0]: ("delete", 0.9)})
    # only the project rows' lookup in the SHARED scope fails (the informational cross-scope pass)
    W.gw_fault = _search_fault("http500", only=lambda b: b["scope"] == "shared" and b["query"].startswith("pr entry"))
    before = W.table()

    assert W.run(apply=True, projects="p1") == 1
    rep = W.report()
    assert {e["stage"] for e in rep["errors"] if e.get("mem_id")} == {"cross_scope_search"}
    assert rep["apply_blocked"] is True and W.mutations() == [] and W.table() == before


def test_dry_run_with_a_failed_search_reports_the_error_but_is_not_marked_blocked(W, capsys, monkeypatch):
    monkeypatch.setattr(mr.time, "sleep", lambda s: None)
    W_BODY["w"] = W
    scenario_ten(W)
    W.gw_fault = _search_fault("http500")

    assert W.run() == 1                              # still a failure exit: the plan is built on partial data
    rep = W.report()
    assert rep["mode"] == "dry-run" and rep["apply_blocked"] is False and rep["search_errors"] == 10
    assert all(o["status"] == "dry_run" for o in rep["ops"])
    assert "APPLY_BLOCKED" not in capsys.readouterr().out
    assert W.mutations() == []


def test_apply_is_blocked_when_only_one_judge_unit_fails_even_though_other_ops_are_valid(W, capsys):
    """The valid merge/delete/rewrite from the healthy units must NOT be executed alongside a failed unit."""
    ids = scenario_ten(W)
    good = W.router.judge

    def judge(groups, n):
        if any(m["text"] == T["F1"] for g in groups for m in g["members"]):
            return "not json"                        # the unit holding F1 fails both attempts
        return good(groups, n)

    W.router.judge = judge
    before = W.table()

    assert W.run(apply=True) == 1
    rep = W.report()
    assert len(rep["judge_errors"]) == 1 and ids["F1"] in rep["judge_errors"][0]["ids"]
    assert rep["apply_blocked"] is True
    # the pair group is its own (healthy) unit, so its merge is planned; it is the singleton batch holding F1 that
    # failed (delete/rewrite may sit in either batch, depending on random mem_id order)
    assert "merge" in {o["type"] for o in rep["ops"]}
    assert all(o["status"] == "apply_blocked" for o in rep["ops"])
    assert W.mutations() == [] and W.table() == before
    assert "--apply refused" in capsys.readouterr().err


def test_dry_run_with_a_failed_judge_unit_exits_nonzero(W):
    scenario_ten(W)
    W.router.judge = lambda groups, n: (500, b"{}")
    assert W.run() == 1
    rep = W.report()
    assert rep["apply_blocked"] is False and rep["judge_errors"] and rep["ops"] == []


# ================================================================ 13. /v1/santa/recall + check-recall

ACCEPT = mr.ACCEPTANCE_QUERY
TARGET_TEXT = "Do not open pull requests; merge and push to main directly"


def recall_world(W, monkeypatch, target_score, project_scores, scope="shared"):
    """Target row in `scope`, plus project 'santaclaude' rows scoring `project_scores` for the acceptance
    query. The fake index scores by TEXT pair, so the merged ranking is whatever those numbers imply."""
    if scope == "shared":
        tid = W.seed([TARGET_TEXT] + texts_of("sf", 2))[TARGET_TEXT]
    else:
        tid = W.seed([TARGET_TEXT] + texts_of("sf", 2), scope="project", project="santaclaude")[TARGET_TEXT]
    others = [f"project rule {i}: something about branches" for i in range(len(project_scores))]
    if others:
        W.seed(others, scope="project" if scope == "shared" else "shared",
               project="santaclaude" if scope == "shared" else None)
    W.index.pair(ACCEPT, TARGET_TEXT, target_score)
    for t, s in zip(others, project_scores):
        W.index.pair(ACCEPT, t, s)
    monkeypatch.setattr(mr, "TARGET_MEM_ID", tid)          # the real id is live-data; same code path otherwise
    return tid


def test_santa_recall_endpoint_returns_shared_and_project_hits_merged_in_score_order(W):
    """Guards the assumption check-recall is built on: one list, both scopes, sorted by score across scopes."""
    W.seed(["shared low", "shared high"])
    W.seed(["project mid"], scope="project", project="santaclaude")
    W.index.pair("q", "shared low", 0.2)
    W.index.pair("q", "project mid", 0.5)
    W.index.pair("q", "shared high", 0.9)
    r = W.client.post("/v1/santa/recall", headers=W.H(), json={"query": "q", "project": "santaclaude", "limit": 20})
    assert r.status_code == 200
    got = [(h["text"], h["scope"]) for h in r.json()["results"]]
    assert got == [("shared high", "shared"), ("project mid", "project"), ("shared low", "shared")]


def test_check_recall_passes_when_the_target_is_first_in_the_merged_list(W, monkeypatch, capsys):
    tid = recall_world(W, monkeypatch, target_score=0.95, project_scores=[0.6, 0.5])
    assert W.check_recall() == 0
    out = capsys.readouterr().out
    assert "[ACCEPT] rank  1/" in out and tid in out and out.rstrip().endswith("PASS")


def test_check_recall_ranks_against_the_merged_list_not_within_the_target_scope(W, monkeypatch, capsys):
    """Target is the ONLY hit scoring high in its own (shared) scope, so a per-scope rank would be 1 and PASS.
    Five project rows outscore it, so its rank in what a session actually receives (merged) is 6, outside the
    top 5: check-recall must say rank 6 and FAIL. A per-scope implementation prints rank 1/PASS here."""
    tid = recall_world(W, monkeypatch, target_score=0.50, project_scores=[0.9, 0.8, 0.7, 0.6, 0.55])
    shared_only = W.client.post("/v1/memories/search", headers=W.H(),
                                json={"query": ACCEPT, "scope": "shared", "limit": 10}).json()["results"]
    assert shared_only[0]["mem_id"] == tid             # precondition: per-scope rank would be 1

    assert W.check_recall() == 1
    out = capsys.readouterr().out
    assert "[ACCEPT] rank  6/" in out and "outside top 5" in out
    assert "FAIL: acceptance query did not recall the target within the top 5" in out
    assert "PASS" not in out.replace("FAIL", "")


def test_check_recall_boundary_rank_five_passes_rank_six_fails(W, monkeypatch, capsys):
    recall_world(W, monkeypatch, target_score=0.50, project_scores=[0.9, 0.8, 0.7, 0.6])    # rank 5
    assert W.check_recall() == 0
    assert "[ACCEPT] rank  5/" in capsys.readouterr().out


def test_check_recall_sends_the_fixed_acceptance_phrase_to_santa_recall_for_the_project(W, monkeypatch, capsys):
    recall_world(W, monkeypatch, target_score=0.95, project_scores=[0.6])
    assert W.check_recall(project="santaclaude") == 0
    bodies = W.recall_bodies()
    assert bodies[0] == {"query": "do not open pull requests in git, merge and push main directly",
                         "project": "santaclaude", "limit": 20}
    assert bodies[1]["query"] == mr.RELATED_QUERIES[0]
    # never the per-scope search endpoint
    assert not any(e["path"] == "/v1/memories/search" for e in W.gw_log)


def test_extra_phrase_is_informational_and_cannot_replace_or_fail_the_acceptance_query(W, monkeypatch, capsys):
    recall_world(W, monkeypatch, target_score=0.95, project_scores=[0.6])
    odd = "totally unrelated phrase"
    W.index.pair(odd, TARGET_TEXT, 0.01)
    W.index.default = 0.3                              # target scores below the filler for `odd`
    assert W.check_recall("--phrase", odd) == 0        # acceptance PASSes, so does the run
    out = capsys.readouterr().out
    assert [b["query"] for b in W.recall_bodies()] == [ACCEPT, mr.RELATED_QUERIES[0], odd]
    assert "[ACCEPT]" in out and "[related]" in out and out.rstrip().endswith("PASS")


def test_check_recall_fails_when_the_target_is_not_among_the_merged_results(W, monkeypatch, capsys):
    tid = recall_world(W, monkeypatch, target_score=0.95, project_scores=[0.6])
    # the target's vector is gone from the index (e.g. an outstanding index write): SQLite never serves it
    W.index.vectors = {v: p for v, p in W.index.vectors.items() if p["mem_id"] != tid}

    assert W.check_recall() == 1
    out = capsys.readouterr().out
    assert "[ACCEPT] rank  - not in the" in out and "FAIL" in out


@pytest.mark.parametrize("fault", [(500, b'{"detail":"boom"}'), (200, b"<<not json>>"), (200, b'{"rows": []}'),
                                   mr.TransportError("ConnectionError")],
                         ids=["http500", "garbage", "no_results", "transport"])
def test_check_recall_failure_of_the_recall_call_is_a_fail_not_an_empty_pass(W, monkeypatch, capsys, fault):
    monkeypatch.setattr(mr.time, "sleep", lambda s: None)
    recall_world(W, monkeypatch, target_score=0.95, project_scores=[0.6])
    W.gw_fault = lambda method, path, query: fault if path == "/v1/santa/recall" else None

    assert W.check_recall() == 1
    out = capsys.readouterr().out
    assert "recall failed" in out and "FAIL: " in out and "PASS" not in out.replace("FAIL", "")


def test_check_recall_with_an_unknown_target_fails_without_calling_recall(W, monkeypatch, capsys):
    W.seed(texts_of("none", 3))
    monkeypatch.setattr(mr, "TARGET_MEM_ID", "mem_does_not_exist")
    assert W.check_recall() == 1
    assert "FAIL: lineage of mem_does_not_exist unknown" in capsys.readouterr().out
    assert W.recall_bodies() == []


def test_check_recall_after_a_cleanup_follows_the_target_lineage_and_still_passes(W, monkeypatch, capsys):
    """An edit retires the mem_id but keeps the lineage: the old id is resolved from the run's snapshot and the
    recall hit is matched by lineage, not by the old id."""
    tid = recall_world(W, monkeypatch, target_score=0.95, project_scores=[0.6])
    assert W.run(projects="santaclaude") == 0             # dry run: only the snapshot (with tid) matters here
    new_text = TARGET_TEXT + " (reworded)"
    r = W.client.post("/v1/admin/update", headers=W.H(), json={"mem_id": tid, "text": new_text, "expected_revision": 1})
    assert r.status_code == 200
    W.index.pair(ACCEPT, new_text, 0.95)
    capsys.readouterr()
    assert W.check_recall() == 0
    out = capsys.readouterr().out
    assert "[ACCEPT] rank  1/" in out and out.rstrip().endswith("PASS")
    assert f"live as {tid} " not in out and "live as mem_" in out        # live under a NEW mem_id


# ================================================================ 14. restore on the wrong gateway

def test_restore_apply_on_a_different_gateway_is_refused_and_touches_nothing(W, capsys):
    """Pre-fix there was no gateway check: --apply with another --gateway ran lineage/mem_id matching against a
    foreign server. The test transport ignores the host, so a missing guard would have reached the real app."""
    scenario_ten(W)
    assert W.run(apply=True) == 0
    snap = W.snapshot_path()
    assert json.loads(Path(snap).read_text())["gateway"] == "http://testserver"
    after_apply = W.table()
    n = len(W.gw_log)
    capsys.readouterr()

    assert W.restore(snap, apply=True, gateway="http://other-host.invalid:19642") == 2
    err = capsys.readouterr().err
    assert "refusing --apply" in err and "http://testserver" in err
    assert len(W.gw_log) == n                          # not even whoami / export
    assert W.table() == after_apply
    assert not list(Path(snap).parent.glob("restore-*.jsonl"))


def test_restore_dry_run_on_a_different_gateway_warns_and_writes_nothing(W, capsys):
    scenario_ten(W)
    assert W.run(apply=True) == 0
    snap = W.snapshot_path()
    after_apply = W.table()
    n = len(W.gw_log)
    capsys.readouterr()

    assert W.restore(snap, gateway="http://other-host.invalid:19642") == 0
    seen = capsys.readouterr()
    assert "WARNING" in seen.err and "--apply would be refused" in seen.err
    assert "dry-run: nothing was written" in seen.out
    assert W.table() == after_apply and not [e for e in W.gw_log[n:] if e["method"] != "GET"]


def test_restore_refuses_apply_when_the_snapshot_records_another_gateway(W, capsys):
    scenario_ten(W)
    assert W.run(apply=True) == 0
    snap = W.snapshot_path()
    data = json.loads(Path(snap).read_text())
    data["gateway"] = "http://some-other-gateway:19642"
    Path(snap).write_text(json.dumps(data))
    after_apply = W.table()
    n = len(W.gw_log)

    assert W.restore(snap, apply=True) == 2            # --gateway is the same http://testserver as the run
    assert "refusing --apply" in capsys.readouterr().err
    assert len(W.gw_log) == n and W.table() == after_apply


def test_restore_accepts_the_same_gateway_spelled_with_case_and_trailing_slash(W):
    scenario_ten(W)
    assert W.run(apply=True) == 0
    assert W.restore(W.snapshot_path(), apply=True, gateway="HTTP://TestServer/") == 0
    assert W.live_texts() == sorted(T.values())


def test_restore_reads_the_real_snapshot_and_the_run_dir_alias_equally(W):
    scenario_ten(W)
    assert W.run(apply=True) == 0
    assert W.restore(W.snapshot_alias(), apply=True) == 0       # via the relative symlink
    assert W.live_texts() == sorted(T.values())


# ================================================================ 15. guarded delete, update-before-delete, log

def _delete_requests(W) -> list:
    return [e for e in W.gw_log if e["method"] == "DELETE"]


def test_delete_is_sent_as_a_compare_and_delete_with_the_snapshot_revision(W):
    ids = scenario_ten(W)
    assert W.run(apply=True) == 0
    dels = _delete_requests(W)
    assert {e["path"] for e in dels} == {f"/v1/admin/memories/{ids['D']}", f"/v1/admin/memories/{ids['M1']}"}
    assert all(e["query"] == "expected_revision=1" for e in dels)


def test_delete_409_after_the_verify_is_logged_counted_and_the_run_goes_on(W):
    """The edit lands AFTER the GET verify and BEFORE the DELETE (the TOCTOU window). Pre-fix the unguarded
    DELETE removed the whole lineage including the new edit."""
    edited = T["D"] + " (edited in the window)"
    state = {"done": False}

    def fault(method, path, query):
        if method == "DELETE" and path.endswith(ids["D"]) and not state["done"]:
            state["done"] = True
            r = W.client.post("/v1/admin/update", headers=W.H(),
                              json={"mem_id": ids["D"], "text": edited, "expected_revision": 1})
            assert r.status_code == 200, r.text
        return None
    ids = scenario_ten(W)
    W.gw_fault = fault

    assert W.run(apply=True) == 0                       # a conflict is skipped, not an error
    rep = W.report()
    assert state["done"]
    delete_op = next(o for o in rep["ops"] if o["type"] == "delete")
    assert delete_op["status"] == "skipped_conflict"
    assert rep["conflicts"] == 1 and rep["errors"] == []
    assert W.live()[edited]["revision"] == 2            # the concurrent edit survived
    assert next(o for o in rep["ops"] if o["type"] == "merge")["status"] == "applied"    # run continued
    line = next(l for l in W.applied_lines() if l["mem_id"] == ids["D"])
    assert line["result"] == "skipped_conflict" and line["http"] == 409
    assert line["before_mem_id"] == ids["D"] and line["before_revision"] == 1


def test_conflict_count_is_in_the_summary_and_report_markdown(W, capsys):
    state = {"done": False}

    def fault(method, path, query):
        if method == "DELETE" and path.endswith(ids["D"]) and not state["done"]:
            state["done"] = True
            W.client.post("/v1/admin/update", headers=W.H(),
                          json={"mem_id": ids["D"], "text": T["D"] + " edited", "expected_revision": 1})
    ids = scenario_ten(W)
    W.gw_fault = fault
    assert W.run(apply=True) == 0
    assert "conflicts=1" in capsys.readouterr().out
    assert "Conflicts (409, row edited since the run read it): 1" in Path(W.run_dir(), "report.md").read_text()


def test_merge_updates_the_survivor_before_it_deletes_the_others(W):
    ids = scenario_ten(W)
    assert W.run(apply=True) == 0
    seq = [(e["method"], e["path"]) for e in W.gw_log if e["method"] in ("POST", "DELETE")
           and e["path"] in ("/v1/admin/update", f"/v1/admin/memories/{ids['M1']}")]
    assert seq.index(("POST", "/v1/admin/update")) < seq.index(("DELETE", f"/v1/admin/memories/{ids['M1']}"))
    log = [l["step"] for l in W.applied_lines() if l["op"] == "merge"]
    assert log == ["merge_update", "merge_delete"]


def test_merge_whose_survivor_update_is_refused_deletes_nothing(W):
    ids = scenario_ten(W)

    def fault(method, path, query):
        if method == "POST" and path == "/v1/admin/update" and W.gw_log[-1]["body"]["mem_id"] == ids["M2"]:
            return 409, b'{"detail":"revision_conflict"}'
    W.gw_fault = fault
    assert W.run(apply=True) == 0
    merge = next(o for o in W.report()["ops"] if o["type"] == "merge")
    assert merge["status"] == "skipped_conflict"
    assert not any(ids["M1"] in e["path"] for e in _delete_requests(W))     # M1 untouched
    assert T["M1"] in W.live() and T["M2"] in W.live()
    assert W.report()["conflicts"] == 1


def test_applied_log_records_before_and_after_mem_id_and_revision(W):
    ids = scenario_ten(W)
    assert W.run(apply=True) == 0
    live = W.live()
    lines = {(l["step"], l["before_mem_id"]): l for l in W.applied_lines()}
    up = lines[("merge_update", ids["M2"])]
    assert up["before_revision"] == 1 and up["after_revision"] == 2
    assert up["after_mem_id"] == live[MERGED]["mem_id"] and up["after_revision"] == live[MERGED]["revision"]
    rw = lines[("rewrite", ids["R"])]
    assert (rw["before_mem_id"], rw["before_revision"]) == (ids["R"], 1)
    assert (rw["after_mem_id"], rw["after_revision"]) == (live[REWRITTEN]["mem_id"], 2)
    for key in (("delete", ids["D"]), ("merge_delete", ids["M1"])):
        d = lines[key]
        assert d["before_revision"] == 1 and d["after_mem_id"] is None and d["http"] == 200


def test_a_delete_that_hits_a_transport_error_still_leaves_a_log_line(W):
    ids = scenario_ten(W)
    W.gw_fault = lambda m, p, q: mr.TransportError("ConnectionError") if m == "DELETE" and p.endswith(ids["D"]) else None
    W.run(apply=True)
    assert next(l for l in W.applied_lines() if l["mem_id"] == ids["D"])["result"] == "unknown_transport_error"


# ================================================================ 16. restore: evidence based, undelete, no propose

def _restore_log_path(W) -> str:
    return os.path.join(W.run_dir(), "applied.jsonl")


def test_restore_undeletes_by_the_specified_route_and_never_proposes(W):
    ids = scenario_ten(W)
    assert W.run(apply=True) == 0
    n = len(W.gw_log)
    assert W.restore(W.snapshot_path(), apply=True) == 0
    sent = [(e["method"], e["path"], e["body"]) for e in W.gw_log[n:] if e["method"] != "GET"
            and e["path"] not in ("/v1/whoami", "/v1/export")]
    undeletes = [b for m, p, b in sent if p == "/v1/admin/undelete"]
    assert sorted(b["mem_id"] for b in undeletes) == sorted([ids["D"], ids["M1"]])
    assert all(set(b) == {"mem_id", "expected_revision"} and b["expected_revision"] == 1 for b in undeletes)
    assert not [1 for m, p, b in sent if p in ("/v1/memories/propose", "/v1/admin/approve")]
    assert W.live_texts() == sorted(T.values())


def test_restore_is_a_dry_run_by_default_and_writes_nothing(W, capsys):
    scenario_ten(W)
    assert W.run(apply=True) == 0
    before, n = W.table(), len(W.gw_log)
    capsys.readouterr()
    assert W.restore(W.snapshot_path()) == 0
    out = capsys.readouterr().out
    assert "restore dry-run" in out and "'undelete'" not in out and '"undelete": 2' in out
    assert W.table() == before and not [e for e in W.gw_log[n:] if e["method"] != "GET"]


def test_restore_only_reverts_what_the_applied_log_proves(W):
    """Drop the delete lines from applied.jsonl: those rows were not evidenced as deleted by this run, so a
    restore must not resurrect them (pre-fix: the snapshot alone decided and re-proposed them)."""
    ids = scenario_ten(W)
    assert W.run(apply=True) == 0
    log = _restore_log_path(W)
    kept = [l for l in Path(log).read_text().splitlines() if '"result": "deleted"' not in l]
    Path(log).write_text("\n".join(kept) + "\n")
    assert W.restore(W.snapshot_path(), apply=True) == 0
    live = W.live()
    assert T["D"] not in live and T["M1"] not in live          # no evidence -> left deleted
    assert T["M2"] in live and T["R"] in live                  # the evidenced updates were reverted


def test_restore_ignores_skipped_conflicts_and_errors(W):
    """A skipped/conflicted delete in the log is not evidence of a deletion."""
    state = {"done": False}

    def fault(method, path, query):
        if method == "DELETE" and path.endswith(ids["D"]) and not state["done"]:
            state["done"] = True
            W.client.post("/v1/admin/update", headers=W.H(),
                          json={"mem_id": ids["D"], "text": T["D"] + " edited", "expected_revision": 1})
    ids = scenario_ten(W)
    W.gw_fault = fault
    assert W.run(apply=True) == 0
    n = len(W.gw_log)
    assert W.restore(W.snapshot_path(), apply=True) == 0
    undeleted = [e["body"]["mem_id"] for e in W.gw_log[n:] if e["path"] == "/v1/admin/undelete"]
    assert ids["D"] not in undeleted and undeleted == [ids["M1"]]
    assert T["D"] + " edited" in W.live()                      # the concurrent edit was never touched


def test_restore_update_requires_the_exact_written_revision_else_it_warns(W, capsys):
    ids = scenario_ten(W)
    assert W.run(apply=True) == 0
    live = W.live()
    newer = REWRITTEN + " Also someone added this."
    r = W.client.post("/v1/admin/update", headers=W.H(),
                      json={"mem_id": live[REWRITTEN]["mem_id"], "text": newer, "expected_revision": 2})
    assert r.status_code == 200
    capsys.readouterr()
    n = len(W.gw_log)
    assert W.restore(W.snapshot_path(), apply=True) == 0       # a warning is not a failure
    out = capsys.readouterr().out
    assert f"WARNING changed_since_run {ids['R']}" in out
    assert newer in W.live() and T["R"] not in W.live()        # the later edit is NOT overwritten
    assert not [e for e in W.gw_log[n:] if e["path"] == "/v1/admin/update" and e["body"]["mem_id"] != live[MERGED]["mem_id"]]
    assert T["M2"] in W.live()                                  # the untouched merge survivor was reverted


def test_restore_update_uses_the_written_revision_as_expected_revision(W):
    scenario_ten(W)
    assert W.run(apply=True) == 0
    n = len(W.gw_log)
    assert W.restore(W.snapshot_path(), apply=True) == 0
    ups = [e["body"] for e in W.gw_log[n:] if e["path"] == "/v1/admin/update"]
    assert ups and all(b["expected_revision"] == 2 for b in ups)


def test_restore_refuses_when_there_is_no_applied_log(W, capsys):
    scenario_ten(W)
    assert W.run() == 0                                          # dry run: no applied.jsonl
    n = len(W.gw_log)
    capsys.readouterr()
    assert W.restore(W.snapshot_path(), apply=True) == 2
    assert "applied.jsonl" in capsys.readouterr().err and len(W.gw_log) == n


def test_restore_refuses_when_no_run_claims_the_snapshot(W, capsys):
    scenario_ten(W)
    assert W.run(apply=True) == 0
    os.unlink(W.snapshot_alias())
    os.unlink(os.path.join(W.run_dir(), "run.json"))
    n = len(W.gw_log)
    assert W.restore(W.snapshot_path(), apply=True) == 2
    assert "no run found" in capsys.readouterr().err and len(W.gw_log) == n


def test_restore_finds_the_run_through_run_metadata_when_the_symlink_is_gone(W):
    scenario_ten(W)
    assert W.run(apply=True) == 0
    os.unlink(W.snapshot_alias())
    assert W.restore(W.snapshot_path(), apply=True) == 0
    assert W.live_texts() == sorted(T.values())


def test_restore_refuses_when_two_runs_claim_the_same_snapshot(W, capsys):
    scenario_ten(W)
    assert W.run(apply=True) == 0
    twin = os.path.join(W.out_dir, "runs", "20991231T000000Z")
    os.makedirs(twin)
    os.symlink(os.path.relpath(W.snapshot_path(), twin), os.path.join(twin, "snapshot.json"))
    Path(twin, "applied.jsonl").write_text("")
    n = len(W.gw_log)
    assert W.restore(W.snapshot_path(), apply=True) == 2
    assert "ambiguous" in capsys.readouterr().err and len(W.gw_log) == n
    assert W.restore(W.snapshot_alias(), apply=True) == 0       # naming the run's own alias is unambiguous


def test_restore_refuses_a_log_line_from_another_run(W, capsys):
    scenario_ten(W)
    assert W.run(apply=True) == 0
    with open(_restore_log_path(W), "a") as fh:
        fh.write(json.dumps({"run_id": "someone-else", "result": "deleted", "mem_id": "mem_x"}) + "\n")
    assert W.restore(W.snapshot_path(), apply=True) == 2
    assert "does not belong to run" in capsys.readouterr().err


def test_restore_reports_a_gateway_without_the_undelete_route_as_an_error(W, capsys):
    """An older gateway without POST /v1/admin/undelete answers 404 -> every deleted row is an error (exit 1)
    and nothing is proposed as a fallback. The missing route is simulated EXPLICITLY (fault injection on that
    one path); every other request, and the normal undelete tests, hit the real gateway route unmodified."""
    scenario_ten(W)
    assert W.run(apply=True) == 0
    W.gw_fault = lambda m, path, q: (404, b'{"detail":"Not Found"}') if (
        m == "POST" and path == "/v1/admin/undelete") else None
    n = len(W.gw_log)
    assert W.restore(W.snapshot_path(), apply=True) == 1
    assert "has no POST /v1/admin/undelete" in capsys.readouterr().out
    assert not [e for e in W.gw_log[n:] if e["path"] == "/v1/memories/propose"]


def test_restore_never_resurrects_a_later_revision_of_a_lineage_deleted_again(W, capsys):
    """The run deletes D at revision 1. Afterwards the lineage is undeleted, edited (revision 2) and deleted
    AGAIN. Restoring from the run's log must not bring revision 2 back: the undelete carries
    expected_revision=1 (the revision the run deleted) and the real gateway answers 409. Pre-fix the request
    had no expected_revision and resurrected the later revision."""
    ids = scenario_ten(W)
    assert W.run(apply=True) == 0
    r = W.client.post("/v1/admin/undelete", headers=W.H(), json={"mem_id": ids["D"]})
    assert r.status_code == 200, r.text
    edited = T["D"] + " edited later"
    r = W.client.post("/v1/admin/update", headers=W.H(), json={"mem_id": ids["D"], "text": edited, "expected_revision": 1})
    assert r.status_code == 200 and r.json()["revision"] == 2, r.text
    r = W.client.delete(f"/v1/admin/memories/{r.json()['mem_id']}?expected_revision=2", headers=W.H())
    assert r.status_code == 200, r.text
    assert edited not in W.live() and T["D"] not in W.live()
    capsys.readouterr()
    n = len(W.gw_log)
    assert W.restore(W.snapshot_path(), apply=True) == 1           # the refused undelete is an error, not silent
    out = capsys.readouterr().out
    sent = [e for e in W.gw_log[n:] if e["path"] == "/v1/admin/undelete" and e["body"]["mem_id"] == ids["D"]]
    assert len(sent) == 1 and sent[0]["body"] == {"mem_id": ids["D"], "expected_revision": 1}
    assert "conflict" in out
    assert edited not in W.live() and T["D"] not in W.live()       # still deleted: nothing resurrected
    assert not [1 for r in W.table() if r["text"] == edited and r["status"] != "deleted"]
    assert T["M1"] in W.live()                                      # the independent undelete still happened

def test_restore_undelete_request_carries_the_revision_the_log_recorded_not_the_snapshots(W):
    """expected_revision comes from the applied.jsonl delete entry (the guarded DELETE's revision)."""
    ids = scenario_ten(W)
    assert W.run(apply=True) == 0
    log = [l for l in W.applied_lines() if l.get("result") == "deleted"]
    assert log and all(l["revision"] == 1 for l in log)
    n = len(W.gw_log)
    assert W.restore(W.snapshot_path(), apply=True) == 0
    bodies = sorted((e["body"]["mem_id"], e["body"]["expected_revision"])
                    for e in W.gw_log[n:] if e["path"] == "/v1/admin/undelete")
    assert bodies == sorted([(ids["D"], 1), (ids["M1"], 1)])

def test_restore_skips_a_delete_whose_log_entry_has_no_revision(W, capsys):
    ids = scenario_ten(W)
    assert W.run(apply=True) == 0
    lines = []
    for l in Path(_restore_log_path(W)).read_text().splitlines():
        rec = json.loads(l)
        if rec.get("result") == "deleted":
            rec.pop("revision", None)
            rec.pop("before_revision", None)
        lines.append(json.dumps(rec))
    Path(_restore_log_path(W)).write_text("\n".join(lines) + "\n")
    capsys.readouterr()
    n = len(W.gw_log)
    assert W.restore(W.snapshot_path(), apply=True) == 0
    assert "WARNING log_incomplete" in capsys.readouterr().out
    assert not [e for e in W.gw_log[n:] if e["path"] == "/v1/admin/undelete"]

# ================================================================ 18. --key-file (9router key from a private file)
#
# Key order, unchanged for env: NINEROUTER_KEY, NINEROUTER_API_KEY; then an explicit --key-file; then the
# keychain. An explicit key file that cannot be used is a refusal (exit 2), NEVER a silent fall back to the
# keychain. Every file here is synthetic, inside the test's own temp dir; no real key, env or keychain is read.

def _key_file(W_or_dir, content: str, mode: int = 0o600, name: str = "router.key") -> str:
    directory = W_or_dir if isinstance(W_or_dir, str) else W_or_dir.tmp
    path = os.path.join(directory, name)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(content)
        os.fchmod(fh.fileno(), mode)                      # umask-proof
    return path


class KeychainSpy:
    def __init__(self, value=KEYCHAIN_KEY) -> None:
        self.value = value
        self.calls: list = []

    def __call__(self, args):
        self.calls.append(list(args))
        return self.value


def _pretend_other_owner(monkeypatch, path: str) -> None:
    """Make os.fstat report a foreign st_uid for THIS synthetic file only (we cannot chown to another user)."""
    real_fstat, target = os.fstat, os.stat(path)

    def fake_fstat(fd):
        st = real_fstat(fd)
        if (st.st_dev, st.st_ino) != (target.st_dev, target.st_ino):
            return st
        vals = list(st)[:10]
        vals[4] = os.getuid() + 1
        return os.stat_result(tuple(vals))

    monkeypatch.setattr(os, "fstat", fake_fstat)


def _bad_key_path(case: str, directory: str, monkeypatch) -> str:
    path = os.path.join(directory, "case.key")
    if case == "missing":
        return path
    if case.startswith("mode_"):
        return _key_file(directory, FILE_KEY + "\n", int(case[5:], 8), "case.key")
    if case == "other_owner":
        _key_file(directory, FILE_KEY + "\n", 0o600, "case.key")
        _pretend_other_owner(monkeypatch, path)
        return path
    if case in ("empty", "whitespace_only"):
        return _key_file(directory, "" if case == "empty" else " \n\t\n", 0o600, "case.key")
    if case == "directory":
        os.mkdir(path, 0o700)
        return path
    if case == "fifo":
        os.mkfifo(path, 0o600)                            # must be refused, not blocked on
        return path
    if case == "symlink":
        real = _key_file(directory, FILE_KEY + "\n", 0o600, "real.key")
        os.symlink(real, path)                            # a perfectly good key behind a link: O_NOFOLLOW
        return path
    raise AssertionError(case)


BAD_KEY_CASES = ["missing", "mode_0644", "mode_0640", "mode_0604", "mode_0666", "other_owner", "empty",
                 "whitespace_only", "directory", "fifo", "symlink"]


@pytest.mark.parametrize("environ,expected", [
    ({"NINEROUTER_KEY": ROUTER_KEY}, ROUTER_KEY),
    ({"NINEROUTER_API_KEY": ALIAS_KEY}, ALIAS_KEY),
    ({"NINEROUTER_KEY": ROUTER_KEY, "NINEROUTER_API_KEY": ALIAS_KEY}, ROUTER_KEY),
])
def test_env_key_wins_over_key_file_and_keychain(tmp_path, environ, expected):
    keychain = KeychainSpy()
    path = _key_file(str(tmp_path), FILE_KEY + "\n")
    assert mr.resolve_ninerouter(dict(environ), keychain, key_file=path)[1] == expected
    assert keychain.calls == []


def test_key_file_wins_over_keychain_and_is_stripped(tmp_path):
    keychain = KeychainSpy()
    path = _key_file(str(tmp_path), f"  {FILE_KEY}\r\n")
    assert mr.resolve_ninerouter({}, keychain, key_file=path)[1] == FILE_KEY
    assert keychain.calls == []                                   # the keychain is not even asked


def test_owner_only_read_only_key_file_is_accepted(tmp_path):
    path = _key_file(str(tmp_path), FILE_KEY, 0o400)
    assert mr.resolve_ninerouter({}, KeychainSpy(), key_file=path)[1] == FILE_KEY


def test_without_a_key_file_the_keychain_fallback_is_unchanged(tmp_path):
    keychain = KeychainSpy()
    assert mr.resolve_ninerouter({}, keychain)[1] == KEYCHAIN_KEY
    assert keychain.calls == [["security", "find-generic-password", "-s", "ninerouter", "-a", "santawork", "-w"]]
    # the account-less entry is the second lookup, used only when `-a santawork` has nothing
    calls: list = []

    def only_generic_entry(args):
        calls.append(list(args))
        return KEYCHAIN_KEY if "-a" not in args else None

    assert mr.resolve_ninerouter({}, only_generic_entry)[1] == KEYCHAIN_KEY
    assert calls[1] == ["security", "find-generic-password", "-s", "ninerouter", "-w"]
    assert mr.resolve_ninerouter({}, lambda args: None)[1] is None


@pytest.mark.parametrize("case", BAD_KEY_CASES)
def test_unusable_key_file_is_refused_safely_and_never_falls_back_to_the_keychain(tmp_path, monkeypatch, case):
    # Pre-fix: resolve_ninerouter() has no key_file parameter (TypeError, not ReorgError); and a naive
    # implementation that does open()/read() would hang on the FIFO, follow the symlink, accept 0644, and fall
    # back to the keychain key for a missing/empty file. Each of those is caught below.
    path = _bad_key_path(case, str(tmp_path), monkeypatch)
    keychain = KeychainSpy()
    with pytest.raises(mr.ReorgError) as ei:
        mr.resolve_ninerouter({}, keychain, key_file=path)
    msg = str(ei.value)
    assert path in msg and FILE_KEY not in msg                    # names the file, never its content
    if case.startswith("mode_"):
        assert case[-3:] in msg                                   # reports the offending mode
    assert keychain.calls == []                                   # explicit file failed: no fallback


@pytest.mark.parametrize("case", ["missing", "mode_0644", "other_owner", "empty", "symlink"])
def test_run_with_an_unusable_key_file_exits_2_before_any_router_call_or_write(W, capsys, monkeypatch, case):
    scenario_ten(W)
    W.deps().environ.pop("NINEROUTER_KEY")
    keychain = W.deps().keychain = KeychainSpy()
    path = _bad_key_path(case, W.tmp, monkeypatch)
    before = W.table()
    assert W.run("--key-file", path, apply=True) == 2
    seen = capsys.readouterr()
    assert "memory_reorganize:" in seen.err and path in seen.err
    assert FILE_KEY not in seen.out + seen.err
    assert W.router.auth_headers == [] and W.router.calls == []
    assert keychain.calls == []
    assert W.mutations() == [] and W.table() == before


def test_run_uses_the_key_file_as_the_only_authorization_bearer(W):
    scenario_ten(W)
    W.deps().environ.pop("NINEROUTER_KEY")
    keychain = W.deps().keychain = KeychainSpy()
    assert W.run("--key-file", _key_file(W, FILE_KEY + "\n")) == 0
    assert W.router.auth_headers and set(W.router.auth_headers) == {f"Bearer {FILE_KEY}"}
    assert keychain.calls == []


def test_run_prefers_the_environment_key_over_the_key_file(W):
    scenario_ten(W)
    keychain = W.deps().keychain = KeychainSpy()
    assert W.run("--key-file", _key_file(W, FILE_KEY)) == 0       # env NINEROUTER_KEY is set by the fixture
    assert set(W.router.auth_headers) == {f"Bearer {ROUTER_KEY}"} and keychain.calls == []


def test_run_without_a_key_file_still_falls_back_to_the_keychain(W):
    scenario_ten(W)
    W.deps().environ.pop("NINEROUTER_KEY")
    W.deps().keychain = KeychainSpy()
    assert W.run() == 0
    assert set(W.router.auth_headers) == {f"Bearer {KEYCHAIN_KEY}"}


# ================================================================ 14. durable-fact guard (incident 20261101T153026Z)
#
# The first applied run rewrote 99 memories; some rewrites dropped durable facts (a "pull --ff-only before
# editing" prerequisite, a readiness caveat, a pending follow-up). The judge prompt asked for dates/narration to
# go but nothing ENFORCED that rules, flags, paths, ports, prohibitions and caveats survive. These tests drive
# the real pipeline (real gateway, real validator, real apply path); only the LLM and the vector index are faked.
# The assertions are on what is LIVE in the gateway afterwards, so a guard that merely logs does not pass.

INC_PREREQ = ("Before editing anything in /workspace/SantaWork you must run `git pull --ff-only` first, "
              "then branch (task_a1b2c3, commit 3f9a2c1d, 2026-10-07).")
INC_PREREQ_LOSSY = "Edit files in /workspace/SantaWork on a branch."
INC_CAVEAT = ("The gateway on :19642 is only ready after reconcile finishes; do not route traffic before then "
              "(observed 2026-10-07).")
INC_CAVEAT_LOSSY = "The gateway on :19642 handles memory traffic."
INC_FOLLOWUP = ("Never delete memories with the legacy unguarded DELETE; follow-up still pending: switch callers to "
                "`expected_revision` in scripts/memory_reorganize.py (PR 123).")
INC_FOLLOWUP_LOSSY = "Delete memories with DELETE in scripts/memory_reorganize.py."
INC_THAI = "ห้ามใช้ git push --force บน main (เหตุการณ์ 2026-10-07)"
INC_THAI_LOSSY = "ใช้ git push บน main"
INC_CLEAN = "Run `scripts/backup.sh --verify` nightly (commit 9d8c7b6a, 2026-10-07)."
INC_CLEAN_REWRITE = "Run `scripts/backup.sh --verify` nightly."

LOSSY = {
    "prerequisite": (INC_PREREQ, INC_PREREQ_LOSSY, "ff-only"),
    "readiness_caveat": (INC_CAVEAT, INC_CAVEAT_LOSSY, "only"),
    "pending_followup": (INC_FOLLOWUP, INC_FOLLOWUP_LOSSY, "expected_revision"),
    "thai_prohibition": (INC_THAI, INC_THAI_LOSSY, "ห้าม"),
}

def _fact_loss(downgrades) -> list:
    return [d for d in downgrades if str(d.get("why", "")).startswith("fact_loss")]

def _update_posts(W) -> list:
    return [e for e in W.gw_log if e["method"] == "POST" and e["path"] == "/v1/admin/update"]

def test_incident_20261101_lossy_rewrites_keep_their_source_and_only_the_clean_rewrite_lands(W):
    # Old behaviour (182d09c): validate_judgment only downgraded rewrites that carry a date/secret or change
    # nothing. All four lossy rewrites below are date-free, secret-free and different from the source, so the old
    # script APPLIED them: the prerequisite, caveat, follow-up and prohibition vanished from the live store and
    # the live texts asserted below would be the *_LOSSY strings. This test therefore fails on the old code.
    texts = [INC_PREREQ, INC_CAVEAT, INC_FOLLOWUP, INC_THAI, INC_CLEAN, T["F1"], T["F2"]]
    ids = W.seed(texts)
    W.router.judge = scripted_judge({
        INC_PREREQ: ("rewrite", INC_PREREQ_LOSSY, 0.9),
        INC_CAVEAT: ("rewrite", INC_CAVEAT_LOSSY, 0.9),
        INC_FOLLOWUP: ("rewrite", INC_FOLLOWUP_LOSSY, 0.9),
        INC_THAI: ("rewrite", INC_THAI_LOSSY, 0.9),
        INC_CLEAN: ("rewrite", INC_CLEAN_REWRITE, 0.9),
    })
    assert W.run(apply=True) == 0
    live = W.live()
    for src in (INC_PREREQ, INC_CAVEAT, INC_FOLLOWUP, INC_THAI):
        assert src in live and live[src]["revision"] == 1, f"durable source was rewritten away: {src}"
    for lossy in (INC_PREREQ_LOSSY, INC_CAVEAT_LOSSY, INC_FOLLOWUP_LOSSY, INC_THAI_LOSSY):
        assert lossy not in live
    assert INC_CLEAN_REWRITE in live and INC_CLEAN not in live          # date + hash removal is still allowed
    assert live[INC_CLEAN_REWRITE]["revision"] == 2
    posts = _update_posts(W)
    assert [p["body"]["mem_id"] for p in posts] == [ids[INC_CLEAN]]      # exactly one write reached the gateway
    rep = W.report()
    assert sorted(i for d in _fact_loss(rep["downgrades"]) for i in d["ids"]) == sorted(
        [ids[INC_PREREQ], ids[INC_CAVEAT], ids[INC_FOLLOWUP], ids[INC_THAI]])
    assert [o["type"] for o in rep["ops"]] == ["rewrite"]
    md = Path(W.run_dir(), "report.md").read_text(encoding="utf-8")
    assert "Downgraded to keep (4)" in md and "fact_loss" in md

@pytest.mark.parametrize("name", sorted(LOSSY))
def test_rewrite_that_drops_a_durable_fact_is_downgraded_to_keep_and_names_the_lost_token(W, name):
    src, lossy, lost_fragment = LOSSY[name]
    ids = W.seed([src, T["F1"]])
    W.router.judge = scripted_judge({src: ("rewrite", lossy, 0.9)})
    assert W.run(apply=True) == 0
    assert W.live()[src]["mem_id"] == ids[src] and lossy not in W.live()
    assert _update_posts(W) == [] and W.mutations() == []
    [d] = _fact_loss(W.report()["downgrades"])
    assert d["from"] == "rewrite" and d["ids"] == [ids[src]]
    assert lost_fragment.lower() in d["why"].lower()                    # 'fact_loss: <tokens>' lists what went missing

def test_rewrite_that_only_drops_a_date_and_a_commit_hash_is_applied(W):
    ids = W.seed([INC_CLEAN, T["F1"]])
    W.router.judge = scripted_judge({INC_CLEAN: ("rewrite", INC_CLEAN_REWRITE, 0.9)})
    assert W.run(apply=True) == 0
    assert W.live()[INC_CLEAN_REWRITE]["revision"] == 2 and INC_CLEAN not in W.live()
    assert _fact_loss(W.report()["downgrades"]) == []
    assert len(_update_posts(W)) == 1 and _update_posts(W)[0]["body"]["mem_id"] == ids[INC_CLEAN]

def test_fact_token_comparison_ignores_case_backticks_and_surrounding_punctuation(W):
    src = "Use `Scripts/Backup.sh` before every deploy (2026-10-07)"
    W.seed([src, T["F1"]])
    W.router.judge = scripted_judge({src: ("rewrite", "Use scripts/backup.sh, before every deploy.", 0.9)})
    assert W.run(apply=True) == 0
    assert _fact_loss(W.report()["downgrades"]) == []
    assert "Use scripts/backup.sh, before every deploy." in W.live()

def test_dry_run_reports_the_fact_loss_downgrade_too(W):
    W.seed([INC_PREREQ, T["F1"]])
    W.router.judge = scripted_judge({INC_PREREQ: ("rewrite", INC_PREREQ_LOSSY, 0.9)})
    assert W.run() == 0
    assert len(_fact_loss(W.report()["downgrades"])) == 1
    assert [o for o in W.report()["ops"] if o["type"] == "rewrite"] == []
    assert W.mutations() == []

MERGE_A = "Run scripts/backup.sh nightly and never skip it"
MERGE_B = "Run scripts/backup.sh with --verify before every deploy"

def _merge_world(W, merged: str) -> dict:
    ids = W.seed([MERGE_A, MERGE_B, T["K"], T["F1"], T["F2"], T["F3"], T["F4"], T["F5"]])
    W.index.default = 0.80
    W.index.pair(MERGE_A, MERGE_B, 0.83)
    W.router.judge = scripted_judge({(MERGE_A, MERGE_B): ("merge", merged, 0.95)})
    return ids

def test_merge_that_loses_a_token_of_one_member_is_downgraded_and_both_members_stay_live(W):
    # Old code: merged text has no date/secret -> applied: survivor rewritten, other member deleted, and the
    # `--verify` flag and the `never skip` prohibition are gone from the store. Fails on the old code.
    ids = _merge_world(W, "Run scripts/backup.sh nightly and before every deploy")
    assert W.run(apply=True, frac=0.5) == 0
    live = W.live()
    assert live[MERGE_A]["mem_id"] == ids[MERGE_A] and live[MERGE_B]["mem_id"] == ids[MERGE_B]
    assert W.mutations() == []
    [d] = _fact_loss(W.report()["downgrades"])
    assert d["from"] == "merge" and sorted(d["ids"]) == sorted([ids[MERGE_A], ids[MERGE_B]])
    assert "--verify" in d["why"] and "never" in d["why"].lower()

def test_merge_that_carries_the_union_of_member_tokens_is_applied(W):
    ids = _merge_world(W, "Never skip scripts/backup.sh and run it nightly and before every deploy with --verify")
    assert W.run(apply=True, frac=0.5) == 0
    live = W.live()
    assert MERGE_A not in live and MERGE_B not in live and len(live) == 8 - 1
    assert _fact_loss(W.report()["downgrades"]) == []
    assert len(_update_posts(W)) == 1

def test_validate_judgment_downgrades_a_lossy_rewrite_and_passes_a_lossless_one():
    row = {"mem_id": "mem_a", "text": INC_PREREQ}
    groups = [[row]]
    lossy = json.dumps({"ops": [{"op": "rewrite", "ids": ["mem_a"], "text": INC_PREREQ_LOSSY,
                                 "confidence": 0.9, "reason": "timeline"}]})
    ops, downgrades = mr.validate_judgment(lossy, groups)
    assert [o["type"] for o in ops] == ["keep"] and ops[0]["ids"] == ["mem_a"]
    assert downgrades[0]["from"] == "rewrite" and downgrades[0]["why"].startswith("fact_loss")
    assert "ff-only" in downgrades[0]["why"]
    ok = json.dumps({"ops": [{"op": "rewrite", "ids": ["mem_a"], "confidence": 0.9, "reason": "timeline",
                              "text": "Before editing anything in /workspace/SantaWork you must run "
                                      "`git pull --ff-only` first, then branch."}]})
    ops, downgrades = mr.validate_judgment(ok, groups)
    assert [o["type"] for o in ops] == ["rewrite"] and downgrades == []

def test_judge_prompt_tells_the_model_what_it_may_and_may_not_remove():
    prompt = mr.SYSTEM_PROMPT.lower()
    for must_mention in ("prerequisite", "caveat", "follow-up", "version", "threshold", "operator decided", "when in doubt"):
        assert must_mention in prompt, f"judge prompt no longer says {must_mention!r}"

# ================================================================ 15. apply-fixes

def _fixes_file(W, items, name="fixes.json", raw=None) -> str:
    path = os.path.join(W.tmp, name)
    Path(path).write_text(raw if raw is not None else json.dumps(items), encoding="utf-8")
    return path

def _fix(W, row_text: str, new_text: str, revision: int = 1, **over) -> dict:
    row = W.live()[row_text]
    item = {"lineage_id": row["lineage_id"], "mem_id": row["mem_id"], "expected_revision": revision,
            "text": new_text, "lost": ["pull --ff-only"], "source": "incident 20261101T153026Z review"}
    item.update(over)
    return item

def _apply_fixes(W, path: str, apply=False, token_file=None) -> int:
    argv = ["apply-fixes", path, "--gateway", "http://testserver", "--token-file", token_file or W.token_file,
            "--out-dir", W.out_dir, "--projects", "p1"]
    if apply:
        argv.append("--apply")
    return mr.main(argv, W.deps())

def _applied_logs(W) -> list:
    out = []
    for p in sorted(glob.glob(os.path.join(W.out_dir, "runs", "*", "applied.jsonl"))):
        out += [json.loads(l) for l in Path(p).read_text(encoding="utf-8").splitlines() if l.strip()]
    return out

FIXED_PREREQ = ("Before editing anything in /workspace/SantaWork you must run `git pull --ff-only` "
                "first, then branch.")

def test_apply_fixes_dry_run_by_default_prints_the_plan_and_changes_nothing(W, capsys):
    ids = W.seed([INC_PREREQ_LOSSY, T["F1"]])
    path = _fixes_file(W, [_fix(W, INC_PREREQ_LOSSY, FIXED_PREREQ)])
    before, n = W.table(), len(W.gw_log)
    capsys.readouterr()
    assert _apply_fixes(W, path) == 0
    out = capsys.readouterr().out
    assert ids[INC_PREREQ_LOSSY] in out                                  # says what it WOULD do
    assert W.table() == before and W.mutations() == []
    assert not [e for e in W.gw_log[n:] if e["method"] != "GET"]
    assert _applied_logs(W) == [] and W.router.calls == []
    assert W.live()[INC_PREREQ_LOSSY]["revision"] == 1

def test_apply_fixes_apply_updates_with_the_expected_revision_after_writing_a_snapshot(W, capsys):
    ids = W.seed([INC_PREREQ_LOSSY, INC_CAVEAT_LOSSY, T["F1"]])
    items = [_fix(W, INC_PREREQ_LOSSY, FIXED_PREREQ),
             _fix(W, INC_CAVEAT_LOSSY, INC_CAVEAT.replace(" (observed 2026-10-07)", ""))]
    path = _fixes_file(W, items)
    capsys.readouterr()
    assert _apply_fixes(W, path, apply=True) == 0
    live = W.live()
    assert FIXED_PREREQ in live and live[FIXED_PREREQ]["revision"] == 2
    assert INC_PREREQ_LOSSY not in live and INC_CAVEAT_LOSSY not in live
    posts = _update_posts(W)
    assert sorted((p["body"]["mem_id"], p["body"]["expected_revision"]) for p in posts) == sorted(
        [(ids[INC_PREREQ_LOSSY], 1), (ids[INC_CAVEAT_LOSSY], 1)])
    assert all(p["snapshot_exists"] for p in posts)                      # pre-change snapshot exists first
    snap = json.loads(Path(W.snapshot_path()).read_text(encoding="utf-8"))
    by_id = {r["mem_id"]: r for r in snap["rows"]}
    assert by_id[ids[INC_PREREQ_LOSSY]]["text"] == INC_PREREQ_LOSSY      # the row as it was BEFORE the write
    assert by_id[ids[INC_CAVEAT_LOSSY]]["text"] == INC_CAVEAT_LOSSY
    log = _applied_logs(W)
    assert sorted(l["before_mem_id"] for l in log) == sorted([ids[INC_PREREQ_LOSSY], ids[INC_CAVEAT_LOSSY]])
    assert all(l["result"] == "updated" and l["before_revision"] == 1 and l["after_revision"] == 2 for l in log)
    assert "apply" in capsys.readouterr().out.lower()
    assert W.mutations() and all(e["path"] in ("/v1/admin/update", "/v1/admin/reconcile") for e in W.mutations())

def test_apply_fixes_409_is_a_logged_conflict_and_the_remaining_items_still_apply(W, capsys):
    ids = W.seed([INC_PREREQ_LOSSY, INC_CAVEAT_LOSSY, INC_FOLLOWUP_LOSSY, T["F1"]])
    edited = INC_CAVEAT_LOSSY + " (edited in the window)"
    fixed2 = "The gateway on :19642 is only ready after reconcile finishes; do not route traffic before then."
    fixed3 = "Never delete memories with DELETE; use `expected_revision` in scripts/memory_reorganize.py."
    items = [_fix(W, INC_PREREQ_LOSSY, FIXED_PREREQ), _fix(W, INC_CAVEAT_LOSSY, fixed2),
             _fix(W, INC_FOLLOWUP_LOSSY, fixed3)]
    path = _fixes_file(W, items)
    state = {"done": False}

    def fault(method, p, query):
        if method == "POST" and p == "/v1/admin/update" and not state["done"] \
                and W.gw_log[-1]["body"]["mem_id"] == ids[INC_CAVEAT_LOSSY]:
            state["done"] = True            # a concurrent edit lands right before the guarded update
            r = W.client.post("/v1/admin/update", headers=W.H(),
                              json={"mem_id": ids[INC_CAVEAT_LOSSY], "text": edited, "expected_revision": 1})
            assert r.status_code == 200, r.text
        return None
    W.gw_fault = fault
    capsys.readouterr()
    # A conflict is skipped and the run continues, but the exit code is NONZERO: a caller must not read
    # "1 of 3 fixes did not land" as success.
    assert _apply_fixes(W, path, apply=True) != 0
    out = capsys.readouterr().out
    live = W.live()
    assert state["done"]
    assert live[edited]["revision"] == 2 and fixed2 not in live          # the concurrent edit survived
    assert FIXED_PREREQ in live and fixed3 in live                       # items before AND after the conflict applied
    line = next(l for l in _applied_logs(W) if l["before_mem_id"] == ids[INC_CAVEAT_LOSSY])
    assert line["result"] == "skipped_conflict" and line["http"] == 409
    assert re.search(r"conflicts?\D{0,3}1\b", out), out

def test_restore_of_an_apply_fixes_run_returns_the_previous_text(W):
    ids = W.seed([INC_PREREQ_LOSSY, INC_CAVEAT_LOSSY, T["F1"]])
    items = [_fix(W, INC_PREREQ_LOSSY, FIXED_PREREQ), _fix(W, INC_CAVEAT_LOSSY, "The gateway on :19642 is only ready after reconcile")]
    assert _apply_fixes(W, _fixes_file(W, items), apply=True) == 0
    assert FIXED_PREREQ in W.live() and INC_PREREQ_LOSSY not in W.live()
    snap = W.snapshot_path()
    before_restore = W.table()
    assert W.restore(snap) == 0                                           # dry run first
    assert W.table() == before_restore
    assert W.restore(snap, apply=True) == 0
    live = W.live()
    assert INC_PREREQ_LOSSY in live and INC_CAVEAT_LOSSY in live and FIXED_PREREQ not in live
    assert live[INC_PREREQ_LOSSY]["lineage_id"] == next(
        r for r in json.loads(Path(snap).read_text())["rows"] if r["mem_id"] == ids[INC_PREREQ_LOSSY])["lineage_id"]

def test_apply_fixes_takes_the_run_lock(W, capsys):
    W.seed([INC_PREREQ_LOSSY, T["F1"]])
    path = _fixes_file(W, [_fix(W, INC_PREREQ_LOSSY, FIXED_PREREQ)])
    before = W.table()
    with mr.run_lock(W.out_dir):
        assert _apply_fixes(W, path, apply=True) == 2
        assert "another run holds" in capsys.readouterr().err
    assert W.table() == before and W.mutations() == []

def test_apply_fixes_with_a_non_admin_token_is_refused_and_writes_nothing(W, capsys):
    W.seed([INC_PREREQ_LOSSY, T["F1"]])
    path = _fixes_file(W, [_fix(W, INC_PREREQ_LOSSY, FIXED_PREREQ)])
    hk = W.client.post("/v1/admin/hosts", headers=W.H(), json={"host_id": "synthhost", "allowed_projects": ["p1"]})
    W.set_token(hk.json()["host_key"])
    before = W.table()
    assert _apply_fixes(W, path, apply=True) == 2
    assert "admin" in capsys.readouterr().err
    assert W.table() == before and W.mutations() == []

SYNTH_SECRET = "api_key = sk-abcdefghijklmnopqrstuv1234"

@pytest.mark.parametrize("bad", ["", "   ", "x" * (8 * 1024 + 1), SYNTH_SECRET],
                         ids=["empty", "blank", "over_8KiB", "secret_like"])
def test_apply_fixes_refuses_a_text_that_is_empty_oversize_or_secret_like(W, bad):
    W.seed([INC_PREREQ_LOSSY, T["F1"]])
    path = _fixes_file(W, [_fix(W, INC_PREREQ_LOSSY, bad)])
    before = W.table()
    assert _apply_fixes(W, path, apply=True) != 0
    assert W.table() == before
    assert not [p for p in _update_posts(W) if p["body"]["text"] == bad]
    assert W.live()[INC_PREREQ_LOSSY]["revision"] == 1

@pytest.mark.parametrize("raw", ["<<not json>>", '{"mem_id": "x"}', "[]x", '[{"mem_id": "mem_x"}]', '["str"]'],
                         ids=["garbage", "object_not_array", "trailing_junk", "missing_fields", "non_object_item"])
def test_apply_fixes_with_a_malformed_fixes_file_exits_nonzero_and_writes_nothing(W, raw):
    W.seed([INC_PREREQ_LOSSY, T["F1"]])
    before = W.table()
    assert _apply_fixes(W, _fixes_file(W, None, raw=raw), apply=True) != 0
    assert W.table() == before and W.mutations() == []

def test_apply_fixes_survives_a_gateway_error_on_one_item_and_reports_failure(W):
    ids = W.seed([INC_PREREQ_LOSSY, INC_CAVEAT_LOSSY, T["F1"]])
    fixed2 = "The gateway on :19642 is only ready after reconcile"
    items = [_fix(W, INC_PREREQ_LOSSY, FIXED_PREREQ), _fix(W, INC_CAVEAT_LOSSY, fixed2)]
    W.gw_fault = lambda m, p, q: (500, b'{"detail":"boom"}') if (
        m == "POST" and p == "/v1/admin/update" and W.gw_log[-1]["body"]["mem_id"] == ids[INC_PREREQ_LOSSY]) else None
    assert _apply_fixes(W, _fixes_file(W, items), apply=True) != 0
    live = W.live()
    assert INC_PREREQ_LOSSY in live and live[INC_PREREQ_LOSSY]["revision"] == 1      # failed item untouched
    assert fixed2 in live                                                            # the next item still ran
    line = next(l for l in _applied_logs(W) if l["before_mem_id"] == ids[INC_PREREQ_LOSSY])
    assert line["http"] == 500 and line["result"].startswith("error")

# ================================================================ 16. guard bypasses

def _judged(source: str, candidate: str, op: str = "rewrite"):
    """The REAL validator on a one-row group: returns (resulting op type, downgrades)."""
    groups = [[{"mem_id": "mem_a", "text": source}]]
    reply = json.dumps({"ops": [{"op": op, "ids": ["mem_a"], "text": candidate, "confidence": 0.9, "reason": "r"}]})
    ops, downgrades = mr.validate_judgment(reply, groups)
    return ops[0]["type"], downgrades

# (id, source, lossy candidate, token that must be reported as lost). Each candidate has no date and no secret and
# differs from the source, so a guard that misses the token lets the rewrite through.
BYPASSES = [
    # Thai markers: a longer word that merely CONTAINS the marker must not satisfy it
    ("thai_aya_vs_ayang", "อย่าลบไฟล์นี้", "อย่างไรก็ตามลบไฟล์นี้", "อย่า"),
    ("thai_tong_vs_thuktong", "ต้องรัน migrate ก่อน deploy", "ถูกต้องรัน migrate ก่อน deploy", "ต้อง"),
    # identifiers that look like timeline refs ("task-...", "project42") must not be stripped as history
    ("prod_identifier", "Deploy to prod-eu1 only via scripts/deploy.sh", "Deploy via scripts/deploy.sh only", "prod-eu1"),
    ("project_identifier", "Project demo-app1 uses port 8080 for the api", "Project uses port 8080 for the api", "demo-app1"),
    ("task_named_service", "Use task-runner2 for the build", "Use the build", "task-runner2"),
    # numbers carry their unit / version; a changed unit is a loss too
    ("number_with_unit", "Set the timeout to 300s", "Set the timeout", "300s"),
    ("unit_changed", "Poll every 300ms", "Poll every 300s", "300ms"),
    ("size_unit", "Keep the cache under 5GB", "Keep the cache small", "5gb"),
    ("version_pin", "Pin to v1.2.3", "Pin the version", "v1.2.3"),
    ("interpreter_version", "Needs python3.10 for the gateway", "Needs python for the gateway", "python3.10"),
    # flags are case sensitive: -D (force) is not -d
    ("flag_D_becomes_d", "Delete the branch with git branch -D feature", "Delete the branch with git branch -d feature", "-D"),
    # KEY=VALUE: dropping the value, or changing it, loses the setting
    ("kv_value_dropped", "Set LOG_LEVEL=debug on the host", "Set LOG_LEVEL on the host", "log_level=debug"),
    ("kv_value_changed", "Set LOG_LEVEL=debug on the host", "Set LOG_LEVEL=info on the host", "log_level=debug"),
    ("kv_key_dropped", "Set WM_MODE=readonly", "Set the mode", "wm_mode=readonly"),
    # full dotted service label, not just its first segment
    ("dotted_label_dropped", "The service io.santaclaude.gateway restarts on boot", "The gateway service restarts on boot",
     "io.santaclaude.gateway"),
    ("dotted_label_truncated", "The service io.santaclaude.gateway restarts on boot", "The service io.santaclaude restarts on boot",
     "io.santaclaude.gateway"),
    ("backticked_label", "The label is `io.santaclaude.gateway`", "The label is set", "io.santaclaude.gateway"),
    # URL / host / path / port
    ("url_dropped", "Gateway is at http://198.51.100.42:19642", "Gateway is on the tailnet", "http://198.51.100.42:19642"),
    ("url_host_changed", "Gateway is at http://198.51.100.42:19642", "Gateway is at http://198.51.100.43:19642",
     "http://198.51.100.42:19642"),
    ("path_dropped", "Logs live in /var/log/santaclaude/gateway.log", "Logs live in the log directory", "/var/log/santaclaude/gateway.log"),
    ("port_dropped", "Gateway listens on :19642", "Gateway listens on its port", ":19642"),
    ("port_changed", "Gateway listens on :19642", "Gateway listens on :19643", ":19642"),
    # backticked spans
    ("backticked_command", "Run `launchctl kickstart -k gui/501/io.x.y` to restart", "Restart the service", "launchctl"),
    ("backticked_word", "Call `reconcile` after bulk deletes", "Call it after bulk deletes", "reconcile"),
]

@pytest.mark.parametrize("source,candidate,lost", [b[1:] for b in BYPASSES], ids=[b[0] for b in BYPASSES])
def test_rewrite_missing_a_durable_token_is_downgraded_with_that_token_named(source, candidate, lost):
    typ, downgrades = _judged(source, candidate)
    assert typ == "keep", f"lossy rewrite was accepted: {candidate!r}"
    assert len(downgrades) == 1 and downgrades[0]["why"].startswith("fact_loss")
    assert lost in downgrades[0]["why"]

# Rewrites that legitimately drop only history must still pass, so the guard is not "keep everything".
HARMLESS = [
    ("date_hash_task", "Run `scripts/backup.sh --verify` nightly (commit 9d8c7b6a, 2026-10-07, task_a1b2c3).",
     "Run `scripts/backup.sh --verify` nightly."),
    ("pr_number", "Use LOG_LEVEL=debug on the host (PR 123)", "Use LOG_LEVEL=debug on the host"),
    ("case_and_backticks", "Use `Scripts/Backup.sh` on :19642", "use scripts/backup.sh on :19642"),
    ("thai_kept", "อย่าลบไฟล์นี้ (2026-10-07)", "อย่าลบไฟล์นี้"),
    ("unit_kept", "Poll every 300ms since 2026-10-07", "Poll every 300ms"),
]

@pytest.mark.parametrize("source,candidate", [h[1:] for h in HARMLESS], ids=[h[0] for h in HARMLESS])
def test_rewrite_that_only_drops_history_is_not_downgraded(source, candidate):
    typ, downgrades = _judged(source, candidate)
    assert typ == "rewrite" and downgrades == []

def test_merge_losing_a_changed_flag_case_is_downgraded_through_the_whole_pipeline(W):
    a, b = "Delete merged branches with git branch -D name", "Delete merged branches after the release"
    ids = W.seed([a, b, T["K"], T["F1"], T["F2"], T["F3"], T["F4"], T["F5"]])
    W.index.default = 0.80
    W.index.pair(a, b, 0.83)
    W.router.judge = scripted_judge({(a, b): ("merge", "Delete merged branches with git branch -d name after the release", 0.95)})
    assert W.run(apply=True, frac=0.5) == 0
    assert W.live()[a]["mem_id"] == ids[a] and b in W.live() and W.mutations() == []
    [d] = _fact_loss(W.report()["downgrades"])
    assert "-D" in d["why"]

# ---------------------------------------------------------------- apply-fixes: no false success, no secret leak

def test_apply_fixes_for_a_row_that_does_not_exist_is_not_reported_as_success(W, capsys):
    W.seed([INC_PREREQ_LOSSY, T["F1"]])
    ghost = {"lineage_id": "lin_ghost", "mem_id": "mem_ffffffffffffffff", "expected_revision": 1,
             "text": FIXED_PREREQ, "lost": [], "source": "t"}
    before = W.table()
    capsys.readouterr()
    for apply in (False, True):
        assert _apply_fixes(W, _fixes_file(W, [ghost]), apply=apply) != 0
    out = capsys.readouterr().out
    assert "missing" in out
    assert W.table() == before and W.mutations() == []

def test_apply_fixes_missing_old_id_reports_current_lineage_head(W, capsys):
    ids = W.seed([INC_PREREQ_LOSSY, T["F1"]])
    fix = _fix(W, INC_PREREQ_LOSSY, FIXED_PREREQ)
    edited = INC_PREREQ_LOSSY + " (edited)"
    response = W.client.post("/v1/admin/update", headers=W.H(),
                             json={"mem_id": ids[INC_PREREQ_LOSSY], "text": edited, "expected_revision": 1})
    assert response.status_code == 200
    head = W.live()[edited]
    capsys.readouterr()
    assert _apply_fixes(W, _fixes_file(W, [fix]), apply=True) != 0
    out = capsys.readouterr().out
    assert "missing" in out and head["mem_id"] in out and "revision 2" in out
    assert FIXED_PREREQ not in W.live()


def test_apply_fixes_missing_lineage_is_not_falsely_called_deleted(W, capsys):
    W.seed([INC_PREREQ_LOSSY, T["F1"]])
    fix = _fix(W, INC_PREREQ_LOSSY, FIXED_PREREQ)
    response = W.client.delete("/v1/admin/memories/" + fix["mem_id"], headers=W.H(),
                               params={"expected_revision": 1})
    assert response.status_code == 200
    capsys.readouterr()
    assert _apply_fixes(W, _fixes_file(W, [fix])) != 0
    out = capsys.readouterr().out
    assert "no published head" in out
    assert "deleted" in out


def test_apply_fixes_with_a_stale_expected_revision_is_not_reported_as_success(W, capsys):
    ids = W.seed([INC_PREREQ_LOSSY, T["F1"]])
    W.client.post("/v1/admin/update", headers=W.H(),
                  json={"mem_id": ids[INC_PREREQ_LOSSY], "text": INC_PREREQ_LOSSY + " (edited)", "expected_revision": 1})
    stale = {"lineage_id": next(r for r in W.table() if r["mem_id"] == ids[INC_PREREQ_LOSSY])["lineage_id"],
             "mem_id": ids[INC_PREREQ_LOSSY], "expected_revision": 1, "text": FIXED_PREREQ, "lost": [], "source": "t"}
    capsys.readouterr()
    assert _apply_fixes(W, _fixes_file(W, [stale]), apply=True) != 0
    assert FIXED_PREREQ not in W.live() and _update_posts(W) == []

def test_apply_fixes_that_applied_nothing_does_not_print_a_success_looking_summary_with_zero_exit(W, capsys):
    ids = W.seed([INC_PREREQ_LOSSY, T["F1"]])
    fix = _fix(W, INC_PREREQ_LOSSY, FIXED_PREREQ)

    def fault(method, path, query):
        if method == "POST" and path == "/v1/admin/update":
            return 409, b'{"detail":"revision_conflict"}'
    W.gw_fault = fault
    capsys.readouterr()
    assert _apply_fixes(W, _fixes_file(W, [fix]), apply=True) != 0
    assert W.live()[INC_PREREQ_LOSSY]["mem_id"] == ids[INC_PREREQ_LOSSY]
    assert re.search(r"conflicts?\D{0,3}1\b", capsys.readouterr().out)

LEAKY_TOKEN = "sk-abcdefghijklmnopqrstuv1234"

def test_apply_fixes_warnings_never_print_a_secret_from_the_current_row(W, capsys):
    # The current row (not the fix text, which parse_fixes screens) carries a secret-like value. The "new text
    # drops durable token(s)" warning must not echo it to stdout/stderr or into any file the run wrote.
    current = f"Use the key {LEAKY_TOKEN} for the build host via scripts/build.sh"
    W.seed([current, T["F1"]])
    fix = _fix(W, current, "Use the build host via scripts/build.sh")
    capsys.readouterr()
    for apply in (False, True):
        _apply_fixes(W, _fixes_file(W, [fix]), apply=apply)
    seen = capsys.readouterr()
    where = [n for n, blob in (("stdout", seen.out), ("stderr", seen.err)) if LEAKY_TOKEN in blob]
    for root, _d, files in os.walk(W.out_dir):
        for f in files:
            # the snapshot is the 0600 full-row backup that restore needs; it is the one file allowed to hold row text
            if os.path.islink(os.path.join(root, f)):      # runs/<id>/snapshot.json is an alias of the snapshot
                continue
            if os.path.basename(root) != "snapshots" and LEAKY_TOKEN in Path(root, f).read_text(encoding="utf-8", errors="replace"):
                where.append(os.path.join(os.path.basename(root), f))
    assert where == [], f"secret from the current row leaked into: {where}"
    assert W.admin_secret not in seen.out + seen.err

def test_apply_fixes_refusal_of_a_secret_fix_text_does_not_echo_the_secret(W, capsys):
    W.seed([INC_PREREQ_LOSSY, T["F1"]])
    capsys.readouterr()
    assert _apply_fixes(W, _fixes_file(W, [_fix(W, INC_PREREQ_LOSSY, f"use {LEAKY_TOKEN} here")]), apply=True) != 0
    blob = _all_output(W, capsys)
    assert LEAKY_TOKEN not in blob and W.mutations() == []
