"""Target preference authority is optional, explicit, and execution-bound."""

import asyncio
import base64
import contextlib
import copy
import json
import sys
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from acp.schema import ConfigOptionUpdate
from fastapi import HTTPException, Request
from agent_remote_driver.session_host import protocol
from agent_remote_driver.session_host.client import SessionHostClient
from agent_remote_driver.session_host.host import SessionHost
from agent_remote_driver.session_preferences import (
    CONTEXT_ENV, PreferenceApplicationError, SOURCE_ENV, client_preferences, execution_receipt,
    execution_settings, validate_receipt,
)

from agent_bridge.acp_client import AcpClient
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.models import ServiceConfig
from agent_bridge.session_status import SessionStatus
from agent_bridge.session_start_models import StartSessionRequest
from agent_bridge.protocol import TARGET_PREFERENCES_PROTOCOL_VERSION
from agent_bridge.routes.sessions import start_session
from agent_bridge.session_manager import SessionManager
from agent_bridge.transport import SpawnTarget

pytestmark = pytest.mark.contract("agent_bridge.target_preferences")


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "COPILOT_HOME",
        "AGENT_BRIDGE_ACP_MODEL", "AGENT_CODESPACES_ACP_MODEL",
        "AGENT_BRIDGE_ACP_EFFORT", "AGENT_CODESPACES_ACP_EFFORT",
        "AGENT_BRIDGE_ACP_CONTEXT", "AGENT_CODESPACES_ACP_CONTEXT",
        "AGENT_BRIDGE_MODEL_PROPAGATE", "AGENT_CODESPACES_MODEL_PROPAGATE",
        "COPILOT_PROVIDER_BASE_URL", "COPILOT_MODEL", "COPILOT_OFFLINE",
    ):
        monkeypatch.delenv(key, raising=False)


def options(context: bool = False) -> list[dict[str, Any]]:
    values = [
        {"id": "model", "currentValue": "native", "options": [
            {"value": value} for value in ("native", "target", "requested", "local", "saved")
        ]},
        {"id": "reasoning_effort", "currentValue": "low",
         "options": [{"value": value} for value in ("low", "medium", "high")]},
    ]
    if context:
        values.append({"id": "context", "currentValue": "default",
                       "options": [{"value": "default"}, {"value": "long_context"}]})
    return values


