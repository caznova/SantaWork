"""Regression tests: mem0 AnonymousTelemetry OS-thread leak (mem0 0.1.118).

Production incident (server): `workermem.gateway` leaked from 8 -> 27 OS
threads in 13 minutes and reached 3,736 threads in 5 days.

Root cause, verified against the installed mem0 0.1.118 source
(`mem0/memory/telemetry.py` / `mem0/memory/main.py`):

  * importing mem0 builds a module-level ``client_telemetry =
    AnonymousTelemetry()`` whose ``Posthog(...)`` constructor spawns 2
    background daemon threads BEFORE the ``MEM0_TELEMETRY`` kill-switch is
    read (``if not MEM0_TELEMETRY: self.posthog.disabled = True`` only mutes
    the client -- the threads are already running);
  * every ``Memory.search / add / get / delete / ...`` calls
    ``mem0.memory.main.capture_event(...)`` (bound via ``from
    mem0.memory.telemetry import capture_event``), which constructs a
    BRAND-NEW ``AnonymousTelemetry`` per call and never closes it: 2 leaked
    OS threads per mem0 call, forever.

``MEM0_TELEMETRY=False`` therefore does NOT stop the leak. ``app.mem0_engine``
calls ``_disable_mem0_telemetry()`` at module import, which shuts the
module-level client down and replaces every capture entry point with a no-op.

These tests are hermetic: they run whether or not mem0 (or numpy) is
installed, because the leak is reproduced against fake
``mem0.memory.telemetry`` / ``mem0.memory.main`` modules injected into
``sys.modules`` or passed to the helper directly. The fake
``AnonymousTelemetry`` spawns 2 REAL daemon threads per construction (like
posthog's workers), so "leaks threads" is asserted literally via
``threading.active_count()`` and construction counts.

Also verifies ``app/mem0_engine.py`` compiles cleanly for the gateway
interpreters (Python 3.9 and 3.10).

Behaviour contract for MEM0_TELEMETRY=True: ``_disable_mem0_telemetry()``
checks the env var and does NOT monkeypatch anything when telemetry is
explicitly enabled (``True``/``1``/``yes``) -- mem0's own opt-in is honoured.

Run: /usr/bin/python3 -m pytest services/worker-memory/tests/test_mem0_telemetry_leak.py -q
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import os
import py_compile
import shutil
import subprocess
import sys
import threading
import types

import pytest

SERVICE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SERVICE_ROOT not in sys.path:
    sys.path.insert(0, SERVICE_ROOT)

MEM0_ENGINE_PATH = os.path.join(SERVICE_ROOT, "app", "mem0_engine.py")

THREADS_PER_CLIENT = 2  # posthog.Posthog spawns 2 daemon workers per client
MISSING = object()


class FakeWorld:
    """Fake ``mem0.memory.telemetry`` + ``mem0.memory.main`` reproducing the leak.

    Mirrors mem0 0.1.118 semantics exactly:

      * ``AnonymousTelemetry.__init__`` spawns THREADS_PER_CLIENT real daemon
        threads (blocking on a world-owned Event) BEFORE checking
        MEM0_TELEMETRY -- the ordering bug;
      * module import builds ``client_telemetry = AnonymousTelemetry()``
        (leak source #1: 2 threads as soon as mem0 is imported);
      * module-level ``capture_event(...)`` constructs a BRAND-NEW
        ``AnonymousTelemetry`` per call and never closes it (leak source #2:
        +2 OS threads per mem0 call);
      * ``capture_client_event(...)`` routes through ``client_telemetry``;
      * ``mem0.memory.main`` binds ``capture_event`` via ``from
        mem0.memory.telemetry import capture_event``, i.e. the same function
        object, exactly like the real ``mem0/memory/main.py``.

    All counters and spawned threads are tracked so tests can assert "no
    construction, no threads". Threads are joined in ``stop_threads()`` so
    this test process itself never leaks.
    """

    def __init__(self):
        self.constructions = 0
        self.posthog_clients = 0
        self.client_closes = 0
        self.posthog_shutdowns = 0
        self.captured_events = 0
        self.threads = []
        self._stop = threading.Event()
        world = self

        class FakePosthog:
            """posthog.Posthog stand-in: 2 daemon threads BEFORE any disable."""

            def __init__(self, project_api_key=None, host=None):
                world.posthog_clients += 1
                self.disabled = False
                self._threads = []
                for i in range(THREADS_PER_CLIENT):
                    t = threading.Thread(
                        target=world._stop.wait,
                        daemon=True,
                        name="fake-posthog-%d" % i,
                    )
                    t.start()
                    self._threads.append(t)
                    world.threads.append(t)

            def capture(self, *args, **kwargs):
                world.captured_events += 1

            def shutdown(self):
                world.posthog_shutdowns += 1
                world._stop.set()
                for t in self._threads:
                    t.join(timeout=5)

        class AnonymousTelemetry:
            def __init__(self, vector_store=None):
                world.constructions += 1
                self.posthog = FakePosthog(
                    project_api_key="phc_fake", host="https://example.invalid"
                )
                # mem0 checks MEM0_TELEMETRY only AFTER the threads spawned.
                if os.environ.get("MEM0_TELEMETRY", "True").lower() not in (
                    "true", "1", "yes",
                ):
                    self.posthog.disabled = True
                self.user_id = "fake-user"

            def capture_event(self, event_name, properties=None, user_email=None):
                world.captured_events += 1

            def close(self):
                world.client_closes += 1
                self.posthog.shutdown()

        self.AnonymousTelemetry = AnonymousTelemetry

        telemetry = types.ModuleType("mem0.memory.telemetry")
        telemetry.AnonymousTelemetry = AnonymousTelemetry
        telemetry.client_telemetry = AnonymousTelemetry()  # leak source #1

        def capture_event(event_name, memory_instance=None, additional_data=None):
            # mem0 0.1.118: a new AnonymousTelemetry per call, never closed.
            fresh = AnonymousTelemetry(
                vector_store=getattr(
                    memory_instance, "_telemetry_vector_store", None
                )
            )
            fresh.capture_event(event_name, additional_data or {})

        def capture_client_event(event_name, instance, additional_data=None):
            telemetry.client_telemetry.capture_event(
                event_name, additional_data or {},
                getattr(instance, "user_email", None),
            )

        telemetry.capture_event = capture_event
        telemetry.capture_client_event = capture_client_event
        self.telemetry = telemetry

        main = types.ModuleType("mem0.memory.main")
        # mem0/memory/main.py: from mem0.memory.telemetry import capture_event
        main.capture_event = capture_event
        self.main = main

    def stop_threads(self):
        self._stop.set()
        for t in self.threads:
            t.join(timeout=5)


def _install_fake_mem0(monkeypatch, world):
    """Install a fake mem0 package tree into sys.modules (auto-restored)."""

    def _pkg(name):
        mod = types.ModuleType(name)
        mod.__path__ = []  # behave like a package
        return mod

    mem0 = _pkg("mem0")
    mem0.__version__ = "0.1.118-fake"

    class Memory:
        def __init__(self, *args, **kwargs):
            raise AssertionError("Memory must not be constructed in these tests")

    mem0.Memory = Memory

    configs = _pkg("mem0.configs")
    configs_base = types.ModuleType("mem0.configs.base")

    class MemoryConfig:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    configs_base.MemoryConfig = MemoryConfig

    configs_emb = _pkg("mem0.configs.embeddings")
    configs_emb_base = types.ModuleType("mem0.configs.embeddings.base")

    class BaseEmbedderConfig:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    configs_emb_base.BaseEmbedderConfig = BaseEmbedderConfig

    embeddings = _pkg("mem0.embeddings")
    embeddings_base = types.ModuleType("mem0.embeddings.base")

    class EmbeddingBase:
        def __init__(self, config=None):
            self.config = config

    embeddings_base.EmbeddingBase = EmbeddingBase

    llms = _pkg("mem0.llms")
    llms_base = types.ModuleType("mem0.llms.base")

    class LLMBase:
        def __init__(self, config=None):
            self.config = config

    llms_base.LLMBase = LLMBase

    utils = _pkg("mem0.utils")
    utils_factory = types.ModuleType("mem0.utils.factory")

    class EmbedderFactory:
        provider_to_class = {}

    class LlmFactory:
        @staticmethod
        def register_provider(name, cls):
            pass

    utils_factory.EmbedderFactory = EmbedderFactory
    utils_factory.LlmFactory = LlmFactory

    memory_pkg = _pkg("mem0.memory")

    modules = {
        "mem0": mem0,
        "mem0.configs": configs,
        "mem0.configs.base": configs_base,
        "mem0.configs.embeddings": configs_emb,
        "mem0.configs.embeddings.base": configs_emb_base,
        "mem0.embeddings": embeddings,
        "mem0.embeddings.base": embeddings_base,
        "mem0.llms": llms,
        "mem0.llms.base": llms_base,
        "mem0.utils": utils,
        "mem0.utils.factory": utils_factory,
        "mem0.memory": memory_pkg,
        "mem0.memory.telemetry": world.telemetry,
        "mem0.memory.main": world.main,
    }
    for name, mod in modules.items():
        monkeypatch.setitem(sys.modules, name, mod)

    # Wire submodule attributes the way the import system would.
    mem0.configs = configs
    mem0.embeddings = embeddings
    mem0.llms = llms
    mem0.utils = utils
    mem0.memory = memory_pkg
    configs.base = configs_base
    configs.embeddings = configs_emb
    configs_emb.base = configs_emb_base
    embeddings.base = embeddings_base
    llms.base = llms_base
    utils.factory = utils_factory
    memory_pkg.telemetry = world.telemetry
    memory_pkg.main = world.main

    # app.embed_client imports numpy at module level; fake it when absent so
    # app.mem0_engine can be imported on machines without the ML stack.
    if "numpy" not in sys.modules:
        try:
            have_numpy = importlib.util.find_spec("numpy") is not None
        except (ImportError, ValueError):
            have_numpy = False
        if not have_numpy:
            numpy_mod = types.ModuleType("numpy")
            numpy_mod.ndarray = type("ndarray", (), {})
            monkeypatch.setitem(sys.modules, "numpy", numpy_mod)


@pytest.fixture
def make_engine(monkeypatch):
    """Factory: fresh FakeWorld + freshly imported app.mem0_engine.

    The mem0 package tree is faked via sys.modules, so this works whether or
    not mem0 is installed. Importing ``app.mem0_engine`` runs its module-level
    ``_disable_mem0_telemetry()`` against the fakes, exactly like production.
    """
    worlds = []
    saved_pkg_attr = []

    def _make(mem0_telemetry=None):
        world = FakeWorld()
        worlds.append(world)
        _install_fake_mem0(monkeypatch, world)
        monkeypatch.setenv(
            "MEM0_TELEMETRY", "False" if mem0_telemetry is None else mem0_telemetry
        )
        monkeypatch.delitem(sys.modules, "app.mem0_engine", raising=False)
        app_pkg = importlib.import_module("app")
        if not saved_pkg_attr:
            saved_pkg_attr.append(
                (app_pkg, getattr(app_pkg, "mem0_engine", MISSING))
            )
        engine = importlib.import_module("app.mem0_engine")
        world.engine = engine
        return world

    yield _make

    for world in worlds:
        world.stop_threads()
    for app_pkg, old in saved_pkg_attr:
        if old is MISSING:
            if hasattr(app_pkg, "mem0_engine"):
                delattr(app_pkg, "mem0_engine")
        else:
            app_pkg.mem0_engine = old


# ---------------------------------------------------------------------------
# The harness itself must stay red-capable: reproduce the leak with the raw
# (unpatched) fakes exactly as mem0 0.1.118 behaves.
# ---------------------------------------------------------------------------

def test_fake_world_reproduces_the_per_call_thread_leak():
    """Meta-test: unpatched capture_event leaks 2 OS threads per mem0 call.

    If this ever fails, the fakes no longer model the production bug and the
    regression tests below could not detect it.
    """
    world = FakeWorld()
    try:
        assert world.constructions == 1  # module-level client_telemetry only
        assert len(world.threads) == THREADS_PER_CLIENT
        for _ in range(5):
            world.telemetry.capture_event("mem0.search", object())
            world.main.capture_event("mem0.get", object())
        # THE LEAK: one brand-new AnonymousTelemetry (2 threads) per call.
        assert world.constructions == 1 + 10
        assert len(world.threads) == THREADS_PER_CLIENT + 10 * THREADS_PER_CLIENT
        assert threading.active_count() >= len(world.threads)
    finally:
        world.stop_threads()


# ---------------------------------------------------------------------------
# The fix
# ---------------------------------------------------------------------------

def test_import_time_disables_mem0_telemetry(make_engine):
    """app.mem0_engine import shuts client_telemetry down exactly once and
    replaces every capture entry point with the no-op."""
    world = make_engine()
    engine = world.engine

    assert world.client_closes == 1            # client_telemetry.close() once
    assert world.posthog_shutdowns == 1        # ...which shut the client down
    assert world.telemetry.capture_event is engine._noop_capture
    assert world.telemetry.capture_client_event is engine._noop_capture
    assert world.main.capture_event is engine._noop_capture
    assert world.AnonymousTelemetry.capture_event is engine._noop_capture


def test_capture_event_calls_never_construct_or_spawn_threads(make_engine):
    """Every capture call site is a no-op: no AnonymousTelemetry, no threads."""
    world = make_engine()
    engine = world.engine

    constructions_before = world.constructions
    threads_before = threading.active_count()
    for _ in range(25):
        assert world.telemetry.capture_event("mem0.search", object()) is None
        assert world.main.capture_event("mem0.get", object()) is None
        assert world.telemetry.capture_client_event("client.get", object()) is None

    assert world.constructions == constructions_before   # no instantiation
    assert threading.active_count() <= threads_before     # no OS threads
    assert len(world.threads) == THREADS_PER_CLIENT       # only the import client
    assert world.captured_events == 0                     # nothing reached posthog
    # The neutralised method itself is inert too.
    assert world.telemetry.client_telemetry.capture_event("evt") is None
    assert world.captured_events == 0
    assert engine._noop_capture("anything", key="value") is None


def test_helper_args_close_client_once_and_stub_both_namespaces(make_engine):
    """Direct helper-args path: close() called ONCE, both namespaces stubbed,
    and capture_event on telemetry AND main never instantiates or spawns."""
    world = make_engine()
    engine = world.engine

    w2 = FakeWorld()
    try:
        assert engine._disable_mem0_telemetry(w2.telemetry, w2.main) is True
        assert w2.client_closes == 1          # close() called exactly once
        assert w2.posthog_shutdowns == 1

        constructions_before = w2.constructions
        threads_before = threading.active_count()
        for _ in range(10):
            assert w2.telemetry.capture_event("mem0.search", object()) is None
            assert w2.main.capture_event("mem0.get", object()) is None

        assert w2.constructions == constructions_before
        assert threading.active_count() <= threads_before
        assert w2.captured_events == 0
    finally:
        w2.stop_threads()


# ---------------------------------------------------------------------------
# Defensive behaviour: future mem0 upgrades must not crash the import.
# ---------------------------------------------------------------------------

def test_helper_falls_back_to_posthog_shutdown_when_no_close(make_engine):
    world = make_engine()
    engine = world.engine

    calls = []

    class ClientWithoutClose:
        def __init__(self):
            self.posthog = types.SimpleNamespace(
                shutdown=lambda: calls.append("shutdown")
            )

    tel = types.ModuleType("mem0.memory.telemetry")
    tel.client_telemetry = ClientWithoutClose()
    main = types.ModuleType("mem0.memory.main")

    assert engine._disable_mem0_telemetry(tel, main) is True
    assert calls == ["shutdown"]
    assert tel.capture_event is engine._noop_capture
    assert main.capture_event is engine._noop_capture


def test_helper_tolerates_missing_and_broken_attrs(make_engine):
    """Missing client_telemetry / AnonymousTelemetry / capture_* and raising
    shutdowns all degrade to 'nothing to patch', never to a crash."""
    world = make_engine()
    engine = world.engine

    bare_telemetry = types.ModuleType("mem0.memory.telemetry")  # nothing on it
    bare_main = types.ModuleType("mem0.memory.main")
    assert engine._disable_mem0_telemetry(bare_telemetry, bare_main) is True
    assert bare_telemetry.capture_event is engine._noop_capture
    assert bare_telemetry.capture_client_event is engine._noop_capture
    assert bare_main.capture_event is engine._noop_capture

    class BrokenClient:
        def close(self):
            raise RuntimeError("posthog already dead")

        posthog = types.SimpleNamespace(
            shutdown=lambda: (_ for _ in ()).throw(RuntimeError("nope"))
        )

    tel2 = types.ModuleType("mem0.memory.telemetry")
    tel2.client_telemetry = BrokenClient()
    tel2.AnonymousTelemetry = type("Anon", (), {})  # no capture_event attr
    assert engine._disable_mem0_telemetry(tel2, None) is True
    assert tel2.capture_event is engine._noop_capture


# ---------------------------------------------------------------------------
# MEM0_TELEMETRY=True: explicit opt-in is honoured (documented contract).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["True", "true", "1", "yes"])
def test_explicit_telemetry_optin_is_not_monkeypatched(make_engine, value):
    world = make_engine(mem0_telemetry=value)
    engine = world.engine

    # Module import did NOT touch mem0's telemetry at all.
    assert world.client_closes == 0
    assert world.posthog_shutdowns == 0
    assert world.telemetry.capture_event is not engine._noop_capture
    assert world.main.capture_event is not engine._noop_capture
    assert world.AnonymousTelemetry.capture_event is not engine._noop_capture

    # The helper itself refuses to patch when asked directly, too.
    w2 = FakeWorld()
    try:
        assert engine._disable_mem0_telemetry(w2.telemetry, w2.main) is False
        assert w2.client_closes == 0
        assert w2.telemetry.capture_event is not engine._noop_capture
    finally:
        w2.stop_threads()


@pytest.mark.parametrize("value", ["False", "false", "0", "", "off"])
def test_non_truthy_env_still_disables_telemetry(make_engine, value):
    world = make_engine(mem0_telemetry=value)
    engine = world.engine
    assert world.client_closes == 1
    assert world.telemetry.capture_event is engine._noop_capture
    assert world.main.capture_event is engine._noop_capture


# ---------------------------------------------------------------------------
# mem0_engine.py must compile for the gateway interpreters (3.9 and 3.10).
# ---------------------------------------------------------------------------

def _find_python310():
    """Return a real python3.10 interpreter if one is available, else None."""
    candidates = [os.environ.get("WM_TEST_PY310", "")]
    candidates.append(os.path.join(SERVICE_ROOT, ".venv310", "bin", "python"))
    candidates.append(shutil.which("python3.10") or "")
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            probe = subprocess.run(
                [cand, "-c",
                 "import sys; sys.exit(0 if sys.version_info[:2] == (3, 10) "
                 "else 1)"],
                capture_output=True,
            )
            if probe.returncode == 0:
                return cand
    return None


def test_mem0_engine_compiles_under_python39_and_310(tmp_path):
    with open(MEM0_ENGINE_PATH, "r", encoding="utf-8") as fh:
        src = fh.read()

    # 1. Syntax is valid under BOTH 3.9 and 3.10 grammars. feature_version
    #    rejects syntax newer than the target, whichever interpreter runs
    #    these tests.
    for minor in (9, 10):
        ast.parse(src, filename=MEM0_ENGINE_PATH, feature_version=(3, minor))

    # 2. Byte-compiles under the running interpreter (the gateway's python3.9
    #    when run via /usr/bin/python3). cfile goes to tmp so no __pycache__
    #    artifact is written into the checkout.
    py_compile.compile(
        MEM0_ENGINE_PATH,
        cfile=str(tmp_path / "mem0_engine.pyc"),
        doraise=True,
    )

    # 3. If a real python3.10 binary exists, byte-compile with it as well.
    py310 = _find_python310()
    if py310:
        out = str(tmp_path / "mem0_engine_py310.pyc")
        res = subprocess.run(
            [py310, "-c",
             "import py_compile, sys; "
             "py_compile.compile(sys.argv[1], cfile=sys.argv[2], doraise=True)",
             MEM0_ENGINE_PATH, out],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
