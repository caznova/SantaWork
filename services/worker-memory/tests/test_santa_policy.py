#!/usr/bin/env python3
"""SantaClaude memory placement/approval policy over the real HTTP + store path.

Isolated temp DB + fake index engine (fixture shared with test_http_regressions).
Run:  .venv310/bin/python -m pytest tests/test_santa_policy.py -q
"""
from __future__ import annotations

import time

from tests.test_http_regressions import H, cli  # noqa: F401  (pytest fixture)


def chat_token(c) -> str:
    """A non-admin interactive principal: santa endpoints must not need admin."""
    kid = c.db.new_id("chat")
    secret, salt = c.db.new_secret(), c.db.new_secret()
    with c.db.tx() as conn:
        conn.execute("INSERT INTO chat_keys (key_id, key_salt, key_hash, label, host_id, created_at)"
                     " VALUES (?,?,?,?,?,?)",
                     (kid, salt, c.db.hash_secret(secret, salt), "t", "host_test", time.time()))
    return f"{kid}.{secret}"


def remember(c, tok, **body):
    r = c.client.post("/v1/santa/remember", headers=H(tok), json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_chat_without_project_lands_in_default_approved(cli):
    tok = chat_token(cli)
    r = remember(cli, tok, text="build uses make", origin="chat")
    assert (r["scope"], r["project"], r["status"]) == ("project", "default", "approved")


def test_chat_in_project_stays_in_project_important_goes_shared(cli):
    tok = chat_token(cli)
    r1 = remember(cli, tok, text="map server uses port 7000", origin="chat", project="demo-app")
    r2 = remember(cli, tok, text="operator prefers UTC", origin="chat", project="demo-app", important=True)
    assert (r1["scope"], r1["project"], r1["status"]) == ("project", "demo-app", "approved")
    assert (r2["scope"], r2["project"], r2["status"]) == ("shared", None, "approved")


def host_token(c) -> str:
    """A read-only machine key: it may mint run tokens and read, never propose."""
    hid = c.db.new_id("host")
    secret, salt = c.db.new_secret(), c.db.new_secret()
    with c.db.tx() as conn:
        conn.execute("INSERT INTO hosts (host_id, tailscale_ip, key_salt, key_hash, created_at)"
                     " VALUES (?,?,?,?,?)",
                     (hid, "100.64.0.9", salt, c.db.hash_secret(secret, salt), time.time()))
    return f"{hid}.{secret}"


def status_of(c, mem_id):
    return c.db.query_one("SELECT status FROM memories WHERE mem_id=?", (mem_id,))["status"]


def test_swarm_worker_proposals_stay_pending_and_boss_review_is_retired(cli):
    # Regression: boss-review approved every pending row in the project (other pipelines, failed tasks)
    tok = chat_token(cli)
    w1 = remember(cli, tok, text="tests need REDIS_URL set", origin="swarm", role="worker", project="demo-app")
    assert (w1["scope"], w1["project"], w1["status"]) == ("project", "demo-app", "pending")

    r = cli.client.post("/v1/santa/boss-review", headers=H(tok), json={"project": "demo-app"})
    assert r.status_code == 410, r.text
    assert status_of(cli, w1["mem_id"]) == "pending"


def test_swarm_without_project_goes_to_default(cli):
    tok = chat_token(cli)
    r = remember(cli, tok, text="scratch fact", origin="swarm", role="worker")
    assert (r["scope"], r["project"], r["status"]) == ("project", "default", "pending")


def test_body_role_boss_cannot_self_approve(cli):
    # Regression: role is a caller claim; "boss" in the body was approved immediately (and sent to shared)
    tok = chat_token(cli)
    r = remember(cli, tok, text="dev-vm runs ComfyUI on :8188", origin="swarm", role="boss", project="demo-app")
    assert (r["scope"], r["project"], r["status"]) == ("project", "demo-app", "pending")
    assert status_of(cli, r["mem_id"]) == "pending"


def test_remember_requires_propose_permission(cli):
    # Regression: any authenticated principal could write, including read-only host keys
    r = cli.client.post("/v1/santa/remember", headers=H(host_token(cli)),
                        json={"text": "host wrote this", "origin": "chat"})
    assert r.status_code == 403, r.text
    assert cli.db.query_one("SELECT count(*) AS n FROM memories")["n"] == 0


def test_recall_covers_shared_and_project_or_default(cli):
    tok = chat_token(cli)
    remember(cli, tok, text="shared fact", origin="chat", important=True)
    remember(cli, tok, text="default fact", origin="chat")
    remember(cli, tok, text="demo-app fact", origin="chat", project="demo-app")
    texts = lambda proj: {h["text"] for h in cli.client.post(
        "/v1/santa/recall", headers=H(tok), json={"query": "fact", "project": proj, "limit": 10}).json()["results"]}
    assert texts(None) == {"shared fact", "default fact"}
    assert texts("demo-app") == {"shared fact", "demo-app fact"}
