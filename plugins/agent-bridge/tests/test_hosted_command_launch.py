"""Same-machine command agents prepared for, and connected through, a local Session Host.

An unelevated local provider command's prepared process becomes a local
Session Host's child, so a bridge restart detaches it like any hosted session.
Every other shape (SSH, an SSH client command, a far-side venue, an
agent-containers member, an elevated agent) is refused here. Routing at
session start is covered in ``test_hosted_session_routing``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge import hosted_transport_prepare
from agent_bridge.hosted_transport_prepare import (
    HostedLaunch,
    child_exit_handler,
    hostable_locally,
    prepare_hosted_launch,
)
from agent_bridge.transport import SpawnTarget


@pytest.fixture
def admitted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[SpawnTarget]:
    checked: list[SpawnTarget] = []

    async def allow(target: SpawnTarget, **_: Any) -> None:
        checked.append(target)

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", allow)
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path / "config"))
    return checked


def _split_unset(env: dict[str, str] | None) -> tuple[dict[str, str], list[str]]:
    from agent_remote_driver.session_host.child_io import CHILD_ENV_UNSET_ENV

    rest = dict(env or {})
    return rest, json.loads(rest.pop(CHILD_ENV_UNSET_ENV, "[]"))


# ---------------------------------------------------------------------------
# prepare_hosted_launch: the launch description a local Session Host runs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_command_target_prepares_its_spawn_command_child(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch,
) -> None:
    argv, env = ["provider", "exec", "--stdio"], {"PROVIDER": "1"}
    prepared = AsyncMock(return_value=(argv, env))
    monkeypatch.setattr("agent_bridge.transport.prepare_command_launch", prepared)
    monkeypatch.setattr("agent_bridge.transport.spawn_raw", AsyncMock(side_effect=AssertionError))
    target = SpawnTarget(type="command", spawn_command=list(argv))

    launch = await prepare_hosted_launch(target)

    assert (launch.argv, launch.boundary, launch.policy_checked) == (argv, "command", True)
    # The prepared environment is complete: every other ambient name is unset.
    assert _split_unset(launch.env) == (env, sorted(n for n in os.environ if n not in env))
    # The child starts where a directly owned child did: the bridge's directory.
    assert launch.cwd == os.getcwd()
    prepared.assert_awaited_once_with(target)


@pytest.mark.asyncio
async def test_command_launch_unsets_the_bridge_virtualenv_in_the_child(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "bridge-venv"))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "bridge-home"))
    target = SpawnTarget(type="command", spawn_command=["provider", "exec", "--stdio"])

    launch = await prepare_hosted_launch(target)

    env, unset = _split_unset(launch.env)
    assert "VIRTUAL_ENV" not in env and "PYTHONHOME" not in env
    assert {"VIRTUAL_ENV", "PYTHONHOME"} <= set(unset)
    assert not set(unset) & set(env)
    assert admitted == [target]


_RELAY_COMMAND = [sys.executable, "-m", "agent_bridge", "acp-connect",
                  "ws://127.0.0.1:50000/acp/worker", "--stdio"]


@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [["sudo", "-A", "copilot", "--acp"], _RELAY_COMMAND],
                         ids=["sudo-wrapped", "elevated-relay"])
async def test_elevated_agent_is_never_hosted_under_an_unelevated_host(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    """An unelevated Host cannot own or stop a root child tree."""
    prepared = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr("agent_bridge.transport.prepare_command_launch", prepared)
    target = SpawnTarget(type="command", spawn_command=list(argv), elevated=True)

    assert not hostable_locally(target)
    with pytest.raises(RuntimeError, match="elevated Session Host"):
        await prepare_hosted_launch(target)
    prepared.assert_not_awaited()
    assert admitted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [
    ["sudo", "-A", "provider", "--acp"],
    ["env", "X=1", "doas", "provider"],
    [r"C:\Tools\gsudo.exe", "provider"],
    ["runas", "/user:Administrator", "provider"],
    ["env", "-P", "/usr/bin", "sudo", "-A", "provider"],
], ids=["sudo", "env-doas", "gsudo", "runas", "env-P-sudo"])
async def test_an_elevation_wrapper_command_is_never_hosted_unelevated(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    """A static ``sudo -A`` command is elevated even when the target is not marked so."""
    prepared = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr("agent_bridge.transport.prepare_command_launch", prepared)
    target = SpawnTarget(type="command", spawn_command=list(argv))

    assert not target.elevated
    assert not hostable_locally(target)
    with pytest.raises(RuntimeError, match="elevation wrapper"):
        await prepare_hosted_launch(target)
    prepared.assert_not_awaited()
    assert admitted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [
    ["env", "-S", "ssh mesh-host"],
    ["env", "--split-string=sudo -A provider"],
    ["env", "-Z", "sudo", "-A", "provider"],
    ["sudo", "--frobnicate", "provider"],
], ids=["short", "long", "unknown-env-option", "unknown-sudo-option"])
async def test_an_uninspectable_command_fails_loud(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    monkeypatch.setattr(
        "agent_bridge.transport.prepare_command_launch", AsyncMock(side_effect=AssertionError),
    )
    target = SpawnTarget(type="command", spawn_command=list(argv))
    # Routed to the hosted path so that the refusal is loud, not a bridge-owned child.
    assert hostable_locally(target)
    with pytest.raises(RuntimeError, match="cannot be inspected"):
        await prepare_hosted_launch(target)
    assert admitted == []


@pytest.mark.asyncio
async def test_unknown_target_shape_fails_loud(admitted: list[SpawnTarget]) -> None:
    with pytest.raises(RuntimeError, match="no Session Host transport"):
        await prepare_hosted_launch(SpawnTarget(type="mystery"))
    with pytest.raises(ValueError, match="Remote ACP"):
        await prepare_hosted_launch(SpawnTarget(type="remote-acp"))
    assert admitted == []


@pytest.mark.asyncio
async def test_ssh_target_is_refused_under_a_local_host(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.connect import ConnectError, ConnectStage, ConnectTracker

    monkeypatch.setattr("agent_bridge.transport.prepare_ssh_launch", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr("agent_bridge.transport.spawn_ssh", AsyncMock(side_effect=AssertionError))
    events: list[dict[str, Any]] = []
    tracker = ConnectTracker(lambda _e, d: events.append(d))

    with pytest.raises(ConnectError) as ei:
        await prepare_hosted_launch(SpawnTarget(type="ssh", host="mesh-host"), tracker=tracker)

    assert ei.value.stage is ConnectStage.SSH_TO_TARGET and ei.value.retryable is False
    assert "mesh-host" in str(ei.value) and "target machine" in str(ei.value)
    assert any(d["status"] == "failed" and d["retryable"] is False for d in events)
    assert admitted == []


_CODESPACE_COMMAND = ["agent-codespaces", "ssh", "cs-one", "--stdio", "--remote-cmd", "copilot --acp"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [
    SpawnTarget(type="command", spawn_command=["venue", "exec"], container={"name": "box"}),
    SpawnTarget(type="command", spawn_command=["venue", "exec"], codespace={"name": "cs-one"}),
    SpawnTarget(type="command", spawn_command=list(_CODESPACE_COMMAND)),
], ids=["container", "codespace-metadata", "codespace-command"])
async def test_far_side_venue_transport_is_never_hosted_locally(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch, target: SpawnTarget,
) -> None:
    monkeypatch.setattr(
        "agent_bridge.transport.prepare_command_launch", AsyncMock(side_effect=AssertionError),
    )
    assert not hostable_locally(target)
    with pytest.raises(RuntimeError, match="far-side Session Host"):
        await prepare_hosted_launch(target)
    assert admitted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [
    SpawnTarget(type="command", spawn_command=["member", "exec"], container={}),
    SpawnTarget(type="command", spawn_command=["member", "exec"],
                venue={"kind": "container", "provider": "agent-containers"}),
], ids=["container-metadata", "venue-provider"])
async def test_agent_containers_member_is_never_hosted_locally(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch, target: SpawnTarget,
) -> None:
    monkeypatch.setattr(
        "agent_bridge.transport.prepare_command_launch", AsyncMock(side_effect=AssertionError),
    )
    assert not hostable_locally(target)
    with pytest.raises(RuntimeError, match="agent-containers member"):
        await prepare_hosted_launch(target)
    assert admitted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [
    ["ssh", "mesh-host", "copilot", "--acp"],
    ["env", "A=1", "sudo", "-A", "/usr/bin/ssh", "mesh-host"],
    ["gh", "codespace", "ssh", "-c", "unregistered"],
])
async def test_ssh_client_command_is_refused_under_a_local_host(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    """A persisted command target that runs an SSH client fails loud, never hosted."""
    monkeypatch.setattr(
        "agent_bridge.transport.prepare_command_launch", AsyncMock(side_effect=AssertionError),
    )
    target = SpawnTarget(type="command", spawn_command=list(argv))
    # Routed to the hosted path so that the refusal is loud, not a bridge-owned child.
    assert hostable_locally(target)
    with pytest.raises(RuntimeError, match="runs an SSH client"):
        await prepare_hosted_launch(target)
    assert admitted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [
    ["agent-codespaces", "--verbose", "ssh", "--stdio", "cs-1", "--remote-cmd=copilot --acp"],
    ["agent-codespaces", "-v", "ssh", "cs-1"],
    ["agent-codespaces", "--config=x", "ssh", "cs-1"],
    ["env", "X=1", "agent-codespaces", "--verbose", "ssh", "cs-1"],
    ["sudo", "-A", "gh", "cs", "ssh", "-c", "cs-1"],
    ["gh", "--repo", "owner/repo", "codespace", "ssh", "-c", "cs-1"],
    ["agent-codespaces", "list"],
    ["python", "-m", "agent_codespaces", "-v", "exec", "cs-1"],
])
async def test_codespace_client_command_is_never_hosted_locally(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    """A CodeSpace client always reaches a CodeSpace, whatever its options."""
    monkeypatch.setattr(
        "agent_bridge.transport.prepare_command_launch", AsyncMock(side_effect=AssertionError),
    )
    target = SpawnTarget(type="command", spawn_command=list(argv))
    assert hostable_locally(target)
    with pytest.raises(RuntimeError, match="runs an? (SSH|CodeSpace) client"):
        await prepare_hosted_launch(target)
    assert admitted == []


@pytest.mark.parametrize(("target", "hosted"), [
    (SpawnTarget(type="command", spawn_command=["provider", "exec"]), True),
    (SpawnTarget(type="command", spawn_command=["provider"], venue={"kind": "container"}), True),
    (SpawnTarget(type="local"), False),
    (SpawnTarget(type="ssh", host="mesh-host"), False),
    (SpawnTarget(type="remote-acp"), False),
    (SpawnTarget(type="mystery"), False),
    (SpawnTarget(type="command", spawn_command=["provider"], elevated=True), False),
    (SpawnTarget(type="command", spawn_command=["sudo", "-A", "provider"]), False),
], ids=["provider", "plain-container-kind", "local", "ssh", "remote-acp", "unknown", "elevated",
        "sudo-wrapped"])
def test_hostable_locally_selects_only_unelevated_same_machine_commands(
    target: SpawnTarget, hosted: bool,
) -> None:
    assert hostable_locally(target) is hosted


# ---------------------------------------------------------------------------
# The child-exit callback surfaces a hosted child's stderr tail
# ---------------------------------------------------------------------------


async def _surfaced() -> None:
    await asyncio.gather(*list(hosted_transport_prepare._TAIL_READS))


@pytest.mark.asyncio
async def test_child_exit_handler_surfaces_the_stderr_tail_once(tmp_path: Path) -> None:
    log_file = tmp_path / "child.log"
    log_file.write_text("first line\nssh: connect to host mesh-host: refused\n")
    client = SimpleNamespace(_connection_loss_error="Session Host child exited (code=255)")
    exits: list[int] = []
    client.mark_host_child_exited = exits.append
    events: list[tuple[str, dict[str, Any]]] = []

    handler = child_exit_handler(client, str(log_file), lambda e, d: events.append((e, d)))
    handler(255)
    handler(255)
    await _surfaced()

    assert exits == [255, 255]
    assert [d["text"] for e, d in events if e == "acp_child_log"] == [
        "first line", "ssh: connect to host mesh-host: refused",
    ]
    assert client._connection_loss_error.endswith("ssh: connect to host mesh-host: refused")
    # Without a log the client's own callback is used unchanged.
    assert child_exit_handler(client, None) == client.mark_host_child_exited


@pytest.mark.asyncio
async def test_child_exit_notifies_at_once_and_reads_the_tail_off_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exit callback runs in the ACP relay task: slow storage never stalls it.

    The client hears of the exit before the (slow) log read starts, the loop
    keeps ticking through the read, and the late tail never overwrites an
    error the client set after the exit.
    """
    import threading

    release = threading.Event()

    def slow_tail(_path: str, *_a: Any) -> str:
        release.wait(5)
        return "late tail"

    monkeypatch.setattr(hosted_transport_prepare, "_read_stderr_tail", slow_tail)
    client = SimpleNamespace(_connection_loss_error=None)
    exits: list[int] = []

    def mark(code: int) -> None:
        exits.append(code)
        client._connection_loss_error = f"Session Host child exited (code={code})"

    client.mark_host_child_exited = mark
    handler = child_exit_handler(client, str(tmp_path / "child.log"))
    started = time.monotonic()
    handler(3)
    assert time.monotonic() - started < 0.5
    assert exits == [3]

    ticks = 0
    for _ in range(10):
        await asyncio.sleep(0.01)
        ticks += 1
    assert ticks == 10 and hosted_transport_prepare._TAIL_READS
    client._connection_loss_error = "a newer error"
    release.set()
    await _surfaced()
    assert client._connection_loss_error == "a newer error"


