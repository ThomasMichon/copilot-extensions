from __future__ import annotations

import asyncio
import sys
import importlib.metadata
import importlib.util
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Literal
from collections.abc import Callable
import socket

import pytest
from fastapi import FastAPI

import agent_bridge
from agent_bridge import __main__ as main
from agent_bridge.serving_reconcile import ServingReconcileError
from zdd import diagnostics
from zdd.routing import Endpoint

pytestmark = pytest.mark.guard
Runtime = tuple[Path, SimpleNamespace, SimpleNamespace, ModuleType]


def _app(**state: Any) -> FastAPI:
    app = FastAPI()
    for key, value in state.items():
        setattr(app.state, key, value)
    return app


def _source_config(root: Path, *, relay: bool) -> SimpleNamespace:
    from agent_bridge.db import Database

    path = root / "bridge.db"
    Database(path).close()
    return SimpleNamespace(bind="127.0.0.1", enable_credential_relay=relay, db_path=path)


def _source_fixture_predecessor(root: Path, monkeypatch: pytest.MonkeyPatch, *, pid: int, version: str) -> Endpoint:
    from agent_bridge import retirement_store
    from agent_bridge.db import Database
    from agent_procutil._daemon_instance_identity import birth_identity
    from zdd import process_exit, routing

    native_start = diagnostics.process_start_time
    monkeypatch.setattr(diagnostics, "process_start_time", lambda who: str(pid) if who == pid else native_start(who))
    monkeypatch.setattr(retirement_store, "birth_identity", lambda who: f"fixture:{pid}" if who == pid else birth_identity(who))
    observe = process_exit.observe_original_exit
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda who, start: False if who == pid else observe(who, start))
    endpoint = routing.publish_active(root, bind="127.0.0.1", port=32000, pid=pid, version=version)
    db = Database(root / "bridge.db")
    try:
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: pid)
            retirement_store.bind_retirement_store(db, endpoint.port, operations=None)
    finally:
        db.close()
    return endpoint


@pytest.mark.parametrize("exit_code", [0, 1, 78])
def test_application_start_uses_installed_callback_and_retains_failure(
    monkeypatch: pytest.MonkeyPatch, exit_code: int,
) -> None:
    calls = []

    def start_exit_code() -> int:
        calls.append("start")
        return exit_code

    monkeypatch.setitem(
        sys.modules,
        "agent_bridge.source_start",
        SimpleNamespace(start_installed_slot_exit_code=start_exit_code),
    )
    arguments = main.build_parser().parse_args(["__source-start"])
    if exit_code == 0:
        arguments.func(arguments)
    else:
        with pytest.raises(SystemExit) as error:
            arguments.func(arguments)
        assert error.value.code == exit_code
    assert calls == ["start"]


GENERATION = "0.4.1-dev3+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Runtime:
    from agent_bridge import config, source_start

    (tmp_path / "current-version").write_text(GENERATION, encoding="utf-8")
    state = SimpleNamespace(endpoint=None, ready=True, launches=[], releases=[])

    def health(_port: int, *, host: str) -> dict[str, Any]:
        endpoint = state.endpoint
        return {
            "version": endpoint.version, "ready": state.ready,
            "slot": {"pid": endpoint.pid, "role": "active", "active": endpoint.to_dict()},
        }

    def launch(argv: list[str], **options: Any) -> SimpleNamespace:
        state.launches.append((argv, options))
        state.endpoint = Endpoint(
            bind="127.0.0.1", port=int(argv[-1]), pid=20, generation=2,
            version=GENERATION, process_start_time="20",
        )
        return SimpleNamespace(pid=20)

    core = SimpleNamespace(
        _INSTALL_DIR=str(tmp_path / "separate-configuration"), _active_endpoint=lambda: state.endpoint,
        _active_endpoint_is_forward=lambda: False, _service_health_on_port=health,
        _acquire_ensure_lock=lambda: 3, _release_ensure_lock=state.releases.append,
        _daemon_launch_argv=lambda: ["python", "-m", "agent_bridge", "start"],
        _launch_bridge_daemon=launch,
    )
    probe = SimpleNamespace(bind=lambda _: None, getsockname=lambda: ("127.0.0.1", 32001))

    class Socket:
        def __enter__(self) -> SimpleNamespace:
            return probe

        def __exit__(self, *_args: object) -> Literal[False]:
            return False

    monkeypatch.setattr(socket, "socket", lambda *_: Socket())
    monkeypatch.setattr(source_start, "_core", lambda: core)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    monkeypatch.setattr(config, "load_config", lambda: SimpleNamespace(bind="127.0.0.1"))
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", core._INSTALL_DIR)
    monkeypatch.setattr(agent_bridge, "__version__", GENERATION)
    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    return tmp_path, state, core, source_start


