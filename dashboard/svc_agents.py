"""HTTP adapter for agent mail: client routes /api/agents/* and post-office routes /api/agents/po/*.

Entry point for the dashboard handler (server.py wires it; nothing here touches the existing endpoints):

    handle(method, path, query, body, headers, runtime=None) -> (code, dict)

`path` is the URL path without the query string, `query` a parse_qs dict (lists) or a flat dict, `body` the
parsed JSON object for POST (None for GET), `headers` the request's header mapping. `runtime` defaults to
agent_bus.current(). Bus OFF (no runtime) -> 503 {"configured": false} for every /api/agents/* path.

Client routes (local callers; POST also re-checks the same-origin rule of server.py):
  GET  status | sessions | session?address= | inbox | thread?thread= | threads | events?session=|thread= |
       receipts?thread=|id=
  POST messages | read {ids, revisions?: {id: observed revision}} | threads/continue | threads/close |
       threads/reopen {thread, text?, note?} (thread/continue|close|reopen accepted too) | watch | unwatch
Every POST is queued in the outbox first (agent_bus.Client.write) and answered with the PO's correlated
result, or {"queued": true} when the PO is unreachable. Reads go to the PO (3 s) with the cached fallback
(`stale: true`).

Public shapes (agreed with the UI/CLI tasks; the PO store's own names are adapted here):
- message: PO fields + `revision`, `updated_at`, `changelog: [{at, kind, summary}]`,
  `receipts: [{recipient, state, reason, at, offline_since}]` (state queued|accepted|held|delivered|read|refused).
- thread summary: PO fields with `status` in requested|started|in_progress|blocked|done|failed|needs_human|
  waiting_for_human|recipient_gone|closed, plus `revision`/`display` of its latest letter, `updated_at`,
  `receipt_state` (least advanced receipt of the latest letter), `recipient_gone`, `gone_session`, `gone_since`,
  `requester` (sender of the newest request) and `ended_parties` (thread parties whose session ended).
- thread GET: {thread, messages (oldest first, incl. letters still in this host's outbox as `queued`),
  events: [{id, thread, type: peer|system, name, from, at, text}], spawns, stale}.
- POST watch|unwatch {address, as_session_id?} -> {ok: true, ...}; POST threads/continue|close {thread} ->
  {ok: true, thread: summary}; POST threads/reopen {thread, text?, note?} -> {ok: true, thread: summary, id, letter}.
- POST threads/purge (thread/purge accepted) {threads: [id...] | stale: true, dry_run?, protect?: [id...],
  min_age_hours?} -> {purged, skipped, export_path, dry_run}. Destructive, so it is NEVER queued in the outbox:
  it goes straight to the PO and answers 502 {error: po_unreachable} when the PO cannot be reached at all (refused),
  but 504 {error: purge_outcome_unknown} when the call timed out / dropped / came back unreadable after it may have
  been sent: the purge may have happened, so callers must not treat that as "nothing was purged".
"""
from __future__ import annotations

import logging
import os
import re
import sys
import time
import uuid
from typing import Any, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import agent_bus  # noqa: E402
import agent_bus_store as store  # noqa: E402

log = logging.getLogger("santaclaude.agent_bus.http")

PREFIX = "/api/agents/"
PO_PREFIX = "/api/agents/po/"
POST_WAIT = 4.0               # how long a local POST waits for the PO's answer before saying "queued"
ENRICH_BUDGET = 2.0           # wall time spent fetching thread details for list views
STATUS_PUBLIC = {"needs-human": "needs_human", "waiting-human": "waiting_for_human",
                 "recipient-gone": "recipient_gone"}
THREAD_ACTIONS = ("continue", "close", "reopen")
PURGE_TIMEOUT = 30.0
PURGE_FIELDS = {"by", "confirmed_action", "threads", "stale", "dry_run", "min_age_hours", "protect"}          # export fsyncs before deleting; far above a normal PO call (the CLI waits longer)
# Transport errors that can only happen before the request reached the PO (nothing can have been purged).
PURGE_NOT_SENT = frozenset({"ConnectionRefusedError", "gaierror"})
STATUS_STORE = {v: k for k, v in STATUS_PUBLIC.items()}
RECEIPT_ORDER = {"queued": 0, "accepted": 1, "held": 2, "refused": 3, "delivered": 4, "read": 5}


