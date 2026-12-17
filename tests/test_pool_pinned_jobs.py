"""Pinned pool (mode_routes.pinned) job cards and pool-level effort rules in the dashboard pool editor:
read_pool_config, validate_pools / validate_pinned_cards / validate_fast_effort / validate_fast_agy_tiers,
write_pools / reset_pools, mode ticks, history lines, the real POST /api/pools/save route (with and without
`enabled`/`pinned`/`fast_effort`), the `santa pool` next-pick parser,
and the v2 Model pool tab (pool.js in a node DOM-shim harness).

Contract (shared with the runner):
- Every pool stores `agy` and `muse` model ids as BASE names with no effort suffix (`gemini-4-argon`,
  `muse-wonder-1.0`); `a` ids stay unchanged; no per-entry `effort` keys anywhere.
- `fast`: `mode_routes.fast.effort` in `low|medium|high` (absent -> `low`), no per-entry weights.
- `pinned`: always enabled; `mode_routes.pinned.cards[].models = [{provider, model: BASE}]`,
  optional `default_job` (job name) and `default_boss` (card label), effort comes from the task spec.
- A legacy `shared_pool`, `jobs` map, or suffixed `agy`/`muse` model names migrate on read and on save."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

_tmp_home = tempfile.TemporaryDirectory()

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "dashboard" / "server.py"
REPO_DEFAULTS = ROOT / "config" / "santawork-default.json"
APP_JS = ROOT / "dashboard" / "v2" / "static" / "app.js"
POOL_JS = ROOT / "dashboard" / "v2" / "static" / "tabs" / "pool.js"
POOL_CSS = ROOT / "dashboard" / "v2" / "static" / "tabs" / "pool.css"

with mock.patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location("dashboard_server_pool_pinned", SERVER)
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)

FAST = [{"provider": "a", "model": "glm-5.3-flash"}]
OPUS = {"provider": "agy", "model": "claude-opus-5-5"}
ASTRA = {"provider": "a", "model": "gpt-6-astra[1m]"}
ARGON = {"provider": "agy", "model": "gemini-4-argon"}
SOL = {"provider": "a", "model": "gpt-6-sol[1m]"}
NOTE = "Job cards. Each card's job names share its ordered model list."

DEFAULT_AGY_LISTING = {
    "gemini-4-argon-low", "gemini-4-argon-medium", "gemini-4-argon-high",
    "gemini-4-hydrogen-low", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-high",
    "gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high",
    "gemini-4-carbon-low", "gemini-4-carbon-medium", "gemini-4-carbon-high",
    "gemini-3.8-flash-low", "gemini-3.8-flash-medium", "gemini-3.8-flash-high",
    "claude-opus-5-5-low", "claude-opus-5-5-medium", "claude-opus-5-5-high",
    "claude-sonnet-5-5-low", "claude-sonnet-5-5-medium", "claude-sonnet-5-5-high",
    "gpt-oss-120b-medium",
}


def card(title, names, models, description=None):
    out = {"title": title, "names": [{"name": n} if isinstance(n, str) else n for n in names], "models": models}
    if description:
        out["description"] = description
    return out


def _config(pinned: dict | None, enabled: object = ..., fast_effort: object = ...) -> dict:
    fast_cfg: dict = {"note": "fast note", "rotation": [dict(m) for m in FAST]}
    if fast_effort is not ...:
        fast_cfg["effort"] = fast_effort
    routes: dict = {"fast": fast_cfg}
    if pinned is not None:
        routes["pinned"] = pinned
    if enabled is not ...:
        routes["enabled"] = enabled
    return {"version": 7, "mode_routes": routes}


class _PinnedBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.config = root / "santawork.json"
        self.defaults = root / "santawork-default.json"
        self.hist = root / "pool-changes.jsonl"
        self.agy_models: set[str] | None = set(DEFAULT_AGY_LISTING)
        for name, value in (
            ("CONFIG_PATH", self.config),
            ("DEFAULT_POOLS_PATH", self.defaults),
            ("POOL_HISTORY_PATH", self.hist),
            ("_refresh_next_fast", lambda: None),
            ("_trigger_mesh_sync", lambda _: None),
            ("agy_listed_models", lambda: self.agy_models),
        ):
            patcher = mock.patch.object(srv, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_cfg(self, cfg: dict) -> None:
        self.config.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    def disk(self) -> dict:
        return json.loads(self.config.read_text(encoding="utf-8"))

    def save(self, pinned=None, base: str | None = None, enabled=None, pools=None, fast_effort=None) -> tuple[int, dict]:
        base = srv.read_pool_config()["hash"] if base is None else base
        return srv.write_pools(pools or {"fast": FAST}, base, "save", pinned, enabled, fast_effort)

    def last_changes(self) -> list[str]:
        return json.loads(self.hist.read_text(encoding="utf-8").splitlines()[-1])["changes"]


class ReadPinnedTests(_PinnedBase):
    def test_read_returns_cards_in_order_with_normalised_provider_and_base_names(self) -> None:
        self.write_cfg(_config({"note": NOTE, "jev": True, "default_job": "rca", "default_boss": "rca", "cards": [
            card("zeta", ["zeta"], [{"provider": "agy", "model": "claude-opus-5-5-high", "effort": "high"}]),
            card("rca", ["rca", "flaky-test"], [
                {"provider": "agy", "model": "gemini-4-argon-high", "effort": "high"},
                {"provider": "glm", "model": "glm-5.3", "effort": "high"},
            ]),
            card("art", ["art-vfx"], []),
        ]}))
        got = srv.read_pool_config()
        self.assertEqual([c.get("title") for c in got["pinned"]["cards"]], ["zeta", "rca", "art"])
        self.assertEqual(got["pinned"]["cards"][0]["models"], [{"provider": "agy", "model": "claude-opus-5-5"}])
        self.assertEqual(got["pinned"]["cards"][1]["names"], [{"name": "rca"}, {"name": "flaky-test"}])
        self.assertEqual(got["pinned"]["cards"][1]["models"], [
            {"provider": "agy", "model": "gemini-4-argon"},
            {"provider": "glm", "model": "glm-5.3"},  # custom provider slug kept, per-entry effort stripped
        ])
        self.assertEqual(got["pinned"]["cards"][2]["models"], [])
        self.assertTrue(got["pinned"]["jev"])
        self.assertEqual(got["pinned"]["default_job"], "rca")
        self.assertEqual(got["pinned"]["default_boss"], "rca")
        self.assertEqual(got["fast"][0], {"provider": "a", "model": "glm-5.3-flash"})
        self.assertEqual(got["fast_effort"], "low")  # absent -> low
        self.assertNotIn("normal", got)
        self.assertNotIn("normal_effort", got)
        self.assertEqual(got["enabled"], ["fast", "pinned"])  # absent -> fast + pinned (pinned always on)
        self.assertEqual(got["hash"], srv._cfg_hash(self.config.read_bytes()))
        self.assertIn("defaults_available", got)

        self.write_cfg(_config(None))
        got = srv.read_pool_config()
        self.assertEqual(got["pinned"], {"jev": False, "default_job": None, "default_boss": None, "cards": []})

    def test_legacy_jobs_map_migrates_to_one_card_per_job_with_base_names_and_deduped_variants(self) -> None:
        self.write_cfg(_config({
            "note": NOTE,
            "jobs": {
                "zeta": [{"provider": "agy", "model": "claude-opus-5-5-high", "effort": "high"}],
                "rca": [
                    {"provider": "agy", "model": "gemini-4-argon-high", "effort": "high"},
                    {"provider": "agy", "model": "gemini-4-argon-low", "effort": "low"},
                    {"provider": "muse", "model": "muse-wonder-1.0-xhigh", "effort": "xhigh"},
                ],
                "art": [],
            },
            "job_descriptions": {"rca": "root cause"},
            "order": ["rca", "zeta", "art"],
        }))
        got = srv.read_pool_config()["pinned"]
        self.assertEqual([c["title"] for c in got["cards"]], ["rca", "zeta", "art"])  # order list wins over key order
        self.assertEqual(got["cards"][0]["names"], [{"name": "rca", "description": "root cause"}])
        self.assertEqual(got["cards"][0]["models"], [
            {"provider": "agy", "model": "gemini-4-argon"},
            {"provider": "muse", "model": "muse-wonder-1.0"},
        ])
        self.assertEqual(got["cards"][1]["models"], [{"provider": "agy", "model": "claude-opus-5-5"}])
        self.assertEqual(got["cards"][2], {"title": "art", "names": [{"name": "art"}], "models": []})

    def test_read_migration_strips_suffixes_and_efforts_and_dedupes_in_fast(self) -> None:
        self.write_cfg({
            "mode_routes": {
                "enabled": ["fast", "normal"],
                "fast": {
                    "effort": "high",
                    "rotation": [
                        {"provider": "agy", "model": "gemini-3.8-flash-low", "effort": "low", "weight": 30},
                        {"provider": "agy", "model": "gemini-3.8-flash-high", "effort": "high", "weight": 20},
                        {"provider": "muse", "model": "muse-spark-1.3-medium", "effort": "medium"},
                        {"provider": "a", "model": "glm-5.3-flash-low", "effort": "low"},
                    ],
                },
            },
            "shared_pool": {
                "effort": "high",
                "rotation": [
                    {"provider": "agy", "model": "gemini-4-argon-high", "weight": 25, "effort": "high"},
                ],
            },
        })
        got = srv.read_pool_config()
        self.assertEqual(got["fast_effort"], "high")
        self.assertEqual(got["enabled"], ["fast", "pinned"])  # normal ignored; pinned always included
        self.assertNotIn("normal", got)
        self.assertEqual(got["fast"], [
            {"provider": "agy", "model": "gemini-3.8-flash"},
            {"provider": "muse", "model": "muse-spark-1.3"},
            {"provider": "a", "model": "glm-5.3-flash-low"},
        ])

    def test_default_job_and_default_boss_naming_no_card_read_as_null(self) -> None:
        self.write_cfg(_config({"default_job": "ghost", "default_boss": "ghost", "cards": [card("rca", ["rca"], [OPUS])]}))
        pinned = srv.read_pool_config()["pinned"]
        self.assertIsNone(pinned["default_job"])
        self.assertIsNone(pinned["default_boss"])

    def test_benchmarks_are_not_served_and_the_repo_file_is_gone(self) -> None:
        self.write_cfg(_config({"cards": []}))
        self.assertNotIn("benchmarks", srv.read_pool_config())  # benchmark data is gone from the backend entirely
        self.assertEqual(srv.read_pool_config()["hash"], srv._cfg_hash(self.config.read_bytes()))
        self.assertFalse((ROOT / "config" / "model_benchmarks.json").exists())

    def test_repo_defaults_hold_base_names_and_match_santawork_default_schema(self) -> None:
        self.assertFalse((ROOT / "config" / "model_pools.default.json").exists())
        d = json.loads(REPO_DEFAULTS.read_text(encoding="utf-8"))
        self.assertEqual(d["jev"]["provider"], "opencode")
        routes = d["mode_routes"]
        self.assertEqual(routes["enabled"], ["fast", "pinned"])
        self.assertEqual(routes["fast"]["effort"], "medium")
        self.assertNotIn("shared_pool", d)
        self.assertNotIn("normal", routes)
        for entry in routes["fast"]["rotation"]:
            self.assertNotIn("effort", entry)
            if entry.get("provider") in ("agy", "muse"):
                self.assertEqual(srv.base_model(entry["model"], entry["provider"]), entry["model"])
            if entry.get("provider") == "agy":
                self.assertFalse(entry["model"].startswith("claude-"), entry)

        pinned = routes["pinned"]
        self.assertEqual(len(pinned["cards"]), 1)
        self.assertEqual(len([n for c in pinned["cards"] for n in c["names"]]), 1)
        self.assertEqual(pinned["default_job"], "general")
        self.assertEqual(pinned["default_boss"], "general")
        self.assertIs(pinned["jev"], False)
        for c in pinned["cards"]:
            for m in c["models"]:
                self.assertEqual(sorted(m.keys()), ["model", "provider"])
                if m["provider"] in ("agy", "muse"):
                    self.assertEqual(srv.base_model(m["model"], m["provider"]), m["model"])
                if m["provider"] == "agy":
                    self.assertFalse(m["model"].startswith("claude-"), m)
        clean, errors = srv.validate_pinned_cards(pinned)
        self.assertEqual(errors, [])
        self.assertEqual(clean, {"jev": False, "default_job": "general", "default_boss": "general",
                                 "cards": srv._pinned_view(d)["cards"]})


class FastEffortTests(_PinnedBase):
    def test_fast_effort_defaults_to_low_when_absent_or_invalid_on_disk(self) -> None:
        self.write_cfg(_config({"cards": []}))
        self.assertEqual(srv.read_pool_config()["fast_effort"], "low")
        self.write_cfg(_config({"cards": []}, fast_effort="high"))
        self.assertEqual(srv.read_pool_config()["fast_effort"], "high")
        self.write_cfg(_config({"cards": []}, fast_effort="bogus"))
        self.assertEqual(srv.read_pool_config()["fast_effort"], "low")

    def test_fast_effort_validates_and_saves_to_fast_route_and_removes_shared_pool(self) -> None:
        cfg = _config({"cards": []})
        cfg["shared_pool"] = {"effort": "medium", "rotation": [{"provider": "a", "model": "gpt-6-sol[1m]", "weight": 10}]}
        self.write_cfg(cfg)
        for bad in ("xhigh", "max", "ultra", "", 123, ["low"]):
            code, res = self.save(fast_effort=bad)
            self.assertEqual(code, 400, bad)
            self.assertTrue(any("fast: effort must be one of low, medium, high" in e for e in res["errors"]), res)
        code, res = self.save(fast_effort="high")
        self.assertEqual(code, 200, res)
        disk = self.disk()
        self.assertEqual(disk["mode_routes"]["fast"]["effort"], "high")
        self.assertNotIn("shared_pool", disk)
        self.assertIn("fast: effort low -> high", res["changes"])

    def test_fast_effort_rejects_missing_agy_tiers_and_allows_muse_or_unavailable_listing(self) -> None:
        self.write_cfg(_config({"cards": []}))
        # agy lists gemini-4-argon-{low,medium} and gemini-3.8-flash-low, so neither has -high
        self.agy_models = {"gemini-4-argon-low", "gemini-4-argon-medium", "gemini-3.8-flash-low"}
        pools = {
            "fast": [
                {"provider": "agy", "model": "gemini-4-argon"},
                {"provider": "agy", "model": "gemini-3.8-flash"},
                {"provider": "muse", "model": "muse-wonder-1.0"},
                {"provider": "a", "model": "gpt-6-sol[1m]"},
            ],
        }
        code, res = self.save(pools=pools, fast_effort="high")
        self.assertEqual(code, 400, res)
        self.assertEqual(res["errors"], [
            "fast: agy has no gemini-4-argon-high",
            "fast: agy has no gemini-3.8-flash-high",
        ])
        # at low effort, both agy models have -low and muse is always allowed
        code, res = self.save(pools=pools, fast_effort="low")
        self.assertEqual(code, 200, res)
        self.assertEqual(self.disk()["mode_routes"]["fast"]["effort"], "low")

        # when the agy listing is unavailable (None), the check is skipped and save succeeds
        self.agy_models = None
        code, res = self.save(pools=pools, fast_effort="high")
        self.assertEqual(code, 200, res)
        self.assertEqual(self.disk()["mode_routes"]["fast"]["effort"], "high")


class SavePinnedTests(_PinnedBase):
    def setUp(self) -> None:
        super().setUp()
        self.write_cfg(_config({"note": NOTE, "keep_me": 1, "jev": False, "default_job": "rca",
                                "cards": [card("rca", ["rca"], [OPUS])]}))

    def test_save_writes_base_names_without_effort_keys_and_deletes_legacy_keys(self) -> None:
        code, res = self.save({"jev": True, "default_job": "art-vfx", "default_boss": "art", "cards": [
            card("rca", ["rca"], [
                dict(OPUS, model="claude-opus-5-5-high", weight=50, effort="high"),
                dict(ASTRA, effort="high"),
                {"provider": "agy", "model": "gemini-4-argon-low", "effort": "max"},
            ]),
            card("art", ["art-vfx", "telegraph"], [ASTRA, OPUS]),  # same models as rca: allowed across cards
            card("empty", ["empty-job"], []),
        ]})
        self.assertEqual(code, 200, res)
        pinned = self.disk()["mode_routes"]["pinned"]
        self.assertEqual(pinned["note"], NOTE)  # note and unknown keys of the block are kept
        self.assertEqual(pinned["keep_me"], 1)
        self.assertNotIn("jobs", pinned)
        self.assertNotIn("job_descriptions", pinned)
        self.assertNotIn("order", pinned)
        self.assertIs(pinned["jev"], True)
        self.assertEqual(pinned["default_job"], "art-vfx")
        self.assertEqual(pinned["default_boss"], "art")
        self.assertEqual([c["title"] for c in pinned["cards"]], ["rca", "art", "empty"])
        self.assertEqual(pinned["cards"][0]["models"], [
            {"provider": "agy", "model": "claude-opus-5-5"},
            {"provider": "a", "model": "gpt-6-astra[1m]"},
            {"provider": "agy", "model": "gemini-4-argon"},
        ])
        self.assertEqual(pinned["cards"][1]["models"], [
            {"provider": "a", "model": "gpt-6-astra[1m]"},
            {"provider": "agy", "model": "claude-opus-5-5"},
        ])
        for c in pinned["cards"]:
            for m in c["models"]:
                self.assertEqual(sorted(m), ["model", "provider"])

    def test_variant_dedupe_in_pools_and_pinned_cards_keeps_first_and_reports_deduped(self) -> None:
        code, res = self.save(
            pools={
                "fast": [
                    {"provider": "agy", "model": "gemini-3.8-flash-low", "effort": "low"},
                    {"provider": "agy", "model": "gemini-3.8-flash-high", "effort": "high"},
                    {"provider": "muse", "model": "muse-wonder-1.0-low", "weight": 30},
                    {"provider": "muse", "model": "muse-wonder-1.0-high", "weight": 15},
                ],
            },
            pinned={
                "jev": False,
                "default_job": "rca",
                "default_boss": "rca",
                "cards": [
                    card("rca", ["rca"], [
                        {"provider": "agy", "model": "gemini-4-argon-high"},
                        {"provider": "agy", "model": "gemini-4-argon-low"},
                        ASTRA,
                    ]),
                ],
            },
        )
        self.assertEqual(code, 200, res)
        disk = self.disk()
        self.assertEqual(disk["mode_routes"]["fast"]["rotation"], [
            {"provider": "agy", "model": "gemini-3.8-flash"},
            {"provider": "muse", "model": "muse-wonder-1.0"},
        ])
        self.assertNotIn("shared_pool", disk)
        self.assertEqual(disk["mode_routes"]["pinned"]["cards"][0]["models"], [
            {"provider": "agy", "model": "gemini-4-argon"},
            {"provider": "a", "model": "gpt-6-astra[1m]"},
        ])
        self.assertEqual(res["deduped"], [
            "fast: deduped agy/gemini-3.8-flash-high -> agy/gemini-3.8-flash",
            "fast: deduped muse/muse-wonder-1.0-high -> muse/muse-wonder-1.0",
            "pinned/rca: deduped agy/gemini-4-argon-low -> agy/gemini-4-argon",
        ])

    def test_cards_round_trip_keeps_order_and_same_model_in_two_cards(self) -> None:
        body = {"jev": False, "default_job": None, "default_boss": "first", "cards": [
            card("first", ["zeta", "alpha"], [OPUS, SOL]),
            card("second", ["beta"], [SOL, OPUS]),
        ]}
        code, res = self.save(body)
        self.assertEqual(code, 200, res)
        back = srv.read_pool_config()["pinned"]
        self.assertEqual(back["default_boss"], "first")
        self.assertEqual([c["title"] for c in back["cards"]], ["first", "second"])
        self.assertEqual([n["name"] for c in back["cards"] for n in c["names"]], ["zeta", "alpha", "beta"])
        self.assertEqual([[m["model"] for m in c["models"]] for c in back["cards"]],
                         [["claude-opus-5-5", "gpt-6-sol[1m]"], ["gpt-6-sol[1m]", "claude-opus-5-5"]])
        code, res = self.save(back)
        self.assertEqual(code, 200, res)
        self.assertEqual(res["changes"], [])  # nothing changed

    def test_duplicate_name_across_cards_rejected_naming_both_cards(self) -> None:
        before = self.config.read_bytes()
        code, res = self.save({"jev": False, "default_job": None, "cards": [
            card("rca", ["rca"], [OPUS]), card("art", ["rca", "art-vfx"], [OPUS]),
        ]})
        self.assertEqual(code, 400)
        self.assertEqual(len(res["errors"]), 1, res)
        self.assertIn('"rca"', res["errors"][0])
        self.assertIn("card \"rca\"", res["errors"][0])
        self.assertIn("card \"art\"", res["errors"][0])
        self.assertEqual(self.config.read_bytes(), before)

    def test_name_cap_regex_and_length_errors(self) -> None:
        code, res = self.save({"cards": [card("c1", [f"n{i}" for i in range(254)], [])]})  # 254 names is allowed
        self.assertEqual(code, 200, res)
        code, res = self.save({"cards": [card("c1", [f"n{i}" for i in range(255)], [])]})
        self.assertEqual(code, 400)
        self.assertIn("pinned: at most 254 job names in total (got 255)", res["errors"])
        for bad in ("Art", "-art", "_art", "a b", "art!", "rca\n", "x" * 33, ""):
            code, res = self.save({"cards": [card("c1", [bad], [])]})
            self.assertEqual(code, 400, bad)
            self.assertTrue(any(e.startswith('pinned: job name "') and "must be 1-32 characters" in e for e in res["errors"]),
                            (bad, res))
        for good in ("art", "9lives", "money-data-path", "unity_client", "x" * 32):
            code, res = self.save({"cards": [card("c1", [good], [])]})
            self.assertEqual(code, 200, (good, res))
        code, res = self.save({"cards": [{"title": "t" * 61, "names": [], "models": []}]})
        self.assertEqual(code, 400)
        self.assertIn("title must be at most 60 characters", res["errors"][0])
        code, res = self.save({"cards": [{"title": "ok", "description": "d" * 301, "names": [], "models": []}]})
        self.assertEqual(code, 400)
        self.assertIn("description must be at most 300 characters", res["errors"][0])
        code, res = self.save({"cards": [{"names": [{"name": "solo", "description": "d" * 301}], "models": []}]})
        self.assertEqual(code, 400)
        self.assertIn('name "solo" description must be at most 300 characters', res["errors"][0])

    def test_default_job_and_default_boss_must_match_existing_or_null(self) -> None:
        code, res = self.save({"default_job": "ghost", "cards": [card("rca", ["rca"], [OPUS])]})
        self.assertEqual(code, 400)
        self.assertIn('pinned: default job "ghost" is not a job name in any card', res["errors"])
        code, res = self.save({"default_boss": "ghost", "cards": [card("rca", ["rca"], [OPUS])]})
        self.assertEqual(code, 400)
        self.assertIn('pinned: default boss "ghost" is not a card in pinned', res["errors"])
        code, res = self.save({"default_job": "rca", "default_boss": "rca", "cards": [card("rca", ["rca"], [OPUS])]})
        self.assertEqual(code, 200, res)
        self.assertEqual(self.disk()["mode_routes"]["pinned"]["default_job"], "rca")
        self.assertEqual(self.disk()["mode_routes"]["pinned"]["default_boss"], "rca")
        code, res = self.save({"default_job": None, "default_boss": None, "cards": [card("rca", ["rca"], [OPUS])]})
        self.assertEqual(code, 200, res)
        self.assertIsNone(self.disk()["mode_routes"]["pinned"]["default_job"])
        self.assertIsNone(self.disk()["mode_routes"]["pinned"]["default_boss"])

    def test_jev_is_a_bool_and_models_are_validated(self) -> None:
        code, res = self.save({"jev": "yes", "default_job": None, "cards": [card("rca", ["rca"], [OPUS])]})
        self.assertEqual(code, 200, res)
        self.assertIs(self.disk()["mode_routes"]["pinned"]["jev"], False)  # only a real true counts
        code, res = self.save({"cards": [card("rca", ["rca"], [{"provider": "a", "model": "claude-opus-5-5"}])]})
        self.assertEqual(code, 200, res)
        # per-entry effort on pinned is stripped, not an error
        code, res = self.save({"cards": [card("rca", ["rca"], [dict(ASTRA, effort="ultra")])]})
        self.assertEqual(code, 200, res)
        self.assertEqual(self.disk()["mode_routes"]["pinned"]["cards"][0]["models"], [ASTRA])
        # duplicate `a` models in the same card are still rejected
        code, res = self.save({"cards": [card("rca", ["rca"], [ASTRA, ASTRA])]})
        self.assertEqual(code, 400)
        self.assertIn("pinned/rca: gpt-6-astra[1m] listed twice", res["errors"])
        code, res = self.save({"cards": [card("rca", ["rca"], [ASTRA, dict(ASTRA, provider="glm")])]})
        self.assertEqual(code, 200)
        code, res = self.save({"cards": [card("rca", ["rca"], [ASTRA, dict(ASTRA, provider="INVALID PROVIDER!")])]})
        self.assertEqual(code, 400)
        self.assertIn("pinned/rca: gpt-6-astra[1m] duplicated after provider normalization", res["errors"])

    def test_fast_weight_and_effort_are_stripped_and_shared_pool_is_removed(self) -> None:
        cfg = self.disk()
        cfg["shared_pool"] = {"rotation": [{"provider": "a", "model": "gpt-6-sol[1m]", "weight": 7}]}
        self.write_cfg(cfg)
        code, res = self.save(pools={"fast": [dict(FAST[0], weight=90, effort="low")]})
        self.assertEqual(code, 200, res)
        cfg = self.disk()
        self.assertEqual(cfg["mode_routes"]["fast"]["rotation"], [
            {"provider": "a", "model": "glm-5.3-flash"}])
        self.assertNotIn("shared_pool", cfg)
        self.assertEqual(srv.read_pool_config()["fast"], [{"provider": "a", "model": "glm-5.3-flash"}])

    def test_enabled_requires_pinned_and_rejects_normal_and_kept_when_absent(self) -> None:
        code, res = self.save(enabled=["pinned", "fast"])
        self.assertEqual(code, 200, res)
        self.assertEqual(self.disk()["mode_routes"]["enabled"], ["pinned", "fast"])
        self.assertEqual(srv.read_pool_config()["enabled"], ["fast", "pinned"])  # POOL_MODES order on read
        code, res = self.save(enabled=["pinned"])
        self.assertEqual(code, 200, res)
        self.assertEqual(srv.read_pool_config()["enabled"], ["pinned"])
        for bad in ([], ["fast"], ["fast", "normal"], ["fast", "nope"], "fast"):
            code, res = self.save(enabled=bad)
            self.assertEqual(code, 400, bad)
            self.assertTrue(any(e.startswith("modes:") for e in res["errors"]), (bad, res))
        code, res = self.save(enabled=["fast"])
        self.assertIn("modes: pinned pool cannot be disabled", res["errors"])
        before = self.disk()["mode_routes"]
        code, res = self.save()  # no enabled key at all -> untouched
        self.assertEqual(code, 200, res)
        self.assertEqual(self.disk()["mode_routes"]["enabled"], before["enabled"])


class SaveRouteTests(_PinnedBase):
    """The real POST /api/pools/save route: optional `enabled`/`pinned`/`fast_effort`, minimal bodies, stale-hash 409."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = srv._ThreadedServer(("127.0.0.1", 0), srv.SantaDashboardHandler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self) -> None:
        super().setUp()
        self.write_cfg(_config({"note": NOTE, "jev": False, "default_job": "rca", "default_boss": "rca",
                                "cards": [card("rca", ["rca"], [OPUS, ASTRA]), card("review", ["review"], [ARGON])]},
                               fast_effort="low"))

    def post(self, body: dict) -> tuple[int, dict]:
        req = urllib.request.Request(self.base + "/api/pools/save", data=json.dumps(body).encode("utf-8"),
                                     method="POST", headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_route_saves_pinned_enabled_and_fast_effort_then_minimal_body_leaves_them_untouched(self) -> None:
        h = srv.read_pool_config()["hash"]
        code, res = self.post({"fast": FAST, "base_hash": h,
                               "fast_effort": "high",
                               "enabled": ["pinned"],
                               "pinned": {"jev": True, "default_job": "art-vfx", "default_boss": "art", "cards": [
                                   card("rca", ["rca"], [ASTRA, OPUS]), card("art", ["art-vfx"], [OPUS])]}})
        self.assertEqual(code, 200, res)
        full_disk = self.disk()
        disk = full_disk["mode_routes"]
        self.assertEqual(disk["enabled"], ["pinned"])
        self.assertEqual(disk["fast"]["effort"], "high")
        self.assertEqual([c["title"] for c in disk["pinned"]["cards"]], ["rca", "art"])
        self.assertEqual(disk["pinned"]["default_boss"], "art")
        pinned_before, enabled_before = disk["pinned"], disk["enabled"]

        # Backwards-compatible callers posting fast only (and a legacy weight) leave fast_effort/pinned/enabled untouched
        h = srv.read_pool_config()["hash"]
        code, res = self.post({"fast": [dict(FAST[0], weight=55)], "base_hash": h})
        self.assertEqual(code, 200, res)
        full_disk = self.disk()
        disk = full_disk["mode_routes"]
        self.assertEqual(disk["fast"]["rotation"][0]["model"], "glm-5.3-flash")
        self.assertNotIn("weight", disk["fast"]["rotation"][0])
        self.assertEqual(disk["pinned"], pinned_before)
        self.assertEqual(disk["enabled"], enabled_before)
        self.assertEqual(disk["fast"]["effort"], "high")
        self.assertEqual(res["changes"], [])
        self.assertEqual(res["config"]["pinned"]["default_job"], "art-vfx")
        self.assertEqual(res["config"]["pinned"]["default_boss"], "art")
        self.assertEqual(res["config"]["fast_effort"], "high")

        # "pinned": null / "enabled": null / "fast_effort": null is treated like absent, never as "wipe"
        h = srv.read_pool_config()["hash"]
        code, res = self.post({"fast": FAST, "base_hash": h,
                               "pinned": None, "enabled": None, "fast_effort": None})
        self.assertEqual(code, 200, res)
        full_disk = self.disk()
        self.assertEqual(full_disk["mode_routes"]["pinned"], pinned_before)
        self.assertEqual(full_disk["mode_routes"]["enabled"], enabled_before)
        self.assertEqual(full_disk["mode_routes"]["fast"]["effort"], "high")

    def test_stale_hash_409_keeps_file_and_returns_current_pinned(self) -> None:
        stale = srv.read_pool_config()["hash"]
        cfg = self.disk()
        cfg["mode_routes"]["pinned"]["cards"][1]["models"].append(ASTRA)  # someone else saved meanwhile
        self.write_cfg(cfg)
        before = self.config.read_bytes()
        code, res = self.post({"fast": FAST, "base_hash": stale,
                               "pinned": {"cards": [card("art", ["art-vfx"], [])]}})
        self.assertEqual(code, 409, res)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(res["current"]["hash"], srv._cfg_hash(before))
        self.assertEqual([e["model"] for e in res["current"]["pinned"]["cards"][1]["models"]],
                         ["gemini-4-argon", "gpt-6-astra[1m]"])


class PinnedHistoryTests(_PinnedBase):
    def test_history_lines_cover_fast_effort_modes_default_boss_names_moves_models_and_cards(self) -> None:
        self.write_cfg(_config({"note": NOTE, "jev": False, "default_job": "general", "default_boss": "review", "cards": [
            card("rca", ["rca", "flaky-test", "doomed"], [OPUS, ASTRA, ARGON]),
            card("review", ["review", "wanderer", "general"], [ARGON, ASTRA]),
            card("old title", ["old-name"], [OPUS]),
            card("gone", ["gone-job"], [ASTRA]),
        ]}, enabled=["fast", "pinned"], fast_effort="low"))
        code, res = self.save(
            fast_effort="high",
            enabled=["pinned"],
            pinned={"jev": True, "default_job": "rca", "default_boss": "rca", "cards": [
                card("rca", ["rca", "wanderer"], [ASTRA, OPUS]),  # two names dropped, wanderer moved in, reordered
                card("review", ["review", "general"], [ARGON, ASTRA, {"provider": "muse", "model": "muse-spark-1.3-low"}]),
                card("new title", ["old-name"], [OPUS]),  # retitling a card is not a name move
                card("fresh", ["brand-new"], [SOL]),  # new card
            ]},
        )
        self.assertEqual(code, 200, res)
        self.assertEqual(res["changes"], [
            "modes: enabled fast, pinned -> pinned",
            "fast: effort low -> high",
            "pinned: jev off -> on",
            "pinned: default job general -> rca",
            "pinned: default boss review -> rca",
            "pinned: - card gone",
            "pinned: name wanderer moved review -> rca",
            "pinned/rca: - name flaky-test",
            "pinned/rca: - name doomed",
            "pinned/rca: - agy/gemini-4-argon",
            "pinned/rca: reordered",
            "pinned/review: + muse/muse-spark-1.3",
            "pinned: - card old title",
            "pinned: + card new title",
            "pinned: + card fresh",
            "pinned/fresh: + name brand-new",
            "pinned/fresh: + a/gpt-6-sol[1m]",
        ])
        self.assertEqual(self.last_changes(), res["changes"])
        self.assertEqual(json.loads(self.hist.read_text(encoding="utf-8").splitlines()[-1])["action"], "save")

        # an unchanged block logs nothing
        cfg = srv.read_pool_config()
        code, res = self.save(cfg["pinned"], enabled=cfg["enabled"], fast_effort=cfg["fast_effort"])
        self.assertEqual(res["changes"], [])

    def test_a_pure_name_add_and_remove_read_as_name_lines(self) -> None:
        self.write_cfg(_config({"cards": [card("rca", ["rca"], [OPUS])]}))
        code, res = self.save({"cards": [card("rca", ["rca", "extra"], [OPUS])]})
        self.assertEqual(res["changes"], ["pinned/rca: + name extra"])
        code, res = self.save({"cards": [card("rca", ["rca"], [OPUS])]})
        self.assertEqual(res["changes"], ["pinned/rca: - name extra"])


class ResetPinnedTests(_PinnedBase):
    def test_reset_restores_enabled_fast_effort_and_pinned_cards(self) -> None:
        self.write_cfg(_config({"note": NOTE, "jev": True, "default_job": None, "default_boss": "art",
                                "cards": [card("art", ["art-vfx"], [ASTRA])]}, enabled=["pinned"], fast_effort="high"))
        self.defaults.write_text(json.dumps({
            "fast": FAST, "fast_effort": "low", "enabled": ["fast", "pinned"],
            "pinned": {"jev": False, "default_job": "rca", "default_boss": "rca",
                       "cards": [card("rca", ["rca"], [OPUS, ASTRA]), card("review", ["review"], [ARGON])]},
        }), encoding="utf-8")
        code, res = srv.reset_pools(srv.read_pool_config()["hash"])
        self.assertEqual(code, 200, res)
        full_disk = self.disk()
        routes = full_disk["mode_routes"]
        self.assertEqual(routes["enabled"], ["fast", "pinned"])
        self.assertEqual(routes["fast"]["effort"], "low")
        self.assertNotIn("shared_pool", full_disk)
        self.assertEqual(routes["pinned"]["note"], NOTE)  # the on-disk note survives the reset
        self.assertEqual([c["title"] for c in routes["pinned"]["cards"]], ["rca", "review"])
        self.assertEqual(routes["pinned"]["default_job"], "rca")
        self.assertEqual(routes["pinned"]["default_boss"], "rca")
        self.assertIs(routes["pinned"]["jev"], False)
        self.assertIn("fast: effort high -> low", res["changes"])
        self.assertIn("modes: enabled pinned -> fast, pinned", res["changes"])
        self.assertIn("pinned: default boss art -> rca", res["changes"])
        self.assertIn("pinned: - card art", res["changes"])
        self.assertEqual(json.loads(self.hist.read_text(encoding="utf-8").splitlines()[-1])["action"], "reset-default")

    def test_reset_with_an_old_defaults_file_leaves_enabled_and_pinned_alone(self) -> None:
        self.write_cfg(_config({"note": NOTE, "cards": [card("art", ["art-vfx"], [ASTRA])]}, enabled=["pinned"]))
        self.defaults.write_text(json.dumps({"fast": FAST}), encoding="utf-8")
        code, res = srv.reset_pools(srv.read_pool_config()["hash"])
        self.assertEqual(code, 200, res)
        routes = self.disk()["mode_routes"]
        self.assertEqual(routes["enabled"], ["pinned"])
        self.assertEqual([c["title"] for c in routes["pinned"]["cards"]], ["art"])

    def test_reset_restores_santawork_default_cards_and_fast_effort(self) -> None:
        self.write_cfg(_config({"cards": []}, enabled=["pinned"], fast_effort="high"))
        self.defaults.write_text(REPO_DEFAULTS.read_text(encoding="utf-8"), encoding="utf-8")
        code, res = srv.reset_pools(srv.read_pool_config()["hash"])
        self.assertEqual(code, 200, res)
        got = srv.read_pool_config()
        self.assertEqual(got["fast_effort"], "medium")
        self.assertEqual(got["enabled"], ["fast", "pinned"])
        self.assertEqual(len(got["fast"]), 3)
        pinned = got["pinned"]
        self.assertEqual(len(pinned["cards"]), 1)
        self.assertEqual(pinned["default_job"], "general")
        self.assertEqual(pinned["default_boss"], "general")
        self.assertIs(pinned["jev"], False)
        all_pinned_models = [m for c in pinned["cards"] for m in c["models"]]
        self.assertTrue(all(not (m["provider"] == "agy" and m["model"].startswith("claude-")) for m in all_pinned_models))


class PoolOutputParserTests(unittest.TestCase):
    NEW_HEAD = ("🎅 SantaClaude Model Pools\n"
                "enabled: fast, pinned\n"
                "fast  (equal turns, effort low (set in dashboard)):\n"
                "  1. [a/glm-5.3-flash]  ◀ next\n"
                "  2. [agy/gemini-3.8-flash]\n"
                "pinned (random per card, skips recently failed):\n"
                "  effort: per task (spec), default medium\n"
                "  default boss: rca\n"
                "  jev: on\n"
                "  rca [default boss]:\n"
                "    names: rca, flaky-test\n"
                "    1. [agy/gemini-4-argon]\n")
    PINNED_HEAD = "pinned (random per card, skips recently failed):\n"
    OLD_PINNED_HEADS = ("pinned (job cards, first eligible wins):\n", "pinned (cards in order):\n")

    def test_only_fast_carries_a_next_pick_with_new_and_legacy_headers(self) -> None:
        self.assertEqual(srv.parse_next_picks(self.NEW_HEAD), {"fast": "glm-5.3-flash"})
        # also accepts the legacy `effort=low` line format
        legacy = ("fast  (20/40/40, low):\n"
                  "  1. [a/glm-5.3-flash] effort=low  ◀ next\n")
        self.assertEqual(srv.parse_next_picks(legacy), {"fast": "glm-5.3-flash"})
        # a pinned section printed BEFORE the pools, or a job named "fast", never becomes the pick
        tangled = ("pinned (x):\n  effort: per task (spec), default medium\n  fast:\n    1. [agy/m]  ◀ next\n" + self.NEW_HEAD)
        self.assertEqual(srv.parse_next_picks(tangled), {"fast": "glm-5.3-flash"})

    def test_pinned_header_wording_never_changes_the_picks(self) -> None:
        want = {"fast": "glm-5.3-flash"}
        self.assertIn(self.PINNED_HEAD, self.NEW_HEAD)
        self.assertEqual(srv.parse_next_picks(self.NEW_HEAD), want)
        # the older "in order" headers still parse the same (a dashboard next to an older CLI)
        for head in self.OLD_PINNED_HEADS:
            with self.subTest(head=head):
                self.assertEqual(srv.parse_next_picks(self.NEW_HEAD.replace(self.PINNED_HEAD, head)), want)
        # a random-per-card pinned block has no upcoming pick: a stray marker inside a card is not believed,
        # whether the block is printed after the pools or before them
        marked = self.NEW_HEAD.replace("    1. [agy/gemini-4-argon]", "    1. [agy/gemini-4-argon]  ◀ next")
        self.assertEqual(srv.parse_next_picks(marked), want)
        pinned_block = marked[marked.index(self.PINNED_HEAD):]
        pools_block = marked[:marked.index(self.PINNED_HEAD)]
        self.assertEqual(srv.parse_next_picks(pinned_block + pools_block), want)
        self.assertEqual(srv.parse_next_picks(pinned_block), {"fast": None})
        # the (off) form of the new header
        off = self.NEW_HEAD.replace(self.PINNED_HEAD, "pinned (random per card, skips recently failed) (off):\n")
        self.assertEqual(srv.parse_next_picks(off), want)

    def test_off_sections_and_enabled_lines_are_ignored(self) -> None:
        off = ("enabled: pinned\n"
               "fast  (effort low (set in dashboard)) (off):\n"
               "  (disabled)\n"
               "pinned (off):\n"
               "  effort: per task (spec), default medium\n"
               "  1. [agy/gemini-4-argon]  ◀ next\n")
        self.assertEqual(srv.parse_next_picks(off), {"fast": None})
        self.assertEqual(srv.parse_next_picks("enabled:\nfast  (effort low (set in dashboard)):\n  1. [a/m]  ◀ next\n"),
                         {"fast": "m"})

    def test_model_with_a_slash_or_context_tag_reads_as_itself(self) -> None:
        out = ("fast  (effort low (set in dashboard)):\n  1. [cc/claude-opus-5-5[1m]]  ◀ next\n")
        self.assertEqual(srv.parse_next_picks(out), {"fast": "claude-opus-5-5[1m]"})


# ── v2 Model pool tab: pool.js + app.js in a node vm with a tiny DOM shim ──

HARNESS_POOL_JS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");

const out = { errors: [], checks: {} };
process.on("uncaughtException", (e) => { out.errors.push("uncaught: " + (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e))); });