def test_selected_source_creates_separate_configuration_before_real_ensure_lock(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from agent_bridge.service_process_cli import _acquire_ensure_lock, _release_ensure_lock

    root, state, core, source_start = runtime
    configuration = Path(core._INSTALL_DIR)
    monkeypatch.setattr(source_start, "time", SimpleNamespace(
        monotonic=lambda: 0.0,
        sleep=lambda _: pytest.fail("the already-ready fixture must not wait"),
    ))
    lock = configuration / "ensure.lock"
    monkeypatch.setattr(main, "_ENSURE_LOCK", str(lock))
    core._acquire_ensure_lock = _acquire_ensure_lock
    core._release_ensure_lock = _release_ensure_lock
    launch = core._launch_bridge_daemon

    def launch_with_real_lock(argv: list[str], **options: Any) -> Any:
        assert lock.read_text() == str(os.getpid())
        return launch(argv, **options)

    core._launch_bridge_daemon = launch_with_real_lock
    assert not configuration.exists()
    assert source_start.start_selected_source(timeout=.1)
    assert len(state.launches) == 1
    assert configuration.is_dir() and not lock.exists()
    assert (root / "current-version").read_text() == GENERATION


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("root_override", [False, True])
def test_installed_application_starts_its_slot_not_the_healthy_predecessor(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, nested: bool, root_override: bool,
) -> None:
    from agent_bridge import install_paths

    root, state, core, source_start = runtime
    slot = root / "versions" / GENERATION
    prefix = slot / ".venv" if nested else slot
    path = prefix / "lib" / "agent_bridge" / "source_start.py"
    path.parent.mkdir(parents=True)
    assert source_start.__file__ is not None
    path.write_bytes(Path(source_start.__file__).read_bytes())
    spec = importlib.util.spec_from_file_location("agent_bridge._application_callback_test", path)
    assert spec is not None and spec.loader is not None
    callback = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(callback)
    monkeypatch.setattr(callback, "_core", lambda: core)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(install_paths, "__file__", str(path.parent / "install_paths.py"))
    if not root_override:
        monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR")
    elif sys.platform == "win32":
        monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", "\\\\?\\" + str(root.resolve()))
    original = importlib.metadata.version
    monkeypatch.setattr(
        importlib.metadata, "version",
        lambda name: "0.4.1.dev3" if name == "agent-bridge" else original(name),
    )
    state.endpoint = Endpoint(
        bind="127.0.0.1", port=32000, pid=10, generation=1,
        version="9.0.0", process_start_time="10",
    )
    assert callback.start_installed_slot()
    assert len(state.launches) == 1 and state.releases == [3]
    assert state.launches[0][1]["contained_last_resort"] is False
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(root / "foreign"))
    with pytest.raises(ServingReconcileError, match="installation root differs"):
        callback.start_installed_slot()
    assert len(state.launches) == 1
    (root / "foreign").mkdir()
    with pytest.raises(ServingReconcileError, match="installation root differs"):
        callback.start_installed_slot()
    assert len(state.launches) == 1