def _off() -> tuple[int, dict]:
    return 503, {"configured": False}


def _q(query: Any) -> dict:
    return agent_bus.flat_query(query)


# ---------------------------------------------------------------- public shapes
def pub_receipt(r: dict) -> dict:
    return {"recipient": r.get("recipient"), "state": r.get("state"), "reason": r.get("reason"),
            "at": r.get("updated_at"), "offline_since": r.get("recipient_offline_since")
            if r.get("recipient_offline") else None, "offline": bool(r.get("recipient_offline")),
            "opened_session": r.get("opened_session"),
            **{k: r[k] for k in ("route_version", "body_rev", "reply_counterparty") if k in r},
            **({"delivery_warning": r["delivery_warning"]} if r.get("delivery_warning") else {})}


def pub_message(m: dict, receipts: Optional[list] = None) -> dict:
    out = dict(m)
    if (m.get("refs") or {}).get("redirected_from"):
        out["redirected_from"] = m["refs"]["redirected_from"]
    out["changelog"] = [{"at": e.get("ts", e.get("at")), "kind": e.get("kind"), "summary": e.get("summary")}
                        for e in m.get("changelog") or [] if isinstance(e, dict)]
    out["receipts"] = [pub_receipt(r) for r in receipts or []]
    if out["receipts"]:
        # The existing CLI consumes singular receipt; preserve the structured array for the UI.
        receipt = min(out["receipts"], key=lambda r: RECEIPT_ORDER.get(r["state"], 99))
        out["receipt"] = dict(receipt)
        if (receipt["state"] == "queued" and receipt["offline_since"] is not None
                and not (receipt["reason"] or "").startswith("redirected from ")):
            since = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(receipt["offline_since"]))
            out["receipt"]["reason"] = f"recipient offline since {since}"
    out.setdefault("revision", 1)
    out.setdefault("updated_at", m.get("created_at"))
    return out


def pub_event(e: dict) -> dict:
    system = e.get("event") == "system"
    data = e.get("data") if isinstance(e.get("data"), dict) else {}
    return {"id": e.get("id"), "thread": e.get("thread"), "type": "system" if system else "peer",
            "name": data.get("reason") if system else e.get("event"),
            "from": "po" if system else e.get("session_address"), "at": e.get("created_at"),
            "text": e.get("recap"), "data": data}


def pub_summary(s: dict, messages: Optional[list[dict]] = None) -> dict:
    """Thread summary in the public shape; `messages` are already public (with receipts) when given."""
    out = dict(s)
    out["status"] = STATUS_PUBLIC.get(s.get("status"), s.get("status"))
    # The PO decides goneness (open thread whose next recipient session ended, no live opened session).
    out["recipient_gone"] = bool(s.get("recipient_gone"))
    out["gone_session"] = s.get("gone_session") if out["recipient_gone"] else None
    out["gone_since"] = s.get("gone_since") if out["recipient_gone"] else None
    # Passed through as the PO computed them; an older PO without them reads as "unknown requester, none ended".
    out["requester"] = s.get("requester")
    out["ended_parties"] = list(s.get("ended_parties") or [])
    if messages:
        latest = max(messages, key=lambda m: (m.get("kind_class") != "peer", m.get("updated_at") or 0, m.get("created_at") or 0))
        out["revision"] = latest.get("revision", 1)
        out["display"] = latest.get("display")
        out["updated_at"] = max(x for x in (s.get("updated_at"), latest.get("updated_at")) if x is not None) \
            if (s.get("updated_at") or latest.get("updated_at")) else None
        least = min(latest.get("receipts") or [], key=lambda r: RECEIPT_ORDER.get(r.get("state"), 99), default=None)
        out["receipt_state"] = least.get("state") if least else None
        out["receipt_reason"] = least.get("reason") if least else None
        out["latest_letter"] = latest.get("id")
        offline = [r.get("offline_since") for r in latest.get("receipts") or [] if r.get("offline")]
        out["offline_since"] = offline[0] if offline else None
    else:
        out.setdefault("revision", None)
        out.setdefault("receipt_state", None)
        out.setdefault("offline_since", None)
    return out