function makeText(text) { return { nodeType: 3, textContent: String(text) }; }
const doc = { readyState: "loading", title: "", activeElement: null, hidden: false };
function walk(node) {
  const acc = [];
  const rec = (n) => { for (const c of (n && n.children) || []) { acc.push(c); rec(c); } };
  rec(node);
  return acc;
}
function makeEl(tag) {
  const node = {
    nodeType: 1, tagName: String(tag || "div").toUpperCase(), children: [], attrs: {}, dataset: {}, style: {},
    hidden: false, id: "", parent: null, _listeners: {},
    value: /^(INPUT|TEXTAREA|SELECT|OPTION)$/.test(String(tag || "div").toUpperCase()) ? "" : undefined,
    appendChild(c) { if (c && c.nodeType) { c.parent = node; node.children.push(c); } return c; },
    append(...cs) { for (const c of cs) { if (c == null) continue; node.appendChild(c.nodeType ? c : makeText(c)); } },
    remove() { if (node.parent) { const i = node.parent.children.indexOf(node); if (i >= 0) node.parent.children.splice(i, 1); node.parent = null; } },
    setAttribute(k, v) {
      node.attrs[k] = String(v);
      if (k === "id") node.id = String(v);
      if (k === "title") node.title = String(v);
      if (k === "value") node.value = String(v);
      if (k === "checked") node.checked = v === "checked" || v === true || v === "true";
      if (k === "disabled") node.disabled = true;
      if (k === "hidden") node.hidden = true;
      if (k.startsWith("data-")) node.dataset[k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = String(v);
    },
    getAttribute(k) { return k in node.attrs ? node.attrs[k] : null; },
    removeAttribute(k) {
      delete node.attrs[k];
      if (k === "disabled") node.disabled = false;
      if (k === "hidden") node.hidden = false;
    },
    hasAttribute(k) { return k in node.attrs; },
    addEventListener(ev, fn) { node._listeners[ev] = fn; },
    removeEventListener() {},
    fire(ev, extra) { const fn = node._listeners[ev]; if (fn) return fn(Object.assign({ currentTarget: node, target: node, preventDefault() {}, stopPropagation() {} }, extra || {})); },
    click() { return node.fire("click"); },
    focus() { doc.activeElement = node; },
    blur() { if (doc.activeElement === node) doc.activeElement = null; },
    closest() { return null; },
    querySelector(sel) { return node.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const cls = sel.startsWith(".") ? sel.slice(1) : null;
      return walk(node).filter((c) => c.nodeType === 1 && cls && c.classList && c.classList.contains(cls));
    },
    getBoundingClientRect() { return { left: 0, right: 0, top: 0, bottom: 0, width: 0, height: 0 }; },
    get textContent() { return node.children.length ? node.children.map((c) => c.textContent).join("") : (node._text != null ? node._text : ""); },
    set textContent(v) { const old = node.children; node.children = []; node._text = String(v); for (const c of old) c.parent = null; },
  };
  const classes = new Set();
  Object.defineProperty(node, "className", {
    get: () => Array.from(classes).join(" "),
    set: (v) => { classes.clear(); String(v).split(/\s+/).filter(Boolean).forEach((c) => classes.add(c)); },
  });
  node.classList = {
    add: (...cs) => cs.forEach((c) => classes.add(c)),
    remove: (...cs) => cs.forEach((c) => classes.delete(c)),
    toggle(c, force) { const want = force === undefined ? !classes.has(c) : Boolean(force); if (want) classes.add(c); else classes.delete(c); return want; },
    contains: (c) => classes.has(c),
  };
  return node;
}
doc.createElement = (t) => makeEl(t);
doc.createTextNode = makeText;
doc.getElementById = () => null;
doc.querySelector = () => null;
doc.querySelectorAll = () => [];
doc.documentElement = makeEl("html");
doc.body = makeEl("body");
doc.addEventListener = () => {};
doc.removeEventListener = () => {};
const storage = {};
const win = {
  document: doc,
  localStorage: { getItem: (k) => (k in storage ? storage[k] : null), setItem: (k, v) => { storage[k] = String(v); }, removeItem: (k) => { delete storage[k]; } },
  location: { hash: "#/pool" }, history: { pushState() {}, replaceState() {} },
  matchMedia: () => ({ matches: false, media: "", addEventListener() {}, removeEventListener() {} }),
  requestAnimationFrame: (cb) => setTimeout(() => cb(Date.now()), 0),
  addEventListener() {}, removeEventListener() {}, innerWidth: 1600, innerHeight: 1000,
};
for (const [k, v] of Object.entries({ window: win, document: doc, localStorage: win.localStorage, location: win.location,
  history: win.history, matchMedia: win.matchMedia, requestAnimationFrame: win.requestAnimationFrame, cancelAnimationFrame: () => {} })) {
  Object.defineProperty(globalThis, k, { value: v, configurable: true, writable: true });
}
vm.runInThisContext(fs.readFileSync(process.env.APPJS_PATH, "utf8"), { filename: process.env.APPJS_PATH });
globalThis.V2 = globalThis.window.V2;
let registered = null;
V2.register = (spec) => { registered = spec; };

const OPUS = { provider: "agy", model: "claude-opus-5-5" };
const ASTRA = { provider: "a", model: "gpt-6-astra[1m]" };
const ARGON = { provider: "agy", model: "gemini-4-argon" };
let config = {
  fast: [
    { provider: "a", model: "glm-5.3-flash" },
    { provider: "agy", model: "gemini-4-argon" },
    { provider: "muse", model: "muse-wonder-1.0" },
  ],
  fast_effort: "low",
  enabled: ["fast", "pinned"],
  pinned: {
    jev: false,
    default_job: "rca",
    default_boss: "rca",
    cards: [
      { title: "rca", description: "root cause work", names: [{ name: "rca", description: "find the cause" }, { name: "flaky-test" }], models: [OPUS, ASTRA] },
      { title: "art", names: [{ name: "art-vfx" }], models: [ARGON] },
      { title: "empty-card", names: [], models: [] },
    ],
  },
  benchmarks: {
    source: "https://benchlm.ai", snapshot: "2026-10-19", columns: ["agentic", "coding", "reasoning", "multimodal"],
    models: {
      "claude-opus-5-5": { label: "Opus 5.5", agentic: 90, coding: 83, reasoning: 86, multimodal: 92 },
      "gemini-4-argon": { label: "Gemini 4 Argon", agentic: 77, coding: 72, reasoning: 81 },
      "muse-wonder-1.0": { label: "Muse Wonder", coding: 74, note: "no main-checkout writes, no sockets; scores were carried over from muse-wonder-full-1.0 (not re-measured)" },
    },
    match_rule: "strip an effort suffix, a [1m]-style tag and a cc/ or zai/ prefix",
  },
  hash: "h1", history: [], defaults_available: true, cooldowns: {},
};
const posts = [];
const toasts = [];
V2.api.get = async (path) => {
  if (path === "/api/pools/config") return JSON.parse(JSON.stringify(config));
  if (path === "/api/models/catalog") return {
    swarm: [
      { id: "gpt-6-sol[1m]", provider: "a", pool_provider: "a", subgroup: "", model: "gpt-6-sol[1m]", usable: true },
      { id: "claude-opus-5-5-low", provider: "agy", pool_provider: "agy", subgroup: "", model: "claude-opus-5-5-low", usable: true },
      { id: "claude-opus-5-5-medium", provider: "agy", pool_provider: "agy", subgroup: "", model: "claude-opus-5-5-medium", usable: true },
      { id: "claude-opus-5-5-high", provider: "agy", pool_provider: "agy", subgroup: "", model: "claude-opus-5-5-high", usable: true },
      // gemini-4-argon has ONLY low and medium in this mock agy catalog (lacks high!)
      { id: "gemini-4-argon-low", provider: "agy", pool_provider: "agy", subgroup: "", model: "gemini-4-argon-low", usable: true },
      { id: "gemini-4-argon-medium", provider: "agy", pool_provider: "agy", subgroup: "", model: "gemini-4-argon-medium", usable: true },
      // gemini-3.8-flash has ONLY low (lacks medium and high!)
      { id: "gemini-3.8-flash-low", provider: "agy", pool_provider: "agy", subgroup: "", model: "gemini-3.8-flash-low", usable: true },
      { id: "muse-wonder-1.0-low", provider: "muse", pool_provider: "muse", subgroup: "", model: "muse-wonder-1.0-low", usable: true },
      { id: "muse-wonder-1.0-medium", provider: "muse", pool_provider: "muse", subgroup: "", model: "muse-wonder-1.0-medium", usable: true },
      { id: "muse-wonder-1.0-high", provider: "muse", pool_provider: "muse", subgroup: "", model: "muse-wonder-1.0-high", usable: true },
    ],
    claude: [],
    clis: [{ id: "agy", installed: true }, { id: "muse", installed: true }],
  };
  if (path === "/api/status") return { pools: [{ name: "fast", models: [{ model: "a/glm-5.3-flash", next: true }] }] };
  if (path === "/api/pools/stats") return { ledger: { exists: false }, windows: {} };
  throw new Error("unexpected path: " + path);
};
V2.api.post = async (path, body) => {
  posts.push({ path, body: JSON.parse(JSON.stringify(body)) });
  if (path !== "/api/pools/save") throw new Error("unexpected post: " + path);
  config = Object.assign({}, config, {
    hash: "h2",
    enabled: body.enabled,
    fast_effort: body.fast_effort,
    pinned: body.pinned,
    fast: body.fast,
  });
  return { status: "ok", changes: ["pinned: + card snippet"] };
};

const byLabel = (root, label) => walk(root).find((n) => n.attrs && n.attrs["aria-label"] === label);
const byClass = (root, cls) => walk(root).filter((n) => n.classList && n.classList.contains(cls));
const cards = (root) => byClass(root, "t-pin-card");
const cardOf = (root, title) => cards(root).find((c) => c.dataset.card === title);
const chipsOf = (c) => byClass(c, "t-pin-chip").map((n) => n.dataset.name);
const modelsOf = (c) => byClass(c, "t-pin-row").map((r) => byClass(r, "t-pool-name")[0].textContent);
const optionsOf = (sel) => walk(sel).filter((n) => n.tagName === "OPTION");
const tick = () => new Promise((r) => setTimeout(r, 30));

async function scenario() {
  vm.runInThisContext(fs.readFileSync(process.env.POOLJS_PATH, "utf8"), { filename: process.env.POOLJS_PATH });
  const polls = [];
  const ctx = {
    params: {}, actions: makeEl("div"), setParams() {}, setFreshness() {}, poll(fn, ms) { polls.push({ fn, ms }); },
    toast(msg, o) { toasts.push({ msg, o }); }, announce() {}, confirm: async () => true,
  };
  const root = makeEl("div");
  registered.mount(root, ctx);
  await tick();
  const c = out.checks;

  // layout + the seeded cards (base names, no per-row effort selects anywhere, no normal pool)
  c.card_titles = cards(root).map((x) => x.dataset.card);
  c.rca_chips = chipsOf(cardOf(root, "rca"));
  c.rca_models = modelsOf(cardOf(root, "rca"));
  c.rca_ord = byClass(cardOf(root, "rca"), "t-pin-ord").map((n) => n.textContent);
  c.empty_card_text = cardOf(root, "empty-card").textContent.includes("No models yet");
  c.no_weight_in_fast = byClass(root, "t-fast-list").every((x) =>
    !byClass(x, "t-pool-slider").length && !byClass(x, "t-pool-pct").length);
  c.no_per_row_effort_anywhere = byClass(root, "t-pool-effort").length === 0;
  c.no_normal_pool = byClass(root, "t-pool-normal").length === 0;
  const fastCol = byClass(root, "t-pool-fast")[0] || root;
  c.fast_subcap = (byClass(fastCol, "t-pool-subcap")[0] || {}).textContent || "";
  const pinCol = byClass(root, "t-pool-pinned")[0] || root;
  c.pinned_subcap = (byClass(pinCol, "t-pool-subcap")[0] || {}).textContent || "";
  c.pinned_agy_tiers = byClass(pinCol, "t-pin-agy-tiers").map((n) => n.textContent);
  c.mode_ticks = byClass(root, "t-mode-tick").map((n) => n.getAttribute("data-mode") + "=" + (n.checked ? "1" : "0"));
  c.pinned_tick_disabled_initially = (() => {
    const t = byClass(root, "t-mode-tick").find((n) => n.getAttribute("data-mode") === "pinned");
    return Boolean(t && t.checked && (t.disabled || t.getAttribute("disabled") != null));
  })();
  c.priority_line = (byClass(root, "t-pool-priority")[0] || {}).textContent || "";
  c.clean_at_start = (await registered.navMeta()).text !== "unsaved";

  // catalog: collapsed base rows + tier lists; pooled models first under "In a pool"; the benchmarks payload is
  // still served (config.benchmarks above) but the catalog must not render scores or a "Scores:" caption any more
  const catItems = byClass(root, "t-pool-cat-item");
  c.cat_models = catItems.map((n) => n.getAttribute("data-model"));
  c.cat_tier_map = {};
  for (const n of catItems) {
    const t = byClass(n, "t-pool-cat-tiers")[0];
    if (t) c.cat_tier_map[n.getAttribute("data-model")] = t.textContent;
  }
  c.bench_elements = byClass(root, "t-pool-bench").length + byClass(root, "t-pool-bench-cap").length;
  c.scores_text_present = root.textContent.includes("Scores:");

  // keyboard reorder on the pinned model list: Move up on choice 2
  byLabel(root, "Move a/gpt-6-astra[1m] up in rca").fire("click", {});
  c.rca_after_move = modelsOf(cardOf(root, "rca"));
  c.dirty_after_move = (await registered.navMeta()).text === "unsaved";
  await polls.find((p) => p.ms === 4000).fn();
  c.rca_after_refresh = modelsOf(cardOf(root, "rca"));

  // fast effort select: starts at low -> switch to high -> gemini-4-argon lacks high -> row error + header summary + Save disabled
  const fastSel = byClass(root, "t-pool-fast-effort")[0];
  c.fast_effort_initial = fastSel.value || fastSel.getAttribute("value");
  fastSel.value = "high";
  fastSel.fire("change", { target: { value: "high" } });
  const fastColAfterHigh = byClass(root, "t-pool-fast")[0];
  c.fast_high_head_err = (byClass(fastColAfterHigh, "t-pool-head-err")[0] || {}).textContent || "";
  c.fast_high_row_errs = byClass(fastColAfterHigh, "t-pool-row-err").map((n) => n.textContent);
  const saveBtnAtHigh = ctx.actions.children.find((n) => n.textContent === "Save");
  c.save_disabled_at_high = Boolean(saveBtnAtHigh.disabled || saveBtnAtHigh.getAttribute("aria-disabled") === "true");
  c.save_reason_at_high = saveBtnAtHigh.title || saveBtnAtHigh.getAttribute("title") || "";

  // switch to medium -> row error clears and Save is re-enabled; dropping gemini-3.8-flash-low into fast at medium is refused inline
  fastSel.value = "medium";
  fastSel.fire("change", { target: { value: "medium" } });
  const saveBtnAtMed = ctx.actions.children.find((n) => n.textContent === "Save");
  c.save_enabled_at_med = !saveBtnAtMed.disabled && saveBtnAtMed.getAttribute("aria-disabled") !== "true";
  const dropOn = (target, data) => target.fire("drop", { clientY: 0, dataTransfer: { getData: () => JSON.stringify(data) } });
  const fastDrop = byClass(byClass(root, "t-pool-fast")[0], "t-pool-drop")[0];
  dropOn(fastDrop, { src: "catalog", model: "gemini-3.8-flash-low", provider: "agy" });
  c.fast_missing_tier_refusal = (byClass(byClass(root, "t-pool-fast")[0], "t-pool-refusal")[0] || {}).textContent || "";

  // add a card, then two names on it
  byClass(root, "t-pin-add")[0].click();
  const addForm = byClass(root, "t-pin-form")[0];
  const titleInput = byClass(addForm, "t-pin-title-input")[0];
  titleInput.value = "snippet";
  titleInput.fire("input");
  titleInput.fire("keydown", { key: "Enter" });
  await tick();
  const snippet = cardOf(root, "snippet");
  c.snippet_exists = Boolean(snippet);
  const nameInput = byClass(snippet, "t-pin-name-input")[0];
  nameInput.value = "snippet-code"; nameInput.fire("input"); nameInput.fire("keydown", { key: "Enter" });
  await tick();
  const nameInput2 = byClass(cardOf(root, "snippet"), "t-pin-name-input")[0];
  nameInput2.value = "pseudo-code"; nameInput2.fire("input"); nameInput2.fire("keydown", { key: "Enter" });
  await tick();
  c.snippet_chips = chipsOf(cardOf(root, "snippet"));

  // duplicate name: the message names the card that already has it
  const again = byClass(cardOf(root, "snippet"), "t-pin-name-input")[0];
  again.value = "rca"; again.fire("input");
  c.dup_msg = (byClass(cardOf(root, "snippet"), "t-pin-msg")[0] || {}).textContent || "";
  c.dup_invalid = again.getAttribute("aria-invalid");
  again.value = ""; again.fire("input");

  // drag a tier variant into snippet -> stores base name; dragging a second variant of the same base is refused inline
  dropOn(cardOf(root, "snippet"), { src: "catalog", model: "gemini-4-argon-low", provider: "agy" });
  dropOn(cardOf(root, "empty-card"), { src: "catalog", model: "gpt-6-sol[1m]", provider: "a" });
  c.snippet_models = modelsOf(cardOf(root, "snippet"));
  c.empty_models = modelsOf(cardOf(root, "empty-card"));
  dropOn(cardOf(root, "snippet"), { src: "catalog", model: "gemini-4-argon-medium", provider: "agy" }); // second variant of same base: refused
  c.snippet_models_after_dup = modelsOf(cardOf(root, "snippet"));
  c.snippet_dup_refusal = (byClass(cardOf(root, "snippet"), "t-pool-refusal")[0] || {}).textContent || "";

  // drag a name chip from rca into art (a move, not a copy)
  dropOn(cardOf(root, "art"), { src: "chip", name: "flaky-test", from: 0 });
  c.chips_after_move = { rca: chipsOf(cardOf(root, "rca")), art: chipsOf(cardOf(root, "art")) };

  // name description edit: click a chip to expand its inline description field
  const rcaChip = byClass(cardOf(root, "rca"), "t-pin-chip-btn").find((n) => n.textContent === "rca");
  rcaChip.click();
  await tick();
  const desc = byClass(cardOf(root, "rca"), "t-pin-name-desc")[0];
  if (desc) { desc.value = "edited description"; desc.fire("input"); }
  c.name_desc = desc ? (desc.value + "|" + (desc.getAttribute("aria-label") || "")) : null;

  // default job + default boss + Jev privacy line
  const defSel = byClass(root, "t-pin-default")[0];
  c.default_options = optionsOf(defSel).map((o) => (o.attrs && o.attrs.value) + ":" + (o.textContent || ""));
  c.default_groups = walk(defSel).filter((n) => n.tagName === "OPTGROUP").map((n) => n.attrs.label);
  defSel.value = "art-vfx";
  defSel.fire("change", { target: { value: "art-vfx" } });
  c.default_value = defSel.value || defSel.getAttribute("value");

  // Default Pinned (default_boss) moved to #/agents: only a link stays here
  c.default_boss_selects = byClass(root, "t-pin-default-boss").length;
  c.default_pinned_links = walk(root).filter((n) => n.tagName === "A" && n.attrs && n.attrs.href === "#/agents")
    .map((n) => n.textContent || "");

  const jev = byClass(root, "t-pin-jev")[0];
  jev.checked = false;
  jev.fire("change", { target: { checked: true } });
  c.jev_privacy = (byClass(root, "t-pin-privacy")[0] || {}).textContent || "";
  c.jev_fallback = (byClass(root, "t-pin-privacy-fallback")[0] || {}).textContent || "";
  c.jev_bare_warn = byClass(root, "t-pin-chip-warn").map((n) => n.textContent);

  // mode ticks: fast toggles off freely; pinned stays checked and disabled at all times
  const ticks = byClass(root, "t-mode-tick");
  const tickOf = (mode) => ticks.find((n) => n.getAttribute("data-mode") === mode);
  tickOf("fast").checked = true; tickOf("fast").fire("change", { target: { checked: false } });
  c.after_untick_fast = ticks.map((n) => n.getAttribute("data-mode") + "=" + (n.checked ? "1" : "0"));
  const pinTick = tickOf("pinned");
  c.pinned_tick_disabled = Boolean(pinTick && (pinTick.disabled || pinTick.getAttribute("disabled") != null));
  pinTick.checked = false; pinTick.fire("change", { target: { checked: false } });
  c.after_untick_pinned = ticks.map((n) => n.getAttribute("data-mode") + "=" + (n.checked ? "1" : "0"));

  // single Save: everything goes in one body
  const saveBtn = ctx.actions.children.find((n) => n.textContent === "Save");
  saveBtn.click();
  await tick();
  const p = posts.find((x) => x.path === "/api/pools/save");
  c.save_body = p ? p.body : null;
  c.clean_after_save = (await registered.navMeta()).text !== "unsaved";
}
scenario().catch((e) => out.errors.push("scenario: " + (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e))))
  .then(() => process.stdout.write(JSON.stringify(out), () => process.exit(0)));