def test_selected_but_unready_application_waits_without_duplicate_launch(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, state, _, source_start = runtime
    state.endpoint = Endpoint(
        bind="127.0.0.1", port=32001, pid=20, generation=2,
        version=GENERATION, process_start_time="20",
    )
    state.ready = False
    assert not source_start.start_selected_source(timeout=0)
    assert state.launches == []
    monkeypatch.setattr(source_start.time, "sleep", lambda _: setattr(state, "ready", True))
    assert source_start.start_selected_source()
    assert state.launches == []


def test_default_source_start_timeout_survives_cold_windows_venv_startup(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newly built venv taking >30s (e.g. 40s) succeeds under the default timeout."""
    _, state, core, source_start = runtime
    assert 90.0 <= source_start.DEFAULT_SOURCE_START_TIMEOUT_S < 180.0
    now = [0.0]
    state.ready = False

    def slow_launch(argv: list[str], **options: Any) -> SimpleNamespace:
        state.launches.append((argv, options))
        state.endpoint = Endpoint(
            bind="127.0.0.1", port=int(argv[-1]), pid=21, generation=2,
            version=GENERATION, process_start_time="21",
        )
        return SimpleNamespace(pid=21, poll=lambda: None)

    def advance(_seconds: float) -> None:
        now[0] += 10.0
        if now[0] >= 40.0:
            state.ready = True

    core._launch_bridge_daemon = slow_launch
    monkeypatch.setattr(source_start, "time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=advance,
    ))
    assert source_start.start_selected_source()
    assert now[0] == 40.0


@pytest.mark.parametrize(
    ("platform_name", "expected_timeout", "ready_at", "expected_ok"),
    [
        ("win32", 150.0, 105.0, True),
        ("linux", 90.0, 105.0, False),
    ],
)
def test_platform_source_start_default_timeout_bounds_windows_and_posix(
    runtime: Runtime,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    platform_name: str,
    expected_timeout: float,
    ready_at: float,
    expected_ok: bool,
) -> None:
    """Windows source startup tolerates >90s cold starts inside the declared
    360s start callback budget while POSIX keeps its 90s default."""
    _, state, core, source_start = runtime
    monkeypatch.setattr(source_start.sys, "platform", platform_name)
    assert source_start.default_source_start_timeout() == expected_timeout
    assert 90.0 <= source_start.default_source_start_timeout() < 180.0
    now = [0.0]
    state.ready = False

    def slow_launch(argv: list[str], **options: Any) -> SimpleNamespace:
        state.launches.append((argv, options))
        state.endpoint = Endpoint(
            bind="127.0.0.1", port=int(argv[-1]), pid=25, generation=2,
            version=GENERATION, process_start_time="25",
        )
        return SimpleNamespace(pid=25, poll=lambda: None)

    def advance(_seconds: float) -> None:
        now[0] += 15.0
        if now[0] >= ready_at:
            state.ready = True

    core._launch_bridge_daemon = slow_launch
    monkeypatch.setattr(source_start, "time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=advance,
    ))
    assert source_start.start_selected_source() is expected_ok
    if expected_ok:
        assert now[0] == ready_at
    else:
        err = capsys.readouterr().err
        assert f"did not become ready within {expected_timeout:.1f}s" in err


def test_pyproject_declares_start_callback_timeout_above_windows_source_start_wait() -> None:
    """agent-bridge declares callback_timeout_seconds so install_timeout is not capped at 180s."""
    import importlib

    from agent_bridge import source_start

    tomllib = importlib.import_module("tomllib")
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    metadata = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    application = metadata["tool"]["copilot-extensions"]["application"]
    assert application["setup"] == []
    assert application["start"] == ["__source-start"]
    assert application["callback_timeout_seconds"] == {"start": 360}
    start_budget = application["callback_timeout_seconds"]["start"]
    assert start_budget > source_start._WINDOWS_SOURCE_START_TIMEOUT_S


def test_source_start_fails_fast_when_spawned_child_exits_early(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _, state, core, source_start = runtime
    state.ready = False

    def crashing_launch(argv: list[str], **options: Any) -> SimpleNamespace:
        state.launches.append((argv, options))
        return SimpleNamespace(pid=22, poll=lambda: 1)

    core._launch_bridge_daemon = crashing_launch
    monkeypatch.setattr(source_start, "time", SimpleNamespace(
        monotonic=lambda: 0.0,
        sleep=lambda _: pytest.fail("must fail fast when child exits instead of sleeping"),
    ))
    assert not source_start.start_selected_source()
    err = capsys.readouterr().err
    assert "exited before becoming ready" in err
    assert "pid=22" in err and "exit_code=1" in err

    definite_exit: list[int] = []
    assert not source_start.start_selected_source(definite_exit_holder=definite_exit)
    assert definite_exit == [1]

    # If the child published its route and then died between polls, do NOT signal 78.
    state.endpoint = Endpoint(
        bind="127.0.0.1", port=32122, pid=22, generation=2,
        version=GENERATION, process_start_time="dead-pid",
    )
    published_then_exited: list[int] = []
    assert not source_start.start_selected_source(definite_exit_holder=published_then_exited)
    assert published_then_exited == []

    # Corrupt active.json must also stay uncertain (no 78 rollback).
    state.endpoint = None
    (Path(core._INSTALL_DIR) / "active.json").write_text("{corrupt", encoding="utf-8")
    corrupt_active: list[int] = []
    assert not source_start.start_selected_source(definite_exit_holder=corrupt_active)
    assert corrupt_active == []

    monkeypatch.setattr(
        source_start, "start_installed_slot",
        lambda *, definite_exit_holder=None: (definite_exit_holder.append(70), False)[1]
        if definite_exit_holder is not None else False,
    )
    assert source_start.start_installed_slot_exit_code() == source_start.STARTUP_ROLLED_BACK_EXIT_CODE
    monkeypatch.setattr(source_start, "start_installed_slot", lambda *, definite_exit_holder=None: False)
    assert source_start.start_installed_slot_exit_code() == 1


def test_source_start_timeout_emits_diagnostic_on_stderr(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _, state, core, source_start = runtime
    state.ready = False
    now = [0.0]

    def hung_launch(argv: list[str], **options: Any) -> SimpleNamespace:
        state.launches.append((argv, options))
        return SimpleNamespace(pid=23, poll=lambda: None)

    def advance(_seconds: float) -> None:
        now[0] += 1.0

    core._launch_bridge_daemon = hung_launch
    monkeypatch.setattr(source_start, "time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=advance,
    ))
    assert not source_start.start_selected_source(timeout=2.0)
    err = capsys.readouterr().err
    assert "did not become ready within 2.0s" in err
    assert "pid=23" in err and "child_exit_code=None" in err


def test_source_start_renews_ensure_lock_across_overlapping_start_past_30s(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Overlapping callers arriving past 30s cannot steal the ensure lock and launch a duplicate."""
    import os
    import time as real_time
    from agent_bridge.service_process_cli import _acquire_ensure_lock, _release_ensure_lock

    _, state, core, source_start = runtime
    configuration = Path(core._INSTALL_DIR)
    lock = configuration / "ensure.lock"
    monkeypatch.setattr(main, "_ENSURE_LOCK", str(lock))
    core._ENSURE_LOCK = str(lock)
    core._acquire_ensure_lock = _acquire_ensure_lock
    core._release_ensure_lock = _release_ensure_lock
    now = [0.0]
    state.ready = False
    overlap_checked = [False]

    def slow_launch(argv: list[str], **options: Any) -> SimpleNamespace:
        state.launches.append((argv, options))
        state.endpoint = Endpoint(
            bind="127.0.0.1", port=int(argv[-1]), pid=24, generation=2,
            version=GENERATION, process_start_time="24",
        )
        return SimpleNamespace(pid=24, poll=lambda: None)

    def advance(_seconds: float) -> None:
        now[0] += 10.0
        if now[0] == 20.0:
            # Backdate mtime past _ENSURE_BACKOFF_S (30s) before the next renewal tick.
            stale = real_time.time() - (main._ENSURE_BACKOFF_S + 5.0)
            os.utime(lock, (stale, stale))
        elif now[0] == 30.0:
            # The tick at t=20s renewed the lock; an overlapping caller arriving past 30s
            # must see a live lock and must not launch a second daemon.
            assert _acquire_ensure_lock() is None
            assert not source_start.start_selected_source(timeout=0)
            assert len(state.launches) == 1
            overlap_checked[0] = True
        elif now[0] >= 40.0:
            state.ready = True

    core._launch_bridge_daemon = slow_launch
    monkeypatch.setattr(source_start, "time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=advance,
    ))
    assert source_start.start_selected_source()
    assert overlap_checked[0] is True
    assert len(state.launches) == 1
    assert not lock.exists()


def test_displaced_or_forwarded_selection_cannot_start_local_application(runtime: Runtime) -> None:
    root, state, core, source_start = runtime
    core._active_endpoint_is_forward = lambda: True
    assert not source_start.start_selected_source()
    core._active_endpoint_is_forward = lambda: False
    (root / "current-version").write_text("different-generation", encoding="utf-8")
    with pytest.raises(ServingReconcileError, match="no longer selected"):
        source_start.start_selected_source()
    assert state.launches == [] and state.releases == []


@pytest.mark.parametrize("selected", [True, False])
@pytest.mark.parametrize("root_override", [False, True])
def test_source_route_uses_installation_selector_not_separate_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selected: bool, root_override: bool,
) -> None:
    import os

    from agent_bridge import install_paths
    from agent_bridge.routing_state import publish_daemon_route_unless_forwarded
    from zdd import routing

    root, config = tmp_path / "installation", tmp_path / "configuration"
    root.mkdir()
    (root / "current-version").write_text(
        GENERATION if selected else "different-generation", encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(root))
    if not root_override:
        prefix = root / "versions" / GENERATION / ".venv"
        monkeypatch.setattr(sys, "prefix", str(prefix))
        monkeypatch.setattr(install_paths, "__file__", str(prefix / "agent_bridge" / "install_paths.py"))
        monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR")
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(config))
    previous, _ = publish_daemon_route_unless_forwarded(
        config, bind="127.0.0.1", port=32000, pid=os.getpid(), version="0.4.1",
    )
    if selected:
        current, _ = publish_daemon_route_unless_forwarded(
            config, bind="127.0.0.1", port=32001, pid=os.getpid(), version=GENERATION,
        )
        assert current.version == GENERATION
    else:
        with pytest.raises(ServingReconcileError, match="no longer selected"):
            publish_daemon_route_unless_forwarded(
                config, bind="127.0.0.1", port=32001, pid=os.getpid(), version=GENERATION,
            )
        assert (routing.read_table(config) or {})["active"] == previous.to_dict()


