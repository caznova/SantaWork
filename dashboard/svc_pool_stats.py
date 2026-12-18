"""Per-model pick and error statistics aggregated from ~/.santawork/model-attempts.jsonl."""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

OK_OUTCOMES = frozenset({"ok", "marker_confirmed"})
ERROR_OUTCOMES = frozenset({"exit", "stalled", "auth", "marker_unconfirmed"})
VALID_OUTCOMES = OK_OUTCOMES | ERROR_OUTCOMES | {"aborted"}
VALID_PICKS = frozenset({"weighted", "pinned", "relay", "cli_cap"})
VALID_POOLS = frozenset({"fast", "normal", "pinned"})
VALID_PROVIDERS = frozenset({"a", "agy", "muse", "claude", "codex"})
_CUSTOM_PROVIDER_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")

WINDOW_SECONDS: dict[str, float] = {
    "24h": 86400.0,
    "7d": 7 * 86400.0,
}

_cache_lock = threading.Lock()
# path_str -> ((mtime_ns, size), parsed_tuple)
_ledger_cache: dict[str, tuple[tuple[int, int], tuple[list[dict[str, Any]], float | None, int, int]]] = {}


def _parse_ledger(path: Path) -> tuple[list[dict[str, Any]], float | None, int, int]:
    """Stream-parse the JSONL ledger line by line.

    Returns (records, first_ts, valid_lines, skipped_lines).
    """
    records: list[dict[str, Any]] = []
    first_ts: float | None = None
    lines = 0
    skipped = 0

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except (ValueError, TypeError):
                skipped += 1
                continue
            if not isinstance(obj, dict) or obj.get("v") != 1:
                skipped += 1
                continue
            try:
                ts_start = float(obj["ts_start"])
                ts_end = float(obj.get("ts_end", ts_start))
                duration_ms = int(obj.get("duration_ms", 0))
            except (KeyError, ValueError, TypeError):
                skipped += 1
                continue

            pool = str(obj.get("pool") or "")
            pick = str(obj.get("pick") or "")
            provider = str(obj.get("provider") or "")
            model = str(obj.get("model") or "").strip()
            outcome = str(obj.get("outcome") or "")

            if (
                pool not in VALID_POOLS
                or pick not in VALID_PICKS
                or (provider not in VALID_PROVIDERS and not _CUSTOM_PROVIDER_RE.fullmatch(provider))
                or not model
                or outcome not in VALID_OUTCOMES
            ):
                skipped += 1
                continue

            reason_raw = obj.get("reason")
            reason = str(reason_raw) if reason_raw is not None else None

            lines += 1
            if first_ts is None or ts_start < first_ts:
                first_ts = ts_start

            records.append({
                "ts_start": ts_start,
                "ts_end": ts_end,
                "duration_ms": duration_ms,
                "pool": pool,
                "pick": pick,
                "provider": provider,
                "model": model,
                "outcome": outcome,
                "reason": reason,
            })

    return records, first_ts, lines, skipped


def _load_cached(path: Path) -> tuple[bool, list[dict[str, Any]], float | None, int, int]:
    """Load parsed records using (mtime_ns, size) cache; never raise on missing/unreadable file."""
    key = str(path)
    try:
        st = path.stat()
    except OSError:
        with _cache_lock:
            _ledger_cache.pop(key, None)
        return False, [], None, 0, 0

    sig = (st.st_mtime_ns, st.st_size)
    with _cache_lock:
        cached = _ledger_cache.get(key)
        if cached is not None and cached[0] == sig:
            records, first_ts, lines, skipped = cached[1]
            return True, records, first_ts, lines, skipped

    try:
        parsed = _parse_ledger(path)
    except OSError:
        return False, [], None, 0, 0

    with _cache_lock:
        _ledger_cache[key] = (sig, parsed)
    records, first_ts, lines, skipped = parsed
    return True, records, first_ts, lines, skipped


def _build_window(records: list[dict[str, Any]], since: float) -> dict[str, Any]:
    total_attempts = 0
    total_errors = 0
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}

    for rec in records:
        ts_start = rec["ts_start"]
        if ts_start < since:
            continue

        total_attempts += 1
        outcome = rec["outcome"]
        is_err = outcome in ERROR_OUTCOMES
        if is_err:
            total_errors += 1

        gkey = (rec["pool"], rec["provider"], rec["model"])
        g = groups.get(gkey)
        if g is None:
            g = {
                "pool": rec["pool"],
                "provider": rec["provider"],
                "model": rec["model"],
                "attempts": 0,
                "weighted": 0,
                "pinned": 0,
                "relay": 0,
                "cli_cap": 0,
                "ok": 0,
                "errors": 0,
                "by_outcome": {},
                "_duration_sum": 0,
                "last_error": None,
            }
            groups[gkey] = g

        g["attempts"] += 1
        pick = rec["pick"]
        if pick in g:
            g[pick] += 1

        if outcome in OK_OUTCOMES:
            g["ok"] += 1
        elif is_err:
            g["errors"] += 1
            prev_err = g["last_error"]
            if prev_err is None or ts_start >= prev_err["ts"]:
                g["last_error"] = {
                    "ts": ts_start,
                    "outcome": outcome,
                    "reason": rec["reason"],
                }

        by_out = g["by_outcome"]
        by_out[outcome] = by_out.get(outcome, 0) + 1
        g["_duration_sum"] += rec["duration_ms"]

    models: list[dict[str, Any]] = []
    for g in groups.values():
        att = g["attempts"]
        dur_sum = g.pop("_duration_sum")
        g["error_rate"] = (g["errors"] / att) if att > 0 else 0.0
        g["avg_duration_ms"] = int(round(dur_sum / att)) if att > 0 else 0
        models.append(g)

    models.sort(key=lambda m: (m["pool"], -m["attempts"], m["model"], m["provider"]))

    return {
        "since": since,
        "attempts": total_attempts,
        "errors": total_errors,
        "models": models,
    }


def pool_stats(path: Path, now: float) -> dict[str, Any]:
    """Aggregate 24h and 7d model attempt statistics from the JSONL ledger."""
    p = Path(path)
    now_f = float(now)
    exists, records, first_ts, lines, skipped = _load_cached(p)

    windows: dict[str, dict[str, Any]] = {}
    for label, span_s in WINDOW_SECONDS.items():
        since = now_f - span_s
        if not exists:
            windows[label] = {
                "since": since,
                "attempts": 0,
                "errors": 0,
                "models": [],
            }
        else:
            windows[label] = _build_window(records, since)

    return {
        "ledger": {
            "path": str(p),
            "exists": exists,
            "first_ts": first_ts,
            "lines": lines,
            "skipped_lines": skipped,
        },
        "windows": windows,
    }