def _outbox_messages_for_thread(client: "agent_bus.Client", thread: Optional[str], known: set,
                                rows: Optional[list[dict]] = None) -> list[dict]:
    msgs = []
    for row in (client.outbox_rows() if rows is None else rows):  # this host's letters not yet at the PO
        b = row["body"]
        if row["sub"] == "messages" and b.get("thread") == thread and b.get("id") not in known:
            msgs.append(pub_message({
                "id": b.get("id"), "thread": thread, "project": b.get("project"), "from": client.from_addr(b),
                "from_host": client.host, "to": b.get("to"), "kind": b.get("kind"), "subject": b.get("subject") or "",
                "text": b.get("text"), "refs": b.get("refs") or {}, "created_at": row["created_at"],
                "updated_at": row["created_at"], "revision": 1, "queued": True, "changelog": []},
                [{"recipient": b.get("to"), "state": "queued", "reason": row["last_error"] and "po_unreachable",
                  "updated_at": row["created_at"]}]))
    return msgs


def _thread_view(client: "agent_bus.Client", body: dict) -> dict:
    """PO thread GET body -> public thread view (summary, messages with receipts, events)."""
    by_msg: dict[str, list[dict]] = {}
    for r in body.get("receipts") or []:
        by_msg.setdefault(r.get("id"), []).append(r)
    msgs = [pub_message(m, by_msg.get(m.get("id"))) for m in body.get("messages") or []]
    thread = (body.get("thread") or {}).get("thread")
    known = {m.get("id") for m in msgs}
    msgs.extend(_outbox_messages_for_thread(client, thread, known))
    out = {k: v for k, v in body.items() if k not in ("receipts",)}
    out["messages"] = msgs
    out["events"] = [pub_event(e) for e in body.get("events") or []]
    out["thread"] = pub_summary(body.get("thread") or {}, msgs)
    return out


def _detail(client: "agent_bus.Client", thread: str, deadline: float) -> Optional[dict]:
    """Thread detail for list enrichment: a fresh GET while the time budget lasts, else the cached copy.
    (No reuse by updated_at: receipts and read marks change without touching the thread's updated_at.)"""
    if time.monotonic() < deadline:
        code, body = client.read_full("thread", {"thread": thread}, timeout=max(0.2, deadline - time.monotonic()))
        if code == 200:
            return body
    cached = client.cache_get(client.cache_key("thread", {"thread": thread}))
    return cached[0] if cached is not None else None


def _thread_receipts(client: "agent_bus.Client", thread: str, deadline: float) -> list[dict]:
    """Receipts for one thread (lightweight alternative to fetching the whole multi-MB thread for inbox)."""
    if time.monotonic() < deadline:
        code, body = client.read_full("receipts", {"thread": thread},
                                      timeout=max(0.2, deadline - time.monotonic()), cache=False)
        if code == 200:
            return body.get("receipts") or []
    cached = client.cache_get(client.cache_key("thread", {"thread": thread}))
    return (cached[0].get("receipts") or []) if cached is not None else []


# ---------------------------------------------------------------- validation of local POST bodies
def _bad(field: str, why: str = "invalid") -> tuple[int, dict]:
    return 400, {"error": f"{why}:{field}"}