async def _eventually(predicate: Callable[[], bool]) -> None:
    async def wait() -> None:
        while not predicate():
            await asyncio.sleep(.01)

    await asyncio.wait_for(wait(), 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("displaced", [False, True])
@pytest.mark.parametrize("relay_enabled", [False, True])
async def test_source_lifespan_defers_route_identity_and_attachment_until_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, displaced: bool, relay_enabled: bool,
) -> None:
    from agent_bridge import app as app_module, runtime_version
    from agent_bridge.agent_registry_resolver import AgentResolver
    from agent_bridge.models import ServiceConfig
    from agent_bridge.db import Database
    from agent_bridge.session_manager import SessionManager
    from zdd import routing

    root = tmp_path
    (root / "current-version").write_text(GENERATION, encoding="utf-8")
    monkeypatch.setattr(agent_bridge, "__version__", GENERATION)
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(root))
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(root))
    monkeypatch.setenv("AGENT_BRIDGE_SELF_RETIRE", "0")
    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(root / "absent.yaml"))
    monkeypatch.setattr(runtime_version, "__version__", GENERATION)
    previous = _source_fixture_predecessor(root, monkeypatch, pid=10, version="previous")
    marker = root / runtime_version.RUNNING_VERSION_FILE
    marker.write_text('{"pid":10,"version":"previous"}', encoding="utf-8")
    previous_identity = marker.read_bytes()
    seed = Database(root / "bridge.db")
    seed.create_session(
        "incumbent-work", "work", None, str(root), "local", "running", 1,
        acp_session_id="incumbent-acp",
    )
    seed.create_turn("incumbent-work", 1, "unfinished work", 1)
    seed.close()
    ready, attached, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls: list[tuple[Any, ...]] = []
    listeners: list[bool] = []
    maintenance: list[str] = []
    beats = 0

    async def recover_cold(*_args: Any, **_kwargs: Any) -> int:
        nonlocal beats
        beats += 1
        return 0

    async def maintain(_self: SessionManager) -> None:
        maintenance.append("session")

    monkeypatch.setattr(app_module, "_HEARTBEAT_INTERVAL_S", .01)
    monkeypatch.setattr(app_module, "_recover_owned_cold", recover_cold)
    monkeypatch.setattr(
        SessionManager, "note_heartbeats", lambda _self: maintenance.append("heartbeat"),
    )
    for method in (
        "recover_disconnected_hosts", "refresh_host_reapable", "reconcile_wedged_running",
    ):
        monkeypatch.setattr(SessionManager, method, maintain)

    async def resolver_work(function: Callable[..., Any], *args: Any) -> AgentResolver:
        assert function is app_module.daemon_resolver
        await ready.wait()
        return AgentResolver({}, {})

    async def reattach(self: SessionManager, *, recover_cold: bool) -> int:
        calls.append(("attach", recover_cold))
        attached.set()
        return 0

    async def relay(_app: FastAPI, *, start_listener: bool = True) -> None:
        listeners.append(start_listener)
        return None

    async def retire(
        app: FastAPI, old: Endpoint, current: Endpoint, *,
        initial_recovery_task: asyncio.Task[Any],
    ) -> None:
        assert old == previous and current.version == GENERATION
        await initial_recovery_task
        calls.append(("retire",))
        await exited.wait()
        app.state.cold_recovery_ready = True

    monkeypatch.setattr(app_module, "_run_in_daemon_thread", resolver_work)
    monkeypatch.setattr(app_module, "_start_credential_relay", relay)
    monkeypatch.setattr(app_module, "_retire_previous_daemon", retire)
    monkeypatch.setattr(SessionManager, "reattach_session_hosts", reattach)
    app = app_module.create_app(config=ServiceConfig(
        bind="127.0.0.1", port=0, db_path=str(root / "bridge.db"),
        enable_credential_relay=relay_enabled,
    ), token="test-token")
    app.state.bound_port = 32001
    app.state.publish_on_ready = True
    app.state.background_readiness = True
    app.state.independent_runtime_start = True
    app.state.uvicorn_server = SimpleNamespace(started=False, should_exit=False)
    context = app.router.lifespan_context(app)
    await context.__aenter__()
    try:
        await _eventually(lambda: beats >= 2)
        assert maintenance == []
        assert app.state.db.get_session("incumbent-work")["status"] == "running"
        assert app.state.db.get_turns("incumbent-work")[0]["completed_at"] is None
        assert (routing.read_table(root) or {})["active"] == previous.to_dict()
        assert marker.read_bytes() == previous_identity and calls == []
        assert not app.state.cold_recovery_ready
        ready.set()
        await _eventually(lambda: app.state.ready)
        assert listeners == [False]
        assert app.state.db.get_session("incumbent-work")["status"] == "running"
        assert app.state.db.get_turns("incumbent-work")[0]["completed_at"] is None
        assert (routing.read_table(root) or {})["active"] == previous.to_dict()
        assert marker.read_bytes() == previous_identity and calls == []
        if displaced:
            (root / "current-version").write_text("rolled-back", encoding="utf-8")
        app.state.uvicorn_server.started = True
        if displaced:
            await _eventually(lambda: app.state.uvicorn_server.should_exit)
            assert (routing.read_table(root) or {})["active"] == previous.to_dict()
            assert marker.read_bytes() == previous_identity and calls == []
        else:
            await asyncio.wait_for(attached.wait(), 5)
            await _eventually(lambda: ("retire",) in calls)
            overlap_beat = beats
            await _eventually(lambda: beats >= overlap_beat + 2)
            assert maintenance == []
            assert app.state.db.get_session("incumbent-work")["status"] == "running"
            assert app.state.db.get_turns("incumbent-work")[0]["completed_at"] is None
            assert (routing.read_table(root) or {})["active"]["version"] == GENERATION
            assert calls == [("attach", False), ("retire",)]
            assert not app.state.cold_recovery_ready
            assert listeners == [False]
            import json
            identity = json.loads(marker.read_text(encoding="utf-8"))
            assert identity["version"] == GENERATION
            assert identity["generation_id"] == app.state.session_manager._generation_id
            exited.set()
            await _eventually(lambda: maintenance.count("session") >= 3)
            assert "heartbeat" in maintenance
    finally:
        ready.set()
        exited.set()
        await context.__aexit__(None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("predecessor", [False, True])
async def test_source_adopts_tcp_relay_only_after_fresh_start_or_predecessor_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, predecessor: bool,
) -> None:
    from agent_bridge import app as app_module, runtime_version, source_start
    from agent_bridge.db import Database
    monkeypatch.setattr(agent_bridge, "__version__", GENERATION)
    monkeypatch.setattr(runtime_version, "__version__", GENERATION)
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "current-version").write_text(GENERATION, encoding="utf-8")
    if predecessor:
        _source_fixture_predecessor(tmp_path, monkeypatch, pid=101, version="old")
    calls = []
    waiting, exited = asyncio.Event(), asyncio.Event()

    async def retire(
        app: FastAPI, _previous: Endpoint, _current: Endpoint, *,
        initial_recovery_task: asyncio.Task[Any],
    ) -> None:
        await initial_recovery_task
        calls.append("retire")
        waiting.set()
        await exited.wait()
        app.state.cold_recovery_ready = True

    async def reattach(**_kwargs: Any) -> None:
        calls.append("reattach")

    async def adopt_relay() -> None:
        calls.append("relay")

    monkeypatch.setattr(app_module, "_retire_previous_daemon", retire)
    config = _source_config(tmp_path, relay=True)
    db = Database(config.db_path)
    app = _app(
        uvicorn_server=SimpleNamespace(started=True, should_exit=False),
        ready=True, shutting_down=False, bound_port=32001, config=config, db=db,
        session_manager=SimpleNamespace(_generation_id="new", reattach_session_hosts=reattach),
        adopt_relay=adopt_relay,
    )
    initial = asyncio.create_task(asyncio.sleep(0))
    task = asyncio.create_task(source_start.complete_source_start(app, asyncio.Event(), initial))
    try:
        if predecessor:
            await asyncio.wait_for(waiting.wait(), 5)
            assert calls == ["retire"]
        else:
            await asyncio.wait_for(asyncio.shield(task), 5)
            assert calls == ["relay"]
    finally:
        exited.set()
        try:
            await asyncio.wait_for(task, 5)
        finally:
            db.close()
    assert calls == (["retire", "relay", "reattach"] if predecessor else ["relay"])