def client(**kwargs: Any) -> tuple[AcpClient, list[tuple[str, dict[str, Any]]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    value = AcpClient(
        preference_source="target-settings",
        on_event=lambda kind, data: events.append((kind, data)),
        **kwargs,
    )
    value._connection = MagicMock()

    async def set_option(*, config_id: str, session_id: str, value: str) -> SimpleNamespace:
        response = copy.deepcopy(owner._verified_options)
        for option in response:
            if option["id"] == config_id:
                option["currentValue"] = value
        return SimpleNamespace(config_options=response)

    owner = value
    value._connection.set_config_option = AsyncMock(side_effect=set_option)
    value._acp_session_id = "session"
    return value, events


def connection(value: AcpClient) -> MagicMock:
    assert isinstance(value._connection, MagicMock)
    return value._connection


def calls(value: AcpClient) -> dict[str, str]:
    return {c.kwargs["config_id"]: c.kwargs["value"]
            for c in connection(value).set_config_option.call_args_list}


def run(awaitable: Awaitable[None]) -> None:
    async def scenario() -> None:
        await awaitable

    asyncio.run(scenario())


@pytest.mark.parametrize("raw,status", [
    (None, "missing"), ("not json", "error"), ("[]", "error"),
    ('{//comment\n"model":"target","effortLevel":"medium","contextTier":"long_context"}',
     "resolved"),
])
def test_execution_side_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str | None, status: str,
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    if raw is not None:
        settings = tmp_path / ".copilot" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(raw, encoding="utf-8")
    receipt = execution_settings(["copilot"], {}, 123)
    assert receipt["status"] == status
    assert validate_receipt(receipt, 123) is None  # Unsealed data is not authority.
    if status == "resolved":
        assert receipt["values"] == {
            "model": "target", "reasoning_effort": "medium", "context": "long_context",
        }


def test_backend_profile_and_opaque_launch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    receipt = execution_settings(
        ["copilot", "--model", "local", "--reasoning-effort=medium"],
        {"COPILOT_PROVIDER_BASE_URL": "http://localhost:1", "COPILOT_MODEL": "other"}, 123,
    )
    assert receipt["values"] == {"model": "local", "reasoning_effort": "medium"}
    assert set(receipt["sources"].values()) == {"launch-profile"}
    assert execution_receipt(["bash", "-lc", "copilot"], {}, 123)["status"] == "unsupported"
    assert validate_receipt(receipt, 456) is None
    assert validate_receipt({**receipt, "version": 2}, 123) is None


def test_executable_basename_cannot_attest_execution_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    fake = tmp_path / "copilot"
    fake.write_text("#!/bin/sh\nHOME=/other exec real-copilot\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for executable in (str(fake), "copilot", "copilot.exe"):
        receipt = execution_receipt([executable], {}, 123)
        assert receipt["status"] == "unsupported"
        assert receipt["values"] == {}
        assert receipt["reason"] == "unverified-executable-provenance"


def test_unattested_v1_values_and_provider_claims_are_rejected() -> None:
    receipt: dict[str, Any] = {"version": 1, "child_pid": 123, "status": "unsupported",
               "values": {"model": "target"}, "sources": {"model": "target-settings"}}
    assert validate_receipt(receipt, 123) is None
    receipt.update(values={}, sources={}, provider_selected=True)
    assert validate_receipt(receipt, 123) is None


@pytest.mark.parametrize("receipt", [
    None, {"version": 1, "child_pid": 123, "status": "missing", "values": {}, "sources": {}},
    {"version": 1, "child_pid": 123, "status": "unsupported", "values": {}, "sources": {}},
    {"version": 1, "child_pid": 999, "status": "missing", "values": {}, "sources": {}},
    b"not-json",
])
def test_hello_extension_and_legacy_peer(receipt: dict[str, Any] | bytes | None) -> None:
    async def scenario() -> None:
        payload = protocol.pack_u64(7) + protocol.pack_u64(123)
        if receipt is not None:
            payload += receipt if isinstance(receipt, bytes) else json.dumps(receipt).encode()
        reader = asyncio.StreamReader()
        reader.feed_data(protocol.encode(protocol.MsgType.HELLO, payload))
        reader.feed_eof()
        writer = MagicMock()
        writer.drain = AsyncMock()
        hello = await SessionHostClient(reader, writer).attach()
        assert (hello.max_seq, hello.child_pid) == (7, 123)
        assert protocol.unpack_u64(payload[:8]) == 7
        valid = (
            isinstance(receipt, dict) and receipt["child_pid"] == 123
            and receipt["status"] == "unsupported"
        )
        assert hello.preference_receipt == (receipt if valid else None)
    asyncio.run(scenario())


@pytest.mark.parametrize("size", [0, 7, 8, 15])
def test_short_hello_is_a_connection_error(size: int) -> None:
    async def scenario() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(protocol.encode(protocol.MsgType.HELLO, b"\0" * size))
        reader.feed_eof()
        writer = MagicMock()
        writer.drain = AsyncMock()
        with pytest.raises(ConnectionError, match="truncated cursor/PID prefix"):
            await SessionHostClient(reader, writer).attach()
    asyncio.run(scenario())


def test_host_sends_execution_bound_receipt() -> None:
    async def scenario() -> None:
        stdout = asyncio.StreamReader()
        stdout.feed_eof()
        child = SimpleNamespace(pid=123, returncode=0, stdout=stdout, stdin=None,
                                wait=AsyncMock(return_value=0))
        receipt = {"version": 1, "child_pid": 123, "status": "unsupported",
                   "values": {}, "sources": {}}
        host = SessionHost(cast(asyncio.subprocess.Process, child), preference_receipt=receipt)
        sock = None
        try:
            port = await host.serve(port=0)
            sock = await SessionHostClient.connect(port=port)
            hello = await sock.attach()
            assert hello.preference_receipt == receipt
        finally:
            if sock:
                await sock.close()
            await host.close()
    asyncio.run(scenario())


def test_golden_unsealed_settings_are_not_accepted_as_authority() -> None:
    async def scenario() -> None:
        fixture = json.loads((
            Path(__file__).parents[1] / "contract" / "fixtures" / "session-host"
            / "current" / "messages.json"
        ).read_text(encoding="utf-8"))["hello_preferences"]
        reader = asyncio.StreamReader()
        reader.feed_data(base64.b64decode(fixture["frame_base64"]))
        reader.feed_eof()
        writer = MagicMock()
        writer.drain = AsyncMock()
        hello = await SessionHostClient(reader, writer).attach()
        assert hello.preference_receipt is None
    asyncio.run(scenario())


@pytest.mark.parametrize("managed_local", [False, True])
def test_connection_propagates_host_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed_local: bool,
) -> None:
    from agent_bridge.session_host.spawner import LocalSpawner
    from agent_bridge.session_host_connection import _SessionHostConnectionMixin

    monkeypatch.setattr("agent_bridge.local_acp_preferences.local_execution_preferences",
                        lambda *_: pytest.fail("not an ordinary direct same-user launch"))
    monkeypatch.setattr("agent_bridge.transport.resolve_local_launch",
                        AsyncMock(return_value=(["worktree-launch"], str(tmp_path), {})))
    monkeypatch.setattr("agent_bridge.local_static_preparation.prepare_for_launch", AsyncMock())

    class HostConnectionHarness(_SessionHostConnectionMixin):
        _db: MagicMock
        _timeouts: SimpleNamespace
        _host_index: None

    async def scenario() -> None:
        manager = HostConnectionHarness()
        manager._db = MagicMock()
        manager._db.execute_read.return_value = []
        manager._timeouts = SimpleNamespace(session_start=1, session_new=1)
        manager._host_index = None
        receipt = {"version": 1, "child_pid": 123, "status": "unsupported",
                   "values": {}, "sources": {}}
        spawned = SimpleNamespace(local_port=1, child_pid=123, nonce="nonce", boundary="test")
        spawn = AsyncMock(return_value=spawned)
        monkeypatch.setattr(LocalSpawner, "spawn", spawn)
        spawner = LocalSpawner() if managed_local else SimpleNamespace(boundary="test", spawn=spawn)
        sock = SimpleNamespace(attach=AsyncMock(return_value=SimpleNamespace(
            preference_receipt=receipt,
        )), close=AsyncMock())
        streams = SimpleNamespace(reader=None, writer=None, aclose=AsyncMock(),
                                  child_exit_code=None)
        fake_client = SimpleNamespace(
            start_streams=AsyncMock(), new_session=AsyncMock(return_value="acp"),
            mark_transport_lost=lambda: None, mark_host_child_exited=lambda *_: None,
        )
        with (
            patch("agent_bridge.session_host.client.SessionHostClient.connect",
                  new=AsyncMock(return_value=sock)),
            patch("agent_bridge.session_host.acp_adapter.open_acp_streams",
                  new=AsyncMock(return_value=streams)),
            patch("agent_bridge.session_manager.AcpClient", return_value=fake_client) as factory,
        ):
            await manager._connect_via_session_host(
                SpawnTarget(type="local", cwd=str(tmp_path), env={SOURCE_ENV: "target-settings"},
                            project="fixture" if managed_local else None),
                tracker=MagicMock(), session_id="session", on_acp_event=lambda *_: None,
                permission_callback=None, spawner=spawner,
                remote_child_argv=None if managed_local else ["copilot"],
                remote_cwd=None if managed_local else "workspace",
            )
            assert factory.call_args.kwargs["preference_source"] == "target-settings"
            assert factory.call_args.kwargs["target_preferences"] == receipt
    asyncio.run(scenario())


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [
    "settings", "override", "failed-readback", "bad-settings", "optional-saturated",
])
async def test_same_user_isolated_non_repo_launch(
    session_manager: SessionManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    selection: str, real_process_table: None,
) -> None:
    from agent_procutil._interpreter import physical_executable
    from agent_remote_driver.session_host.child_io import CHILD_ENV_UNSET_ENV

    from agent_bridge import local_acp_preferences, local_launch_env
    from agent_bridge.session_host import spawner

    caller_home, target_home, target_dir = (tmp_path / name for name in (
        "caller-profile", "target-profile", "target-directory",
    ))
    for path in (caller_home, target_home, target_dir):
        path.mkdir()
    (caller_home / "settings.json").write_text('{"model":"saved"}', encoding="utf-8")
    (target_home / "settings.json").write_text(
        "{" if selection == "bad-settings" else '{"model":"target","effortLevel":"medium"}',
        encoding="utf-8",
    )
    monkeypatch.setenv("COPILOT_HOME", str(caller_home))
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1")
    monkeypatch.delenv("USE_TGREP", raising=False)
    test_thread = threading.current_thread()
    enabled = local_launch_env._agent_index_enabled

    def observe_launch_probe(*args: Any, **kwargs: Any) -> bool:
        assert threading.current_thread() is not test_thread
        assert selection != "optional-saturated"
        return enabled(*args, **kwargs)

    monkeypatch.setattr(local_launch_env, "_agent_index_enabled", observe_launch_probe)
    interpreter = physical_executable(getattr(sys, "_base_executable", sys.executable))
    assert interpreter is not None
    audit = tmp_path / "acp.jsonl"
    peer = """
import json, os, sys
from pathlib import Path

audit, selection = sys.argv[1:3]
choices = {"model": ["native", "target", "local", "requested"], "reasoning_effort": ["low", "medium", "high"]}
current = {"model": "native", "reasoning_effort": "low"}

def options():
    return [{"id": key, "name": key, "type": "select", "currentValue": current[key],
             "options": [{"value": value, "name": value} for value in values]}
            for key, values in choices.items()]

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method, params = request["method"], request.get("params", {})
    if method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {}}
    elif method == "session/new":
        with Path(audit).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps([os.getcwd(), params["cwd"], os.getenv("COPILOT_HOME"),
                                     os.getenv("COPILOT_MODEL")]) + "\\n")
        result = {"sessionId": "fixture-acp", "configOptions": options()}
    elif method == "session/set_config_option":
        if not (selection == "failed-readback" and params["configId"] == "model"):
            current[params["configId"]] = params["value"]
        result = {"configOptions": options()}
    else:
        raise AssertionError(method)
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""
    handles = []
    launch = spawner.launch_session_host

    def launch_fixture(args: list[str], **kwargs: Any) -> Any:
        assert args[1:3] == ["--acp", "--stdio"]
        handle = launch(
            [interpreter, "-u", "-c", peer, str(audit), selection, *args[1:]],
            state_dir=tmp_path / "host-state", **kwargs,
        )
        handles.append(handle)
        return handle

    monkeypatch.setattr("agent_bridge.transport._find_copilot", lambda *_a, **_kw: interpreter)
    monkeypatch.setattr(spawner, "launch_session_host", launch_fixture)
    app = SimpleNamespace(state=SimpleNamespace(session_manager=session_manager, agent_resolver=None))
    request = cast(Request, SimpleNamespace(app=app, headers={}))
    explicit = selection == "override"
    profile_key = "Copilot_Home" if sys.platform == "win32" else "COPILOT_HOME"
    optional_slots = threading.BoundedSemaphore(1)
    if selection == "optional-saturated":
        assert optional_slots.acquire(blocking=False)
        monkeypatch.setattr(local_acp_preferences, "_OPTIONAL_READ_SLOTS", optional_slots)
        monkeypatch.setattr(local_acp_preferences, "_MAX_WAITERS", 0)
    try:
        response = await start_session(StartSessionRequest(
            target_dir=str(target_dir), plugin_policy="isolated",
            preference_source="target-settings", env={
                profile_key: str(target_home), "HOME": str(tmp_path),
                "COPILOT_MODEL": "saved", "COPILOT_OFFLINE": "true",
                CHILD_ENV_UNSET_ENV: '["COPILOT_MODEL", "COPILOT_OFFLINE"]',
            },
            caller_session_id="fixture-caller",
            caller_owner_ref="fixture-machine/fixture-project/fixture-worktree",
            copilot_args=["--model=local", "--reasoning-effort=high"] if explicit else None,
            model="requested" if explicit or selection == "bad-settings" else None,
        ), request)
        session = session_manager.get_session(response.session_id)
        assert session is not None
        assert response.caller_session_id == "fixture-caller"
        assert session.target.caller_owner_ref == "fixture-machine/fixture-project/fixture-worktree"
        assert session.target.worktree_id is None and session.target.plugin_policy == "isolated"
        events = session_manager.db.get_events(response.session_id)
        application = next(event["data"] for event in events
                           if event["event_type"] == "preference_application")
        if selection == "bad-settings":
            assert response.status == SessionStatus.FAILED
            assert application["status"] == "error"
            assert application["requested"] == {"model": "requested"}
            assert not handles and not audit.exists()
            return
        cwd, acp_cwd, home, model_env = json.loads(audit.read_text(encoding="utf-8"))
        assert Path(cwd) == Path(acp_cwd) == target_dir
        assert Path(home) == target_home and model_env is None
        if selection == "failed-readback":
            assert response.status == SessionStatus.FAILED
            assert application["status"] == "error"
            assert application["failures"][0]["reason"] == "not-confirmed"
            assert not any(event["event_type"] == "preference_selected" for event in events)
        else:
            assert response.status == SessionStatus.IDLE
            assert application["effective"] == application["requested"] == (
                {"model": "requested", "reasoning_effort": "high"} if explicit else
                {"model": "target", "reasoning_effort": "medium"}
            )
    finally:
        if selection == "optional-saturated":
            optional_slots.release()
        for session in session_manager.list_sessions():
            if session.client is not None:
                host = cast(SessionHostClient | None, getattr(session.client, "session_host_client", None))
                if host is not None:
                    with contextlib.suppress(ConnectionError):
                        await host.terminate()
                await session.client.shutdown()
        for handle in handles:
            await asyncio.to_thread(handle.proc.wait, timeout=10)


def test_unconfigured_local_profile_requires_a_restorable_native_selection() -> None:
    value, events = client(
        target_preferences={"status": "missing", "values": {}}, local_target_settings=True,
    )
    run(value._apply_model_config(options()))
    assert value.confirmed_preferences["model"] == "native"
    assert value._preferences_ready
    assert next(data for kind, data in events if kind == "preference_application")[
        "status"
    ] == "native-default"
    restored, _ = client(confirmed_preferences=value.confirmed_preferences)
    run(restored._apply_model_config(options(), resuming=True))
    assert restored._preferences_ready

    value, events = client(
        target_preferences={"status": "missing", "values": {}}, local_target_settings=True,
    )
    with pytest.raises(PreferenceApplicationError):
        run(value._apply_model_config(options()[1:]))
    assert not value._preferences_ready
    assert not calls(value)
    application = next(data for kind, data in events if kind == "preference_application")
    assert application["failures"][0]["reason"] == "native-default-unconfirmed"


def test_unsupported_local_context_is_nonfatal_but_not_applied() -> None:
    value, events = client(
        target_preferences={"status": "resolved", "values": {"context": "long_context"}},
        local_target_settings=True,
    )
    run(value._apply_model_config(options()))
    assert value._preferences_ready and not calls(value)
    application = next(data for kind, data in events if kind == "preference_application")
    assert application["status"] == "unsupported"
    assert application["context_failures"][0]["reason"] == "not-advertised"


@pytest.mark.parametrize("invalid", ["oversized", "directory", "broken-link"])
def test_invalid_local_profile_is_not_missing(
    tmp_path: Path, invalid: str, native_file_symlink: Callable[[Path, Path], None],
) -> None:
    from agent_bridge.local_acp_preferences import local_execution_preferences

    settings = tmp_path / "settings.json"
    if invalid == "directory":
        settings.mkdir()
    elif invalid == "broken-link":
        native_file_symlink(settings, tmp_path / "absent")
    else:
        settings.write_bytes(b"{}" + b" " * (256 * 1024))
    receipt = local_execution_preferences(["copilot"], {"COPILOT_HOME": str(tmp_path)})
    assert receipt == {"status": "error", "reason": "settings-unavailable"}


def test_local_preferences_use_child_home_without_a_profile_override(tmp_path: Path) -> None:
    from agent_bridge.local_acp_preferences import local_execution_preferences

    profile = tmp_path / ".copilot"
    profile.mkdir()
    (profile / "settings.json").write_text('{"model":"target"}', encoding="utf-8")
    key = "USERPROFILE" if sys.platform == "win32" else "HOME"
    receipt = local_execution_preferences(["copilot"], {key: str(tmp_path)})
    assert receipt["values"] == {"model": "target"}


@pytest.mark.asyncio
async def test_timed_out_profile_read_keeps_its_worker_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge import local_acp_preferences as preference_reader

    slots = threading.BoundedSemaphore(1)
    started, release = threading.Event(), threading.Event()

    def blocked_read(*_args: Any) -> dict[str, Any]:
        assert threading.current_thread().daemon
        started.set()
        assert release.wait(5)
        return {"status": "missing"}

    monkeypatch.setattr(preference_reader, "_READ_SLOTS", slots)
    monkeypatch.setattr(preference_reader, "_MAX_WAITERS", 1)
    monkeypatch.setattr(preference_reader, "_PROFILE_READ_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(preference_reader, "local_execution_preferences", blocked_read)
    read = preference_reader.read_local_execution_preferences
    try:
        initial = asyncio.create_task(preference_reader.require_local_execution_preferences(
            ["copilot"], {}, timeout=240, on_event=lambda *_: None, requested={},
        ))
        assert await asyncio.to_thread(started.wait, 2)
        with pytest.raises(PreferenceApplicationError, match="settings-read-timeout"):
            await asyncio.wait_for(initial, timeout=2)
        waiting = asyncio.create_task(read(["copilot"], {}, timeout=2))
        await asyncio.sleep(0)
        assert (await read(["copilot"], {}, timeout=1))["reason"] == "settings-read-busy"
        release.set()
        assert (await waiting)["status"] == "missing"
    finally:
        release.set()
        assert await asyncio.to_thread(slots.acquire, True, 2)
        slots.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("elevated", [False, True])
async def test_optional_launch_defaults_keep_profile_worker_failure_local(
    monkeypatch: pytest.MonkeyPatch, elevated: bool,
) -> None:
    from agent_bridge import local_acp_preferences, local_launch_env

    profile_io = AsyncMock(side_effect=local_acp_preferences.LocalProfileIOError("settings-read-busy"))
    monkeypatch.setattr(local_acp_preferences, "run_local_profile_io", profile_io)
    monkeypatch.setattr(local_launch_env, "_agent_index_enabled", lambda *a, **kw: True)
    target = SpawnTarget(type="local", elevated=elevated, env={SOURCE_ENV: "target-settings"})
    environment = await local_launch_env.prepare_direct_launch_env_defaults({}, None, [], target)
    assert environment[local_launch_env.EVENT_LOG_ROTATION_ENV]
    if elevated:
        profile_io.assert_not_called()
        assert environment["USE_TGREP"] == "false"
    else:
        profile_io.assert_awaited_once()
        assert "USE_TGREP" not in environment


@pytest.mark.asyncio
@pytest.mark.parametrize("trust_config", ["oversized", "deeply-nested", "dangling-link"])
async def test_optional_defaults_do_not_guess_repo_trust_after_a_bounded_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trust_config: str,
    native_file_symlink: Callable[[Path, Path], None],
) -> None:
    from agent_bridge import local_launch_env
    from agent_bridge.local_acp_preferences import LOCAL_SETTINGS_MAX_BYTES

    work_dir = tmp_path / "checkout"
    work_dir.mkdir()
    profile = tmp_path / "profile"
    profile.mkdir()
    config = profile / "config.json"
    if trust_config == "dangling-link":
        native_file_symlink(config, tmp_path / "absent")
    elif trust_config == "deeply-nested":
        config.write_text('{"trustedFolders":' + "[" * 2000 + "0" + "]" * 2000 + "}", encoding="utf-8")
    else:
        config.write_text(
            json.dumps({"trustedFolders": [str(work_dir)]}) + " " * LOCAL_SETTINGS_MAX_BYTES,
            encoding="utf-8",
        )
    global_plugins = MagicMock(return_value=SimpleNamespace(
        authority=None, active={"agent-index@fixture": object()},
    ))
    monkeypatch.setattr("plugin_activation.resolve_active_plugins", global_plugins)
    env = {"COPILOT_HOME": str(profile), SOURCE_ENV: "target-settings"}
    defaults = await local_launch_env.prepare_direct_launch_env_defaults(
        env, str(work_dir), [], SpawnTarget(type="local", env=env),
    )
    assert defaults[local_launch_env.EVENT_LOG_ROTATION_ENV]
    assert "USE_TGREP" not in defaults
    global_plugins.assert_not_called()


def test_unequal_caller_target_and_context_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_bridge.acp_client.resolve_acp_model_config",
                        lambda: pytest.fail("target mode must not read caller settings"))
    receipt = {"status": "resolved", "values": {
        "model": "target", "reasoning_effort": "medium", "context": "long_context",
    }, "sources": {}}
    value, events = client(target_preferences=receipt)
    run(value._apply_model_config(options(context=True)))
    assert calls(value) == receipt["values"]
    assert value.confirmed_preferences == receipt["values"]
    value, events = client(target_preferences=receipt)
    run(value._apply_model_config(options()))
    fallback = next(data for kind, data in events if kind == "model_fallback")
    assert fallback["fallbacks"][0]["reason"] == "not-advertised"
    assert "context" not in value.confirmed_preferences


def test_missing_authority_never_uses_caller_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_bridge.acp_client.resolve_acp_model_config",
                        lambda: pytest.fail("caller fallback is forbidden"))
    value, events = client()
    with pytest.raises(PreferenceApplicationError):
        run(value._apply_model_config(options()))
    assert calls(value) == {}
    assert ("preference_resolution", {
        "source": "target-settings", "status": "unsupported", "reason": "authority-unavailable",
    }) in events
    assert value.confirmed_preferences == {}
    application = next(data for kind, data in events if kind == "preference_application")
    assert application["status"] == "unsupported"
    assert application["effective"]["model"] == "native"
    assert not any(kind == "preference_selected" for kind, _ in events)


def test_explicit_request_and_backend_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_ACP_MODEL", "target")
    receipt = {"status": "resolved", "values": {"model": "local"},
               "sources": {"model": "launch-profile"}}
    value, _ = client(target_preferences=receipt)
    run(value._apply_model_config(options()))
    assert calls(value)["model"] == "local"
    value, _ = client(target_preferences=receipt, model_override="requested")
    run(value._apply_model_config(options()))
    assert calls(value)["model"] == "requested"


def test_unoffered_and_failed_rpc_are_visible() -> None:
    value, events = client(model_override="requested")
    advertised = options()
    advertised[0]["options"] = []
    with pytest.raises(PreferenceApplicationError):
        run(value._apply_model_config(advertised))
    assert not calls(value)
    assert next(d for k, d in events if k == "model_fallback")["fallbacks"][0][
        "reason"
    ] == "not-offered"
    value, events = client(model_override="native", context_override="long_context")
    connection(value).set_config_option.side_effect = RuntimeError("test failure")
    with pytest.raises(PreferenceApplicationError, match="required model/effort was not verified"):
        run(value._apply_model_config(options(context=True)))
    assert not any(kind in {"usage_update", "model_applied"} for kind, _ in events)
    assert next(d for k, d in events if k == "model_fallback")["fallbacks"][0][
        "reason"
    ] == "rpc-failed"
    assert "context" not in value.confirmed_preferences


def test_load_and_recreate_preserve_confirmed_choices() -> None:
    receipt = {"status": "resolved", "values": {"model": "target"}, "sources": {}}
    for resuming in (True, False):
        value, _ = client(
            target_preferences=receipt, model_override="requested",
            confirmed_preferences={"model": "saved", "reasoning_effort": "high"},
        )
        run(value._apply_model_config(options(), resuming=resuming))
        assert calls(value) == {"model": "saved", "reasoning_effort": "high"}
    value, _ = client(target_preferences=receipt, model_override="requested")
    with pytest.raises(PreferenceApplicationError):
        run(value._apply_model_config(options(), resuming=True))
    assert calls(value) == {}
    assert value.confirmed_preferences == {}


def test_selected_notification_and_persistence() -> None:
    value, events = client()
    changed = options()
    changed[0]["currentValue"] = "saved"
    update = ConfigOptionUpdate.model_construct(config_options=changed)
    value._handle_session_update(update)
    assert not events
    value._preferences_ready = True
    value._handle_session_update(update)
    snapshot = next(data for kind, data in events if kind == "preference_selected")
    assert snapshot["model"] == "saved"
    value.confirmed_preferences["context"] = "long_context"
    value._handle_session_update(update)
    assert "context" not in value.confirmed_preferences
    db = MagicMock()
    db.execute_read.return_value = [{"data_json": json.dumps(snapshot)}]
    target = SpawnTarget(type="local", env={SOURCE_ENV: "target-settings"}, copilot_args=[])
    assert client_preferences(target, db, "session")["confirmed_preferences"] == snapshot
    db.flush.assert_called_once()
    assert "LIMIT 1" in db.execute_read.call_args.args[0]


@pytest.mark.parametrize("failure", [
    "not-offered", "not-advertised", "rpc-failed", "not-confirmed", "readback-unavailable",
])
def test_required_model_failure_never_claims_a_ready_selection(failure: str) -> None:
    value, events = client(model_override="requested")
    offered = options()
    if failure == "not-offered":
        offered[0]["options"] = [{"value": "native"}]
    elif failure == "not-advertised":
        offered = offered[1:]
    elif failure == "rpc-failed":
        connection(value).set_config_option.side_effect = RuntimeError("test failure")
    elif failure == "not-confirmed":
        connection(value).set_config_option.side_effect = None
        connection(value).set_config_option.return_value = SimpleNamespace(config_options=options())
    else:
        connection(value).set_config_option.side_effect = None
        connection(value).set_config_option.return_value = SimpleNamespace()
    with pytest.raises(PreferenceApplicationError):
        run(value._apply_model_config(offered))
    assert not value._preferences_ready
    assert not any(kind in {"model_applied", "preference_selected"} for kind, _ in events)
    assert value.confirmed_preferences == {}
    application = next(data for kind, data in events if kind == "preference_application")
    assert application["status"] in {"unsupported", "error"}
    assert application["effective"].get("model") != "requested"


def test_failed_restore_keeps_the_prior_confirmed_intent() -> None:
    value, events = client(confirmed_preferences={"model": "saved"})
    connection(value).set_config_option.side_effect = None
    connection(value).set_config_option.return_value = SimpleNamespace(config_options=options())
    with pytest.raises(PreferenceApplicationError):
        run(value._apply_model_config(options(), resuming=True))
    assert value.confirmed_preferences == {"model": "saved"}
    assert not any(kind == "preference_selected" for kind, _ in events)


def test_execution_receipt_honors_copilot_home_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_home = tmp_path / "user"
    (default_home / ".copilot").mkdir(parents=True)
    (default_home / ".copilot" / "settings.json").write_text(
        json.dumps({"model": "default-model"}), encoding="utf-8",
    )
    dev_drive = tmp_path / "dev-drive-copilot"
    dev_drive.mkdir()
    (dev_drive / "settings.json").write_text(
        json.dumps({"model": "dev-drive-model", "effortLevel": "high"}), encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", lambda: default_home)
    monkeypatch.delenv("COPILOT_HOME", raising=False)

    receipt = execution_settings(
        ["copilot"],
        {"COPILOT_HOME": str(dev_drive)},
        child_pid=123,
    )
    assert receipt["status"] == "resolved"
    assert receipt["values"]["model"] == "dev-drive-model"
    assert receipt["values"]["reasoning_effort"] == "high"


def test_grouped_advertised_model_choice_is_verified() -> None:
    value, _ = client(model_override="requested")
    offered = options()
    offered[0]["options"] = [{"group": "choices", "options": [{"value": "requested"}]}]
    run(value._apply_model_config(offered))
    assert value.confirmed_preferences["model"] == "requested"


def test_final_readback_cannot_change_model_behind_effort() -> None:
    value, events = client(model_override="requested", effort_override="medium")
    original = connection(value).set_config_option.side_effect

    async def reset_model(**kwargs: Any) -> SimpleNamespace:
        result = await original(**kwargs)
        assert isinstance(result, SimpleNamespace)
        if kwargs["config_id"] == "reasoning_effort":
            result.config_options[0]["currentValue"] = "native"
        return result

    connection(value).set_config_option.side_effect = reset_model
    with pytest.raises(PreferenceApplicationError):
        run(value._apply_model_config(options()))
    assert not any(kind == "preference_selected" for kind, _ in events)
    application = next(data for kind, data in events if kind == "preference_application")
    assert application["effective"]["model"] == "native"


def test_intentional_native_provider_precedes_cloud_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_ACP_MODEL", "target")
    receipt = {"status": "resolved", "provider_selected": True,
               "values": {"reasoning_effort": "medium"}, "sources": {}}
    value, _ = client(target_preferences=receipt)
    run(value._apply_model_config(options()))
    assert calls(value) == {"reasoning_effort": "medium"}
    assert value.confirmed_preferences["model"] == "native"


@pytest.mark.asyncio
@pytest.mark.parametrize("current,expected", [
    ("native", SessionStatus.FAILED), ("requested", SessionStatus.IDLE),
])
async def test_manager_never_readies_an_unverified_model(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch, current: str,
    expected: SessionStatus, permitted_provider_hosting: None,
) -> None:
    from agent_bridge.hosted_transport_launch import HostedLaunchCustody

    launched: list[list[str]] = []
    reaped: list[str] = []

    async def spawn(self: HostedLaunchCustody, child_argv: list[str], **_kwargs: Any) -> Any:
        launched.append(child_argv)
        spawned: Any = SimpleNamespace(
            local_port=1, host_pid=0, child_pid=0, nonce="nonce", boundary="local",
            protocol_version=1, state_file="", aclose=AsyncMock(),
        )
        self.spawned = spawned
        return spawned

    async def reap(self: HostedLaunchCustody, _manager: Any, session_id: str, _reason: str) -> Any:
        if self.spawned is None:
            return None
        if self.reaped is None:
            reaped.append(session_id)
            self.reaped = {"pid": 0, "host_pid": 0, "reaped": True}
        return self.reaped

    sock = SimpleNamespace(
        attach=AsyncMock(return_value=SimpleNamespace(preference_receipt=None)),
        close=AsyncMock(), terminate=AsyncMock(),
    )
    streams = SimpleNamespace(reader=None, writer=None, aclose=AsyncMock(), child_exit_code=None)
    monkeypatch.setattr(HostedLaunchCustody, "spawn", spawn)
    monkeypatch.setattr(HostedLaunchCustody, "reap", reap)
    monkeypatch.setattr("agent_bridge.session_host.client.SessionHostClient.connect",
                        AsyncMock(return_value=sock))
    monkeypatch.setattr("agent_bridge.session_host.acp_adapter.open_acp_streams",
                        AsyncMock(return_value=streams))
    created: list[AcpClient] = []

    def factory(**kwargs: Any) -> AcpClient:
        value = AcpClient(**kwargs)
        monkeypatch.setattr(value, "start_streams", AsyncMock())
        monkeypatch.setattr(value, "shutdown", AsyncMock())
        value._connection = MagicMock()
        offered = options()
        offered[0]["currentValue"] = current
        value._connection.new_session = AsyncMock(return_value=SimpleNamespace(
            session_id="acp", config_options=offered,
        ))
        value._connection.set_config_option = AsyncMock(return_value=SimpleNamespace(
            config_options=offered,
        ))
        created.append(value)
        return value

    monkeypatch.setattr("agent_bridge.session_manager.AcpClient", factory)
    session = await session_manager.start_session(
        SpawnTarget(type="command", spawn_command=["fake-provider"],
                    env={SOURCE_ENV: "target-settings"}),
        model="requested",
    )
    assert session.status == expected
    assert launched and launched[0][-1] == "fake-provider"
    assert created[0]._preferences_ready == (expected == SessionStatus.IDLE)
    events = session_manager.db.get_events(session.session_id)
    selected = [event for event in events if event["event_type"] == "preference_selected"]
    if expected == SessionStatus.FAILED:
        assert not selected
        assert reaped == [session.session_id]
    else:
        assert reaped == []
        assert selected[-1]["data"]["model"] == "requested"


def test_client_capability_gate_and_legacy_default() -> None:
    bridge = BridgeClient("http://localhost:1", "test")
    bridge._daemon_proto = (TARGET_PREFERENCES_PROTOCOL_VERSION - 1, 1)
    with patch.object(bridge, "_request", return_value={}) as request:
        with pytest.raises(BridgeClientError):
            bridge.start_session(preference_source="target-settings")
        request.assert_not_called()
        bridge.start_session()
        assert "preference_source" not in request.call_args.args[2]
        bridge._daemon_proto = (TARGET_PREFERENCES_PROTOCOL_VERSION, 1)
        bridge.start_session(preference_source="target-settings", context="long_context")
        assert request.call_args.args[2]["preference_source"] == "target-settings"
    assert ServiceConfig().preference_source == "caller-settings"


@pytest.mark.parametrize("policy", ["", False, 0, {}, []])
def test_client_rejects_every_explicit_invalid_policy_before_request(policy: Any) -> None:
    bridge = BridgeClient("http://localhost:1", "test")
    bridge._daemon_proto = (TARGET_PREFERENCES_PROTOCOL_VERSION - 1, 1)
    with patch.object(bridge, "_request", return_value={}) as request:
        with pytest.raises(ValueError, match="unsupported preference_source"):
            bridge.start_session(preference_source=policy)
        request.assert_not_called()


@pytest.mark.parametrize("policy", ["target-settings", "target-setting", "null", "false", "''"])
def test_invalid_target_configuration_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, policy: str,
) -> None:
    from agent_bridge import config

    monkeypatch.setattr(config, "config_dir", lambda: tmp_path)
    (tmp_path / "config.yaml").write_text(
        f"preference_source: {policy}\nport: not-a-port\n", encoding="utf-8",
    )
    with pytest.raises(ValueError, match="refusing caller-settings fallback"):
        config.load_config()


@pytest.mark.parametrize("text", [
    "preference_source: target-settings\nport: [",
    "preference_source: target-settings\nbad: 'unterminated",
    "- preference_source: target-settings\n",
])
def test_unparseable_authority_configuration_refuses_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str,
) -> None:
    from agent_bridge import config

    monkeypatch.setattr(config, "config_dir", lambda: tmp_path)
    (tmp_path / "config.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="refusing caller-settings fallback"):
        config.load_config()


def test_unreadable_authority_configuration_refuses_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_bridge import config

    monkeypatch.setattr(config, "config_dir", lambda: tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text("preference_source: target-settings", encoding="utf-8")
    original = Path.read_text

    def read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == path:
            raise PermissionError("test read failure")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    with pytest.raises(ValueError, match="refusing caller-settings fallback"):
        config.load_config()


@pytest.mark.parametrize("text", [
    "default_env:\n  AGENT_BRIDGE_PREFERENCE_SOURCE: target-settings\nbad: [",
    "default_env: false\n",
    "default_env:\n  AGENT_BRIDGE_PREFERENCE_SOURCE: target-setting\n",
    "preference_source: target-settings\n",
])
def test_invalid_repo_authority_configuration_refuses_fallback(tmp_path: Path, text: str) -> None:
    from agent_bridge import config

    path = tmp_path / ".copilot-extensions" / "agent-bridge" / "config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="refusing authority fallback"):
        config.load_repo_bridge_config(tmp_path)


def test_unreadable_repo_authority_configuration_refuses_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_bridge import config

    path = tmp_path / ".copilot-extensions" / "agent-bridge" / "config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("default_env: {}", encoding="utf-8")
    original = Path.read_text

    def read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == path:
            raise PermissionError("test repository read failure")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    with pytest.raises(ValueError, match="refusing authority fallback"):
        config.load_repo_bridge_config(tmp_path)


@pytest.mark.parametrize("env", [
    {"COPILOT_PROVIDER_BASE_URL": "http://localhost:1"},
    {"COPILOT_OFFLINE": "1"},
])
def test_real_request_owned_provider_intent_preserves_native_model(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str],
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_ACP_MODEL", "target")
    target = SpawnTarget(type="local", env={SOURCE_ENV: "target-settings", **env}, copilot_args=[])
    kwargs = client_preferences(target)
    assert kwargs.pop("preference_source") == "target-settings"
    assert kwargs["provider_intent"]
    instance, _ = client(**kwargs)
    run(instance._apply_model_config(options()))
    assert calls(instance) == {}
    assert instance.confirmed_preferences["model"] == "native"


def test_affinity_reuse_cannot_ignore_explicit_preferences_or_provider() -> None:
    from agent_bridge.preference_requests import reused_preference_source

    existing = SimpleNamespace(
        target=SimpleNamespace(env={SOURCE_ENV: "target-settings"}),
        client=SimpleNamespace(
            _preferences_ready=True,
            confirmed_preferences={"model": "saved", "reasoning_effort": "medium"},
        ),
    )
    assert reused_preference_source(
        StartSessionRequest(model="saved", effort="medium"), existing,
    ) == "target-settings"
    for request in (
        StartSessionRequest(model="requested"),
        StartSessionRequest(env={"COPILOT_PROVIDER_BASE_URL": "http://localhost:1"}),
        StartSessionRequest(copilot_args=["--model=requested"]),
    ):
        with pytest.raises(HTTPException) as error:
            reused_preference_source(request, existing)
        assert error.value.status_code == 409
    existing.target.env = {}
    assert reused_preference_source(
        StartSessionRequest(model="requested"), existing,
    ) == "caller-settings"
    for request in (
        StartSessionRequest(context="long_context"),
        StartSessionRequest(env={CONTEXT_ENV: "long_context"}),
    ):
        with pytest.raises(HTTPException) as error:
            reused_preference_source(request, existing)
        assert error.value.status_code == 422


def test_target_propagation_off_keeps_explicit_environment_choices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_MODEL_PROPAGATE", "0")
    monkeypatch.setenv("AGENT_BRIDGE_ACP_MODEL", "target")
    monkeypatch.setenv("AGENT_BRIDGE_ACP_EFFORT", "medium")
    instance, _ = client()
    run(instance._apply_model_config(options()))
    assert calls(instance) == {"model": "target", "reasoning_effort": "medium"}
    assert instance.confirmed_preferences["model"] == "target"


@pytest.mark.parametrize("policy", ["", "target-setting"])
def test_invalid_policy_environment_never_selects_another_authority(policy: str) -> None:
    from agent_bridge.preference_requests import apply_request_preferences, reused_preference_source

    request = StartSessionRequest(env={SOURCE_ENV: policy})
    target = SimpleNamespace(env={})
    state = SimpleNamespace(config=ServiceConfig())
    with pytest.raises(HTTPException) as error:
        apply_request_preferences(request, state, target)
    assert error.value.status_code == 422
    with pytest.raises(HTTPException) as error:
        reused_preference_source(request, SimpleNamespace(target=target))
    assert error.value.status_code == 422


@pytest.mark.parametrize("key,value", [("model", "requested"), ("reasoning_effort", "medium")])
def test_unoffered_already_current_value_cannot_ready_target_mode(key: str, value: str) -> None:
    instance, events = client(model_override="native" if key != "model" else value,
                              effort_override=value if key == "reasoning_effort" else None)
    offered = options()
    selected = next(item for item in offered if item["id"] == key)
    selected["currentValue"] = value
    selected["options"] = []
    with pytest.raises(PreferenceApplicationError):
        run(instance._apply_model_config(offered))
    assert not instance._preferences_ready
    assert not any(kind == "preference_selected" for kind, _ in events)
    applied = [data for kind, data in events if kind == "model_applied"]
    assert not any(key in data for data in applied)


def test_rpc_current_value_must_remain_offered() -> None:
    instance, events = client(model_override="requested")
    readback = options()
    readback[0]["currentValue"] = "requested"
    readback[0]["options"] = []
    connection(instance).set_config_option.side_effect = None
    connection(instance).set_config_option.return_value = SimpleNamespace(config_options=readback)
    with pytest.raises(PreferenceApplicationError):
        run(instance._apply_model_config(options()))
    assert not instance._preferences_ready
    assert not any(kind == "preference_selected" for kind, _ in events)


def test_route_persists_policy_as_request_owned_env() -> None:
    async def scenario() -> None:
        mgr = MagicMock()
        mgr.is_draining = False
        mgr.start_session = AsyncMock(return_value=SimpleNamespace(
            session_id="new", name="new", status=SessionStatus.IDLE, caller_session_id=None,
        ))
        request = cast(Request, SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            session_manager=mgr, config=ServiceConfig(preference_source="target-settings"),
        ))))
        response = await start_session(StartSessionRequest(context="long_context"), request)
        assert response.preference_source == "target-settings"
        call = mgr.start_session.call_args
        target = call.args[0]
        assert target.env[SOURCE_ENV] == "target-settings"
        assert call.kwargs["env_overrides"] == target.env
        with pytest.raises(HTTPException):
            await start_session(StartSessionRequest(
                preference_source="caller-settings", context="long_context",
            ), request)
    asyncio.run(scenario())
