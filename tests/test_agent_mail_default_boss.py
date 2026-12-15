"""Agent Mail default Boss model selection via mode_routes.pinned.default_boss card.

Verifies that when `mode_routes.pinned.default_boss` names a pinned card in santaclaude.json:
- Watcher resolves that card's gateway (`provider == 'a'`) models against the live chat catalogue
  (skipping worker-CLI-only `agy`/`muse` entries).
- Active backend harness (`claude` vs `pi`/`maki`, with missing binary fallback to `claude`)
  controls whether `cc/claude-*` gateway models are eligible.
- Selection uses the same pinned-card algorithm as ModelRouter:
  active cooldown exclusion (model-cooldowns.json, falling back only when all are benched),
  uniform random draw preferring models without recent failures (pinned-recent-failures.json),
  and avoiding the most recent failure when every candidate failed recently.
- Early API-error fallback records the failed model in pinned-recent-failures.json and real
  assistant output clears it.
- A configured `default_boss` card with no live eligible models fails closed (`[]`, no silent
  fallback to DEFAULT_SPAWN_MODELS); leaving `default_boss` unset preserves legacy spawn_models.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_agent_bus_live import (CATALOG, FAST, PROJECT, agent_watcher, pair, stub, until)  # noqa: E402,F401


def _watcher(host, **kw):
    return agent_watcher.Watcher(host.rt.client, host.chat, host.rt.events_db, host.rt.pipelines_dir, **{**FAST, **kw})


def _write_cfg(host, cfg: dict) -> Path:
    path = Path(host.chat.CONFIG_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return path


def test_default_boss_card_filters_gateway_models_and_obeys_active_cli(pair):
    _mac, master = pair()
    master.start(watcher=False)
    master.dash.models = ["cx/gpt-6-astra[1m]", "cc/claude-opus-5-5", "mm/mimo-v2.6-pro"]
    master.chat._reset_models_cache()
    w = _watcher(master)
    try:
        card_models = [
            {"provider": "agy", "model": "gemini-4-argon"},
            {"provider": "muse", "model": "muse-wonder-1.0"},
            {"provider": "a", "model": "cx/gpt-6-astra[1m]"},
            {"provider": "a", "model": "cc/claude-opus-5-5"},
            {"provider": "a", "model": "mm/mimo-v2.6-pro"},
        ]
        _write_cfg(master, {
            "engine_policy": {"default_cli": "claude"},
            "mode_routes": {
                "enabled": ["fast", "pinned"],
                "pinned": {
                    "default_boss": "critical-debug",
                    "cards": [{"title": "critical-debug", "names": [{"name": "rca"}], "models": card_models}],
                },
            },
        })
        w._rng = lambda: 0.0
        got_claude = w._spawn_models_now()
        assert set(got_claude) == {"cx/gpt-6-astra[1m]", "mm/mimo-v2.6-pro"}
        assert "cc/claude-opus-5-5" not in got_claude
        assert w._st["default_boss_card"] == "critical-debug"
        assert w._st["spawn_models_resolved"] is True

        for harness in ("maki", "pi"):
            _write_cfg(master, {
                "engine_policy": {"default_cli": harness},
                "mode_routes": {
                    "enabled": ["fast", "pinned"],
                    "pinned": {
                        "default_boss": "critical-debug",
                        "cards": [{"title": "critical-debug", "names": [{"name": "rca"}], "models": card_models}],
                    },
                },
            })
            with mock.patch.object(master.chat, "_cli_bin", side_effect=lambda name: f"/bin/{name}" if name == harness else None):
                got = w._spawn_models_now()
            assert set(got) == {"cx/gpt-6-astra[1m]", "cc/claude-opus-5-5", "mm/mimo-v2.6-pro"}

            # Missing binary falls back to claude -> cc/claude-* excluded again
            with mock.patch.object(master.chat, "_cli_bin", return_value=None):
                got_missing = w._spawn_models_now()
            assert set(got_missing) == {"cx/gpt-6-astra[1m]", "mm/mimo-v2.6-pro"}
    finally:
        w.db.close()


def test_default_boss_card_uses_pinned_random_cooldown_and_recent_failure_logic(pair):
    _mac, master = pair()
    master.start(watcher=False)
    master.dash.models = ["cx/gpt-6-astra[1m]", "gw/gpt-6.1-terra[1m]", "mm/mimo-v2.6-pro"]
    master.chat._reset_models_cache()
    _write_cfg(master, {
        "engine_policy": {"default_cli": "claude", "pinned_failure_avoid_minutes": 15},
        "mode_routes": {
            "enabled": ["fast", "pinned"],
            "pinned": {
                "default_boss": "boss",
                "cards": [{
                    "title": "boss",
                    "names": [{"name": "general"}],
                    "models": [
                        {"provider": "a", "model": "cx/gpt-6-astra[1m]"},
                        {"provider": "a", "model": "gw/gpt-6.1-terra[1m]"},
                        {"provider": "a", "model": "mm/mimo-v2.6-pro"},
                    ],
                }],
            },
        },
    })
    w = _watcher(master)
    try:
        # Uniform random draw via _rng selects across all 3 models
        w._rng = lambda: 0.0
        assert w._spawn_models_now()[0] == "cx/gpt-6-astra[1m]"
        w._rng = lambda: 0.4
        assert w._spawn_models_now()[0] == "gw/gpt-6.1-terra[1m]"
        w._rng = lambda: 0.9
        assert w._spawn_models_now()[0] == "mm/mimo-v2.6-pro"

        # Active cooldown excludes benched model; falls back when all are benched
        cd_path = w.root.parent / "model-cooldowns.json"
        now_s = time.time()
        cd_path.write_text(json.dumps({
            "v": 1,
            "models": {"a/cx/gpt-6-astra[1m]": {"until": now_s + 600, "reason": "quota"}},
        }), encoding="utf-8")
        w._rng = lambda: 0.0
        assert w._spawn_models_now() == ["gw/gpt-6.1-terra[1m]", "mm/mimo-v2.6-pro"]

        cd_path.write_text(json.dumps({
            "v": 1,
            "models": {
                "a/cx/gpt-6-astra[1m]": {"until": now_s + 600, "reason": "quota"},
                "a/gw/gpt-6.1-terra[1m]": {"until": now_s + 600, "reason": "quota"},
                "a/mm/mimo-v2.6-pro": {"until": now_s + 600, "reason": "quota"},
            },
        }), encoding="utf-8")
        assert len(w._spawn_models_now()) == 3

        # Expired cooldown restores eligibility
        cd_path.write_text(json.dumps({
            "v": 1,
            "models": {"a/cx/gpt-6-astra[1m]": {"until": now_s - 10, "reason": "old"}},
        }), encoding="utf-8")
        assert w._spawn_models_now()[0] == "cx/gpt-6-astra[1m]"

        # Recent failure avoidance: failed model is pushed behind fresh models
        now_ms = time.time() * 1000.0
        w._record_pinned_failure("cx/gpt-6-astra[1m]", now_ms=now_ms - 5_000)
        w._rng = lambda: 0.0
        order = w._spawn_models_now()
        assert order[:2] == ["gw/gpt-6.1-terra[1m]", "mm/mimo-v2.6-pro"]
        assert order[2] == "cx/gpt-6-astra[1m]"

        # When all models failed recently, avoid the latest failure last
        w._record_pinned_failure("gw/gpt-6.1-terra[1m]", now_ms=now_ms - 2_000)
        w._record_pinned_failure("mm/mimo-v2.6-pro", now_ms=now_ms - 1_000)
        w._rng = lambda: 0.0
        order_all_failed = w._spawn_models_now()
        assert order_all_failed[-1] == "mm/mimo-v2.6-pro"
        assert set(order_all_failed[:2]) == {"cx/gpt-6-astra[1m]", "gw/gpt-6.1-terra[1m]"}

        # Clearing a model's failure makes it fresh again
        w._clear_pinned_failure("mm/mimo-v2.6-pro", now_ms=now_ms)
        w._rng = lambda: 0.0
        assert w._spawn_models_now()[0] == "mm/mimo-v2.6-pro"
    finally:
        w.db.close()


def test_default_boss_card_label_collisions_fail_closed_and_unset_fallback(pair):
    _mac, master = pair()
    master.start(watcher=False)
    master.dash.models = list(CATALOG)
    master.chat._reset_models_cache()
    w = _watcher(master)
    try:
        # Duplicate card titles are disambiguated as "ops" and "ops (2)"
        _write_cfg(master, {
            "mode_routes": {
                "pinned": {
                    "default_boss": "ops (2)",
                    "cards": [
                        {"title": "ops", "names": [{"name": "a"}], "models": [{"provider": "a", "model": "cx/gpt-6-astra[1m]"}]},
                        {"title": "ops", "names": [{"name": "b"}], "models": [{"provider": "a", "model": "mm/mimo-v2.6-pro"}]},
                    ],
                },
            },
        })
        assert w._spawn_models_now() == ["mm/mimo-v2.6-pro"]
        assert w._st["default_boss_card"] == "ops (2)"

        # Configured default_boss card with no live eligible models fails closed (never falls back to DEFAULT_SPAWN_MODELS)
        _write_cfg(master, {
            "mode_routes": {
                "pinned": {
                    "default_boss": "agy-only",
                    "cards": [
                        {"title": "agy-only", "names": [{"name": "a"}], "models": [{"provider": "agy", "model": "gemini-4-argon"}]},
                    ],
                },
            },
        })
        assert w._spawn_models_now() == []
        assert w._st["spawn_models_resolved"] is False
        assert w._st["default_boss_card"] == "agy-only"

        # Unset default_boss prefers configured pinned cards before legacy spawn_models / DEFAULT_SPAWN_MODELS
        _write_cfg(master, {
            "mode_routes": {
                "pinned": {
                    "default_boss": None,
                    "cards": [
                        {"title": "ops", "names": [{"name": "a"}], "models": [{"provider": "a", "model": "mm/mimo-v2.6-pro"}]},
                    ],
                },
            },
        })
        assert w._spawn_models_now()[0] == "mm/mimo-v2.6-pro"
        assert w._st["default_boss_card"] is None
        assert w._st["spawn_models_resolved"] is True

        # Empty pinned cards with unset default_boss falls back to legacy spawn_models / DEFAULT_SPAWN_MODELS
        _write_cfg(master, {"mode_routes": {"pinned": {"default_boss": None, "cards": []}}})
        assert w._spawn_models_now()[0] == "cx/gpt-6-astra[1m]"
        assert w._st["default_boss_card"] is None
        assert w._st["spawn_models_resolved"] is True
    finally:
        w.db.close()


def test_default_boss_early_api_error_records_pinned_failure_and_fallback_succeeds(pair):
    mac, master = pair()
    master.dash.models = ["cx/gpt-6-astra[1m]", "gw/gpt-6.1-terra[1m]"]
    master.chat._reset_models_cache()
    _write_cfg(master, {
        "engine_policy": {"default_cli": "claude", "pinned_failure_avoid_minutes": 15},
        "mode_routes": {
            "enabled": ["fast", "pinned"],
            "pinned": {
                "default_boss": "boss",
                "cards": [{
                    "title": "boss",
                    "names": [{"name": "general"}],
                    "models": [
                        {"provider": "a", "model": "cx/gpt-6-astra[1m]"},
                        {"provider": "a", "model": "gw/gpt-6.1-terra[1m]"},
                    ],
                }],
            },
        },
    })
    # Stub returns an early API Error on cx/gpt-6-astra[1m] and succeeds on gw/gpt-6.1-terra[1m]
    stub_path = master.home / "stub.json"
    stub_cfg = json.loads(stub_path.read_text(encoding="utf-8"))
    stub_cfg["fail_models"] = ["cx/gpt-6-astra[1m]"]
    stub_path.write_text(json.dumps(stub_cfg), encoding="utf-8")

    master.start()
    mac.start()
    master.rt.watcher._rng = lambda: 0.0
    # Pre-seed a stale failure on the healthy model to confirm real output clears it
    master.rt.watcher._record_pinned_failure("gw/gpt-6.1-terra[1m]", now_ms=time.time() * 1000.0 - 60_000)
    # Wait: keep healthy model NOT fresh? If we seed it BEFORE spawn, first pick would prefer cx/gpt-6-astra[1m] (fresh) ->
    # hits API error -> records cx/gpt-6-astra[1m] -> retries on gw/gpt-6.1-terra[1m] -> succeeds -> clears gw/gpt-6.1-terra[1m]!
    sent = mac.ok("POST", "messages", {
        "from_session_id": "boss-1", "to": "host:master", "kind": "request",
        "project": PROJECT, "subject": "boss card fallback", "text": "please run check",
    })
    until(lambda: master.mail_sessions("worker"), timeout=15, what="boss session spawned")
    sid = master.mail_sessions("worker")[0]
    until(lambda: master.registry().get(sid, {}).get("model") == "gw/gpt-6.1-terra[1m]",
          timeout=15, what="fallback to second card model")
    until(lambda: not master.registry().get(sid, {}).get("busy"),
          timeout=15, what="fallback turn completes")

    # Wait for watcher loop to drain the assistant/exit events and update pinned-recent-failures.json
    failures_path = master.rt.watcher._pinned_failure_path()
    until(lambda: failures_path.exists()
          and "a/cx/gpt-6-astra[1m]" in json.loads(failures_path.read_text(encoding="utf-8")).get("models", {})
          and "a/gw/gpt-6.1-terra[1m]" not in json.loads(failures_path.read_text(encoding="utf-8")).get("models", {}),
          timeout=10, what="pinned failure recorded for failed model and cleared for healthy fallback")
    data = json.loads(failures_path.read_text(encoding="utf-8"))
    assert "a/cx/gpt-6-astra[1m]" in data["models"]
    assert "a/gw/gpt-6.1-terra[1m]" not in data["models"]

    # Next boss pick prefers gw/gpt-6.1-terra[1m] even with _rng = 0.0
    master.rt.watcher._rng = lambda: 0.0
    assert master.rt.watcher._spawn_models_now() == ["gw/gpt-6.1-terra[1m]", "cx/gpt-6-astra[1m]"]
    assert sent["thread"]


def test_default_boss_allows_non_a_provider_and_overrides_mail_model_to_pinned_card(pair):
    _mac, master = pair()
    master.start(watcher=False)
    master.dash.models = ["agy/gemini-4-neon", "cx/gpt-6.3-astra[1m]", "cx/gpt-6.1-terra[1m]"]
    master.chat._reset_models_cache()
    _write_cfg(master, {
        "engine_policy": {"default_cli": "maki"},
        "mode_routes": {
            "enabled": ["fast", "pinned"],
            "pinned": {
                "default_boss": "analysis-smart",
                "cards": [{
                    "title": "analysis-smart",
                    "names": [{"name": "boss-work"}],
                    "models": [
                        {"provider": "agy", "model": "gemini-4-neon"},
                        {"provider": "a", "model": "cx/gpt-6.3-astra[1m]"},
                    ],
                }],
            },
        },
    })
    w = _watcher(master)
    try:
        with mock.patch.object(master.chat, "_cli_bin", side_effect=lambda name: f"/bin/{name}" if name == "maki" else None):
            w._rng = lambda: 0.0
            got = w._spawn_models_now()
            assert "agy/gemini-4-neon" in got
            assert "cx/gpt-6.3-astra[1m]" in got
            assert "cx/gpt-6.1-terra[1m]" not in got

            # svc_chat._resolve_pinned_boss_model ignores out-of-card mail models (e.g. terra)
            enforced = master.chat._resolve_pinned_boss_model("cx/gpt-6.1-terra[1m]", "maki")
            assert enforced in ("agy/gemini-4-neon", "cx/gpt-6.3-astra[1m]")
            assert enforced != "cx/gpt-6.1-terra[1m]"

            # In-card non-'a' provider model is preserved
            assert master.chat._resolve_pinned_boss_model("agy/gemini-4-neon", "maki") == "agy/gemini-4-neon"
    finally:
        w.db.close()
