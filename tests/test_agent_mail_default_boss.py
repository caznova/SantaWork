"""Agent Mail default Boss model selection via mode_routes.pinned.default_boss card.

Verifies that when `mode_routes.pinned.default_boss` names a pinned card in santaclaude.json:
- Watcher resolves that card's gateway (`provider == 'a'`) and custom-provider models against the live chat
  catalogue (built from the config `custom_providers` section), skipping worker-only native subscription
  CLIs (`agy`/`muse`/`claude`/`codex`): those are Swarm Model Pool workers and can never be passed as
  `--model` to pi/maki Boss Chat.
- Boss / mail-spawned sessions run ONLY on `pi`/`maki`: `_effective_chat_cli` never resolves `claude` (or any
  other worker-only CLI); an unusable `default_cli` or a missing binary falls back within ("maki", "pi").
- Selection uses the same pinned-card algorithm as ModelRouter:
  active cooldown exclusion (model-cooldowns.json, falling back only when all are benched),
  uniform random draw preferring models without recent failures (pinned-recent-failures.json),
  and avoiding the most recent failure when every candidate failed recently.
- Early API-error fallback records the failed model in pinned-recent-failures.json and real
  assistant output clears it.
- A configured `default_boss` card with no live eligible models fails closed (`[]`, no silent
  fallback to DEFAULT_SPAWN_MODELS); leaving `default_boss` unset preserves legacy spawn_models.
- svc_chat._resolve_pinned_boss_model never resolves a worker-only CLI model id for a Boss session and
  replaces out-of-card mail models with in-card gateway / custom-provider ones.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_agent_bus_live import (FAST, PROJECT, agent_watcher, pair, stub, until)  # noqa: E402,F401
import agent_bus  # noqa: E402

WORKER_ONLY = ("agy", "muse", "claude", "codex")


@pytest.fixture(autouse=True)
def _legacy_layout(monkeypatch):
    # ponytail: the shared test_agent_bus_live harness still writes the pre-rename .santaclaude bus layout and
    # its stub spools there; bridge agent_bus.bus_dir to it and pin SANTAWORK_HOME off so watcher files land in
    # <home>/.santawork. Remove once the shared harness moves to the .santawork layout.
    monkeypatch.setattr(agent_bus, "bus_dir", lambda home: Path(home) / ".santaclaude" / "agent-bus")
    monkeypatch.delenv("SANTAWORK_HOME", raising=False)


def _watcher(host, **kw):
    return agent_watcher.Watcher(host.rt.client, host.chat, host.rt.events_db, host.rt.pipelines_dir, **{**FAST, **kw})


def _catalog(*ids: str) -> list[dict]:
    """`custom_providers` config section whose live catalogue ids are exactly the given `<provider>/<model>` ids."""
    out: dict[str, list[str]] = {}
    for i in ids:
        p, _, m = i.partition("/")
        out.setdefault(p, []).append(m)
    return [{"id": p, "models": ms} for p, ms in out.items()]


def _write_cfg(host, cfg: dict, catalog: tuple[str, ...] = ()) -> Path:
    if catalog:
        cfg = {**cfg, "custom_providers": _catalog(*catalog)}
    path = Path(host.chat.CONFIG_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return path


def test_default_boss_card_filters_worker_cli_models_and_obeys_active_cli(pair):
    _mac, master = pair()
    master.start(watcher=False)
    w = _watcher(master)
    try:
        card_models = [
            {"provider": "agy", "model": "gemini-4-argon"},
            {"provider": "muse", "model": "muse-wonder-1.0"},
            {"provider": "claude", "model": "sonnet"},
            {"provider": "codex", "model": "gpt-5.4"},
            {"provider": "a", "model": "cx/gpt-6-astra[1m]"},
            {"provider": "a", "model": "cc/claude-opus-5-5"},
            {"provider": "a", "model": "mm/mimo-v2.6-pro"},
            {"provider": "xai", "model": "grok-4.7"},
        ]
        catalog = ("cx/gpt-6-astra[1m]", "cc/claude-opus-5-5", "mm/mimo-v2.6-pro", "xai/grok-4.7")
        eligible = {"cx/gpt-6-astra[1m]", "cc/claude-opus-5-5", "mm/mimo-v2.6-pro", "xai/grok-4.7"}

        def cfg_with(default_cli):
            return {
                "engine_policy": {"default_cli": default_cli},
                "mode_routes": {
                    "enabled": ["fast", "pinned"],
                    "pinned": {
                        "default_boss": "critical-debug",
                        "cards": [{"title": "critical-debug", "names": [{"name": "rca"}], "models": card_models}],
                    },
                },
            }

        # worker-only native CLI entries are skipped in the card; gateway and custom-provider entries pass
        _write_cfg(master, cfg_with("claude"), catalog)
        boss, models = w._default_boss_card_models(w._read_pool_cfg())
        assert boss == "critical-debug"
        assert models == ["cx/gpt-6-astra[1m]", "cc/claude-opus-5-5", "mm/mimo-v2.6-pro", "xai/grok-4.7"]

        w._rng = lambda: 0.0
        got = w._spawn_models_now()
        assert set(got) == eligible
        assert not any(g.split("/", 1)[0] in WORKER_ONLY for g in got)
        assert w._st["default_boss_card"] == "critical-debug"
        assert w._st["spawn_models_resolved"] is True

        # _effective_chat_cli resolves ONLY maki/pi: a worker-only default_cli, a missing default or a missing
        # binary never falls back to claude
        for configured in ("claude", "codex", "agy", None):
            cfg = cfg_with(configured)
            with mock.patch.object(master.chat, "_cli_bin", side_effect=lambda name: f"/bin/{name}"):
                assert w._effective_chat_cli(cfg) == "maki"
            with mock.patch.object(master.chat, "_cli_bin",
                                   side_effect=lambda name: f"/bin/{name}" if name == "pi" else None):
                assert w._effective_chat_cli(cfg) == "pi"
            with mock.patch.object(master.chat, "_cli_bin", return_value=None):
                assert w._effective_chat_cli(cfg) in ("maki", "pi")

        for harness in ("maki", "pi"):
            _write_cfg(master, cfg_with(harness), catalog)
            with mock.patch.object(master.chat, "_cli_bin",
                                   side_effect=lambda name: f"/bin/{name}" if name == harness else None):
                assert w._effective_chat_cli() == harness
                assert set(w._spawn_models_now()) == eligible
    finally:
        w.db.close()


def test_default_boss_card_uses_pinned_random_cooldown_and_recent_failure_logic(pair):
    _mac, master = pair()
    master.start(watcher=False)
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
    }, ("cx/gpt-6-astra[1m]", "gw/gpt-6.1-terra[1m]", "mm/mimo-v2.6-pro"))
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
        cd_path = w.home / ".santawork" / "model-cooldowns.json"
        cd_path.parent.mkdir(parents=True, exist_ok=True)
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
        }, ("cx/gpt-6-astra[1m]", "mm/mimo-v2.6-pro"))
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
        }, ("cx/gpt-6-astra[1m]",))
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
        }, ("mm/mimo-v2.6-pro",))
        assert w._spawn_models_now()[0] == "mm/mimo-v2.6-pro"
        assert w._st["default_boss_card"] is None
        assert w._st["spawn_models_resolved"] is True

        # Empty pinned cards with unset default_boss falls back to legacy spawn_models / DEFAULT_SPAWN_MODELS
        _write_cfg(master, {"mode_routes": {"pinned": {"default_boss": None, "cards": []}}}, ("cx/gpt-6-astra[1m]",))
        assert w._spawn_models_now()[0] == "cx/gpt-6-astra[1m]"
        assert w._st["default_boss_card"] is None
        assert w._st["spawn_models_resolved"] is True
    finally:
        w.db.close()


def test_default_boss_early_api_error_records_pinned_failure_and_fallback_succeeds(pair, stub):
    mac, master = pair()
    # Boss mail sessions run on maki/pi (never the worker-only claude CLI): point both bins at the stub CLI.
    master.chat.MAKI_BIN = master.chat.PI_BIN = str(stub)
    master.chat.MAKI_PROMPT_ENRICH = False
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
    }, ("cx/gpt-6-astra[1m]", "gw/gpt-6.1-terra[1m]"))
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


def test_default_boss_skips_worker_cli_models_and_overrides_mail_model_to_pinned_card(pair):
    _mac, master = pair()
    master.start(watcher=False)
    w = _watcher(master)
    try:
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
                            {"provider": "claude", "model": "sonnet"},
                            {"provider": "codex", "model": "gpt-5.4"},
                            {"provider": "a", "model": "cx/gpt-6.3-astra[1m]"},
                            {"provider": "xai", "model": "grok-4.7"},
                        ],
                    }],
                },
            },
        }, ("cx/gpt-6.3-astra[1m]", "cx/gpt-6.1-terra[1m]", "xai/grok-4.7"))
        with mock.patch.object(master.chat, "_cli_bin", side_effect=lambda name: f"/bin/{name}" if name == "maki" else None):
            w._rng = lambda: 0.0
            got = w._spawn_models_now()
            # agy/claude/codex entries are skipped just like muse; gateway and custom-provider entries resolve
            assert set(got) == {"cx/gpt-6.3-astra[1m]", "xai/grok-4.7"}
            assert not any(g.split("/", 1)[0] in WORKER_ONLY for g in got)
            assert "cx/gpt-6.1-terra[1m]" not in got

            # svc_chat._resolve_pinned_boss_model ignores out-of-card mail models (e.g. terra)
            enforced = master.chat._resolve_pinned_boss_model("cx/gpt-6.1-terra[1m]")
            assert enforced in ("cx/gpt-6.3-astra[1m]", "xai/grok-4.7")
            assert enforced != "cx/gpt-6.1-terra[1m]"

            # In-card gateway / custom-provider models are preserved
            assert master.chat._resolve_pinned_boss_model("cx/gpt-6.3-astra[1m]") == "cx/gpt-6.3-astra[1m]"
            assert master.chat._resolve_pinned_boss_model("xai/grok-4.7") == "xai/grok-4.7"

            # Worker-only CLI model ids are never resolved for a Boss session
            for worker_id in ("agy/gemini-4-neon", "claude/sonnet", "codex/gpt-5.4", "muse/muse-wonder-1.0"):
                out = master.chat._resolve_pinned_boss_model(worker_id)
                assert out != worker_id
                assert out.split("/", 1)[0] not in WORKER_ONLY

        # A card entry flattened to a bare id still never hands back a worker-only prefix
        # (cur "claude/sonnet" basename-matches card model "sonnet" and must be rejected)
        _write_cfg(master, {
            "engine_policy": {"default_cli": "maki"},
            "mode_routes": {
                "enabled": ["fast", "pinned"],
                "pinned": {
                    "default_boss": "bare-ids",
                    "cards": [{
                        "title": "bare-ids",
                        "names": [{"name": "boss-work"}],
                        "models": [
                            {"provider": "claude", "model": "sonnet"},
                            {"provider": "a", "model": "sonnet"},
                            {"provider": "a", "model": "cx/gpt-6.3-astra[1m]"},
                        ],
                    }],
                },
            },
        }, ("cx/gpt-6.3-astra[1m]",))
        out = master.chat._resolve_pinned_boss_model("claude/sonnet")
        assert out != "claude/sonnet"
        assert out.split("/", 1)[0] not in WORKER_ONLY
    finally:
        w.db.close()