def _message_body(client: "agent_bus.Client", d: dict, watcher=None) -> tuple[Optional[dict], Optional[tuple[int, dict]]]:
    kind = d.get("kind") or "request"
    if kind not in store.KINDS:
        return None, _bad("kind")
    text = d.get("text")
    if not isinstance(text, str) or not text.strip():
        return None, _bad("text", "missing")
    if len(text) > 64000 or "\x00" in text:
        return None, _bad("text", "too_long" if len(text) > 64000 else "invalid")
    to = d.get("to")
    if not isinstance(to, str) or not to or len(to) > 200 or store.CTRL_RE.search(to):
        return None, _bad("to", "missing" if not to else "invalid")
    out: dict[str, Any] = {"kind": kind, "text": text, "to": to}
    # Private SantaWork Network: SANTA_MAIL_TOKEN / session_token is no longer required
    # at the server — callers with or without a token pass freely. Any caller-supplied `model`
    # field is intentionally ignored so Boss sessions always use the pinned `default_boss` card.
    sid = d.get("from_session_id") or d.get("as_session_id")
    if sid:
        if not isinstance(sid, str) or not store.SID_RE.match(sid):
            return None, _bad("from_session_id")
        if kind == "note":
            return None, (403, {"error": "note_requires_checker"})
        out["from_session_id"] = sid
    elif d.get("from"):
        from_val = str(d.get("from"))
        if from_val != f"{client.host}/dashboard-human":
            host_part, sep, sid_part = from_val.partition("/")
            if sep and host_part == client.host and store.SID_RE.match(sid_part):
                out["from_session_id"] = sid_part
            else:
                return None, _bad("from")
    for k, rx in (("thread", store.THREAD_RE), ("project", store.PROJECT_RE)):
        v = d.get(k)
        if v:
            if not isinstance(v, str) or not rx.match(v):
                return None, _bad(k)
            out[k] = v
    subj = d.get("subject")
    if subj:
        if not isinstance(subj, str) or store.CTRL_RE.search(subj):
            return None, _bad("subject")
        out["subject"] = subj[:120]
    if d.get("refs") is not None:
        if not isinstance(d["refs"], dict):
            return None, _bad("refs")
        try:
            out["refs"] = store._refs(d["refs"])
        except store.BusError as exc:
            return None, (exc.code, {"error": exc.error})
    if kind == "request" and not out.get("thread"):
        if not out.get("project"):
            return None, _bad("project", "missing")
        out["thread"] = f"letter:{uuid.uuid4().hex}"  # sender-generated, so a queued letter already has its thread
    elif kind != "request" and not out.get("thread"):
        return None, _bad("thread", "missing")
    cid = d.get("id")
    if cid is not None:
        if not isinstance(cid, str) or not store.ID_RE.match(cid):
            return None, _bad("id")
        out["id"] = cid
    return out, None


def _addr_or_400(v: Any, field: str) -> tuple[Optional[str], Optional[tuple[int, dict]]]:
    if not isinstance(v, str) or "/" not in v:
        return None, _bad(field, "missing" if not v else "invalid")
    host, _, sid = v.partition("/")
    if not store.HOST_RE.match(host) or not store.SID_RE.match(sid):
        return None, _bad(field)
    return v, None


def _write(client: "agent_bus.Client", sub: str, body: dict) -> tuple[int, dict]:
    code, resp = client.write(sub, body, wait=True, timeout=POST_WAIT)
    if code == 202:
        return 202, {**resp, "queued": True}
    return code, {**resp, "queued": False} if isinstance(resp, dict) else {"queued": False}