# ---------------------------------------------------------------------------
# End to end: a real local Session Host hosting a command transport child
# ---------------------------------------------------------------------------


_FAKE_TRANSPORT_SRC = (
    "import asyncio, json, os, sys, time, acp\n"
    "from acp.schema import InitializeResponse, NewSessionResponse, AgentCapabilities\n"
    "mode = sys.argv[1]\n"
    "with open(sys.argv[2], 'w') as fh:\n"
    "    json.dump({k: os.environ.get(k) for k in\n"
    "               ('AGENT_BRIDGE_SESSION_ID', 'HOSTED_MARK', 'VIRTUAL_ENV')}, fh)\n"
    "with open(sys.argv[2] + '.cwd', 'w') as fh:\n"
    "    fh.write(os.getcwd())\n"
    "print('transport stderr: ' + mode, file=sys.stderr, flush=True)\n"
    "if mode == 'exit':\n"
    "    time.sleep(0.2)\n"
    "    sys.exit(3)\n"
    "if mode == 'stall':\n"
    "    time.sleep(60)\n"
    "class Agent:\n"
    "    async def initialize(self, protocol_version, **kw):\n"
    "        return InitializeResponse(protocol_version=protocol_version, agent_capabilities=AgentCapabilities())\n"
    "    async def new_session(self, cwd, **kw):\n"
    "        return NewSessionResponse(session_id='hosted-command-sess')\n"
    "    def __getattr__(self, name):\n"
    "        if name.startswith('_') or name == 'on_connect':\n"
    "            raise AttributeError(name)\n"
    "        async def _noop(*a, **k):\n"
    "            return None\n"
    "        return _noop\n"
    "asyncio.run(acp.run_agent(Agent()))\n"
)