@pytest.mark.asyncio
@pytest.mark.parametrize("reattach_error", [False, True])
async def test_source_retries_host_attachment_after_native_exit_without_stopping_ready_frontend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reattach_error: bool,
) -> None:
    from agent_bridge import app as app_module, runtime_version, source_start
    from agent_bridge.db import Database
    from zdd import routing

    monkeypatch.setattr(agent_bridge, "__version__", GENERATION)
    monkeypatch.setattr(runtime_version, "__version__", GENERATION)
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "current-version").write_text(GENERATION, encoding="utf-8")
    _source_fixture_predecessor(tmp_path, monkeypatch, pid=101, version="old")
    calls = []

    async def reattach(*, recover_cold: bool, recover_exact_ends: bool) -> int:
        assert not recover_cold and recover_exact_ends
        calls.append("reattach")
        if reattach_error:
            raise OSError("host temporarily unavailable")
        return 1

    async def retire(
        app: FastAPI, _previous: Endpoint, _current: Endpoint, *,
        initial_recovery_task: asyncio.Task[Any],
    ) -> None:
        await initial_recovery_task
        calls.append("retire")
        app.state.cold_recovery_ready = True

    monkeypatch.setattr(app_module, "_retire_previous_daemon", retire)
    config = _source_config(tmp_path, relay=False)
    db = Database(config.db_path)
    app = _app(
        uvicorn_server=SimpleNamespace(started=True, should_exit=False),
        ready=True, shutting_down=False, bound_port=32001, config=config, db=db,
        session_manager=SimpleNamespace(_generation_id="new", reattach_session_hosts=reattach),
    )
    published = asyncio.Event()
    initial = asyncio.create_task(asyncio.sleep(0))
    try:
        await source_start.complete_source_start(app, published, initial)
    finally:
        db.close()
    assert calls == ["retire", "reattach"]
    assert published.is_set() and app.state.cold_recovery_ready
    assert not app.state.uvicorn_server.should_exit
    assert (routing.read_table(tmp_path) or {})["active"]["version"] == GENERATION