# ---------------------------------------------------------------- client routes
def _get(rt: "agent_bus.Runtime", sub: str, q: dict) -> Optional[tuple[int, dict]]:
    client = rt.client
    if sub == "status":
        return 200, {**rt.status(), "human_kinds": store.HUMAN_KINDS}
    if sub == "sessions":
        params = {k: q[k] for k in ("host", "role", "status", "state", "project", "q", "active", "limit") if q.get(k)}
        params.setdefault("limit", 200)
        code, body = client.read_full("sessions", params)
        if code == 200:
            body["sessions"] = sorted(body.get("sessions") or [], key=lambda s: s.get("last_seen") or 0, reverse=True)
        return code, body
    if sub == "session":
        if not q.get("address"):
            return _bad("address", "missing")
        code, body = client.read_full("session", {"address": q["address"]})
        if code != 200:
            return code, body
        body["letters"] = [pub_message(m) for m in body.get("letters") or []]
        body["messages"] = body["letters"]  # agreed public name; `letters` kept for older callers
        ecode, ev = client.read_full("events", {"session": q["address"], "limit": 100})
        body["events"] = [pub_event(e) for e in ev.get("events") or []] if ecode == 200 else []
        body.setdefault("watching", [])
        body.setdefault("watched_by", [])
        return 200, body
    if sub == "inbox":
        params = {"agent": q.get("agent") or "all-local", "unread": q.get("unread"), "limit": q.get("limit")}
        code, body = client.read_full("inbox", params)
        if code != 200:
            return code, body
        deadline = time.monotonic() + ENRICH_BUDGET
        receipts_by_thread: dict[str, list[dict]] = {}
        out = []
        for m in body.get("messages") or []:
            t = m.get("thread")
            if t and t not in receipts_by_thread:
                receipts_by_thread[t] = _thread_receipts(client, t, deadline)
            recs = [r for r in receipts_by_thread.get(t, []) if r.get("id") == m.get("id")]
            out.append(pub_message(m, recs))
        body["messages"] = out
        return 200, body
    if sub == "thread":
        if not q.get("thread"):
            return _bad("thread", "missing")
        tparams = {"thread": q["thread"]}
        if q.get("exclude_peer"):
            tparams["exclude_peer"] = q["exclude_peer"]
        code, body = client.read_full("thread", tparams)
        if code != 200:
            return code, body
        return 200, _thread_view(client, body)
    if sub == "threads":
        params = {k: q[k] for k in ("host", "project", "limit") if q.get(k)}
        if q.get("status"):
            params["status"] = STATUS_STORE.get(q["status"], q["status"])
        params["include_latest"] = "1"
        code, body = client.read_full("threads", params)
        if code != 200:
            return code, body
        deadline = time.monotonic() + ENRICH_BUDGET
        outbox_rows = client.outbox_rows()
        out = []
        for raw_s in body.get("threads") or []:
            if "_latest" in raw_s:
                s = {k: v for k, v in raw_s.items() if k != "_latest"}
                latest = raw_s["_latest"]
                msgs = [pub_message(latest["message"], latest.get("receipts"))] if isinstance(latest, dict) and latest.get("message") else []
                known = {m.get("id") for m in msgs}
                msgs.extend(_outbox_messages_for_thread(client, s.get("thread"), known, outbox_rows))
                out.append(pub_summary(s, msgs or None))
            else:
                d = _detail(client, raw_s.get("thread"), deadline)
                out.append(pub_summary(raw_s, _thread_view(client, d)["messages"] if d else None))
        body["threads"] = out
        return 200, body
    if sub == "events":
        params = {k: q[k] for k in ("session", "thread", "limit") if q.get(k)}
        code, body = client.read_full("events", params)
        if code == 200:
            body["events"] = [pub_event(e) for e in body.get("events") or []]
        return code, body
    if sub == "receipts":
        params = {k: q[k] for k in ("thread", "id") if q.get(k)}
        code, body = client.read_full("receipts", params)
        if code == 200:
            body["receipts"] = [{**pub_receipt(r), "id": r.get("id"), "thread": r.get("thread")}
                                for r in body.get("receipts") or []]
        return code, body
    return None


def _confirmation_requested(d: dict, action: str, headers: Any) -> bool:
    if os.environ.get("SANTA_MAIL_REQUIRE_GUI_APPROVAL") != "1":
        # Private SantaWork Network: trusted Boss sessions and local CLI/UI may
        # execute thread actions (reopen/continue/close/purge/resolve-opening) without interactive popups.
        return True
    if d.get("confirmed_action") != action or d.get("by") != "dashboard-human":
        return False
    allowed = PURGE_FIELDS if action == "purge" else {"by", "confirmed_action", "thread", "text", "note"}
    if action == "resolve-opening":
        allowed = {"by", "confirmed_action", "thread", "claim_id", "session_address", "outcome"}
    if d.keys() - allowed or any(agent_bus.header(headers, k) for k in ("X-Agent-Id", "X-Session-Id", "X-Santa-Agent")):
        return False
    if agent_bus.header(headers, "Origin"):
        return agent_bus.header(headers, "Sec-Fetch-Site") == "same-origin"
    return agent_bus.header(headers, "X-Santa-Human-Confirmation") == action