def _pid_alive(pid: int) -> bool:
    from agent_bridge.hosted_transport_launch import _process_gone

    return not _process_gone(pid)


@contextlib.asynccontextmanager
async def _hosted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, *, relative: bool = False,
) -> Any:
    from agent_bridge.db import Database
    from agent_bridge.session_manager import SessionManager

    checks: list[SpawnTarget] = []

    async def allow(target: SpawnTarget, **_: Any) -> None:
        checks.append(target)

    def refuse_local_path(*_: Any, **__: Any) -> None:
        raise AssertionError("a hosted transport is not a local copilot launch")

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", allow)
    monkeypatch.setattr("agent_bridge.hosting_policy.require_path_hosting", refuse_local_path)
    monkeypatch.setattr("agent_bridge.transport.resolve_local_launch", AsyncMock(side_effect=AssertionError))
    lock_writes = AsyncMock()
    monkeypatch.setattr("agent_bridge.bridge_lock.write", lock_writes)
    remembered = MagicMock()
    monkeypatch.setattr("agent_bridge.privileged_plugins.remember_host_launch", remembered)
    work = tmp_path / "work"
    work.mkdir()
    script = work / "fake_transport.py"
    script.write_text(_FAKE_TRANSPORT_SRC)
    env_file = work / f"child-env-{mode}.json"
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "bridge-venv"))
    argv = [sys.executable, str(script), mode, str(env_file)]
    # The bridge runs from its own directory (the daemon's is its config
    # directory), never from a checkout whose policy refuses agent hosting.
    monkeypatch.chdir(work)
    if relative:
        # A command written relative to the bridge's working directory.
        argv = [sys.executable, script.name, mode, env_file.name]
    target = SpawnTarget(
        type="command", spawn_command=argv,
        env={"HOSTED_MARK": "1"},
    )
    db = Database(tmp_path / "s.db")
    manager = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
    session = SimpleNamespace(
        session_id=f"sid-{mode}", target=target, mcp_servers=[],
        model_override=None, effort_override=None,
    )
    custody = manager._hosted_launch_custody()
    state = SimpleNamespace(
        manager=manager, session=session, custody=custody, checks=checks,
        lock_writes=lock_writes, remembered=remembered, env_file=env_file,
    )
    try:
        yield state
    except BaseException:
        await _retire_through_custody(state, report=False)
        raise
    else:
        await _retire_through_custody(state, report=True)
    finally:
        db.close()


