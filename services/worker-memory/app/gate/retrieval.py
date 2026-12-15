"""S2: retrieval against approved knowledge (docs/knowledge-gate-design.md §3b.4).

Finds the closest approved memories and classifies the proposal's relation to the best one:
  duplicate   -- very close and adds no new literal (number, path, identifier)
  contradicts -- related and states a different value for the same anchor (port 19640 vs 19642)
  related     -- same topic with something new (a refinement or neighbour)
  novel       -- nothing close

Bands are for multilingual-e5 scores, measured on live data 2026-10-07: identical text 0.95,
paraphrase 0.88, same topic 0.83-0.85, unrelated 0.77. They live in the ruleset thresholds
and are placeholders until the golden set calibrates them.

Network I/O (embedding + vector search) happens here, OUTSIDE any DB lock; a failure leaves
the proposal at stage 1 (never a silent 'novel').
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Set, Tuple

from .. import db, mem0_engine

DUP = 0.90              # with no new literal: a rephrasing (live paraphrase scored 0.917)
RELATED = 0.86
DUP_OVERLAP = 0.5
CONFLICT_MIN = 0.82     # anchors are precise, so contradictions are looked for a little further out
CONFLICT_OVERLAP = 0.3 # ...but only between texts about the same thing (content-word Jaccard)
_WORD = re.compile(r"[a-zก-๙][a-zก-๙0-9_-]{2,}", re.I)
_STOP = frozenset("the and for with from that this are was use uses used into when not but its has have via on in of to is"
                  .split())
# Generic words around an anchor say nothing about WHAT has the value; ignored when matching subjects
_ANCHOR_CONTEXT = frozenset("listens listen runs run port ports set sets default now behind using".split())
_LITERAL = re.compile(r"[\w./:@-]*\d[\w./:@-]*|[\w-]+/[\w./-]+|`[^`\n]{1,80}`")
# (key word, value): "port 19642", ":19642", "v2.5", "timeout 30s", "uses blue-green"
_ANCHOR = re.compile(r"\b([a-z][a-z_-]{1,30})[ :=]+(?:is |=|to )?([0-9][\w.:/-]*)", re.I)
_PORT = re.compile(r"(?<![\w.]):(\d{2,5})\b")


def literals(text: str) -> Set[str]:
    return {m.group(0).strip("`.,").lower() for m in _LITERAL.finditer(text)} - {""}


def anchors(text: str) -> Dict[str, Set[str]]:
    out: Dict[str, Set[str]] = {}
    for k, v in _ANCHOR.findall(text):
        out.setdefault(k.lower(), set()).add(v.lower().rstrip(".,"))
    for v in _PORT.findall(text):
        out.setdefault("port", set()).add(v)
    return out


def conflicting_anchors(a: str, b: str) -> List[Tuple[str, List[str], List[str]]]:
    """Same key, disjoint values on both sides -> a stated fact changed."""
    xa, xb = anchors(a), anchors(b)
    return [(k, sorted(xa[k]), sorted(xb[k])) for k in sorted(set(xa) & set(xb)) if not (xa[k] & xb[k])]


def overlap(a: str, b: str, ignore: Set[str] = frozenset()) -> float:
    wa = {w.lower() for w in _WORD.findall(a)} - _STOP - set(ignore)
    wb = {w.lower() for w in _WORD.findall(b)} - _STOP - set(ignore)
    return len(wa & wb) / max(1, len(wa | wb))


def neighbours(text: str, scope: str, project: Optional[str], limit: int = 5) -> List[Dict[str, Any]]:
    """Approved, indexed memories closest to `text` in the scopes it could duplicate (no DB lock held)."""
    scopes = [("shared", None)] if scope == "shared" else [("shared", None), ("project", project)]
    seen, out = set(), []
    for sc, proj in scopes:
        for cand in mem0_engine.search(text, sc, proj, max(limit * 4, 20)):
            if cand["mem_id"] in seen:
                continue
            row = db.query_one("SELECT mem_id, text, scope, project, status, indexed, vector_id FROM memories"
                               " WHERE mem_id=?", (cand["mem_id"],))
            if row is None or row["status"] != "approved" or not row["indexed"]:
                continue
            if cand.get("vector_id") and row["vector_id"] != cand["vector_id"]:
                continue
            seen.add(cand["mem_id"])
            out.append({"mem_id": row["mem_id"], "text": row["text"], "scope": row["scope"],
                        "score": round(float(cand["score"]), 4)})
    out.sort(key=lambda h: h["score"], reverse=True)
    return out[:limit]


def classify(text: str, hits: List[Dict[str, Any]], dup: float = DUP, related: float = RELATED,
             conflict_min: float = CONFLICT_MIN) -> Dict[str, Any]:
    for h in hits:                                  # a changed value anywhere close on the same subject
        if h["score"] < conflict_min:
            break
        conflicts = conflicting_anchors(text, h["text"])
        keys = {k for k, _a, _b in conflicts} | _ANCHOR_CONTEXT
        # the subject must match, not just the anchor word: "code-index port 19631" vs "dashboard port 19888"
        if conflicts and overlap(text, h["text"], ignore=keys) >= CONFLICT_OVERLAP:
            return {"relation": "contradicts", "cosine": h["score"], "neighbor": h["mem_id"],
                    "tags": ["contradiction_suspect"], "conflicts": conflicts[:10], "neighbor_text": h["text"][:300]}
    if not hits or hits[0]["score"] < related:
        return {"relation": "novel", "cosine": hits[0]["score"] if hits else 0.0, "neighbor": None, "tags": []}
    best = hits[0]
    new_literals = sorted(literals(text) - literals(best["text"]))
    # Literal-poor text (Thai, prose) adds no literals even when it says something else: also require the
    # same words (live: "dev-vm uses OpenSSH on 22" vs "dev-vm connection host/user" scored 0.91)
    same_words = overlap(text, best["text"]) >= DUP_OVERLAP
    relation = "duplicate" if best["score"] >= dup and not new_literals and same_words else "related"
    return {"relation": relation, "cosine": best["score"], "neighbor": best["mem_id"], "tags": [],
            "new_literals": new_literals[:20], "neighbor_text": best["text"][:300]}


def stage2(p: Dict[str, Any], effective_scope: Optional[str], thresholds: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """S2 for a new memory; None when it does not apply (skills: resolver similarity is not wired yet)."""
    if p["target"] != "memory" or p["op"] != "new":
        return None
    t = (thresholds or {}).get("memory") or {}
    text = (p.get("payload") or {}).get("text", "")
    hits = neighbours(text, effective_scope or "project", p.get("project"))
    return classify(text, hits, float(t.get("dup", DUP)), float(t.get("related", RELATED)))