"""


# A second, dedicated node scenario for the catalog grouping (pooled models first, boss-only models last) so the
# seeded-card scenario above keeps its saved-model and ordering assertions. It reuses the DOM shim half of
# HARNESS_POOL_JS (everything before the fixtures) and brings its own config + catalog fixtures.
_SHIM_ONLY = HARNESS_POOL_JS.split("const OPUS = ", 1)[0]

HARNESS_CATALOG_JS = _SHIM_ONLY + r"""
const A = (model, extra) => Object.assign({ provider: "a", model }, extra || {});
const G = (model, extra) => Object.assign({ provider: "agy", model }, extra || {});
const config = {
  // a/gpt-6-sol[1m] and a/glm-5.3-flash sit in fast; agy/gemini-4-argon is in fast AND two cards;
  // a/claude-opus-5-5 is in fast AND pinned and Pi only;
  // agy/claude-opus-5-5 is the same model name under another provider and is a legitimate worker.
  fast: [A("gpt-6-sol[1m]"), A("glm-5.3-flash"), G("gemini-4-argon"), A("claude-opus-5-5")],
  fast_effort: "low",
  enabled: ["fast", "pinned"],
  pinned: {
    jev: false, default_job: "art", default_boss: "art",
    cards: [
      { title: "art", names: [{ name: "art-vfx" }], models: [G("gemini-4-argon"), G("claude-opus-5-5"), A("claude-opus-5-5")] },
      { title: "rca", names: [{ name: "rca" }], models: [G("gemini-4-argon"), G("gpt-oss-120b"), A("gpt-oss-120b")] },
    ],
  },
  benchmarks: {
    source: "https://benchlm.ai", snapshot: "2026-10-19", columns: ["agentic", "coding"],
    models: {
      "claude-opus-5-5": { label: "Opus 5.5", agentic: 90, coding: 83 },
      "gemini-4-argon": { label: "Gemini 4 Argon", agentic: 77, coding: 72 },
      "gpt-6-sol[1m]": { label: "Sol", agentic: 80, coding: 79 },
    },
  },
  hash: "h1", history: [], defaults_available: true, cooldowns: {},
};
const cliRow = (cli, model, label) => ({ id: cli + "/" + model, provider: cli, pool_provider: cli, model, label, usable: true });
const swarmRow = (id, subgroup, model, usable) => ({ id, provider: subgroup, pool_provider: "a", subgroup, model, usable });
// NO_BOSS=1: a live catalog with no usable:false entries (claude: [], no blocked rows).
const noBoss = (cat) => process.env.NO_BOSS ? Object.assign(cat, { claude: [], swarm: cat.swarm.filter((m) => m.usable) }) : cat;
V2.api.get = async (path) => {
  if (path === "/api/pools/config") return JSON.parse(JSON.stringify(config));
  if (path === "/api/models/catalog") return noBoss(({
    swarm: [
      swarmRow("gpt-6-sol[1m]", "", "gpt-6-sol[1m]", true),
      swarmRow("gpt-oss-120b", "", "gpt-oss-120b", true),
      swarmRow("zai/glm-5.3", "zai", "glm-5.3", true),
      // Live gateway Claude entries remain selectable under either harness.
      { ...swarmRow("cc/claude-opus-5-5", "cc", "claude-opus-5-5", true), pi_only: true },
      { ...swarmRow("cc/claude-haiku-5-5", "cc", "claude-haiku-5-5", true), pi_only: true },
      { ...swarmRow("cc/claude-sonnet-5-5", "cc", "claude-sonnet-5-5", true), pi_only: true },
      // denied by the explicit flag alone (name is not a claude-* name)
      swarmRow("vendor/blocked-model-1", "vendor", "blocked-model-1", false),
      // agy / muse rows as the catalog lists them: one row per effort tier
      cliRow("agy", "gpt-oss-120b-medium", "GPT OSS 120B (medium)"),
      cliRow("agy", "gemini-3.8-flash-low", "Gemini 3.8 Flash (low)"),
      cliRow("muse", "muse-wonder-1.0-low", "Muse Wonder (low)"),
      cliRow("muse", "muse-wonder-1.0-medium", "Muse Wonder (medium)"),
      cliRow("muse", "muse-wonder-1.0-high", "Muse Wonder (high)"),
    ],
    claude: [
      { id: "claude-fable-5-1", provider: "anthropic", model: "claude-fable-5-1", usable: false },
      { id: "claude-fable-5-1", provider: "anthropic", model: "claude-fable-5-1", usable: false }, // duplicate listing
      { id: "claude-opus-5-6", provider: "anthropic", model: "claude-opus-5-6", usable: false },
    ],
    clis: [
      cliRow("agy", "gemini-4-argon-low", "Gemini 4 Argon (low)"),
      cliRow("agy", "gemini-4-argon-medium", "Gemini 4 Argon (medium)"),
      cliRow("agy", "claude-opus-5-5-low", "Claude Opus 5.5 (low)"),
      cliRow("agy", "claude-opus-5-5-medium", "Claude Opus 5.5 (medium)"),
      cliRow("agy", "claude-opus-5-5-high", "Claude Opus 5.5 (high)"),
    ],
  }));
  if (path === "/api/status") return { pools: [] };
  if (path === "/api/pools/stats") return { ledger: { exists: false }, windows: {} };
  throw new Error("unexpected path: " + path);
};
V2.api.post = async () => { throw new Error("no save in this scenario"); };