async def _retire_through_custody(state: Any, *, report: bool) -> None:
    """Stop the test's own launch through its custody; never kill a bare pid.

    The custody signals only the Host whose creation identity it pinned, so a
    reused pid is never touched. A launch not confirmed gone is reported.
    """
    if state.custody.spawned is None:
        return
    result = await state.custody.reap(state.manager, state.session.session_id, "test teardown")
    if result is not None and not result.get("reaped"):
        message = f"hosted launch cleanup unconfirmed: {result}"
        if report:
            pytest.fail(message)
        logging.getLogger(__name__).warning(message)


@pytest.mark.asyncio
async def test_command_transport_runs_as_a_reattachable_host_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _hosted(tmp_path, monkeypatch, "serve") as hosted:
        client, acp_sid = await asyncio.wait_for(hosted.manager._connect_owned_host(
            hosted.session, on_acp_event=lambda *_: None, permission_callback=None,
            custody=hosted.custody,
        ), timeout=30)
        try:
            assert acp_sid == "hosted-command-sess"
            # The policy check ran once, while preparing the launch.
            assert hosted.checks == [hosted.session.target]
            child_env = json.loads(hosted.env_file.read_text())
            assert child_env == {
                "AGENT_BRIDGE_SESSION_ID": "sid-serve", "HOSTED_MARK": "1", "VIRTUAL_ENV": None,
            }
            rec = hosted.manager._host_index.get("sid-serve")
            assert rec is not None and rec.boundary == "local"
            assert rec.child_pid == hosted.custody.spawned.child_pid
            extra = rec.extra or {}
            assert extra["hosted_transport"] == "command"
            assert extra["host_process_start"] and extra["child_process_start"]
            # An auto-approving launch is not recorded as manual.
            assert "manual_permissions" not in extra
            assert Path(extra["stderr_log"]).is_file()
            # No local copilot evidence or worktree lock describes a transport.
            hosted.lock_writes.assert_not_called()
            hosted.remembered.assert_not_called()

            # Detaching leaves the Host and its transport child running.
            await client.shutdown()
            await asyncio.sleep(0.2)
            assert _pid_alive(rec.host_pid) and _pid_alive(rec.child_pid)
        finally:
            with contextlib.suppress(Exception):
                await client.shutdown()