def _purge(client: "agent_bus.Client", d: dict, headers: Any = None) -> tuple[int, dict]:
    """Validate a purge body and send it to the PO directly (no outbox: a destructive write must never replay)."""
    if os.environ.get("SANTA_MAIL_REQUIRE_GUI_APPROVAL") == "1":
        if d.get("by", "dashboard-human") != "dashboard-human" or d.keys() - PURGE_FIELDS:
            return 403, {"error": "human_only"}
    out: dict[str, Any] = {"dry_run": True}
    for field in ("stale", "dry_run"):
        if d.get(field) is not None:
            if not isinstance(d[field], bool):
                return _bad(field)
            out[field] = d[field]
    for field in ("threads", "protect"):
        value = d.get(field)
        if value is None:
            continue
        if not isinstance(value, list) or len(value) > 500 or \
                not all(isinstance(x, str) and store.THREAD_RE.match(x) for x in value):
            return _bad(field)
        out[field] = value
    if bool(out.get("threads")) == bool(out.get("stale")):
        return _bad("selection", "need_exactly_one")
    age = d.get("min_age_hours")
    if age is not None:
        if isinstance(age, bool) or not isinstance(age, (int, float)) or not age == age or age < 0 or age == float("inf"):
            return _bad("min_age_hours")
        out["min_age_hours"] = age
    if not out["dry_run"]:
        if not _confirmation_requested(d, "purge", headers):
            return 403, {"error": "human_only"}
        if not client.confirm_human("purge", out):
            return 403, {"error": "human_only"}
    code, resp = client.request("POST", "thread/purge", out, timeout=PURGE_TIMEOUT)
    # A timeout, reset or garbled 2xx can happen after the PO already exported and deleted: a failed call is not
    # proof that nothing was purged. Only a dry run or a connect-time failure may claim that.
    not_sent = code == 0 and resp.get("detail") in PURGE_NOT_SENT
    garbled_ok = resp.get("error") == "bad_response" and 200 <= (resp.get("http") or 0) < 300
    if ((code == 0 and not not_sent) or garbled_ok) and not out.get("dry_run"):
        return 504, {"ok": False, "error": "purge_outcome_unknown", "outcome": "unknown",
                     "detail": resp.get("detail") or resp.get("error"),
                     "message": "the post office did not answer in time or the answer was unreadable; threads may "
                                "already be purged. Check threads / the hub purged/ directory before retrying."}
    if code == 0:
        return 502, {**resp, "ok": False}
    return code, {**resp, "ok": code == 200}