@pytest.mark.asyncio
@pytest.mark.parametrize("proved_exit", [False, True])
@pytest.mark.parametrize("custody", ["hold", "preparation"])
@pytest.mark.parametrize("ordinary", [False, True])
async def test_source_publication_preserves_a_held_predecessor_until_native_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proved_exit: bool, custody: str, ordinary: bool,
) -> None:
    import time
    from unittest.mock import AsyncMock

    from agent_bridge import app as app_module, runtime_version, source_start
    from agent_bridge.core_v2.operations import OperationStore
    from agent_bridge.core_v2.session_view import SessionRegistryStore
    from agent_bridge.db import Database
    from agent_bridge.db_end_retirement import exact_end_operation_db
    from test_retirement_store import retain_fixture_deletion
    from zdd import process_exit, routing

    monkeypatch.setattr(agent_bridge, "__version__", GENERATION)
    monkeypatch.setattr(runtime_version, "__version__", GENERATION)
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "current-version").write_text(GENERATION, encoding="utf-8")
    native_start = diagnostics.process_start_time
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid) if pid in (101, 202) else native_start(pid))
    old = routing.publish_active(
        tmp_path, bind="127.0.0.1", port=32000, pid=101, version="old", process_start_time="101",
    )
    config = _source_config(tmp_path, relay=False)
    db = Database(config.db_path)
    try:
        from agent_bridge import retirement_store
        from agent_bridge.core_v2.store_identity import StoreIdentity

        operations: StoreIdentity | None = None
        db.create_session("held", "held", None, str(tmp_path), "local", "idle", time.time())
        if custody == "hold":
            operations = retain_fixture_deletion(db, "held")
        else:
            operation_db = exact_end_operation_db(config.db_path)
            SessionRegistryStore(operation_db).close()
            with OperationStore(operation_db) as store:
                operations = store.owner_store_identity
                scope = "session:held"
                store.acquire(scope=scope, dedup_key="key", kind="end-stop")
                assert store.reserve_end_preparation(
                    scope=scope, alternate="unkeyed-end:held", dedup_key="key", owner="incumbent",
                )
        monkeypatch.setattr(retirement_store, "birth_identity", lambda pid: f"fixture:{pid}")
        monkeypatch.setattr(retirement_store, "operation_owner_identity", lambda _: operations)
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: 101)
            retirement_store.bind_retirement_store(db, old.port, operations=operations)

        def proof(pid: int, birth: str) -> bool:
            assert (pid, birth) == (101, "101")
            return proved_exit

        monkeypatch.setattr(process_exit, "observe_original_exit", proof)
        if ordinary:
            monkeypatch.setattr(source_start, "_check_ordinary_selection", lambda *_: None)
            with monkeypatch.context() as native_owner:
                native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: 202)
                retirement_store.bind_retirement_store(db, 32001, operations=operations)

            def publish_ordinary() -> tuple[Endpoint, Endpoint | None]:
                return source_start._publish_selected_route(
                    tmp_path, tmp_path, bind="127.0.0.1", port=32001, pid=202, version=GENERATION,
                    require_selector=False, source_retirement_db=config.db_path,
                )

            if proved_exit:
                replacement, _ = publish_ordinary()
                assert replacement.pid == 202
            else:
                with pytest.raises(ServingReconcileError, match="Exact retirement"):
                    publish_ordinary()
                assert (routing.read_table(tmp_path) or {})["active"] == old.to_dict()
            return
        retirement = AsyncMock()
        monkeypatch.setattr(app_module, "_retire_previous_daemon", retirement)
        app = _app(
            uvicorn_server=SimpleNamespace(started=True, should_exit=False),
            ready=True, shutting_down=False, bound_port=32001, config=config, db=db,
            session_manager=SimpleNamespace(_generation_id="new"),
        )
        published = asyncio.Event()
        await source_start.complete_source_start(app, published, None)
        assert db.exact_end_worktree_held("held") is (custody == "hold")
        active = (routing.read_table(tmp_path) or {})["active"]
        if proved_exit:
            assert published.is_set() and active["version"] == GENERATION
            retirement.assert_awaited_once()
        else:
            assert not published.is_set() and active == old.to_dict()
            retirement.assert_not_awaited()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_complete_source_start_serializes_route_publication_with_publication_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rollback under the publication lease prevents a racing candidate from publishing."""
    import os
    from contextlib import contextmanager, nullcontext
    from collections.abc import Iterator
    from agent_bridge import retirement_store, runtime_version, source_start
    from agent_bridge.db import Database
    from zdd import process_exit, routing

    monkeypatch.setattr(agent_bridge, "__version__", GENERATION)
    monkeypatch.setattr(runtime_version, "__version__", GENERATION)
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "current-version").write_text(GENERATION, encoding="utf-8")
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_: False)
    monkeypatch.setattr(retirement_store, "birth_identity", lambda pid: f"fixture:{pid}")
    old = routing.publish_active(tmp_path, bind="127.0.0.1", port=32000, pid=101, version="old")
    db = Database(tmp_path / "bridge.db")
    try:
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: old.pid)
            retirement_store.bind_retirement_store(db, old.port, operations=None)
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: 203)
            retirement_store.bind_retirement_store(db, 32003, operations=None)
    finally:
        db.close()

    lease_entered: list[Path] = []

    @contextmanager
    def rollback_wins_lease(root: Path) -> Iterator[None]:
        lease_entered.append(root)
        # Simulate installer rollback completing under the publication lease right
        # before the standalone candidate acquires it to publish active.json.
        (root / "current-version").write_text("old\n", encoding="utf-8")
        yield

    monkeypatch.setattr(source_start, "_publication_lease_for", rollback_wins_lease)
    app = _app(
        uvicorn_server=SimpleNamespace(started=True, should_exit=False),
        ready=True, shutting_down=False, bound_port=32001,
        config=_source_config(tmp_path, relay=False),
        session_manager=SimpleNamespace(_generation_id="new"),
    )
    published = asyncio.Event()
    await source_start.complete_source_start(app, published, None)
    assert lease_entered == [tmp_path]
    assert not published.is_set()
    assert app.state.uvicorn_server.should_exit is True
    assert (routing.read_table(tmp_path) or {})["active"]["version"] == "old"

    # Direct non-source (+repair.*) publication path also checks selection under the lease.
    with pytest.raises(ServingReconcileError):
        source_start._publish_selected_route(
            tmp_path, tmp_path, bind="127.0.0.1", port=32002, pid=202,
            version="0.4.1+repair.deadbeef", require_selector=False, source_retirement_db=app.state.config.db_path,
        )
    assert (routing.read_table(tmp_path) or {})["active"]["version"] == "old"

    # Ordinary installed slot spelling (0.4.1-dev3) matches physical slot dir even when
    # distribution metadata reports PEP 440 normalized __version__ (0.4.1.dev3).
    ordinary_slot = tmp_path / "versions" / "0.4.1-dev3" / ".venv"
    ordinary_slot.mkdir(parents=True)
    (tmp_path / "current-version").write_text("0.4.1-dev3\n", encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(ordinary_slot))
    monkeypatch.setattr(source_start, "_publication_lease_for", lambda _root: nullcontext())
    published_ordinary, _ = source_start._publish_selected_route(
        tmp_path, tmp_path, bind="127.0.0.1", port=32003, pid=203,
        version="0.4.1.dev3", require_selector=False, source_retirement_db=app.state.config.db_path,
    )
    assert published_ordinary.port == 32003

    # Canonical versioned_runtime.py returning slot_python() -> None falls back to LKG
    # cleanly instead of raising AttributeError before fallback.
    lkg_slot = tmp_path / "versions" / "0.4.1-dev3"
    lkg_py = lkg_slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    lkg_py.parent.mkdir(parents=True, exist_ok=True)
    lkg_py.write_bytes(b"")
    runtime_dir = tmp_path / "scripts"
    runtime_dir.mkdir(exist_ok=True)
    (runtime_dir / "versioned_runtime.py").write_text(
        "from pathlib import Path\n"
        "def is_complete(root, name):\n"
        "    return name in ('0.4.2-dev1', '0.4.1-dev3')\n"
        "def slot_python(root, name):\n"
        f"    return Path({str(lkg_py)!r}) if name == '0.4.1-dev3' else None\n",
        encoding="utf-8",
    )
    (tmp_path / "current-version").write_text("0.4.2-dev1\n", encoding="utf-8")
    (tmp_path / "last-known-good").write_text("0.4.1-dev3\n", encoding="utf-8")
    assert source_start._slot_is_usable(tmp_path, "0.4.2-dev1") is False
    assert source_start._slot_is_usable(tmp_path, "0.4.1-dev3") is True
    source_start._check_ordinary_selection(tmp_path, "0.4.1.dev3")

    # Unreadable completion marker (OSError from is_complete) falls back to LKG cleanly.
    (runtime_dir / "versioned_runtime.py").write_text(
        "from pathlib import Path\n"
        "def is_complete(root, name):\n"
        "    if name == '0.4.2-rc1':\n"
        "        raise PermissionError('unreadable marker')\n"
        "    return name == '0.4.1-rc1'\n"
        "def slot_python(root, name):\n"
        f"    return Path({str(lkg_py)!r})\n",
        encoding="utf-8",
    )
    (tmp_path / "current-version").write_text("0.4.2-rc1\n", encoding="utf-8")
    (tmp_path / "last-known-good").write_text("0.4.1-rc1\n", encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "external"))
    assert source_start._slot_is_usable(tmp_path, "0.4.2-rc1") is False
    source_start._check_ordinary_selection(tmp_path, "0.4.1rc1")


def test_source_start_keeps_uncertain_when_candidate_publishes_exits_and_is_reaped(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a candidate publishes, exits, and is reaped between polls, exit stays 1 (not 78)."""
    from zdd import routing

    root, state, core, source_start = runtime
    cfg_dir = Path(core._INSTALL_DIR)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    routing.publish_active(cfg_dir, bind="127.0.0.1", port=32000, pid=101, version="old")

    def launch_publish_exit_reap(argv: list[str], **_options: Any) -> SimpleNamespace:
        # Simulate candidate publishing active.json, exiting, and being reaped (table cleared).
        routing.publish_active(cfg_dir, bind="127.0.0.1", port=int(argv[-1]), pid=202, version=GENERATION)
        (cfg_dir / "active.json").unlink()
        return SimpleNamespace(pid=202, poll=lambda: 1)

    core._launch_bridge_daemon = launch_publish_exit_reap
    definite_exit: list[int] = []
    assert source_start.start_selected_source(timeout=5.0, definite_exit_holder=definite_exit) is False
    assert definite_exit == []


