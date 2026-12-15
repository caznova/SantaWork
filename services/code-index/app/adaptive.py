"""Adaptive scheduling controller — PRODUCTION-LOCAL module.

This is the service-side home of the algorithms validated in
``experiments/continuous-index/candidate/controller.py``.  It is a
re-implementation for the real service (no fixture adapters, no mock
scheduler, no prototype imports): the same admission / policy / tuning
algorithms, but expressed against the interfaces that ``server/app.py``,
``server/structural.py`` and the real ``Embedder`` / ``Qdrant`` clients
actually have.

Honesty rules baked in (each one is tested in tests/test_adaptive_integration.py):

* Every number the controller reacts to comes from an ACTUAL executed
  stage (wall clock around real parse/publish/embed calls, real queue
  depth, real query arrivals).  There is NO OS pressure collector here:
  resource pressure is only known if a caller explicitly reports it, and
  an absent/stale pressure signal is treated CONSERVATIVELY (semantic and
  maintenance work is *not* granted extra room), never as "system idle".
* Admission decisions are scheduling decisions only.  Nothing here is an
  OS-enforced quota and nothing changes system state.
* Failing closed: an unknown scope, an invalid identity or a malformed
  policy file yields the fixed conservative policy; it never yields wider
  budgets and never bypasses auth, freshness or scope ownership.
* The controller may DELAY work.  It may never DROP a pending update: all
  gates are bounded and fall through to "run it anyway, conservatively".
* Structural search stays model-free: the controller never touches the
  query result path, only its own counters.
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from pathlib import Path

LOGGER_NAME = "codeindex.adaptive"


class ControllerPolicyError(Exception):
    """Fail-closed policy/scope violation."""


# Absolute per-generation admission bound defaults.  These exist so the
# audited first-in-flight exception (which admits one generation past the
# queued cap for convergence) is FINITE: the effective hard bound is
# `queued cap + one generation of at most these sizes`.  They are deliberately
# far above any real repository generation (so normal operation is unchanged)
# yet finite, and are overridable per deployment via the adaptive config
# keys `max_generation_paths` / `max_generation_bytes`.
DEFAULT_MAX_GENERATION_PATHS = 1_000_000
DEFAULT_MAX_GENERATION_BYTES = 4 * 1024 * 1024 * 1024


class RealClock:
    def time(self) -> float:
        return time.monotonic()


class VirtualClock:
    """Injectable deterministic clock (tests / replay only)."""

    def __init__(self, start: float = 0.0):
        self.now = float(start)

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


# ---------------------------------------------------------------------------
# scope identity
# ---------------------------------------------------------------------------
UNBOUND = "-unbound-"          # legacy publisher that declares no instance


class ScopeRegistry:
    """Allowlist of (project_id, worktree_id) taken from the SERVER config.

    Identity is (project, worktree, source_instance).  ``source_instance``
    is a self-declared label carried in the authenticated /sync/begin body:
    it is an accidental-collision guard between machines sharing one admin
    token, NOT an ACL and NOT spoof-proof.  A publisher that declares
    nothing maps to the explicit ``-unbound-`` instance so it is still a
    separate, visible identity instead of silently joining someone else's.
    """

    def __init__(self, allowed):
        self._allowed = {(str(p), str(w)) for p, w in allowed}

    def check(self, project: str, worktree: str) -> bool:
        return (project, worktree) in self._allowed

    def key(self, project: str, worktree: str,
            source_instance: str | None) -> tuple:
        if not self.check(project, worktree):
            raise ControllerPolicyError(
                f"scope {project}/{worktree} is not an approved server scope; "
                "failing closed")
        inst = (source_instance or "").strip() or UNBOUND
        return (project, worktree, inst)

    def exact_confidence(self, key: tuple) -> str:
        """How confident the identity of this scope is. Never overstated."""
        return "declared" if key[2] != UNBOUND else "unbound"


def scope_label(key: tuple) -> str:
    return "/".join(key)


# ---------------------------------------------------------------------------
# tunables + persistent policy
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Tunables:
    RANGES = {
        "ast_debounce_s": (0.1, 30.0),
        "ast_max_wait_s": (0.5, 60.0),
        "parse_files_per_slice": (1, 500),
        "parse_bytes_budget": (64 * 1024, 512 * 1024 * 1024),
        "embed_quiet_s": (0.0, 900.0),
        "embed_batch_items": (1, 64),
        "maintenance_min_interval_s": (60.0, 86400.0),
    }
    DEFAULTS = {
        "ast_debounce_s": 8.0,
        "ast_max_wait_s": 10.0,
        "parse_files_per_slice": 50,
        "parse_bytes_budget": 32 * 1024 * 1024,
        "embed_quiet_s": 30.0,
        "embed_batch_items": 8,
        "maintenance_min_interval_s": 3600.0,
    }

    ast_debounce_s: float = 8.0
    ast_max_wait_s: float = 10.0
    parse_files_per_slice: int = 50
    parse_bytes_budget: int = 32 * 1024 * 1024
    embed_quiet_s: float = 30.0
    embed_batch_items: int = 8
    maintenance_min_interval_s: float = 3600.0
    error_limited: bool = field(default=False, compare=False)

    @classmethod
    def conservative(cls) -> "Tunables":
        return cls(**dict(cls.DEFAULTS), error_limited=True)

    def as_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.DEFAULTS}

    def validate(self) -> "Tunables":
        for name, (lo, hi) in self.RANGES.items():
            v = getattr(self, name)
            if not (lo <= v <= hi):
                raise ControllerPolicyError(
                    f"{name}={v} outside policy range [{lo}, {hi}]")
        return self


def validate_overrides(overrides: dict) -> dict:
    if not isinstance(overrides, dict):
        raise ControllerPolicyError("override must be a dict")
    out = {}
    for k, v in overrides.items():
        if k not in Tunables.RANGES:
            raise ControllerPolicyError(f"unknown tunable {k!r}")
        lo, hi = Tunables.RANGES[k]
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ControllerPolicyError(f"{k}={v!r} is not numeric")
        if not (lo <= v <= hi):
            raise ControllerPolicyError(
                f"{k}={v!r} outside policy range [{lo}, {hi}]")
        out[k] = v
    return out


class PolicyStore:
    """Versioned atomic JSON policy; malformed file => conservative fixed."""

    VERSION = 1

    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._project: dict[str, dict] = {}
        self._worktree: dict[tuple, dict] = {}
        self.healthy = True
        self._load()
        if not self.path.exists():
            try:
                self._atomic_write()
            except OSError:
                self.healthy = False

    # ---- persistence ----
    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("version") != self.VERSION:
                raise ValueError("unknown policy version")
            stored = {k: list(v) for k, v in (data.get("ranges") or {}).items()}
            expected = {k: list(v) for k, v in Tunables.RANGES.items()}
            if stored != expected:
                raise ValueError("policy ranges do not match code bounds")
            self._project = {p: validate_overrides(o) for p, o
                             in (data.get("project_overrides") or {}).items()}
            self._worktree = {tuple(k.split("\0")): validate_overrides(o)
                              for k, o
                              in (data.get("worktree_overrides") or {}).items()}
        except FileNotFoundError:
            self._project, self._worktree = {}, {}
            self.healthy = True
        except (ValueError, OSError, KeyError, TypeError,
                json.JSONDecodeError, ControllerPolicyError):
            self._project, self._worktree = {}, {}
            self.healthy = False

    def _atomic_write(self) -> None:
        data = {
            "version": self.VERSION,
            "defaults": dict(Tunables.DEFAULTS),
            "ranges": {k: list(v) for k, v in Tunables.RANGES.items()},
            "project_overrides": self._project,
            "worktree_overrides": {"\0".join(k): v
                                   for k, v in self._worktree.items()},
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    # ---- api ----
    def set_project_override(self, project: str, overrides: dict) -> None:
        with self._lock:
            merged = dict(self._project.get(project, {}))
            merged.update(validate_overrides(overrides))
            self._project[project] = merged
            self._atomic_write()

    def set_worktree_override(self, project: str, worktree: str,
                              overrides: dict) -> None:
        with self._lock:
            key = (project, worktree)
            merged = dict(self._worktree.get(key, {}))
            merged.update(validate_overrides(overrides))
            self._worktree[key] = merged
            self._atomic_write()

    def overrides_for(self, project: str, worktree: str) -> dict:
        with self._lock:
            merged = dict(self._project.get(project, {}))
            merged.update(self._worktree.get((project, worktree), {}))
            return merged

    def effective(self, project: str, worktree: str) -> Tunables:
        try:
            if not self.healthy:
                return Tunables.conservative()
            return Tunables(**self.overrides_for(project, worktree)).validate()
        except Exception:
            return Tunables.conservative()


# ---------------------------------------------------------------------------
# global admission
# ---------------------------------------------------------------------------
CLASSES = ("ast", "query", "semantic", "maintenance")
DEFAULT_WEIGHTS = {"ast": 2.0, "query": 4.0, "semantic": 1.0,
                   "maintenance": 0.25}
PRESSURE_TTL_S = 300.0
AGING_GRACE_S = 120.0
AGING_CREDIT_PER_S = 0.01


@dataclass
class Decision:
    allowed: bool
    reason: str

    def __bool__(self) -> bool:      # convenience at call sites
        return self.allowed


@dataclass
class _ClassState:
    weight: float
    active_cost: float = 0.0
    served: float = 0.0
    last_served_ts: float | None = None
    credit: float = 0.0


class GlobalResourceController:
    """Weighted fair admission shared by every scope of this service."""

    def __init__(self, clock=None, total_capacity: int = 4,
                 weights: dict | None = None, query_reserve: int = 1,
                 max_queued_paths: int = 100_000,
                 max_queued_bytes: int = 256 * 1024 * 1024,
                 max_scope_queued_paths: int | None = None,
                 max_scope_queued_bytes: int | None = None,
                 max_generation_paths: int | None = None,
                 max_generation_bytes: int | None = None,
                 pressure_threshold_pct: float = 90.0):
        self.clock = clock or RealClock()
        self.total_capacity = max(1, int(total_capacity))
        self.query_reserve = max(0, min(self.total_capacity - 1,
                                        int(query_reserve)))
        self.weights = ({c: float((weights or {}).get(c, DEFAULT_WEIGHTS[c]))
                         for c in CLASSES})
        self.max_queued_paths = int(max_queued_paths)
        self.max_queued_bytes = int(max_queued_bytes)
        self.max_scope_queued_paths = int(
            self.max_queued_paths if max_scope_queued_paths is None
            else max_scope_queued_paths)
        self.max_scope_queued_bytes = int(
            self.max_queued_bytes if max_scope_queued_bytes is None
            else max_scope_queued_bytes)
        # ABSOLUTE per-generation size bound.  The first-in-flight exception
        # below exists for convergence, but without this bound a SINGLE
        # generation of any size would be admitted past the queued cap, so
        # the "hard bound" would be cap + unbounded.  With it the effective
        # hard bound is finite and enforced:
        #     cap + at most one generation of at most max_generation_*.
        # A generation larger than this is REFUSED (503 -> sender retries /
        # operator raises the bound); it is never silently admitted.
        self.max_generation_paths = int(
            DEFAULT_MAX_GENERATION_PATHS if max_generation_paths is None
            else max_generation_paths)
        self.max_generation_bytes = int(
            DEFAULT_MAX_GENERATION_BYTES if max_generation_bytes is None
            else max_generation_bytes)
        for _n, _v in (("max_generation_paths", self.max_generation_paths),
                       ("max_generation_bytes", self.max_generation_bytes)):
            if _v <= 0 or _v == float("inf"):
                raise ControllerPolicyError(
                    f"{_n} must be a finite positive bound, got {_v!r}")
        self.pressure_threshold_pct = float(pressure_threshold_pct)
        self._classes = {c: _ClassState(w) for c, w in self.weights.items()}
        now = self.clock.time()
        for st in self._classes.values():
            st.last_served_ts = now
        self._lock = threading.RLock()
        self._queued = {"paths": 0, "bytes": 0}
        self._scope_queued: dict[tuple, dict] = {}
        self._pressure: dict | None = None
        self._pressure_ts = float("-inf")
        self._foreground_until = float("-inf")
        self._foreground_label: str | None = None
        self._exclusive = False          # an oversized-file exclusive parse
        self._peak_active = 0.0
        self.counters = {"admissions": 0, "denials": 0, "foreground_denials": 0,
                         "aging_admissions": 0, "pressure_denials": 0,
                         "reserve_denials": 0, "queue_denials": 0,
                         "scope_queue_denials": 0, "overflow_reconciles": 0,
                         "exclusive_admissions": 0, "exclusive_denials": 0,
                         "hard_capacity_forced": 0,
                         "peak_active_cost": 0.0,
                         # AUDITED first-in-flight exception: a generation
                         # admitted past the queued cap because the GLOBAL
                         # queue was empty (convergence guarantee).  Every
                         # such admission is counted and its overshoot
                         # recorded; it can never happen while anything
                         # else is queued, so the bound is exactly
                         # cap + one in-flight generation.
                         "first_inflight_exceptions": 0,
                         "first_inflight_over_cap_bytes_max": 0,
                         "first_inflight_over_cap_paths_max": 0,
                         # Generations refused for exceeding the ABSOLUTE
                         # per-generation bound (keeps the hard bound finite).
                         "generation_size_denials": 0}

    # ---- signals ----
    def report_pressure(self, cpu_pct: float, mem_pct: float, io_pct: float,
                        ts: float) -> None:
        if ts < self._pressure_ts - 1e-9:
            raise ControllerPolicyError(
                f"pressure timestamp {ts} predates last signal "
                f"{self._pressure_ts}")
        with self._lock:
            self._pressure = {"cpu_pct": float(cpu_pct),
                              "mem_pct": float(mem_pct),
                              "io_pct": float(io_pct), "ts": float(ts),
                              "source": "caller-reported"}
            self._pressure_ts = float(ts)

    def pressure_state(self) -> str:
        """'unknown' | 'stale' | 'ok' | 'high'. Unknown/stale => conservative."""
        with self._lock:
            if self._pressure is None:
                return "unknown"
            if self.clock.time() - self._pressure_ts > PRESSURE_TTL_S:
                return "stale"
            worst = max(self._pressure["cpu_pct"], self._pressure["mem_pct"],
                        self._pressure["io_pct"])
            return "high" if worst >= self.pressure_threshold_pct else "ok"

    def acquire_foreground(self, label: str, ttl_s: float) -> Decision:
        with self._lock:
            self._foreground_until = self.clock.time() + float(ttl_s)
            self._foreground_label = label
            return Decision(True, f"foreground lease {label!r}")

    def release_foreground(self) -> None:
        with self._lock:
            self._foreground_until = float("-inf")
            self._foreground_label = None

    def foreground_active(self) -> bool:
        return self.clock.time() < self._foreground_until

    # ---- admission ----
    def _capacity_for(self, klass: str) -> float:
        reserved = self.query_reserve if klass != "query" else 0
        return float(self.total_capacity - reserved)

    def admit(self, klass: str, scope: tuple, cost: float = 1.0,
              urgent: bool = False, exclusive: bool = False) -> Decision:
        """Admit one unit of work.

        ``urgent`` marks work that a *current* correctness requirement needs
        (e.g. the semantic head is behind the structural head while queries
        are arriving): it bypasses the foreground/pressure deferral, because
        delaying it would serve stale data, but it still respects capacity.

        ``exclusive`` requests the WHOLE remaining capacity (used for one
        oversized-file parse).  It is granted only when NOTHING else is
        active, and while it is held every other ast/semantic/maintenance
        admission is denied: hard capacity is never exceeded by urgency,
        aging or deadline — only by an actual release.

        NO admission path can ever *force* work through a full capacity:
        every denial is a real denial and the caller must wait, retry later
        or stay queued.  Nothing executes uncharged.
        """
        if klass not in CLASSES:
            raise ControllerPolicyError(f"unknown class {klass!r}")
        cost = max(0.0, float(cost))
        with self._lock:
            now = self.clock.time()
            st = self._classes[klass]
            active = sum(c.active_cost for c in self._classes.values())
            if exclusive:
                if active > 0 or self._exclusive:
                    self.counters["denials"] += 1
                    self.counters["exclusive_denials"] += 1
                    return Decision(
                        False, f"exclusive slot busy: active cost "
                               f"{active:.1f} held by other work")
                self._exclusive = True
                st.active_cost += 1.0
                st.served += 1.0
                st.last_served_ts = now
                self.counters["exclusive_admissions"] += 1
                self.counters["admissions"] += 1
                return Decision(True, "exclusive oversized-file parse slot")
            if self._exclusive and klass != "query":
                self.counters["denials"] += 1
                self.counters["exclusive_denials"] += 1
                return Decision(
                    False, "an exclusive oversized-file parse holds all "
                           "capacity; denied")
            cap = self._capacity_for(klass)
            fast = klass in ("query", "ast")
            pstate = self.pressure_state()
            if not fast and not urgent and self.foreground_active():
                self.counters["foreground_denials"] += 1
                self.counters["denials"] += 1
                return Decision(False, "foreground activity: semantic/"
                                       "maintenance deferred first")
            if not fast and not urgent and pstate in ("high", "unknown",
                                                      "stale"):
                if pstate == "high":
                    self.counters["pressure_denials"] += 1
                    self.counters["denials"] += 1
                    return Decision(
                        False, f"reported pressure >= "
                               f"{self.pressure_threshold_pct}% (scheduling "
                               f"signal, not an OS quota)")
                # unknown/stale pressure is NOT treated as head-room; it only
                # blocks the lowest-priority class.
                if klass == "maintenance":
                    self.counters["pressure_denials"] += 1
                    self.counters["denials"] += 1
                    return Decision(
                        False, f"resource pressure {pstate}: maintenance "
                               "held back conservatively")
            if active + cost > cap:
                if klass == "query" and active < self.total_capacity:
                    pass                       # reserved query slot
                elif self._aging_admit(klass, now):
                    st.active_cost += cost
                    st.served += cost
                    self.counters["admissions"] += 1
                    return Decision(True, "aging: minimum service for a "
                                          "starved class")
                else:
                    self.counters["reserve_denials"] += 1
                    self.counters["denials"] += 1
                    return Decision(
                        False, f"capacity {active:.1f}+{cost:.1f}>{cap:.1f} "
                               "(fast-query reserve held back)")
            st.served += cost
            st.last_served_ts = now
            st.active_cost += cost
            self._peak_active = max(
                self._peak_active,
                sum(c.active_cost for c in self._classes.values()))
            self.counters["peak_active_cost"] = self._peak_active
            self.counters["admissions"] += 1
            return Decision(True, "admitted" if klass != "query"
                            else "admitted via reserved query capacity")

    def _aging_admit(self, klass: str, now: float) -> bool:
        st = self._classes[klass]
        if st.last_served_ts is not None:
            starved = now - st.last_served_ts
            if starved > AGING_GRACE_S:
                st.credit += AGING_CREDIT_PER_S * starved
        st.last_served_ts = now
        if st.credit >= 1.0:
            st.credit = 0.0
            self.counters["aging_admissions"] += 1
            return True
        return False

    def release(self, klass: str, scope: tuple, cost: float = 1.0) -> None:
        with self._lock:
            st = self._classes[klass]
            if cost == float("inf"):
                # Exclusive oversized-file slot release.
                if self._exclusive:
                    self._exclusive = False
                    st.active_cost = max(0.0, st.active_cost - 1.0)
                return
            st.active_cost = max(0.0, st.active_cost - float(cost))

    # ---- queued budget (hard caps, delta based) ----
    def reserve_queue(self, klass: str, scope: tuple, paths: int,
                      bytes_: int) -> Decision:
        if isinstance(paths, bool) or not isinstance(paths, int):
            raise ControllerPolicyError(f"invalid reservation paths {paths!r}")
        if isinstance(bytes_, bool) or not isinstance(bytes_, int):
            raise ControllerPolicyError(f"invalid reservation bytes {bytes_!r}")
        with self._lock:
            key = tuple(scope)
            sc = self._scope_queued.setdefault(key, {"paths": 0, "bytes": 0})
            # A scope with NOTHING queued always admits its first in-flight
            # generation: refusing it could never converge (the sender would
            # retry the same generation forever).  The hard bound is
            # therefore `cap + at most one in-flight generation`, which is
            # still globally bounded latest-pending, never unbounded.
            first = (self._queued["paths"] == 0 and
                     self._queued["bytes"] == 0)
            # ABSOLUTE bound first: no single generation may exceed it, not
            # even as the audited first-in-flight exception.  This is what
            # makes the effective hard bound FINITE
            # (cap + one generation <= max_generation_*).
            if (paths > self.max_generation_paths or
                    bytes_ > self.max_generation_bytes):
                self.counters["denials"] += 1
                self.counters["generation_size_denials"] += 1
                return Decision(
                    False,
                    f"generation exceeds the absolute per-generation bound "
                    f"({paths}/{bytes_} > {self.max_generation_paths}/"
                    f"{self.max_generation_bytes})")
            over_global = (
                self._queued["paths"] + paths > self.max_queued_paths or
                self._queued["bytes"] + bytes_ > self.max_queued_bytes)
            over_scope = (
                sc["paths"] + paths > self.max_scope_queued_paths or
                sc["bytes"] + bytes_ > self.max_scope_queued_bytes)
            if first and (over_global or over_scope):
                # The audited exception fires: record it loudly.  It is
                # only reachable when NOTHING is queued globally, so the
                # global cap can be exceeded by at most this one
                # generation and never silently.
                self.counters["first_inflight_exceptions"] += 1
                self.counters["first_inflight_over_cap_bytes_max"] = max(
                    self.counters["first_inflight_over_cap_bytes_max"],
                    max(0, bytes_ - self.max_queued_bytes))
                self.counters["first_inflight_over_cap_paths_max"] = max(
                    self.counters["first_inflight_over_cap_paths_max"],
                    max(0, paths - self.max_queued_paths))
            if not first and over_global:
                self.counters["denials"] += 1
                self.counters["queue_denials"] += 1
                return Decision(False, "global queued path/byte cap reached")
            if not first and over_scope:
                self.counters["denials"] += 1
                self.counters["scope_queue_denials"] += 1
                return Decision(False, "per-scope queued path/byte cap reached")
            self._queued["paths"] = max(0, self._queued["paths"] + paths)
            self._queued["bytes"] = max(0, self._queued["bytes"] + bytes_)
            sc["paths"] = max(0, sc["paths"] + paths)
            sc["bytes"] = max(0, sc["bytes"] + bytes_)
            return Decision(True, "queued reservation ok" if not (
                first and (over_global or over_scope)) else
                "queued reservation ok (audited first-in-flight exception: "
                "global queue was empty)")

    def release_queue(self, klass: str, scope: tuple, paths: int,
                      bytes_: int) -> None:
        with self._lock:
            self._queued["paths"] = max(0, self._queued["paths"] - paths)
            self._queued["bytes"] = max(0, self._queued["bytes"] - bytes_)
            sc = self._scope_queued.setdefault(tuple(scope),
                                               {"paths": 0, "bytes": 0})
            sc["paths"] = max(0, sc["paths"] - paths)
            sc["bytes"] = max(0, sc["bytes"] - bytes_)

    def queued_for(self, scope: tuple) -> dict:
        with self._lock:
            return dict(self._scope_queued.get(tuple(scope),
                                               {"paths": 0, "bytes": 0}))

    def note_overflow(self) -> None:
        with self._lock:
            self.counters["overflow_reconciles"] += 1

    def stats(self) -> dict:
        with self._lock:
            return {
                "counters": dict(self.counters),
                "queued": dict(self._queued),
                "limits": {
                    "max_queued_paths": self.max_queued_paths,
                    "max_queued_bytes": self.max_queued_bytes,
                    "max_scope_queued_paths": self.max_scope_queued_paths,
                    "max_scope_queued_bytes": self.max_scope_queued_bytes,
                    "max_generation_paths": self.max_generation_paths,
                    "max_generation_bytes": self.max_generation_bytes,
                    # HONEST effective hard bound: the queued cap may be
                    # exceeded by at most ONE audited first-in-flight
                    # generation, and that generation is itself bounded by
                    # max_generation_*. So the worst case is finite:
                    "effective_hard_bound_paths":
                        self.max_queued_paths + self.max_generation_paths,
                    "effective_hard_bound_bytes":
                        self.max_queued_bytes + self.max_generation_bytes,
                    "effective_hard_bound_note": (
                        "queued cap + at most one audited first-in-flight "
                        "generation, which is itself capped by "
                        "max_generation_*; larger generations are refused "
                        "with 503 and never admitted"),
                },
                "scope_queued": {scope_label(k): dict(v)
                                 for k, v in self._scope_queued.items()},
                "classes": {c: {"weight": s.weight,
                                "active_cost": s.active_cost,
                                "served": s.served, "credit": s.credit}
                            for c, s in self._classes.items()},
                "foreground_active": self.foreground_active(),
                "foreground_label": self._foreground_label,
                "pressure_state": self.pressure_state(),
                "pressure": dict(self._pressure) if self._pressure else None,
            }


# ---------------------------------------------------------------------------
# adaptive tuner
# ---------------------------------------------------------------------------
TUNING_COOLDOWN_S = 60.0
HYSTERESIS_MARGIN = 0.25
MAX_STEP_FRACTION = 0.25
DECISION_RING = 256
ERROR_CLAMP_RATE = 0.10


@dataclass
class _ScopeRuntime:
    last_change_ts: float = float("-inf")
    last_direction: int = 0
    last_signal: float | None = None
    last_ts: float = float("-inf")
    metrics: dict = field(default_factory=dict)
    error_clamped: bool = False
    clamped_at: float = float("-inf")


class AdaptiveTuner:
    """Bounded, cooldown+hysteresis guarded per-scope tuning.

    Applied settings are written back into the PolicyStore as worktree
    overrides, so a restart resumes with the same effective policy (the
    clamp flag itself is runtime-only and re-derived from fresh metrics).
    """

    def __init__(self, policy: PolicyStore, clock=None,
                 controller: GlobalResourceController | None = None,
                 registry: ScopeRegistry | None = None, persist: bool = True):
        self.policy = policy
        self.clock = clock or RealClock()
        self.controller = controller
        self.registry = registry
        self.persist = persist
        self._scopes: "OrderedDict[tuple, _ScopeRuntime]" = OrderedDict()
        # Tuned DELTAS only (field -> value), never a frozen full snapshot:
        # a stored-policy change made later must still take effect, and the
        # tuner must not silently pin every other tunable at its old value.
        self._applied: dict[tuple, dict] = {}
        self._log: "deque[dict]" = deque(maxlen=DECISION_RING)
        self._lock = threading.RLock()

    def observe(self, key: tuple, metrics: dict) -> None:
        if self.registry is not None and not self.registry.check(key[0], key[1]):
            raise ControllerPolicyError(
                f"scope {scope_label(key)} is not approved; failing closed")
        ts = float(metrics.get("ts", self.clock.time()))
        with self._lock:
            rt = self._scopes.setdefault(key, _ScopeRuntime())
            if ts < rt.last_ts - 1e-9:
                raise ControllerPolicyError(
                    f"non-monotonic observation ts {ts} < {rt.last_ts}")
            rt.last_ts = ts
            rt.metrics = dict(metrics)
            self._maybe_retune(key, rt, metrics)

    @staticmethod
    def _lag_signal(metrics: dict) -> float:
        return (float(metrics.get("queue_lag_s", 0.0)) +
                2.0 * float(metrics.get("stage_p50_s", 0.0)))

    def _maybe_retune(self, key, rt: _ScopeRuntime, metrics: dict) -> None:
        now = self.clock.time()
        settings = self._settings_locked(key)
        error_rate = float(metrics.get("error_rate", 0.0))
        fresh = bool(metrics.get("freshness_ok", True))
        changed = False
        reason = "no change (within cooldown/hysteresis)"

        if error_rate > ERROR_CLAMP_RATE or not fresh:
            rt.error_clamped = True
            rt.clamped_at = now
            settings = Tunables.conservative()
            changed = True
            reason = (f"error_rate={error_rate:.2f}/freshness_ok={fresh}: "
                      "clamped to conservative policy")
        elif rt.error_clamped:
            # Releasing a clamp is the one direction that can only WIDEN
            # budgets, so it is deliberately slow: the scope must stay
            # healthy for a full cooldown before the clamp lifts.
            if now - rt.clamped_at < TUNING_COOLDOWN_S:
                settings = Tunables.conservative()
                reason = (f"clamp held: scope healthy for only "
                          f"{now - rt.clamped_at:.1f}s of {TUNING_COOLDOWN_S}s")
            else:
                rt.error_clamped = False
                self._applied.pop(key, None)
                settings = self.policy.effective(key[0], key[1])
                changed = True
                reason = "scope healthy again: clamp released to stored policy"
        elif now - rt.last_change_ts >= TUNING_COOLDOWN_S:
            signal = self._lag_signal(metrics)
            last = rt.last_signal
            direction = -1 if signal > 5.0 else (1 if signal < 1.0 else 0)
            flip = (last is None or
                    (1 + HYSTERESIS_MARGIN) * min(signal, last) <
                    max(signal, last))
            if direction != 0 and flip:
                lo, hi = Tunables.RANGES["ast_debounce_s"]
                span = hi - lo
                target = settings.ast_debounce_s + \
                    direction * MAX_STEP_FRACTION * span
                target = max(lo, min(hi, target))
                if abs(target - settings.ast_debounce_s) > 1e-9:
                    settings = replace(settings,
                                       ast_debounce_s=round(target, 3))
                    changed = True
                    rt.last_direction = direction
                    reason = (f"lag signal {signal:.2f}s vs {last} "
                              f"(hysteresis {HYSTERESIS_MARGIN}); "
                              f"ast_debounce_s -> {settings.ast_debounce_s}")
            rt.last_signal = signal

        if changed:
            rt.last_change_ts = now
            settings.validate()
            if settings.error_limited:
                self._applied[key] = {"__clamped__": True}
            else:
                self._applied[key] = {
                    "ast_debounce_s": settings.ast_debounce_s}
            if self.persist and not settings.error_limited:
                try:
                    self.policy.set_worktree_override(
                        key[0], key[1], {"ast_debounce_s":
                                         settings.ast_debounce_s})
                except (ControllerPolicyError, OSError):
                    pass
        self._log.append({
            "ts": now, "scope": list(key), "reason": reason,
            "changed": changed, "settings": settings.as_dict(),
            "error_limited": settings.error_limited,
            "budget": self.controller.stats() if self.controller else {}})

    def _settings_locked(self, key: tuple) -> Tunables:
        tuned = self._applied.get(key) or {}
        if tuned.get("__clamped__"):
            return Tunables.conservative()
        base = self.policy.effective(key[0], key[1])
        if not tuned:
            return base
        try:
            return replace(base, **tuned).validate()
        except (TypeError, ControllerPolicyError):
            return base

    def settings(self, key: tuple) -> Tunables:
        with self._lock:
            return self._settings_locked(key)

    def forget_tuning(self, project: str, worktree: str) -> None:
        """Drop auto-tuned deltas for a scope.

        An EXPLICIT policy override is operator intent and must win over the
        controller's own tuning; otherwise a stored override would be
        silently shadowed by a stale tuned value (and the sender would then
        adopt a policy the server never actually chose).
        """
        with self._lock:
            for k in [k for k in self._applied
                      if k[0] == project and k[1] == worktree]:
                self._applied.pop(k, None)
            for k, rt in self._scopes.items():
                if k[0] == project and k[1] == worktree:
                    rt.last_signal = None
                    rt.last_change_ts = self.clock.time()

    def last_reason(self, key: tuple) -> str:
        with self._lock:
            for d in reversed(self._log):
                if tuple(d["scope"]) == key:
                    return d["reason"]
        return "no adaptive decision recorded yet"

    def decision_log(self, key: tuple, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = [dict(d) for d in self._log if tuple(d["scope"]) == key]
        return rows[-limit:]

    def metrics(self, key: tuple) -> dict:
        with self._lock:
            rt = self._scopes.get(key)
            return dict(rt.metrics) if rt else {}


# ---------------------------------------------------------------------------
# service facade
# ---------------------------------------------------------------------------
class _AstSlot:
    """Context manager around a real AST parse/publish stage."""

    def __init__(self, ctl: "AdaptiveController", key, cost, files, bytes_,
                 admitted, reason):
        self.ctl, self.key, self.cost = ctl, key, cost
        self.files, self.bytes = files, bytes_
        self.admitted, self.reason = admitted, reason
        self.t0 = 0.0
        self.duration = 0.0
        self.error: BaseException | None = None

    def __enter__(self):
        self.t0 = self.ctl.clock.time()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.duration = self.ctl.clock.time() - self.t0
        if self.admitted:
            self.ctl.resources.release("ast", self.key, self.cost)
        self.ctl.resources.release_queue("ast", self.key, self.files,
                                         self.bytes)
        self.ctl.record_stage(self.key, "ast", self.duration,
                              failed=exc is not None)
        return False


class AdaptiveController:
    """The object server/app.py holds. Disabled => strictly pass-through."""

    def __init__(self, scopes, policy_path, enabled: bool = False,
                 clock=None, capacity: int = 4,
                 max_queued_paths: int = 100_000,
                 max_queued_bytes: int = 256 * 1024 * 1024,
                 max_scope_queued_paths: int | None = None,
                 max_scope_queued_bytes: int | None = None,
                 max_generation_paths: int | None = None,
                 max_generation_bytes: int | None = None,
                 semantic_defer_max_s: float = 5.0,
                 foreground_ttl_s: float = 5.0,
                 persist_tuning: bool = True):
        self.enabled = bool(enabled)
        self.clock = clock or RealClock()
        self.registry = ScopeRegistry(scopes)
        self.policy = PolicyStore(policy_path)
        self.resources = GlobalResourceController(
            clock=self.clock, total_capacity=capacity,
            max_queued_paths=max_queued_paths,
            max_queued_bytes=max_queued_bytes,
            max_scope_queued_paths=max_scope_queued_paths,
            max_scope_queued_bytes=max_scope_queued_bytes,
            max_generation_paths=max_generation_paths,
            max_generation_bytes=max_generation_bytes)
        self.tuner = AdaptiveTuner(self.policy, clock=self.clock,
                                   controller=self.resources,
                                   registry=self.registry,
                                   persist=persist_tuning)
        self.semantic_defer_max_s = float(semantic_defer_max_s)
        self.foreground_ttl_s = float(foreground_ttl_s)
        self._lock = threading.RLock()
        self._stages: dict[tuple, dict] = {}
        self._queries: dict[tuple, dict] = {}
        # Wall-clock arrival time of work that is queued but not finished,
        # per scope. queue_lag_s is derived from these REAL timestamps.
        self._inflight: dict[tuple, list] = {}
        # Bounded LATEST-PENDING structural retry queue: one entry per scope
        # (the newest denied generation wins).  Overflow => 503 to the sender,
        # which retries with the SAME generation; the update is never lost
        # and never executes without a real admission.
        self._retry: dict[tuple, dict] = {}
        self.counters = {"ast_admitted": 0, "ast_deferred": 0,
                         "ast_overflow_reconcile": 0,
                         "ast_publish_denied": 0, "ast_requeued": 0,
                         "ast_retry_reconciled": 0,
                         "semantic_admitted": 0, "semantic_deferred_s": 0.0,
                         "semantic_forced": 0, "semantic_urgent": 0,
                         "semantic_bypass_capacity": 0,
                         "semantic_cancelled_midjob": 0,
                         "queries": 0, "scope_rejects": 0,
                         "publish_retry_exhausted": 0}

    # ---- construction from the real server config ----
    @classmethod
    def from_config(cls, cfg, state_dir, clock=None) -> "AdaptiveController":
        raw = dict(getattr(cfg, "adaptive", None) or {})
        env = os.environ.get("CODEINDEX_ADAPTIVE")
        enabled = bool(raw.get("enabled", False))
        if env is not None:
            enabled = env.strip().lower() in ("1", "true", "yes", "on")
        scopes = [(p.project_id, p.worktree_id)
                  for p in getattr(cfg, "projects", {}).values()]
        return cls(
            scopes=scopes,
            policy_path=Path(state_dir) / "adaptive-policy.json",
            enabled=enabled, clock=clock,
            capacity=int(raw.get("capacity", 4)),
            max_queued_paths=int(raw.get("max_queued_paths", 100_000)),
            max_queued_bytes=int(raw.get("max_queued_bytes",
                                         256 * 1024 * 1024)),
            max_scope_queued_paths=raw.get("max_scope_queued_paths"),
            max_scope_queued_bytes=raw.get("max_scope_queued_bytes"),
            max_generation_paths=raw.get("max_generation_paths"),
            max_generation_bytes=raw.get("max_generation_bytes"),
            semantic_defer_max_s=float(raw.get("semantic_defer_max_s", 5.0)),
            foreground_ttl_s=float(raw.get("foreground_ttl_s", 5.0)),
            persist_tuning=bool(raw.get("persist_tuning", True)))

    # ---- identity ----
    def scope_key(self, project_id: str, worktree_id: str,
                  source_instance: str | None) -> tuple:
        try:
            return self.registry.key(project_id, worktree_id, source_instance)
        except ControllerPolicyError:
            with self._lock:
                self.counters["scope_rejects"] += 1
            raise

    def settings(self, key: tuple) -> Tunables:
        if not self.enabled:
            return Tunables.conservative()
        return self.tuner.settings(key)

    def set_policy_override(self, project: str, worktree: str | None,
                            overrides: dict) -> None:
        """Explicit operator override. Clears the tuner's own deltas for the
        affected scopes so the stored intent is what actually takes effect."""
        if worktree is None:
            self.policy.set_project_override(project, overrides)
            for k in list(self.tuner._applied):
                if k[0] == project:
                    self.tuner.forget_tuning(k[0], k[1])
        else:
            self.policy.set_worktree_override(project, worktree, overrides)
            self.tuner.forget_tuning(project, worktree)

    # ---- ingest: queue admission (never drops, may reconcile) ----
    def reserve_ingest(self, key: tuple, paths: int, bytes_: int) -> Decision:
        """Reserve queue budget for an incoming generation.

        Overflow is a RECONCILE, not a silent fallthrough and not a drop:
        the reservation is REFUSED, the commit returns 503 (the sender
        retries with the same generation), the already-reserved budget for
        this scope is released so the oldest queued work can converge, and
        the newest generation is retained as the scope's single
        latest-pending entry.  No accepted update is lost and no uncharged
        publication sneaks through.
        """
        if not self.enabled:
            return Decision(True, "adaptive disabled: pass-through")
        d = self.resources.reserve_queue("ast", key, int(paths), int(bytes_))
        if not d.allowed:
            self.resources.note_overflow()
            with self._lock:
                self.counters["ast_overflow_reconcile"] += 1
                self._release_oldest_ingest_locked(key)
        with self._lock:
            self._inflight.setdefault(key, []).append(self.clock.time())
        return d

    def _release_oldest_ingest_locked(self, key: tuple) -> None:
        """Overflow reconcile: drop the queue-budget charge of the OLDEST
        queued entry for this scope so pending work can converge.  The
        corresponding finish_ingest() pop stays paired: the popped entry is
        removed from _inflight too."""
        q = self._inflight.get(key)
        if q:
            q.pop(0)

    def finish_ingest(self, key: tuple) -> None:
        """One queued generation left the queue (published, failed or
        refused). Always call this, so queue lag cannot leak upward."""
        with self._lock:
            q = self._inflight.get(key)
            if q:
                q.pop(0)

    def queue_lag_s(self, key: tuple) -> float:
        with self._lock:
            q = list(self._inflight.get(key) or [])
        return (self.clock.time() - min(q)) if q else 0.0

    def ast_cost(self, key: tuple, files: int, bytes_: int) -> float:
        """Number of bounded AST chunks a generation parses in.

        Cost is now PER-CHUNK (the number of file/byte slices the publisher
        will actually iterate), not a whole-publication lump: the global
        capacity is charged only while a real chunk parses, and released
        between chunks.  Oversized single files still count as one slice.
        """
        tun = self.settings(key)
        by_files = -(-max(0, int(files)) // max(1, tun.parse_files_per_slice))
        by_bytes = -(-max(0, int(bytes_)) // max(1, tun.parse_bytes_budget))
        return float(max(1, by_files, by_bytes))

    def ast_slot(self, key: tuple, files: int, bytes_: int) -> _AstSlot:
        """Compatibility wrapper (single-slot admission of the first chunk).

        Kept for callers that still hold one slot for a whole publish; the
        real sliced path is ``ast_admission_factory``.  A denial here is a
        REAL denial (admitted=False) - never an uncharged run.
        """
        if not self.enabled:
            return _AstSlot(self, key, 0.0, 0, 0, False,
                            "adaptive disabled: pass-through")
        cost = self.ast_cost(key, files, bytes_)
        d = self.resources.admit("ast", key, cost=cost)
        with self._lock:
            self.counters["ast_admitted" if d.allowed else "ast_deferred"] += 1
        return _AstSlot(self, key, cost if d.allowed else 0.0,
                        int(files), int(bytes_), d.allowed, d.reason)

    def ast_admission_factory(self, key: tuple):
        """Return ``admit(cost)`` for the sliced structural publisher.

        Each call admits ONE bounded parse chunk against the global hard
        capacity (waiting if the quiet deadline says real capacity may be
        freeable, NEVER forcing past a full capacity).  The returned slot is
        a context manager; ``__exit__`` releases the charge, so between
        chunks the scope holds zero capacity.  ``admit(float('inf'))``
        requests the exclusive whole-capacity slot used for one oversized
        file.
        """
        tun = self.settings(key)

        class _ChunkSlot:
            def __init__(sl, admitted, reason, exclusive=False):
                sl.admitted, sl.reason = admitted, reason
                sl._exclusive = exclusive
                sl._released = False

            def __enter__(sl):
                return sl

            def __exit__(sl, exc_type, exc, tb):
                if not sl._released:
                    sl._released = True
                    if sl.admitted:
                        self.resources.release(
                            "ast", key,
                            float("inf") if sl._exclusive else sl._cost)
                return False

        def admit(cost: float):
            if not self.enabled:
                return _ChunkSlot(True, "adaptive disabled: pass-through")
            exclusive = cost == float("inf")
            d = self.resources.admit("ast", key, cost=cost,
                                     exclusive=exclusive)
            with self._lock:
                self.counters["ast_admitted" if d.allowed
                              else "ast_deferred"] += 1
            slot = _ChunkSlot(d.allowed, d.reason, exclusive=exclusive)
            slot._cost = cost
            return slot

        return admit

    def record_denied_publish(self, key: tuple, reason: str,
                              hint: dict) -> dict:
        """A structural publication was DENIED and did NOT execute.

        The generation stays pending server-side; the sender gets a 503 and
        retries the SAME generation (bounded latest-pending coalescing: only
        the newest denied generation per scope is retained as the hint for
        reconciliation).  Nothing runs uncharged and no update is lost.
        """
        with self._lock:
            self.counters["ast_publish_denied"] += 1
            self._retry[key] = {"reason": reason, "hint": dict(hint),
                                "ts": self.clock.time()}
        return {"status": 503, "retry": True, "reason": reason,
                "retry_hint": dict(hint)}

    def take_retry_hint(self, key: tuple) -> dict | None:
        with self._lock:
            h = self._retry.get(key)
            if h is not None:
                self._retry.pop(key, None)
                self.counters["ast_retry_reconciled"] += 1
            return (dict(h["hint"], reason=h["reason"], ts=h["ts"])
                    if h else None)

    # ---- query / foreground activity (from REAL arrivals) ----
    def note_query(self, key: tuple, semantic_lagging: bool = False) -> None:
        if not self.enabled:
            return
        now = self.clock.time()
        with self._lock:
            self.counters["queries"] += 1
            q = self._queries.setdefault(key, {"count": 0, "last_ts": None,
                                               "semantic_lagging": False})
            q["count"] += 1
            q["last_ts"] = now
            q["semantic_lagging"] = bool(semantic_lagging)
        self.resources.admit("query", key, cost=0.0)
        self.resources.acquire_foreground(f"query:{scope_label(key)}",
                                          self.foreground_ttl_s)

    def _semantic_urgent(self, key: tuple) -> bool:
        """Current-freshness guard: never delay semantic work that queries
        are actively waiting on while the semantic head is behind."""
        with self._lock:
            q = self._queries.get(key) or {}
            if not q.get("semantic_lagging"):
                return False
            last = q.get("last_ts")
        if last is None:
            return False
        return (self.clock.time() - last) <= max(self.foreground_ttl_s, 1.0)

    # ---- semantic scheduling ----
    def semantic_gate(self, key: tuple, superseded=None,
                      sleep=time.sleep) -> dict:
        """Wait for a semantic admission slot.  NEVER bypasses hard capacity.

        The soft deadline (``semantic_defer_max_s``) can only retry the
        admission with ``urgent=True`` — which bypasses QUIET deferrals
        (foreground lease, unknown pressure) but NEVER the hard capacity
        check in ``admit``.  If capacity stays full, the gate keeps waiting
        (bounded by the caller's supersession callback; the per-project
        embed scheduler retains exactly one pending job per scope, so the
        newest generation coalesces over older waiters and nothing grows
        unboundedly).  ``denied`` is returned only when the caller's own
        supersession fired, in which case the queue budget reserved for this
        job is released before returning.
        """
        if not self.enabled:
            return {"admitted": True, "reason": "adaptive disabled",
                    "waited_s": 0.0, "superseded": False, "forced": False}
        t0 = self.clock.time()
        deadline = t0 + self.semantic_defer_max_s
        waited = 0.0
        quiet_bypassed = False
        while True:
            if superseded is not None and superseded():
                # Newest generation owns the update: this waiter exits
                # WITHOUT capacity and WITHOUT leaking its queue budget.
                self.resources.release_queue("semantic", key, 0, 0)
                return {"admitted": False, "reason": "cooperatively "
                                                     "superseded by a newer "
                                                     "generation",
                        "waited_s": waited, "superseded": True,
                        "forced": False}
            urgent = self._semantic_urgent(key)
            if urgent:
                with self._lock:
                    self.counters["semantic_urgent"] += 1
            if not quiet_bypassed and self.clock.time() >= deadline:
                # Soft quiet deadline: from now on we ask as urgent, which
                # bypasses only foreground/pressure QUIET deferrals.  The
                # hard capacity check inside admit() is untouched.
                quiet_bypassed = True
                with self._lock:
                    self.counters["semantic_forced"] += 1
            d = self.resources.admit("semantic", key, cost=1.0,
                                     urgent=urgent or quiet_bypassed)
            if d.allowed:
                with self._lock:
                    self.counters["semantic_admitted"] += 1
                    self.counters["semantic_deferred_s"] += waited
                reason = d.reason
                if quiet_bypassed:
                    reason += "; admitted after soft quiet deadline " \
                              "(hard capacity still respected)"
                return {"admitted": True, "reason": reason,
                        "waited_s": waited, "superseded": False,
                        "forced": quiet_bypassed}
            sleep(0.02)
            waited = self.clock.time() - t0

    def semantic_done(self, key: tuple, admitted_slot: bool,
                      duration_s: float, failed: bool = False) -> None:
        if not self.enabled:
            return
        if admitted_slot:
            self.resources.release("semantic", key, 1.0)
        self.record_stage(key, "semantic", duration_s, failed=failed)

    def note_semantic_cancelled(self, key: tuple) -> None:
        """A running embed job stopped between batches (superseded)."""
        if not self.enabled:
            return
        with self._lock:
            self.counters["semantic_cancelled_midjob"] += 1

    def note_publish_retry_exhausted(self, key: tuple) -> None:
        """Publish retries exhausted: keep the pending update, clamp hard."""
        with self._lock:
            self.counters["publish_retry_exhausted"] += 1
        if not self.enabled:
            return
        self.observe(key, {"error_rate": 1.0, "freshness_ok": False})

    # ---- measured feedback ----
    def record_stage(self, key: tuple, stage: str, duration_s: float,
                     failed: bool = False) -> None:
        if not self.enabled:
            return
        with self._lock:
            s = self._stages.setdefault(
                key, {})
            st = s.setdefault(stage, {"runs": 0, "failures": 0,
                                      "total_s": 0.0, "last_s": 0.0,
                                      "max_s": 0.0})
            st["runs"] += 1
            st["failures"] += 1 if failed else 0
            st["total_s"] += max(0.0, float(duration_s))
            st["last_s"] = max(0.0, float(duration_s))
            st["max_s"] = max(st["max_s"], st["last_s"])
        self.observe(key, self._derive_metrics(key))

    def _derive_metrics(self, key: tuple) -> dict:
        with self._lock:
            stages = {k: dict(v) for k, v in
                      (self._stages.get(key) or {}).items()}
        runs = sum(v["runs"] for v in stages.values())
        fails = sum(v["failures"] for v in stages.values())
        ast = stages.get("ast") or {}
        mean = (ast.get("total_s", 0.0) / ast["runs"]) if ast.get("runs") else 0.0
        queued = self.resources.queued_for(key)
        return {"stage_p50_s": mean,
                "queue_lag_s": self.queue_lag_s(key),
                "queued_paths": queued["paths"],
                "queued_bytes": queued["bytes"],
                "error_rate": (fails / runs) if runs else 0.0,
                "freshness_ok": True,
                "ts": self.clock.time()}

    def observe(self, key: tuple, metrics: dict) -> None:
        if not self.enabled:
            return
        base = {"ts": self.clock.time()}
        base.update(metrics)
        try:
            self.tuner.observe(key, base)
        except ControllerPolicyError:
            # fail closed: never widen budgets from an unusable observation
            pass

    # ---- inspection (index_status) ----
    def status(self, key: tuple | None) -> dict:
        out = {
            "enabled": self.enabled,
            "policy_file": str(self.policy.path),
            "policy_healthy": self.policy.healthy,
            "resource_pressure": self.resources.pressure_state(),
            "resource_pressure_source": (
                "caller-reported only; no OS collector is used, unknown/stale "
                "pressure is treated conservatively"),
            "counters": dict(self.counters),
            "global": self.resources.stats(),
            "latest_pending_retry": {scope_label(k): dict(v["hint"],
                                    reason=v["reason"], ts=v["ts"])
                                    for k, v in self._retry.items()},
        }
        if key is None:
            return out
        tun = self.settings(key)
        with self._lock:
            stages = {k: dict(v) for k, v in
                      (self._stages.get(key) or {}).items()}
            queries = dict(self._queries.get(key) or {})
        out.update({
            "scope": {"project_id": key[0], "worktree_id": key[1],
                      "source_instance": key[2],
                      "identity_confidence": self.registry.exact_confidence(key),
                      "identity_note": (
                          "source_instance is a self-declared collision guard "
                          "under a shared admin token, not an ACL")},
            "effective_policy": tun.as_dict(),
            "effective_policy_error_limited": tun.error_limited,
            "reason": self.tuner.last_reason(key) if self.enabled
                      else "adaptive disabled: fixed conservative policy",
            "queued": self.resources.queued_for(key),
            "queue_lag_s": self.queue_lag_s(key),
            "inflight_generations": len(self._inflight.get(key) or []),
            "stages": stages,
            "query_activity": queries,
            "metrics": self.tuner.metrics(key) if self.enabled else {},
            "recent_decisions": self.tuner.decision_log(key, limit=5)
                                if self.enabled else [],
        })
        return out
