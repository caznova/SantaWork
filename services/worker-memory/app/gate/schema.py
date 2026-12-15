"""Knowledge Gate tables (docs/knowledge-gate-design.md §3, §5).

Phase B runs in SHADOW mode: proposals are screened and decided, and every
decision is recorded, but nothing is ever applied to `memories` or the skill
store. These tables are append-mostly; a proposal's state only moves forward.
"""

from __future__ import annotations

SQL = """
CREATE TABLE IF NOT EXISTS gate_proposals (
    proposal_id          TEXT PRIMARY KEY,
    idempotency_key      TEXT NOT NULL UNIQUE,
    received_at          REAL NOT NULL,
    mode                 TEXT NOT NULL,             -- 'shadow' until Phase D enforces
    source               TEXT NOT NULL,             -- 'intake' | 'tee:santa/remember'
    principal_id         TEXT,                      -- credential ID (never a secret)
    principal_kind       TEXT,                      -- admin|chat|run|host
    host_id              TEXT,
    actor_kind_claimed   TEXT,
    actor_kind_effective TEXT NOT NULL,             -- derived server-side, never taken from the body
    attestation          TEXT NOT NULL,             -- claimed|runner_attested|...
    boss_session         TEXT,
    actor_id             TEXT,
    project              TEXT,
    work_unit_kind       TEXT,
    work_unit_ref        TEXT,
    run_id               TEXT,
    model                TEXT,
    op                   TEXT NOT NULL,             -- new|update|delete
    target               TEXT NOT NULL,             -- memory|skill
    kind                 TEXT NOT NULL,             -- fact|preference|decision|skill
    target_ref           TEXT,                      -- JSON
    requested_scope      TEXT,
    effective_scope      TEXT,
    content_hash         TEXT,
    dedup_key            TEXT,                      -- same op, same target/place, same content
    fingerprint          TEXT,                      -- every field a rule can read (R021 reproposal)
    merged_into          TEXT,                      -- proposal_id this one corroborates (state=merged)
    mem_id               TEXT,                      -- memory the legacy remember wrote (tee), for attestation binding
    payload              TEXT NOT NULL,             -- JSON, secrets redacted
    rationale            TEXT,
    reason_code          TEXT,
    context              TEXT NOT NULL,             -- JSON rule context (replayed by dry-run)
    completed_stage      INTEGER NOT NULL,
    state                TEXT NOT NULL,             -- decided | merged | awaiting_s2 | ...
    state_version        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_gate_prop_dedup ON gate_proposals(dedup_key, received_at);
CREATE INDEX IF NOT EXISTS idx_gate_prop_fprint ON gate_proposals(fingerprint, received_at);
CREATE INDEX IF NOT EXISTS idx_gate_prop_state ON gate_proposals(state);
CREATE INDEX IF NOT EXISTS idx_gate_prop_received ON gate_proposals(received_at);

CREATE TABLE IF NOT EXISTS gate_stage_results (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id  TEXT NOT NULL,
    stage        INTEGER NOT NULL,                  -- 1..4
    verdict      TEXT NOT NULL,
    tags         TEXT NOT NULL,                     -- JSON list
    detail       TEXT,                              -- JSON
    created_at   REAL NOT NULL,
    UNIQUE (proposal_id, stage)
);

CREATE TABLE IF NOT EXISTS gate_decisions (
    decision_id         TEXT PRIMARY KEY,
    proposal_id         TEXT NOT NULL UNIQUE,
    decided_at          REAL NOT NULL,
    action              TEXT NOT NULL,              -- auto_approve|queue_for_boss|auto_reject|...
    rule_id             TEXT NOT NULL,
    ruleset_version     INTEGER NOT NULL,
    at_stage            INTEGER,
    reason              TEXT,
    invariant_downgrade TEXT,
    explanation         TEXT NOT NULL,              -- rendered from a template, never by an LLM
    with_json           TEXT,
    shadow              INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS gate_rulesets (
    version        INTEGER PRIMARY KEY,
    yaml           TEXT NOT NULL,
    sha256         TEXT NOT NULL UNIQUE,
    parent_version INTEGER,
    source         TEXT NOT NULL,                   -- file path it was loaded from
    created_at     REAL NOT NULL,
    activated_at   REAL                             -- last time it became the active version
);

-- Secret hits keep only where they were and which pattern fired. No hash of the raw value:
-- an unsalted hash next to the redacted context would let a weak password be guessed offline.
CREATE TABLE IF NOT EXISTS gate_quarantine (
    proposal_id     TEXT PRIMARY KEY,
    spans           TEXT NOT NULL,                  -- JSON [[field, start, end, pattern], ...]
    created_at      REAL NOT NULL
);

-- Who really made a proposal, as observed by a hook process (Phase C). Advisory while every
-- local process shares one credential: it says which path produced the proposal, not who
-- holds the key. Bound to at most one proposal, in either arrival order, within 120 s.
CREATE TABLE IF NOT EXISTS gate_attestations (
    att_id        TEXT PRIMARY KEY,
    created_at    REAL NOT NULL,
    principal_id  TEXT,
    kind          TEXT NOT NULL,                    -- human_typed | hook_attested
    actor_kind    TEXT NOT NULL,                    -- boss_human | boss_model | subagent | swarm
    session_id    TEXT,
    agent_id      TEXT,
    agent_type    TEXT,
    text_sha      TEXT,                             -- sha256 of the normalized memory text
    mem_id        TEXT,                             -- or the memory the remember wrote
    proposal_id   TEXT UNIQUE                       -- set once bound
);
CREATE INDEX IF NOT EXISTS idx_gate_att_text ON gate_attestations(text_sha, created_at);
CREATE INDEX IF NOT EXISTS idx_gate_att_mem ON gate_attestations(mem_id);
"""

# Columns added after a table first shipped: CREATE TABLE IF NOT EXISTS never adds them.
_ADDED_COLUMNS = {"gate_proposals": {"mem_id": "TEXT"}}


def migrate(conn) -> None:
    for table, cols in _ADDED_COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_gate_prop_mem ON gate_proposals(mem_id)")