def test_settled_native_call_finishes_when_asyncio_run_cancels_pending_tasks() -> None:
    import subprocess
    import textwrap

    from agent_procutil import no_window_kwargs
    from agent_bridge import app_lifecycle

    script = textwrap.dedent("""
        import asyncio, contextvars, threading
        from agent_bridge.app_lifecycle import settled_thread_call

        context = contextvars.ContextVar('fixture_context')
        entered, release = threading.Event(), threading.Event()
        observed = []

        def native(*, label):
            entered.set()
            assert release.wait(3)
            observed.append(('worker', context.get(), label))

        async def caller():
            try:
                await settled_thread_call(native, label='native-call')
            except asyncio.CancelledError:
                observed.append(('cancelled',))

        async def main():
            context.set('inherited-context')
            asyncio.create_task(caller())
            assert await asyncio.to_thread(entered.wait, 3)
            threading.Timer(.05, release.set).start()

        asyncio.run(main())
        assert observed == [
            ('worker', 'inherited-context', 'native-call'), ('cancelled',),
        ], observed
    """)
    source = str(Path(app_lifecycle.__file__).resolve().parents[1])
    result = subprocess.run(
        [sys.executable, "-c", f"import sys; sys.path.insert(0, {source!r});\n" + script],
        capture_output=True, text=True, timeout=10, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