const byClass = (root, cls) => walk(root).filter((n) => n.classList && n.classList.contains(cls));
const tick = () => new Promise((r) => setTimeout(r, 30));
// Walk headings and rows in document order, including nested gateway subgroups.
function groupsOf(box) {
  const groups = [];
  let cur = null;
  for (const n of walk(box)) {
    if (n.nodeType !== 1) continue;
    const t = n.textContent;
    if (n.classList.contains("t-pool-cat-group") || n.classList.contains("t-pool-cat-subgroup")) {
      cur = { heading: t, items: [] };
      groups.push(cur);
    } else if (n.classList.contains("t-pool-cat-item")) {
      if (!cur) { cur = { heading: null, items: [] }; groups.push(cur); }
      cur.items.push(n);
    }
  }
  return groups;
}
const keyOf = (n) => n.getAttribute("data-provider") + "/" + n.getAttribute("data-model");
const describe = (groups) => groups.map((g) => ({ heading: g.heading, keys: g.items.map(keyOf) }));

async function scenario() {
  const search = makeEl("input");
  doc.getElementById = (id) => (id === "page-search" ? search : null);
  vm.runInThisContext(fs.readFileSync(process.env.POOLJS_PATH, "utf8"), { filename: process.env.POOLJS_PATH });
  const ctx = {
    params: {}, actions: makeEl("div"), setParams() {}, setFreshness() {}, poll() {},
    toast() {}, announce() {}, confirm: async () => true,
  };
  const root = makeEl("div");
  registered.mount(root, ctx);
  await tick();
  const c = out.checks;
  const box = walk(root).find((n) => n.id === "t-pool-catalog");
  const countEl = walk(root).find((n) => n.id === "t-pool-count");
  c.has_catalog_box = Boolean(box && countEl);

  const snapshot = () => ({ groups: describe(groupsOf(box)), count: countEl.textContent });
  const setQuery = (q) => { search.value = q; search.fire("input"); };

  // unfiltered
  const groups = groupsOf(box);
  c.groups = describe(groups);
  c.count = countEl.textContent;
  c.bench_elements = byClass(root, "t-pool-bench").length + byClass(root, "t-pool-bench-cap").length;
  c.scores_text_present = root.textContent.includes("Scores:");
  c.rows = {};
  groups.forEach((g) => {
    for (const n of g.items) {
      let drag = null;
      n.fire("dragstart", { dataTransfer: { setData: (_, data) => { drag = JSON.parse(data); } } });
      c.rows[keyOf(n)] = {
        group: g.heading,
        denied: n.classList.contains("denied"),
        drag,
        has_add: byClass(n, "t-pool-cat-add").length,
        draggable: n.getAttribute("draggable"),
        tags: byClass(n, "t-pool-tag").map((t) => t.textContent).filter((t) => t !== "boss only"),
        tiers: (byClass(n, "t-pool-cat-tiers")[0] || {}).textContent || null,
        title: n.getAttribute("title") || "",
      };
    }
  });
  walk(root).find((n) => n.dataset?.defaultCli === "pi").fire("click");
  const piRow = groupsOf(box).flatMap((g) => g.items).find((n) => keyOf(n) === "a/claude-opus-5-5");
  c.pi_tags = byClass(piRow, "t-pool-tag").map((t) => t.textContent);
  walk(root).find((n) => n.dataset?.defaultCli === "maki").fire("click");
  // the section wrapper planned for the general groups
  const hAncestors = (txt) => {
    const h = walk(box).find((n) => n.nodeType === 1 && n.textContent === txt && !n.children.some((k) => k.textContent === txt));
    const chain = []; for (let p = h; p; p = p.parent) chain.push(p);
    return chain.some((p) => p.classList && p.classList.contains("t-pool-cat-section"));
  };
  c.pool_heading_in_section = groups.length ? hAncestors(groups[0].heading) : null;
  c.boss_heading_in_section = groups.length ? hAncestors(groups[groups.length - 1].heading) : null;

  // page filter
  setQuery("gpt-oss"); c.q_gptoss = snapshot();
  setQuery("claude"); c.q_claude = snapshot();
  setQuery("blocked"); c.q_blocked = snapshot();
  setQuery("zzz-no-such-model"); c.q_none = snapshot();
  c.q_none_empty_state = box.textContent.includes("No models match");
  setQuery(""); c.q_cleared = snapshot();
}
scenario().catch((e) => out.errors.push("scenario: " + (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e))))
  .then(() => process.stdout.write(JSON.stringify(out), () => process.exit(0)));