def _post(rt: "agent_bus.Runtime", sub: str, d: dict, headers: Any = None) -> Optional[tuple[int, dict]]:
    client = rt.client
    if sub in ("threads/resolve-opening", "thread/resolve-opening"):
        if not _confirmation_requested(d, "resolve-opening", headers):
            return 403, {"error": "human_only"}
        claim = d.get("claim_id")
        if not isinstance(claim, str) or not store.ID_RE.fullmatch(claim):
            return _bad("claim_id")
        out = {k: d.get(k) for k in ("thread", "claim_id", "session_address", "outcome")}
        if not client.confirm_human("resolve-opening", out):
            return 403, {"error": "human_only"}
        code, resp = client.request("POST", f"spawn-claim/{claim}/resolve-opening", out)
        return code or 502, {**resp, "ok": code == 200}
    if sub in ("threads/purge", "thread/purge"):
        return _purge(client, d, headers)
    if sub == "messages":
        body, err = _message_body(client, d, rt.watcher)
        if err:
            return err
        if d.get("by") or d.get("confirmed_action"):
            if d.get("by") != "dashboard-human" or d.get("confirmed_action") != "messages" or body.get("from_session_id"):
                return 403, {"error": "human_only"}
            body["from"] = f"{client.host}/dashboard-human"
            if not client.confirm_human("messages", body):
                return 403, {"error": "human_only"}
        if body.get("from_session_id") and getattr(client, "_mail_key", None):
            body = client.session_message(body)
        code, resp = _write(client, "messages", body)
        resp.setdefault("thread", body["thread"])
        resp["id"] = resp.get("id") or body.get("id")
        return code, resp
    if sub == "read":
        # ids: [id, ...] (legacy: acknowledges the current revision) and/or [{id, revision}, ...]; `revisions`
        # {id: revision} names the revision the reader actually SAW, so a body replaced since stays unread.
        ids, revs = d.get("ids"), d.get("revisions")
        if not isinstance(ids, list) or not ids or len(ids) > 500:
            return _bad("ids")
        if revs is not None and not isinstance(revs, dict):
            return _bad("revisions")
        out_ids: list[str] = []
        out_revs: dict[str, int] = {}
        for e in ids:
            i, r = (e.get("id"), e.get("revision")) if isinstance(e, dict) else (e, None)
            if not isinstance(i, str) or not store.ID_RE.match(i):
                return _bad("ids")
            r = r if r is not None else (revs or {}).get(i)
            if r is not None:
                if not isinstance(r, int) or isinstance(r, bool) or r < 1:
                    return _bad("revisions")
                out_revs[i] = r
            out_ids.append(i)
        routes = d.get("routes", {})
        if not isinstance(routes, dict) or any(i not in out_ids or not isinstance(r, dict) for i, r in routes.items()):
            return _bad("routes")
        return _write(client, "read", {"ids": out_ids, **({"revisions": out_revs} if out_revs else {}),
                                       **({"routes": routes} if routes else {})})
    if sub.partition("/")[0] in ("threads", "thread") and sub.partition("/")[2] in THREAD_ACTIONS:
        t = d.get("thread")
        if not isinstance(t, str) or not store.THREAD_RE.match(t):
            return _bad("thread", "missing" if not t else "invalid")
        action = sub.split("/", 1)[1]
        out: dict[str, Any] = {"thread": t}
        if action == "reopen":
            for field, limit in (("text", 64000), ("note", 4000)):
                value = d.get(field)
                if value is None:
                    continue
                if not isinstance(value, str) or len(value) > limit or "\x00" in value:
                    return _bad(field, "too_long" if isinstance(value, str) and len(value) > limit else "invalid")
                if value.strip():  # blank text -> the PO writes the auto digest
                    out[field] = value
        try:
            if not _confirmation_requested(d, action, headers) or not client.confirm_human(action, out):
                return 403, {"error": "human_only"}
        except store.BusError as exc:
            return exc.code, {"error": exc.error, **exc.extra}
        code, resp = _write(client, f"thread/{action}", out)
        if code == 200:
            return 200, {**resp, "ok": True, "thread": pub_summary(resp.get("thread") or {})}
        return code, {**resp, "ok": False}
    if sub in ("watch", "unwatch"):
        peer, err = _addr_or_400(d.get("address") or d.get("peer"), "address")
        if err:
            return err
        sid = d.get("as_session_id") or d.get("subscriber_session_id")
        sub_addr = d.get("subscriber")
        if sub_addr:
            sub_addr, err = _addr_or_400(sub_addr, "subscriber")
            if err:
                return err
        elif sid:
            if not isinstance(sid, str) or not store.SID_RE.match(sid):
                return _bad("as_session_id")
            sub_addr = f"{client.host}/{sid}"
        else:
            sub_addr = f"{client.host}/dashboard-human"
        code, resp = _write(client, sub, {"subscriber": sub_addr, "peer": peer})
        return code, {**resp, "ok": code in (200, 202)}
    return None


def handle(method: str, path: str, query: Any = None, body: Any = None, headers: Any = None,
           runtime: Optional["agent_bus.Runtime"] = None) -> tuple[int, dict]:
    """Route one /api/agents/* request. Never raises."""
    rt = runtime if runtime is not None else agent_bus.current()
    method = (method or "GET").upper()
    path = (path or "").split("?", 1)[0]
    if not path.startswith(PREFIX) and path != PREFIX.rstrip("/"):
        return 404, {"error": "not_found"}
    if rt is None:
        return _off()
    try:
        if path.startswith(PO_PREFIX):
            if not agent_bus.origin_ok(agent_bus.header(headers, "Origin"), agent_bus.header(headers, "Host")):
                return 403, {"error": "cross_origin"}
            return agent_bus.po_handle(rt, method, path[len(PO_PREFIX):], query, body, headers)
        sub = path[len(PREFIX):].strip("/")
        if method == "GET":
            res = _get(rt, sub, _q(query))
        elif method == "POST":
            if not agent_bus.origin_ok(agent_bus.header(headers, "Origin"), agent_bus.header(headers, "Host")):
                return 403, {"error": "cross_origin"}
            if body is None:
                body = {}
            if not isinstance(body, dict):
                return 400, {"error": "invalid:body"}
            res = _post(rt, sub, body, headers)
        else:
            return 405, {"error": "method_not_allowed"}
        return res if res is not None else (404, {"error": "not_found", "path": path})
    except Exception:  # noqa: BLE001 - route boundary: log + 500, never leak internals
        log.exception("agent bus: %s %s failed", method, path)
        return 500, {"error": "internal"}
    finally:
        rt.client.close_thread()