@pytest.mark.asyncio
async def test_an_already_prepared_child_is_launched_without_preparing_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A relaunch prepares before it retires; the connector reuses that preparation."""
    async with _hosted(tmp_path, monkeypatch, "serve") as hosted:
        prepared = await prepare_hosted_launch(hosted.session.target, session_id="sid-serve")
        again = AsyncMock(side_effect=AssertionError)
        monkeypatch.setattr(hosted_transport_prepare, "prepare_hosted_launch", again)
        client, acp_sid = await asyncio.wait_for(hosted.manager._connect_owned_host(
            hosted.session, on_acp_event=lambda *_: None, permission_callback=None,
            custody=hosted.custody, hosted=prepared,
        ), timeout=30)
        try:
            assert acp_sid == "hosted-command-sess"
            again.assert_not_awaited()
            assert hosted.checks == [hosted.session.target]
        finally:
            with contextlib.suppress(Exception):
                await client.shutdown()


@pytest.mark.asyncio
async def test_relative_command_starts_in_the_bridge_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _hosted(tmp_path, monkeypatch, "serve", relative=True) as hosted:
        client, acp_sid = await asyncio.wait_for(hosted.manager._connect_owned_host(
            hosted.session, on_acp_event=lambda *_: None, permission_callback=None,
            custody=hosted.custody,
        ), timeout=30)
        try:
            assert acp_sid == "hosted-command-sess"
            # The relative script and its relative output both resolved against
            # the bridge's directory, never the Host's state or config directory.
            cwd_file = Path(str(hosted.env_file) + ".cwd")
            assert Path(cwd_file.read_text()).resolve() == (tmp_path / "work").resolve()
        finally:
            with contextlib.suppress(Exception):
                await client.shutdown()


@pytest.mark.asyncio
async def test_transport_exit_during_startup_reports_its_stderr_and_is_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _hosted(tmp_path, monkeypatch, "exit") as hosted:
        with pytest.raises(Exception) as ei:
            await asyncio.wait_for(hosted.manager._connect_owned_host(
                hosted.session, on_acp_event=lambda *_: None, permission_callback=None,
                custody=hosted.custody,
            ), timeout=30)

        assert "transport stderr: exit" in str(ei.value)
        spawned = hosted.custody.spawned
        assert spawned is not None
        assert not _pid_alive(spawned.host_pid) and not _pid_alive(spawned.child_pid)
        assert hosted.manager._host_index.get("sid-exit") is None


@pytest.mark.asyncio
async def test_stalled_transport_timeout_carries_its_stderr_tail_and_is_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.connect import ConnectError

    async with _hosted(tmp_path, monkeypatch, "stall") as hosted:
        hosted.manager._timeouts.session_start = 3.0
        events: list[tuple[str, dict[str, Any]]] = []

        with pytest.raises(ConnectError):
            await asyncio.wait_for(hosted.manager._connect_owned_host(
                hosted.session, on_acp_event=lambda e, d: events.append((e, d)),
                permission_callback=None, custody=hosted.custody,
            ), timeout=30)

        stalls = [d for e, d in events if e == "acp_launch_timeout"]
        assert len(stalls) == 1 and "transport stderr: stall" in stalls[0]["stderr_tail"]
        spawned = hosted.custody.spawned
        assert spawned is not None
        assert not _pid_alive(spawned.host_pid) and not _pid_alive(spawned.child_pid)
        assert hosted.manager._host_index.get("sid-stall") is None


@pytest.mark.asyncio
async def test_a_failed_hosted_start_commits_its_intent_before_the_host_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No socket terminate precedes the custody's retiring marker and hold."""
    from agent_remote_driver.session_host.client import SessionHostClient

    from agent_bridge import hosted_transport_launch
    from agent_bridge.connect import ConnectError

    terminated: list[bool] = []
    real_terminate = SessionHostClient.terminate

    async def spy_terminate(self: Any, *a: Any, **k: Any) -> Any:
        terminated.append(True)
        return await real_terminate(self, *a, **k)

    monkeypatch.setattr(SessionHostClient, "terminate", spy_terminate)
    index_readable = {"value": False}
    real_mark = hosted_transport_launch.mark_index_retiring

    def mark(*a: Any, **k: Any) -> Any:
        return real_mark(*a, **k) if index_readable["value"] else None

    monkeypatch.setattr(hosted_transport_launch, "mark_index_retiring", mark)
    async with _hosted(tmp_path, monkeypatch, "stall") as hosted:
        hosted.manager._timeouts.session_start = 2.0
        with pytest.raises(ConnectError, match="cleanup is inconclusive"):
            await asyncio.wait_for(hosted.manager._connect_owned_host(
                hosted.session, on_acp_event=lambda *_: None, permission_callback=None,
                custody=hosted.custody,
            ), timeout=30)

        # The marker could not be committed, so nothing stopped the Host.
        spawned = hosted.custody.spawned
        assert spawned is not None
        assert terminated == []
        assert _pid_alive(spawned.host_pid) and _pid_alive(spawned.child_pid)
        # Once it commits, the custody stops the launch through its Host.
        index_readable["value"] = True
        result = await hosted.custody.reap(hosted.manager, "sid-stall", "retry")
        assert result is not None and result["reaped"], result
        assert terminated == []


