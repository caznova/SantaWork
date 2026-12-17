"""Jev job-category helper (mods/claude-mod/scripts/jev_job_pick.py) and the jev_choice.py refactor it relies on.

- jev_choice.pick() must send byte-for-byte the request it sent before choose() existed (the skill resolver's
  JIT path), so the expected body below is spelled out literally, not rebuilt from the module's constants.
- the helper takes the configured route first (OpenCode Free: https://opencode.ai/zen/v1/systemone, jev-1.13-free,
  by default) and falls back to direct TypeSafe (jev-latest) on any failure. Tests inject fake transports/keys or a
  fake jev_choice.py: no test reaches OpenCode, 9router or TypeSafe.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "mods/claude-mod" / "scripts" / "jev_job_pick.py"
JEV_CHOICE = ROOT / "services" / "skill-resolver" / "app" / "multi_client_resolver" / "jev_choice.py"


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


jev = load("test_jev_choice_mod", JEV_CHOICE)
helper = load("test_jev_job_pick_mod", HELPER)

KEY = "sk-test-not-a-real-key"
NR_KEY = "sk-9router-test-not-a-real-key"
TS_KEY = "sk-typesafe-test-not-a-real-key"


class FakeTransport:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def __call__(self, url, body, headers, timeout_s):
        self.calls.append({"url": url, "body": body, "headers": dict(headers), "timeout_s": timeout_s})
        if isinstance(self.response, Exception):
            raise self.response
        return self.response(json.loads(body)) if callable(self.response) else self.response


class PickBodyUnchanged(unittest.TestCase):
    def test_pick_request_body_is_byte_identical(self) -> None:
        t = FakeTransport({"answers": {"skill": {"choice": "webapp-git-vm-deploy",
                                                  "probabilities": {"webapp-git-vm-deploy": 0.8}}}})
        sel = jev.JevChoiceSelector(KEY, transport=t, max_desc_chars=20)
        res = sel.pick("deploy webapp ขึ้น VM ด้วย git", {"webapp-git-vm-deploy": "Deploy   webapp to a VM over git, long text",
                                                         "github-pr": "Open a PR"})
        self.assertEqual((res.skill_id, res.probability, res.choice), ("webapp-git-vm-deploy", 0.8, "webapp-git-vm-deploy"))
        # the pre-refactor body, written out literally (QUESTION / NO_SKILL_CRITERION wording included)
        expected = json.dumps({
            "state": {"user_message": "deploy webapp ขึ้น VM ด้วย git"},
            "model": "jev-latest",
            "questions": {"skill": {
                "type": "choice",
                "instructions": ("An AI coding assistant receives `user_message`. Which skill's instructions would "
                                 "it need to read to handle this message well?"),
                "criteria": {
                    "webapp-git-vm-deploy": "Deploy webapp to a V…",
                    "github-pr": "Open a PR",
                    "none_of_these": ("No listed skill is specifically needed; the message is chit-chat, general "
                                      "coding, or about something none of the skills cover."),
                }}},
        }).encode("utf-8")
        self.assertEqual(t.calls[0]["body"], expected)
        self.assertEqual(t.calls[0]["headers"], {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"})
        self.assertEqual(t.calls[0]["url"], "https://api.typesafe.ai/v1/systemone")

    def test_pick_keeps_its_none_and_guard_behaviour(self) -> None:
        none = FakeTransport({"answers": {"skill": {"choice": "none_of_these", "probabilities": {"none_of_these": 0.7}}}})
        self.assertEqual(jev.JevChoiceSelector(KEY, transport=none).pick("hi", {"a": "x"}), jev.JevPick(None, 0.7))
        self.assertEqual(jev.JevChoiceSelector(KEY, transport=none).pick("hi", {}), jev.JevPick(None, 1.0))
        with self.assertRaisesRegex(jev.JevUnavailable, "skill_id_collides_with_no_skill_option"):
            jev.JevChoiceSelector(KEY, transport=none).pick("hi", {"none_of_these": "x"})
        self.assertNotIn(KEY, repr(jev.JevChoiceSelector(KEY, transport=none)))

    def test_lookup_key_needs_no_server_config_and_keeps_the_order(self) -> None:
        seen = []
        orig = (jev.keychain_key, jev.file_key, os.environ.get("TYPESAFE_API_KEY"))
        try:
            jev.keychain_key = lambda s: seen.append(("keychain", s)) or None
            jev.file_key = lambda p: seen.append(("file", p)) or "from-file"
            os.environ.pop("TYPESAFE_API_KEY", None)
            self.assertEqual(jev.lookup_key(), "from-file")
            self.assertEqual(seen, [("keychain", "typesafe"), ("file", "~/.santaclaude/typesafe.key")])
            os.environ["TYPESAFE_API_KEY"] = " from-env "
            seen.clear()
            self.assertEqual(jev.lookup_key(), "from-env")
            self.assertEqual(seen, [])  # env wins before the Keychain is even asked
        finally:
            jev.keychain_key, jev.file_key = orig[0], orig[1]
            if orig[2] is None:
                os.environ.pop("TYPESAFE_API_KEY", None)
            else:
                os.environ["TYPESAFE_API_KEY"] = orig[2]


OPTIONS = {"rca": "Find the root cause", "review": "Code review of a diff", "general": "Anything else"}
STATE = "task title: t\ntask prompt (first 500 characters): fix it\nsuggested job: review"


class HelperContract(unittest.TestCase):
    def pick(self, nr_response, ts_response=None, payload=None, nr_key=NR_KEY, ts_key=TS_KEY, nr_endpoint=None):
        nr_t = FakeTransport(nr_response)
        ts_t = FakeTransport(ts_response if ts_response is not None else jev.JevUnavailable("ts_not_expected"))
        out = helper.run(
            payload or {"state_text": STATE, "options": OPTIONS, "timeout_s": 4},
            jev=jev,
            ninerouter_key=nr_key,
            ninerouter_endpoint=nr_endpoint,
            ninerouter_transport=nr_t,
            typesafe_key=ts_key,
            typesafe_transport=ts_t,
        )
        return out, nr_t, ts_t

    def test_ninerouter_success_does_not_call_typesafe_and_egress_is_state_plus_options_only(self) -> None:
        out, nr_t, ts_t = self.pick(
            {"answers": {"job": {"choice": "rca", "probabilities": {"rca": 0.91, "review": 0.05}}}},
            nr_endpoint="http://198.51.100.10:20128/v1",
        )
        self.assertEqual(set(out), {"job", "probability", "ms", "route"})
        self.assertEqual((out["job"], out["probability"], out["route"]), ("rca", 0.91, "9router"))
        self.assertIsInstance(out["ms"], int)
        self.assertEqual(len(nr_t.calls), 1)
        self.assertEqual(ts_t.calls, [])
        self.assertEqual(nr_t.calls[0]["url"], "http://198.51.100.10:20128/v1/systemone")
        self.assertEqual(nr_t.calls[0]["headers"], {"Authorization": f"Bearer {NR_KEY}", "Content-Type": "application/json"})
        body = json.loads(nr_t.calls[0]["body"])
        self.assertEqual(body["state"], {"task": STATE})
        self.assertEqual(body["model"], "oc/jev-1.13-free")
        q = body["questions"]["job"]
        self.assertEqual(q["type"], "choice")
        self.assertEqual(list(q["criteria"]), ["rca", "review", "general", "none_of_these"])
        self.assertEqual(q["criteria"]["rca"], "Find the root cause")
        self.assertEqual(set(body), {"state", "model", "questions"})
        self.assertEqual(nr_t.calls[0]["timeout_s"], 4.0)
        self.assertNotIn(NR_KEY, json.dumps(out))
        self.assertNotIn(TS_KEY, json.dumps(out))

    def test_ninerouter_probability_null_when_gateway_gives_none(self) -> None:
        for ans in [{"choice": "rca"}, {"choice": "rca", "probabilities": None}, {"choice": "rca", "probabilities": {}}]:
            out, _, ts_t = self.pick({"answers": {"job": ans}})
            self.assertEqual((out["job"], out["probability"], out["route"]), ("rca", None, "9router"))
            self.assertEqual(ts_t.calls, [])

    def test_none_answer_is_null_job(self) -> None:
        out, _, ts_t = self.pick({"answers": {"job": {"choice": "none_of_these", "probabilities": {"none_of_these": 0.6}}}})
        self.assertEqual((out["job"], out["probability"], out["route"]), (None, 0.6, "9router"))
        self.assertEqual(ts_t.calls, [])

    def test_ninerouter_failure_falls_back_to_typesafe(self) -> None:
        ts_ok = {"answers": {"job": {"choice": "review", "probabilities": {"review": 0.88}}}}
        cases = [
            (jev.JevUnavailable("transport_URLError"), "transport_URLError"),
            (jev.JevUnavailable("http_503"), "http_503"),
            (jev.JevUnavailable("http_404"), "http_404"),
            (jev.JevUnavailable("transport_TimeoutError"), "transport_TimeoutError"),
            ({"answers": {}}, "malformed_response"),
            ({"answers": {"job": {"choice": "deploy", "probabilities": {"deploy": 1.0}}}}, "choice_outside_options"),
            ({"answers": {"job": {"choice": "deploy"}}}, "choice_outside_options"),
        ]
        for nr_response, expected_nr_err in cases:
            out, nr_t, ts_t = self.pick(nr_response, ts_response=ts_ok)
            self.assertEqual(out["job"], "review")
            self.assertEqual(out["probability"], 0.88)
            self.assertEqual(out["route"], "typesafe")
            self.assertEqual(out["ninerouter_error"], expected_nr_err)
            self.assertEqual(len(nr_t.calls), 1)
            self.assertEqual(len(ts_t.calls), 1)
            self.assertEqual(ts_t.calls[0]["url"], "https://api.typesafe.ai/v1/systemone")
            self.assertEqual(json.loads(ts_t.calls[0]["body"])["model"], "jev-latest")
            self.assertEqual(ts_t.calls[0]["headers"]["Authorization"], f"Bearer {TS_KEY}")
            self.assertNotIn(NR_KEY, json.dumps(out))
            self.assertNotIn(TS_KEY, json.dumps(out))

        # missing 9router key also falls back cleanly to TypeSafe without calling 9router transport
        out, nr_t, ts_t = self.pick(ts_ok, ts_response=ts_ok, nr_key="")
        self.assertEqual((out["job"], out["route"], out["ninerouter_error"]), ("review", "typesafe", "no_key"))
        self.assertEqual(nr_t.calls, [])
        self.assertEqual(len(ts_t.calls), 1)

    def test_both_fail_maps_to_short_error_and_records_ninerouter_reason(self) -> None:
        cases = [
            (jev.JevUnavailable("http_401"), "http_401"),
            (jev.JevUnavailable("transport_TimeoutError"), "transport_TimeoutError"),
            ({"answers": {}}, "malformed_response"),
            ({"answers": {"job": {"choice": "deploy", "probabilities": {"deploy": 1.0}}}}, "choice_outside_options"),
        ]
        for ts_response, ts_reason in cases:
            out, nr_t, ts_t = self.pick(jev.JevUnavailable("http_503"), ts_response=ts_response)
            self.assertEqual(out, {"error": ts_reason, "ninerouter_error": "http_503"})
            self.assertEqual((len(nr_t.calls), len(ts_t.calls)), (1, 1))
            self.assertNotIn(NR_KEY, json.dumps(out))
            self.assertNotIn(TS_KEY, json.dumps(out))

    def test_no_key_and_bad_input_never_call_jev(self) -> None:
        out, nr_t, ts_t = self.pick({"answers": {}}, ts_response={"answers": {}}, nr_key="", ts_key="")
        self.assertEqual((out, nr_t.calls, ts_t.calls), ({"error": "no_key", "ninerouter_error": "no_key"}, [], []))
        for bad in [None, {"state_text": 1, "options": OPTIONS}, {"state_text": "x", "options": {}},
                    {"state_text": "x", "options": {"rca": 3}}, {"state_text": "x", "options": OPTIONS, "timeout_s": "soon"}]:
            nr_t = FakeTransport({"answers": {}})
            ts_t = FakeTransport({"answers": {}})
            self.assertEqual(
                helper.run(bad, jev=jev, ninerouter_key=NR_KEY, ninerouter_transport=nr_t,
                           typesafe_key=TS_KEY, typesafe_transport=ts_t),
                {"error": "bad_input"},
            )
            self.assertEqual((nr_t.calls, ts_t.calls), ([], []))

    def test_a_job_named_like_the_none_option_is_unavailable_not_a_crash(self) -> None:
        out, nr_t, ts_t = self.pick({"answers": {}}, payload={"state_text": "x", "options": {"none_of_these": "x"}})
        self.assertEqual(out, {"error": "option_collides_with_none_option"})
        self.assertEqual((nr_t.calls, ts_t.calls), ([], []))

    def test_state_text_is_capped(self) -> None:
        _, nr_t, _ = self.pick(
            {"answers": {"job": {"choice": "rca", "probabilities": {"rca": 1}}}},
            payload={"state_text": "y" * 5000, "options": OPTIONS},
        )
        self.assertEqual(len(json.loads(nr_t.calls[0]["body"])["state"]["task"]), helper.MAX_STATE_CHARS)

    def test_lookup_ninerouter_reads_claude_settings_then_keychain_and_ignores_desktop_anthropic_url(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            settings = Path(d, "settings.json")
            settings.write_text(json.dumps({
                "env": {
                    "ANTHROPIC_BASE_URL": "http://198.51.100.10:20128/v1/",
                    "ANTHROPIC_AUTH_TOKEN": " from-settings ",
                }
            }))
            orig_kc = helper.ninerouter_keychain_key
            orig_env = (os.environ.get("ANTHROPIC_BASE_URL"), os.environ.get("ANTHROPIC_AUTH_TOKEN"))
            try:
                kc_calls = []
                helper.ninerouter_keychain_key = lambda *a, **kw: kc_calls.append(1) or "from-keychain"
                ep, k = helper.lookup_ninerouter(settings)
                self.assertEqual((ep, k, kc_calls), ("http://198.51.100.10:20128/v1/systemone", "from-settings", []))

                # settings.json without token -> falls back to Keychain `ninerouter`
                settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://198.51.100.10:20128"}}))
                ep, k = helper.lookup_ninerouter(settings)
                self.assertEqual((ep, k, len(kc_calls)), ("http://198.51.100.10:20128/v1/systemone", "from-keychain", 1))

                # missing settings.json + Claude Desktop ANTHROPIC_BASE_URL=https://api.anthropic.com -> ignored, uses default + Keychain
                os.environ["ANTHROPIC_BASE_URL"] = "https://api.anthropic.com"
                os.environ["ANTHROPIC_AUTH_TOKEN"] = "desktop-session-token"
                ep, k = helper.lookup_ninerouter(Path(d, "missing.json"))
                self.assertEqual((ep, k), ("http://127.0.0.1:20128/v1/systemone", "from-keychain"))
            finally:
                helper.ninerouter_keychain_key = orig_kc
                for name, val in zip(("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"), orig_env):
                    if val is None:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = val

    def test_main_reads_stdin_and_writes_one_json_line(self) -> None:
        out = io.StringIO()
        self.assertEqual(helper.main(io.StringIO("not json"), out), 0)
        self.assertEqual(json.loads(out.getvalue()), {"error": "bad_input"})


FAKE_JEV_CHOICE = '''
SYSTEM_CA_FILE = "/nonexistent"
class JevUnavailable(Exception):
    pass
class _Pick:
    def __init__(self, choice, p):
        self.choice, self.probability = choice, p
def lookup_ninerouter():
    return "http://127.0.0.1:20128/v1/systemone", "fake-nr-key"
def lookup_key(**kw):
    return "fake-ts-key"
class JevChoiceSelector:
    def __init__(self, key, *, endpoint="https://api.typesafe.ai/v1/systemone", model="jev-latest", **kw):
        assert key in ("fake-nr-key", "fake-ts-key", "public")
        self.endpoint = endpoint
        self.model = model
    def choose(self, state, qid, instructions, options, none_option):
        import json, os
        seen_path = os.environ["FAKE_JEV_SEEN"]
        prev = json.loads(open(seen_path).read()) if os.path.exists(seen_path) else []
        prev.append({"endpoint": self.endpoint, "model": self.model, "state": state,
                     "qid": qid, "options": options, "none": list(none_option)})
        with open(seen_path, "w") as f:
            json.dump(prev, f)
        task_text = state["task"]
        primary = self.endpoint != "https://api.typesafe.ai/v1/systemone"  # anything but the TypeSafe fallback
        if "nr_fail" in task_text and primary:
            raise JevUnavailable("http_503")
        if "boom" in task_text:
            raise JevUnavailable("http_503" if primary else "http_502")
        return _Pick(sorted(options)[0], 0.75)
'''


class ConfiguredRoute(unittest.TestCase):
    """No injected keys/transports: the route comes from the SantaWork config, OpenCode Free by default."""

    def setUp(self) -> None:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        patcher = mock.patch.dict(os.environ, {"SANTAWORK_HOME": d.name, "SANTAWORK_CONFIG": str(Path(d.name, "config.json"))})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("OPENCODE_API_KEY", None)  # put back by patcher.stop
        os.environ.pop("TYPESAFE_API_KEY", None)  # never let a test resolve the developer's real TypeSafe key
        self.dir = Path(d.name)

    def run_configured(self, config=None, results=None) -> tuple:
        """helper.run() with the real jev_choice module and _pick_once replaced by a recorder: (out, per-call kwargs)."""
        if config is not None:
            Path(self.dir, "config.json").write_text(json.dumps(config))
        calls, results = [], list(results or [(("rca", 0.9, 1), None)])

        def fake_pick(jev_mod, state_text, options, timeout_s, **kw):
            calls.append(kw)
            return results.pop(0) if len(results) > 1 else results[0]
        with mock.patch.object(helper, "_pick_once", fake_pick), \
                mock.patch.object(jev, "lookup_key", lambda **kw: "fake-ts-key"), \
                mock.patch.object(helper, "lookup_ninerouter", lambda: ("http://127.0.0.1:20128/v1/systemone", "fake-nr-key")):
            out = helper.run({"state_text": STATE, "options": OPTIONS, "timeout_s": 4}, jev=jev)
        return out, calls

    def test_default_route_is_opencode_free_with_the_public_key(self) -> None:
        out, calls = self.run_configured()
        self.assertEqual(out, {"job": "rca", "probability": 0.9, "ms": 1, "route": "opencode"})
        self.assertEqual([(c["endpoint"], c["model"], c["key"]) for c in calls],
                         [("https://opencode.ai/zen/v1/systemone", "jev-1.13-free", "public")])
        self.assertNotIn("fake-", json.dumps(out))

    def test_configured_gemini_uses_decisions_protocol(self) -> None:
        (self.dir / "config.json").write_text(json.dumps({"jev": {"provider": "gemini"}}))
        (self.dir / "provider-secrets.json").write_text(
            json.dumps({"providers": {"gemini_decision": {"api_key": KEY}}}))
        body = {"answers": {"job": {"choice": "rca", "probabilities": {"rca": 0.94}}}}
        with mock.patch.object(helper.urllib.request, "urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(body).encode()
            out = helper.run({"state_text": STATE, "options": OPTIONS}, jev=jev, clock=lambda: 0)
        self.assertEqual(out, {"job": "rca", "probability": 0.94, "ms": 0, "route": "gemini"})
        req = urlopen.call_args.args[0]
        self.assertEqual(req.full_url, helper.GEMINI_ENDPOINT)
        self.assertEqual(req.get_header("X-goog-api-key"), KEY)
        self.assertEqual(json.loads(req.data)["questions"]["job"]["criteria"],
                         {**OPTIONS, helper.NONE_ID: helper.NONE_CRITERION})
        self.assertNotIn(KEY, json.dumps(out))

    def test_vercel_is_a_systemone_route(self) -> None:
        out, calls = self.run_configured({"jev": {"provider": "vercel"}})
        self.assertEqual(out["route"], "vercel")
        self.assertEqual(calls[0]["model"], "typesafe-ai/jev")
        self.assertTrue(calls[0]["endpoint"].endswith("/typesafe/v1/systemone"))

    def test_key_is_provider_secrets_then_env(self) -> None:
        with mock.patch.dict(os.environ, {"OPENCODE_API_KEY": " sk-from-env "}):
            _, calls = self.run_configured()
        self.assertEqual(calls[0]["key"], "sk-from-env")
        Path(self.dir, "provider-secrets.json").write_text(
            json.dumps({"providers": {"jev": {"api_key": "sk-from-secrets"}}}))
        with mock.patch.dict(os.environ, {"OPENCODE_API_KEY": "sk-from-env"}):
            _, calls = self.run_configured()
        self.assertEqual(calls[0]["key"], "sk-from-secrets")

    def test_config_endpoint_and_model_override_the_defaults(self) -> None:
        _, calls = self.run_configured({"jev": {"api_key": "sk-inline", "endpoint": "https://jev.example/v1/systemone", "model": "jev-x"}})
        self.assertEqual((calls[0]["endpoint"], calls[0]["model"]), ("https://jev.example/v1/systemone", "jev-x"))

    def test_configured_9router_route_discovers_endpoint_and_key(self) -> None:
        out, calls = self.run_configured({"jev": {"provider": "9router"}})
        self.assertEqual(out["route"], "9router")
        self.assertEqual((calls[0]["endpoint"], calls[0]["model"], calls[0]["key"]),
                         ("http://127.0.0.1:20128/v1/systemone", "oc/jev-1.13-free", "fake-nr-key"))

    def test_primary_failure_falls_back_to_typesafe(self) -> None:
        out, calls = self.run_configured(results=[(None, "http_503"), (("review", 0.8, 2), None)])
        self.assertEqual(out, {"job": "review", "probability": 0.8, "ms": 2, "route": "typesafe", "ninerouter_error": "http_503"})
        self.assertEqual(["endpoint" in c for c in calls], [True, False])  # the fallback calls TypeSafe's own default
        self.assertEqual(calls[1]["key"], "fake-ts-key")

    def test_typesafe_config_skips_the_primary_and_both_failing_is_an_error(self) -> None:
        out, calls = self.run_configured({"jev": {"provider": "typesafe"}}, results=[(None, "http_502")])
        self.assertEqual((out, len(calls)), ({"error": "http_502"}, 1))

    def test_custom_without_endpoint_is_a_short_error_and_never_calls_jev(self) -> None:
        out, calls = self.run_configured({"jev": {"provider": "custom"}})
        self.assertEqual((out, calls), ({"error": "jev_endpoint_missing"}, []))
        out, calls = self.run_configured({"jev": {"provider": "custom", "endpoint": "https://jev.example/v1/systemone", "model": "m", "api_key": "k"}})
        self.assertEqual(out["route"], "custom")


class HelperProcess(unittest.TestCase):
    """The real script as the runner spawns it, with jev_choice.py swapped via SANTA_JEV_CHOICE_PY (no network)."""

    def spawn(self, payload, config=None):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d, "jev_choice.py")
            fake.write_text(FAKE_JEV_CHOICE)
            seen = Path(d, "seen.json")
            env = {k: v for k, v in os.environ.items() if not k.startswith(("SANTAWORK_", "SANTACLAUDE_", "OPENCODE_"))
                   and k not in ("TYPESAFE_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN")}
            env.update(HOME=d, SANTA_JEV_CHOICE_PY=str(fake), FAKE_JEV_SEEN=str(seen))
            if config is not None:  # the SantaWork config the helper reads ($SANTAWORK_CONFIG)
                Path(d, "config.json").write_text(json.dumps(config))
                env["SANTAWORK_CONFIG"] = str(Path(d, "config.json"))
            r = subprocess.run(["/usr/bin/python3", str(HELPER)], input=json.dumps(payload), capture_output=True,
                               text=True, env=env, timeout=30)
            return r, (json.loads(seen.read_text()) if seen.exists() else None)

    def test_stdin_stdout_contract_via_default_opencode(self) -> None:
        r, seen = self.spawn({"state_text": STATE, "options": OPTIONS, "timeout_s": 4})
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)
        self.assertEqual((out["job"], out["probability"], out["route"]), ("general", 0.75, "opencode"))
        self.assertEqual(seen, [{
            "endpoint": "https://opencode.ai/zen/v1/systemone",
            "model": "jev-1.13-free",
            "state": {"task": STATE},
            "qid": "job",
            "options": OPTIONS,
            "none": ["none_of_these", helper.NONE_CRITERION],
        }])
        self.assertNotIn("fake-nr-key", r.stdout + r.stderr)
        self.assertNotIn("fake-ts-key", r.stdout + r.stderr)

    def test_configured_9router_route_uses_the_discovered_endpoint_and_key(self) -> None:
        r, seen = self.spawn({"state_text": STATE, "options": OPTIONS, "timeout_s": 4}, config={"jev": {"provider": "9router"}})
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)
        self.assertEqual((out["job"], out["route"]), ("general", "9router"))
        self.assertEqual([(c["endpoint"], c["model"]) for c in seen],
                         [("http://127.0.0.1:20128/v1/systemone", "oc/jev-1.13-free")])
        self.assertNotIn("fake-nr-key", r.stdout + r.stderr)

    def test_ninerouter_failure_falls_back_to_typesafe_in_subprocess(self) -> None:
        r, seen = self.spawn({"state_text": "nr_fail", "options": OPTIONS, "timeout_s": 4})
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)
        self.assertEqual(
            (out["job"], out["probability"], out["route"], out["ninerouter_error"]),
            ("general", 0.75, "typesafe", "http_503"),
        )
        self.assertEqual([c["model"] for c in seen], ["jev-1.13-free", "jev-latest"])
        self.assertNotIn("fake-nr-key", r.stdout + r.stderr)
        self.assertNotIn("fake-ts-key", r.stdout + r.stderr)

    def test_unavailable_is_an_error_line_not_a_crash(self) -> None:
        r, seen = self.spawn({"state_text": "boom", "options": OPTIONS})
        self.assertEqual((r.returncode, json.loads(r.stdout)),
                         (0, {"error": "http_502", "ninerouter_error": "http_503"}))
        self.assertEqual(len(seen), 2)


if __name__ == "__main__":
    unittest.main()