"""

@unittest.skipUnless(shutil.which("node"), "node is not on PATH")
class TestV2PoolCards(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        env = dict(os.environ, APPJS_PATH=str(APP_JS), POOLJS_PATH=str(POOL_JS))
        proc = subprocess.run(["node", "-e", HARNESS_POOL_JS], capture_output=True, text=True, env=env, timeout=30)
        try:
            cls.result = json.loads(proc.stdout)
        except json.JSONDecodeError:
            raise AssertionError(f"node harness produced no JSON (exit {proc.returncode})\n{proc.stderr}\n{proc.stdout}")
        cls.c = cls.result["checks"]

    def test_no_js_errors(self) -> None:
        self.assertEqual(self.result["errors"], [])

    def test_job_cards_carry_chips_and_ordered_base_models_without_effort_selects(self) -> None:
        self.assertEqual(self.c.get("card_titles"), ["rca", "art", "empty-card"])
        self.assertEqual(self.c.get("rca_chips"), ["rca", "flaky-test"])
        self.assertEqual(self.c.get("rca_models"), ["agy/claude-opus-5-5", "a/gpt-6-astra[1m]"])
        self.assertEqual(self.c.get("rca_ord"), ["1.", "2."])
        self.assertTrue(self.c.get("empty_card_text"), self.c)
        self.assertTrue(self.c.get("no_per_row_effort_anywhere"), self.c)
        self.assertIn("Effort is set per task in the spec", self.c.get("pinned_subcap") or "")
        self.assertIn("agy tiers: low · medium", " | ".join(self.c.get("pinned_agy_tiers") or []))
        self.assertTrue(self.c.get("clean_at_start"), self.c)

    def test_fast_validates_agy_effort_tiers_and_normal_pool_is_gone(self) -> None:
        self.assertTrue(self.c.get("no_weight_in_fast"), self.c)
        self.assertTrue(self.c.get("no_normal_pool"), self.c)
        self.assertIn("Every task from this pool runs at this effort", self.c.get("fast_subcap") or "")
        self.assertEqual(self.c.get("fast_effort_initial"), "low")
        self.assertIn("1 model has no high tier", self.c.get("fast_high_head_err") or "")
        self.assertEqual(self.c.get("fast_high_row_errs"), ["■agy has no gemini-4-argon-high"])
        self.assertTrue(self.c.get("save_disabled_at_high"), self.c)
        self.assertIn("1 model has no high tier", self.c.get("save_reason_at_high") or "")
        self.assertTrue(self.c.get("save_enabled_at_med"), self.c)
        self.assertIn("agy has no gemini-3.8-flash-medium", self.c.get("fast_missing_tier_refusal") or "")
        self.assertTrue(self.c.get("priority_line").startswith("Priority: pinned"), self.c)
        self.assertEqual(self.c.get("mode_ticks"), ["fast=1", "pinned=1"])
        self.assertTrue(self.c.get("pinned_tick_disabled_initially"), self.c)
        css = POOL_CSS.read_text(encoding="utf-8")
        self.assertIn(".t-pool-pools {\n  grid-area: pools;\n  display: grid;\n  grid-template-columns: minmax(0, 1fr);", css)

    def test_catalog_collapses_variants_to_base_with_tiers_and_shows_no_benchlm_scores(self) -> None:
        # pooled models now lead the catalog, so the order inside the list is covered by TestV2PoolCatalogGrouping;
        # here only the set of rows, the pooled-first split and the per-model tier lists are pinned.
        pooled = {"glm-5.3-flash", "gpt-6-astra[1m]", "claude-opus-5-5", "gemini-4-argon",
                  "muse-wonder-1.0"}
        models = self.c.get("cat_models") or []
        self.assertEqual(len(models), len(set(models)), models)
        self.assertEqual(set(models), pooled | {"gemini-3.8-flash", "gpt-6-sol[1m]"})
        self.assertEqual(set(models[:len(pooled)]), pooled, models)
        self.assertEqual(set(models[len(pooled):]), {"gemini-3.8-flash", "gpt-6-sol[1m]"})
        self.assertEqual(self.c.get("cat_tier_map"), {
            "claude-opus-5-5": "low · medium · high",
            "gemini-3.8-flash": "low",
            "gemini-4-argon": "low · medium",
            "muse-wonder-1.0": "low · medium · high",
        })
        # a mock config still carrying a benchmarks payload must render no score line or caption in the catalog
        self.assertEqual(self.c.get("bench_elements"), 0, self.c)
        self.assertFalse(self.c.get("scores_text_present"), self.c)

    def test_keyboard_reorder_keeps_the_draft_through_a_refresh(self) -> None:
        self.assertEqual(self.c.get("rca_after_move"), ["a/gpt-6-astra[1m]", "agy/claude-opus-5-5"])
        self.assertTrue(self.c.get("dirty_after_move"), self.c)
        self.assertEqual(self.c.get("rca_after_refresh"), ["a/gpt-6-astra[1m]", "agy/claude-opus-5-5"])

    def test_add_card_with_two_names_and_an_inline_duplicate_error(self) -> None:
        self.assertTrue(self.c.get("snippet_exists"), self.c)
        self.assertEqual(self.c.get("snippet_chips"), ["snippet-code", "pseudo-code"])
        self.assertIn("rca", self.c.get("dup_msg"))
        self.assertEqual(self.c.get("dup_invalid"), "true")

    def test_dropping_variant_stores_base_and_second_variant_is_refused_inline(self) -> None:
        self.assertEqual(self.c.get("snippet_models"), ["agy/gemini-4-argon"])
        self.assertEqual(self.c.get("empty_models"), ["a/gpt-6-sol[1m]"])
        self.assertEqual(self.c.get("snippet_models_after_dup"), ["agy/gemini-4-argon"])
        self.assertIn("gemini-4-argon is already in this card", self.c.get("snippet_dup_refusal") or "")

    def test_a_name_chip_moves_between_cards_and_its_description_is_editable(self) -> None:
        chips = self.c.get("chips_after_move") or {}
        self.assertEqual(chips.get("art"), ["art-vfx", "flaky-test"])
        self.assertEqual(chips.get("rca"), ["rca"])
        desc = self.c.get("name_desc") or ""
        self.assertTrue(desc.startswith("edited description|"), self.c)
        self.assertIn("rca", desc)

    def test_default_job_default_boss_jev_privacy_and_locked_pinned_tick(self) -> None:
        options = self.c.get("default_options") or []
        self.assertIn(":None — tasks without a job fail", options)
        self.assertTrue(any(str(o).startswith("art-vfx:") for o in options), self.c)
        self.assertEqual(self.c.get("default_groups"), ["rca", "art", "snippet"])
        self.assertEqual(self.c.get("default_value"), "art-vfx")
        self.assertEqual(self.c.get("default_boss_selects"), 0)
        self.assertEqual(self.c.get("default_pinned_links"), ["Default Pinned → Agents & Mail"])
        privacy = self.c.get("jev_privacy") or ""
        self.assertIn("configured decision model", privacy)
        self.assertIn("first 500 characters", privacy)
        self.assertIn("If the decision model is unavailable", self.c.get("jev_fallback") or "")
        warns = self.c.get("jev_bare_warn") or []
        self.assertTrue(warns and all("Decision model sees only the name" in w for w in warns), self.c)
        self.assertEqual(self.c.get("after_untick_fast"), ["fast=0", "pinned=1"])
        self.assertTrue(self.c.get("pinned_tick_disabled"), self.c)
        self.assertEqual(self.c.get("after_untick_pinned"), ["fast=0", "pinned=1"])

    def test_one_save_body_carries_everything_without_per_entry_efforts(self) -> None:
        body = self.c.get("save_body")
        self.assertIsNotNone(body, self.c)
        self.assertEqual(body["base_hash"], "h1")
        self.assertEqual(body["fast_effort"], "medium")
        self.assertNotIn("normal", body)
        self.assertNotIn("normal_effort", body)
        self.assertEqual(body["enabled"], ["pinned"])
        self.assertEqual(sorted(body["pinned"]), ["cards", "default_boss", "default_job", "jev"])
        titles = [c.get("title") for c in body["pinned"]["cards"]]
        self.assertIn("snippet", titles)
        self.assertEqual(body["pinned"]["default_job"], "art-vfx")
        self.assertEqual(body["pinned"]["default_boss"], "rca")  # kept from disk; edited on #/agents
        self.assertIs(body["pinned"]["jev"], True)
        snippet = next(c for c in body["pinned"]["cards"] if c.get("title") == "snippet")
        self.assertEqual([n["name"] for n in snippet["names"]], ["snippet-code", "pseudo-code"])
        self.assertEqual(snippet["models"], [{"provider": "agy", "model": "gemini-4-argon"}])
        for entry in body["fast"]:
            self.assertNotIn("effort", entry)
        self.assertTrue(self.c.get("clean_after_save"), self.c)
        clean, errors = srv.validate_pinned_cards(body["pinned"])
        self.assertEqual(errors, [])
        self.assertEqual(clean["jev"], True)
        self.assertEqual(clean["default_boss"], "rca")
        _, enabled_errors = srv.validate_enabled(body["enabled"])
        self.assertEqual(enabled_errors, [])


@unittest.skipUnless(shutil.which("node"), "node is not on PATH")
class TestV2PoolCatalogGrouping(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        env = dict(os.environ, APPJS_PATH=str(APP_JS), POOLJS_PATH=str(POOL_JS))
        proc = subprocess.run(["node", "-e", HARNESS_CATALOG_JS], capture_output=True, text=True, env=env, timeout=30)
        if proc.returncode:
            raise AssertionError(f"node harness exited {proc.returncode}\n{proc.stderr}\n{proc.stdout}")
        cls.result = json.loads(proc.stdout)
        cls.c = cls.result["checks"]

    def test_no_js_errors(self) -> None:
        self.assertEqual(self.result["errors"], [])
        self.assertTrue(self.c["has_catalog_box"])

    def test_all_pooled_workers_lead_once_with_metadata_and_controls(self) -> None:
        groups = self.c["groups"]
        self.assertEqual(groups[0], {"heading": "In a pool · 7", "keys": [
            "a/claude-opus-5-5", "agy/claude-opus-5-5", "agy/gemini-4-argon", "a/glm-5.3-flash",
            "a/gpt-6-sol[1m]", "a/gpt-oss-120b", "agy/gpt-oss-120b",
        ]})
        keys = [key for group in groups for key in group["keys"]]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(len(keys), 15)
        self.assertTrue(self.c["pool_heading_in_section"])
        rows = self.c["rows"]
        self.assertEqual(rows["a/gpt-6-sol[1m]"]["tags"], ["fast"])
        self.assertEqual(rows["agy/gemini-4-argon"]["tags"], ["fast", "pinned 2"])
        self.assertEqual(rows["agy/gemini-4-argon"]["tiers"], "low · medium")
        self.assertIn("Gemini 4 Argon", rows["agy/gemini-4-argon"]["title"])
        self.assertEqual(rows["agy/claude-opus-5-5"]["tiers"], "low · medium · high")
        for key in groups[0]["keys"]:
            self.assertEqual(rows[key]["has_add"], 1, key)
            self.assertEqual(rows[key]["draggable"], "true", key)
            self.assertFalse(rows[key]["denied"], key)
            provider, model = key.split("/", 1)
            self.assertEqual(rows[key]["drag"], {"src": "catalog", "provider": provider, "model": model})
        self.assertEqual(self.c["count"], "15 models · 12 swarm workers · 3 boss only")

    def test_boss_only_rows_are_last_even_when_pooled(self) -> None:
        groups = self.c["groups"]
        boss = groups[-1]
        self.assertEqual(boss["heading"], "Boss only · 3 (not a swarm worker)")
        expected = {"a/blocked-model-1", "anthropic/claude-fable-5-1", "anthropic/claude-opus-5-6"}
        self.assertEqual(set(boss["keys"]), expected)
        self.assertTrue(self.c["boss_heading_in_section"])
        for group in groups[:-1]:
            self.assertFalse(expected.intersection(group["keys"]), group)
        for key in expected:
            self.assertEqual(self.c["rows"][key]["has_add"], 0, key)
            self.assertIsNone(self.c["rows"][key]["draggable"], key)
            self.assertIsNone(self.c["rows"][key]["drag"], key)
            self.assertTrue(self.c["rows"][key]["denied"], key)
        self.assertEqual(self.c["rows"]["a/claude-opus-5-5"]["tags"], ["fast", "pinned"])
        self.assertEqual(self.c["pi_tags"], ["fast", "pinned"])

    def test_no_boss_only_section_or_count_when_catalog_has_no_unusable_entries(self) -> None:
        env = dict(os.environ, APPJS_PATH=str(APP_JS), POOLJS_PATH=str(POOL_JS), NO_BOSS="1")
        proc = subprocess.run(["node", "-e", HARNESS_CATALOG_JS], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["errors"], [])
        c = result["checks"]
        self.assertFalse([g for g in c["groups"] if g["heading"].startswith("Boss only")])
        self.assertIn("swarm workers", c["count"])
        self.assertNotIn("boss only", c["count"])

    def test_page_filter_applies_to_pooled_and_boss_sections_and_counts(self) -> None:
        filtered = self.c["q_gptoss"]
        self.assertEqual(filtered["groups"], [{"heading": "In a pool · 2", "keys": [
            "a/gpt-oss-120b", "agy/gpt-oss-120b",
        ]}])
        self.assertEqual(filtered["count"], '2 shown · 15 models · 12 swarm workers · 3 boss only · filter “gpt-oss”')
        self.assertEqual(self.c["q_claude"]["groups"][0]["keys"], ["a/claude-opus-5-5", "agy/claude-opus-5-5"])
        self.assertEqual(self.c["q_claude"]["groups"][-1]["heading"], "Boss only · 2 (not a swarm worker)")
        self.assertEqual(self.c["q_blocked"]["groups"], [{
            "heading": "Boss only · 1 (not a swarm worker)", "keys": ["a/blocked-model-1"],
        }])
        self.assertEqual(self.c["q_none"]["groups"], [])
        self.assertTrue(self.c["q_none"]["count"].startswith("0 shown · 15 models"))
        self.assertTrue(self.c["q_none_empty_state"])
        self.assertEqual(self.c["q_cleared"], {"groups": self.c["groups"], "count": self.c["count"]})

    def test_served_benchmarks_do_not_render(self) -> None:
        self.assertEqual(self.c["bench_elements"], 0)
        self.assertFalse(self.c["scores_text_present"])


if __name__ == "__main__":
    unittest.main()
