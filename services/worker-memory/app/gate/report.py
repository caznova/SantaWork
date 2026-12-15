"""Shadow report: what the gate would have done (docs/knowledge-gate-design.md §3b.10, Phase B8).

Counts are the measurement the operator tunes rules with; `recent` shows the items behind
them. Payloads are stored redacted, so nothing here can echo a secret.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any, Dict


def shadow_report(conn, since: float, recent: int = 20) -> Dict[str, Any]:
    rows = conn.execute(
        "SELECT p.proposal_id, p.received_at, p.source, p.actor_kind_effective, p.op, p.target, p.kind,"
        " p.project, p.state, p.merged_into, p.work_unit_ref, p.principal_id, p.payload, p.context, d.action,"
        " d.rule_id, d.reason, d.explanation"
        " FROM gate_proposals p LEFT JOIN gate_decisions d ON d.proposal_id = p.proposal_id"
        " WHERE p.received_at >= ? ORDER BY p.received_at DESC", (since,)).fetchall()
    by_state, by_action, by_rule, by_actor, by_source, tag_freq = (Counter() for _ in range(6))
    # Corroboration counts independent work units: copies inside one envelope or retries of one unit do not count
    units = {r["proposal_id"]: r["work_unit_ref"] for r in rows}
    corroborators: Dict[str, set] = {}
    for r in rows:
        if r["merged_into"] and r["work_unit_ref"] != units.get(r["merged_into"]):
            corroborators.setdefault(r["merged_into"], set()).add((r["principal_id"], r["work_unit_ref"]))
    merged_into = Counter({k: len(v) for k, v in corroborators.items()})
    for r in rows:
        by_state[r["state"]] += 1
        by_action[r["action"] or "undecided"] += 1
        if r["rule_id"]:
            by_rule[r["rule_id"]] += 1
        by_actor[r["actor_kind_effective"]] += 1
        by_source[r["source"]] += 1
        tag_freq.update(json.loads(r["context"]).get("tags") or [])

    def snippet(r) -> str:
        payload = json.loads(r["payload"])
        text = str(payload.get("text") or payload.get("skill_id") or "")
        return text if len(text) <= 140 else text[:137] + "..."

    return {
        "since": since, "total": len(rows),
        "by_state": dict(by_state), "by_action": dict(by_action), "by_rule": dict(by_rule.most_common()),
        "by_actor": dict(by_actor), "by_source": dict(by_source), "tags": dict(tag_freq.most_common()),
        "most_corroborated": dict(merged_into.most_common(10)),
        "recent": [{"proposal_id": r["proposal_id"], "received_at": r["received_at"], "op": r["op"],
                    "target": r["target"], "kind": r["kind"], "project": r["project"], "state": r["state"],
                    "snippet": snippet(r), "decision": r["explanation"]} for r in rows[:recent]],
    }