@pytest.mark.asyncio
async def test_an_unheld_failed_start_refuses_the_next_launch_until_it_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No index record and no hold: the custody itself is kept for the session."""
    from agent_bridge import hosted_cleanup_pending, hosted_transport_prepare
    from agent_bridge.connect import ConnectError

    real_write = hosted_cleanup_pending._write
    storage = {"ok": False}

    def write(*a: Any, **k: Any) -> Any:
        if not storage["ok"]:
            raise OSError("disk full")
        return real_write(*a, **k)

    monkeypatch.setattr(hosted_cleanup_pending, "_write", write)
    monkeypatch.setattr(hosted_transport_prepare, "_UNSETTLED", {})
    async with _hosted(tmp_path, monkeypatch, "stall") as hosted:
        hosted.manager._timeouts.session_start = 2.0
        with pytest.raises(ConnectError):
            await asyncio.wait_for(hosted.manager._connect_owned_host(
                hosted.session, on_acp_event=lambda *_: None, permission_callback=None,
                custody=hosted.custody,
            ), timeout=30)
        first = hosted.custody.spawned
        assert first is not None and _pid_alive(first.host_pid) and _pid_alive(first.child_pid)
        # The ledger is empty, so only the kept custody refuses a second launch.
        assert hosted_cleanup_pending.settled("sid-stall")

        second = hosted.manager._hosted_launch_custody()
        with pytest.raises(hosted_cleanup_pending.HostedCleanupPendingError):
            await asyncio.wait_for(hosted.manager._connect_owned_host(
                hosted.session, on_acp_event=lambda *_: None, permission_callback=None,
                custody=second,
            ), timeout=30)
        assert second.spawned is None
        assert _pid_alive(first.host_pid) and _pid_alive(first.child_pid)

        # Storage recovery restores the receipt, not admission's stop authority.
        storage["ok"] = True
        third = hosted.manager._hosted_launch_custody()
        argv = list(hosted.session.target.spawn_command)
        argv[2] = "serve"
        serve = SpawnTarget(type="command", spawn_command=argv, env={"HOSTED_MARK": "1"})
        with pytest.raises(hosted_cleanup_pending.HostedCleanupPendingError):
            await hosted.manager._connect_owned_host(
                hosted.session, on_acp_event=lambda *_: None, permission_callback=None,
                custody=third, target=serve,
            )
        assert third.spawned is None
        assert _pid_alive(first.host_pid) and _pid_alive(first.child_pid)
        await hosted_transport_prepare.settle_local_launch_for_session_end(
            hosted.manager, "sid-stall", exact=False,
        )
        client, acp_sid = await asyncio.wait_for(hosted.manager._connect_owned_host(
            hosted.session, on_acp_event=lambda *_: None, permission_callback=None,
            custody=third, target=serve,
        ), timeout=30)
        hosted.custody = third
        try:
            assert acp_sid == "hosted-command-sess"
            assert not _pid_alive(first.host_pid) and not _pid_alive(first.child_pid)
            assert hosted_transport_prepare._UNSETTLED == {}
        finally:
            with contextlib.suppress(Exception):
                await client.shutdown()


@pytest.mark.asyncio
async def test_a_cancelled_start_closes_its_connection_after_recording_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation after attachment, retirement deferred: the connection still closes."""
    from agent_remote_driver.session_host.client import SessionHostClient

    from agent_bridge import hosted_transport_launch

    terminated: list[bool] = []
    real_terminate = SessionHostClient.terminate

    async def spy_terminate(self: Any, *a: Any, **k: Any) -> Any:
        terminated.append(True)
        return await real_terminate(self, *a, **k)

    monkeypatch.setattr(SessionHostClient, "terminate", spy_terminate)
    index_readable = {"value": False}
    real_mark = hosted_transport_launch.mark_index_retiring

    def mark(*a: Any, **k: Any) -> Any:
        return real_mark(*a, **k) if index_readable["value"] else None

    monkeypatch.setattr(hosted_transport_launch, "mark_index_retiring", mark)
    async with _hosted(tmp_path, monkeypatch, "stall") as hosted:
        hosted.manager._timeouts.session_start = 30.0
        task = asyncio.ensure_future(hosted.manager._connect_owned_host(
            hosted.session, on_acp_event=lambda *_: None, permission_callback=None,
            custody=hosted.custody,
        ))
        deadline = time.monotonic() + 20
        while len(hosted.custody._connection) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        sock, streams = hosted.custody._connection
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=30)

        # Nothing was signalled (the marker never committed) and no TERMINATE
        # was sent, yet the streams and socket are closed.
        assert terminated == [] and hosted.custody.cleanup_pending
        assert sock._closed and all(t.done() for t in streams._tasks)
        assert hosted.custody._connection == []
        index_readable["value"] = True
        result = await hosted.custody.reap(hosted.manager, "sid-stall", "retry")
        assert result is not None and result["reaped"], result
        assert terminated == []


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True], ids=["no hold", "permission held"])
async def test_keep_auto_approve_never_overrides_a_durable_permission_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool,
) -> None:
    monkeypatch.setattr(
        "agent_bridge.retained_session_recovery.permission_held", lambda *_a: held,
    )
    async with _hosted(tmp_path, monkeypatch, "serve") as hosted:
        client, _ = await asyncio.wait_for(hosted.manager._connect_owned_host(
            hosted.session, on_acp_event=lambda *_: None, permission_callback=AsyncMock(),
            custody=hosted.custody, keep_auto_approve=True,
        ), timeout=30)
        try:
            # The override spares only the supplied callback, never a hold.
            assert client.auto_approve is (not held)
            # A held launch is recorded as manual, so a reattach keeps it so.
            rec = hosted.manager._host_index.get("sid-serve")
            assert rec is not None
            assert (rec.extra or {}).get("manual_permissions", False) is held
        finally:
            with contextlib.suppress(Exception):
                await client.shutdown()


@pytest.mark.asyncio
async def test_hosted_launch_carries_its_own_child_and_custody(tmp_path: Path) -> None:
    from agent_bridge.db import Database
    from agent_bridge.session_manager import SessionManager

    db = Database(tmp_path / "s.db")
    try:
        manager = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
        with pytest.raises(ValueError, match="carries its own child"):
            await manager._connect_via_session_host(
                SpawnTarget(type="command", spawn_command=["provider"]),
                tracker=None, session_id="sid-mixed", on_acp_event=lambda *_: None,
                permission_callback=None, mcp_servers=[], spawner=MagicMock(),
                hosted_launch=HostedLaunch(argv=["provider"]), remote_child_argv=["other"],
            )
    finally:
        db.close()
