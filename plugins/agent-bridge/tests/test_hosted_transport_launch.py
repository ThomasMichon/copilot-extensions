"""SSH and command ACP sessions run under a local Session Host.

No ACP session drives its agent over a bridge-owned transport process: the
prepared ssh client / provider command becomes a Session Host child, is
recorded in the durable host index (so a drain preserves it and a restarted
bridge reattaches it), and is reaped when its start fails or it is stopped.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge.db import Database
from agent_bridge.hosted_transport_launch import HostedLaunch, prepare_hosted_launch
from agent_bridge.session_status import SessionStatus
from agent_bridge.session_manager import SessionManager
from agent_bridge.transport import SpawnTarget

_ENV_KEYS = ("HOSTED_MARKER", "AGENT_BRIDGE_SESSION_ID", "VIRTUAL_ENV", "PYTHONHOME")
_FAKE_AGENT_SRC = (
    "import asyncio, json, os, sys, time, acp\n"
    "from acp.schema import InitializeResponse, NewSessionResponse, AgentCapabilities\n"
    "out = os.environ.get('HOSTED_ENV_OUT')\n"
    "if out:\n"
    "    with open(out, 'w') as fh:\n"
    f"        json.dump({{k: os.environ.get(k) for k in {_ENV_KEYS!r}}}, fh)\n"
    "if os.environ.get('HOSTED_CWD_OUT'):\n"
    "    with open(os.environ['HOSTED_CWD_OUT'], 'w') as fh:\n"
    "        fh.write(os.getcwd())\n"
    "if os.environ.get('HOSTED_STDERR'):\n"
    "    sys.stderr.write(os.environ['HOSTED_STDERR'] + '\\n')\n"
    "    sys.stderr.flush()\n"
    "    time.sleep(float(os.environ.get('HOSTED_STALL', '0.5')))\n"
    "    sys.exit(255)\n"
    "class Agent:\n"
    "    async def initialize(self, protocol_version, **kw):\n"
    "        return InitializeResponse(protocol_version=protocol_version, agent_capabilities=AgentCapabilities())\n"
    "    async def new_session(self, cwd, **kw):\n"
    "        if os.environ.get('HOSTED_FAIL_NEW_SESSION'):\n"
    "            raise RuntimeError('agent refused the session')\n"
    "        return NewSessionResponse(session_id='hosted-sess')\n"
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


def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return False


def _kill(*pids: int | None) -> None:
    for pid in pids:
        if not pid:
            continue
        with contextlib.suppress(Exception):
            if sys.platform == "win32":
                import subprocess

                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            else:
                os.kill(pid, signal.SIGKILL)


# ---------------------------------------------------------------------------
# prepare_hosted_launch: the launch description a Session Host consumes
# ---------------------------------------------------------------------------


@pytest.fixture
def admitted(monkeypatch: pytest.MonkeyPatch) -> list[SpawnTarget]:
    checked: list[SpawnTarget] = []

    async def allow(target: SpawnTarget, **_: Any) -> None:
        checked.append(target)

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", allow)
    return checked


@pytest.mark.asyncio
async def test_ssh_target_prepares_a_self_contained_ssh_child(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = MagicMock()
    manager.direct_stdio_command = AsyncMock(
        return_value=(["ssh", "-o", "RemoteCommand=none", "-T", "-R", "40001:127.0.0.1:50001",
                       "--", "mesh-host", "copilot --acp"],
                      {"SSH_AUTH_SOCK": "agent.sock"}),
    )
    forwards = [(40001, 50001)]
    prepare_ssh = AsyncMock(return_value=(manager, "copilot --acp", forwards))
    monkeypatch.setattr("agent_bridge.transport.prepare_ssh_launch", prepare_ssh)
    monkeypatch.setattr("agent_bridge.transport.spawn_ssh", AsyncMock(side_effect=AssertionError))
    target = SpawnTarget(type="ssh", host="mesh-host")

    launch = await prepare_hosted_launch(target, connect_timeout=12.0, session_id="sid-1")

    assert launch.boundary == "ssh"
    assert launch.argv[0] == "ssh" and "mesh-host" in launch.argv
    # The profile's pinned environment is complete: nothing ambient leaks in.
    assert _split_unset(launch.env) == ({"SSH_AUTH_SOCK": "agent.sock"}, _ambient_except("SSH_AUTH_SOCK"))
    assert launch.cwd is not None and os.path.isabs(launch.cwd) and Path(launch.cwd).is_dir()
    assert admitted == [target]
    assert prepare_ssh.await_args is not None
    assert prepare_ssh.await_args.kwargs["connect_timeout"] == 12.0
    assert prepare_ssh.await_args.kwargs["session_id"] == "sid-1"
    # The hosted client outlives the bridge's connection: it owns its forwards.
    assert prepare_ssh.await_args.kwargs["own_forwards"] is True
    # The client's config checks run where the Host will start the client.
    manager.direct_stdio_command.assert_awaited_once_with(
        "mesh-host", "copilot --acp", port_forwards=forwards, cwd=launch.cwd,
    )


@pytest.mark.asyncio
async def test_ssh_client_that_cannot_own_its_forwards_is_refused(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.connect import ConnectError, ConnectStage, ConnectTracker

    manager = MagicMock()
    manager.direct_stdio_command = AsyncMock(
        side_effect=ValueError(
            "A forward the SSH configuration for mesh-host declares contends for "
            "a requested remote listener",
        ),
    )
    monkeypatch.setattr(
        "agent_bridge.transport.prepare_ssh_launch",
        AsyncMock(return_value=(manager, "copilot --acp", ["-R 21000:127.0.0.1:7001"])),
    )
    events: list[dict[str, Any]] = []
    tracker = ConnectTracker(lambda _e, d: events.append(d))

    with pytest.raises(ConnectError) as ei:
        await prepare_hosted_launch(SpawnTarget(type="ssh", host="mesh-host"), tracker=tracker)

    assert ei.value.stage is ConnectStage.SSH_TO_TARGET and ei.value.retryable is False
    assert "self-contained SSH client" in str(ei.value) and "contends" in str(ei.value)
    assert any(d["status"] == "failed" and d["retryable"] is False for d in events)


@pytest.mark.asyncio
async def test_windows_proxied_route_is_a_named_non_retryable_limitation(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ssh_manager.self_contained_launch import ProxiedRouteUnsupportedError

    from agent_bridge.connect import ConnectError, ConnectStage, ConnectTracker

    manager = MagicMock()
    manager.direct_stdio_command = AsyncMock(
        side_effect=ProxiedRouteUnsupportedError("route to mesh-host is proxied"),
    )
    monkeypatch.setattr(
        "agent_bridge.transport.prepare_ssh_launch",
        AsyncMock(return_value=(manager, "copilot --acp", ["-R 21000:127.0.0.1:7001"])),
    )
    events: list[dict[str, Any]] = []
    tracker = ConnectTracker(lambda _e, d: events.append(d))

    with pytest.raises(ConnectError) as ei:
        await prepare_hosted_launch(SpawnTarget(type="ssh", host="mesh-host"), tracker=tracker)

    assert ei.value.stage is ConnectStage.SSH_TO_TARGET and ei.value.retryable is False
    assert "Windows bridge cannot use a proxied route" in str(ei.value)
    assert "mesh-host" in str(ei.value)
    assert isinstance(ei.value.__cause__, ProxiedRouteUnsupportedError)
    assert any(d["status"] == "failed" and d["retryable"] is False for d in events)


@pytest.mark.asyncio
@pytest.mark.parametrize(("elevated", "boundary"), [(False, "command"), (True, "elevated")])
async def test_command_target_prepares_its_spawn_command_child(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch, elevated: bool, boundary: str,
) -> None:
    argv = ["sudo", "-A", "copilot", "--acp"] if elevated else ["provider", "exec", "--stdio"]
    env = {"SUDO_ASKPASS": "/askpass"} if elevated else {"PROVIDER": "1"}
    monkeypatch.setattr(
        "agent_bridge.transport.prepare_command_launch", AsyncMock(return_value=(argv, env)),
    )
    monkeypatch.setattr("agent_bridge.transport.spawn_raw", AsyncMock(side_effect=AssertionError))
    target = SpawnTarget(type="command", spawn_command=list(argv), elevated=elevated)

    launch = await prepare_hosted_launch(target)

    assert (launch.argv, launch.boundary) == (argv, boundary)
    assert _split_unset(launch.env) == (env, _ambient_except(*env))


def _split_unset(env: dict[str, str] | None) -> tuple[dict[str, str], list[str]]:
    from agent_remote_driver.session_host.child_io import CHILD_ENV_UNSET_ENV

    rest = dict(env or {})
    return rest, json.loads(rest.pop(CHILD_ENV_UNSET_ENV, "[]"))


def _ambient_except(*names: str) -> list[str]:
    return sorted(name for name in os.environ if name not in names)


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


@pytest.mark.parametrize("capture", [False, True])
def test_custody_never_unsets_a_name_its_final_environment_supplies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capture: bool,
) -> None:
    from agent_remote_driver.session_host.child_io import CHILD_ENV_UNSET_ENV, CHILD_STDERR_LOG_ENV

    from agent_bridge.hosted_transport_launch import HostedLaunchCustody
    from agent_bridge.session_host.local_spawner import LocalSpawner

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path / "config"))
    seen: dict[str, Any] = {}

    async def spawn(self: Any, child_argv: list[str], **kwargs: Any) -> object:
        seen.update(kwargs)
        return object()

    monkeypatch.setattr(LocalSpawner, "spawn", spawn)
    monkeypatch.setattr(HostedLaunchCustody, "_retain", lambda self, spawned: None)
    custody = HostedLaunchCustody()
    custody.capture_stderr = capture
    prepared = {CHILD_ENV_UNSET_ENV: json.dumps(["AGENT_BRIDGE_SESSION_ID", "VIRTUAL_ENV"])}

    asyncio.run(custody.spawn(
        ["provider"], session_id="sid-1", env={**prepared, "AGENT_BRIDGE_SESSION_ID": "sid-1"},
    ))

    env = seen["env"]
    assert json.loads(env[CHILD_ENV_UNSET_ENV]) == ["VIRTUAL_ENV"]
    assert env["AGENT_BRIDGE_SESSION_ID"] == "sid-1"
    assert (CHILD_STDERR_LOG_ENV in env) is capture
    if capture:
        log_path = Path(env[CHILD_STDERR_LOG_ENV])
        assert log_path.parent == tmp_path / "config" / "hosted-stderr"
        assert custody.stderr_log == str(log_path)


@pytest.mark.asyncio
async def test_elevated_relay_token_stays_off_the_hosted_command_line(
    admitted: list[SpawnTarget], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from agent_bridge import elevated
    from agent_bridge.acp_connect import ACP_CONNECT_TOKEN_ENV

    secret = "relay-secret-7f3a"
    monkeypatch.setattr(elevated, "is_process_elevated", lambda: False)
    monkeypatch.setattr(elevated, "ensure_running", lambda **_: secret)
    monkeypatch.setattr(elevated, "discovered_port", lambda **_: 59051)
    persisted = [sys.executable, "-m", "agent_bridge", "acp-connect",
                 "ws://127.0.0.1:50000/acp/worker", "--token", "stale-token", "--stdio"]
    target = SpawnTarget(type="command", spawn_command=persisted, elevated=True)

    with caplog.at_level(logging.DEBUG, logger="agent-bridge"):
        launch = await prepare_hosted_launch(target)

    assert launch.argv[-3:] == ["acp-connect", "ws://127.0.0.1:59051/acp/worker", "--stdio"]
    assert not any(secret in arg or "stale-token" in arg for arg in launch.argv)
    assert launch.env[ACP_CONNECT_TOKEN_ENV] == secret
    assert secret not in caplog.text


@pytest.mark.asyncio
async def test_unknown_target_shape_fails_loud(admitted: list[SpawnTarget]) -> None:
    with pytest.raises(RuntimeError, match="no Session Host transport"):
        await prepare_hosted_launch(SpawnTarget(type="mystery"))
    with pytest.raises(ValueError, match="Remote ACP"):
        await prepare_hosted_launch(SpawnTarget(type="remote-acp"))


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
    with pytest.raises(RuntimeError, match="far-side Session Host"):
        await prepare_hosted_launch(target)
    assert admitted == []


# ---------------------------------------------------------------------------
# End to end: a real local Session Host hosting the transport child
# ---------------------------------------------------------------------------


@pytest.fixture
def hosted_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Route SSH/command preparation to a fake ACP agent hosted for real."""
    script = tmp_path / "fake_agent.py"
    script.write_text(_FAKE_AGENT_SRC)
    env_out = tmp_path / "child-env.json"
    state: dict[str, Any] = {"prepared": [], "env_out": env_out}

    async def prepare(target: SpawnTarget, **kwargs: Any) -> HostedLaunch:
        state["prepared"].append((target.type, kwargs.get("session_id")))
        boundary = "ssh" if target.type == "ssh" else "command"
        return HostedLaunch(
            argv=[sys.executable, str(script)],
            env={"HOSTED_MARKER": f"prepared-{boundary}", "HOSTED_ENV_OUT": str(env_out),
                 **state.get("extra_env", {})},
            cwd=str(tmp_path), boundary=boundary,
        )

    async def never(*_: Any, **__: Any) -> None:
        raise AssertionError("an ACP session must not drive a bridge-owned transport process")

    monkeypatch.setattr("agent_bridge.hosted_transport_launch.prepare_hosted_launch", prepare)
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    for name in ("spawn", "spawn_ssh", "spawn_raw", "spawn_local"):
        monkeypatch.setattr(f"agent_bridge.transport.{name}", never)
    monkeypatch.setattr("agent_bridge.session_manager.spawn", never)
    return state


_TARGETS = {
    "ssh": lambda: SpawnTarget(type="ssh", host="mesh-host", ssh_shell="bash"),
    "command": lambda: SpawnTarget(type="command", spawn_command=["provider", "exec", "--stdio"]),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(_TARGETS))
async def test_hosted_transport_survives_restart_and_stops_on_request(
    tmp_path: Path, hosted_child: dict[str, Any], caplog: pytest.LogCaptureFixture, kind: str,
) -> None:
    dbpath, statedir = tmp_path / "s.db", str(tmp_path / "hosts")
    host_pid = child_pid = None
    caplog.set_level(logging.INFO, logger="agent-bridge")
    try:
        db1 = Database(dbpath)
        mgr1 = SessionManager(db1, session_host_state_dir=statedir)
        session = await asyncio.wait_for(mgr1.start_session(_TARGETS[kind]()), timeout=30)
        sid = session.session_id

        assert session.status == SessionStatus.IDLE
        assert session.acp_session_id == "hosted-sess"
        assert hosted_child["prepared"] == [(kind, sid)]
        assert mgr1._host_index is not None
        rec = mgr1._host_index.get(sid)
        assert rec is not None and rec.boundary == "local"
        assert rec.extra.get("hosted_transport") == kind
        host_pid, child_pid = rec.host_pid, rec.child_pid
        assert session.pid == child_pid and _pid_alive(child_pid)
        seen = json.loads(hosted_child["env_out"].read_text())
        assert (seen["HOSTED_MARKER"], seen["AGENT_BRIDGE_SESSION_ID"]) == (f"prepared-{kind}", sid)
        assert f"mode=session-host boundary={kind}" in caplog.text
        # The drain preserves exactly the sessions with a live Host record.
        assert sid in {r.session_id for r in mgr1._live_host_records()}

        # Restart: the outgoing bridge detaches; the Host and its child survive.
        assert session.client is not None
        await session.client.shutdown()
        db1.close()
        mgr1._host_index.release_all(mgr1._generation_id)
        await asyncio.sleep(0.2)
        assert _pid_alive(host_pid) and _pid_alive(child_pid)

        db2 = Database(dbpath)
        mgr2 = SessionManager(db2, session_host_state_dir=statedir)
        assert await asyncio.wait_for(mgr2.reattach_session_hosts(), timeout=30) == 1
        s2 = mgr2.get_session(sid)
        assert s2 is not None and s2.status == SessionStatus.IDLE
        assert s2.client is not None and s2.client.pid == child_pid
        assert s2.target.type == kind
        assert mgr2._host_index is not None
        assert mgr2._host_index.get(sid).extra.get("hosted_transport") == kind

        # An explicit stop ends the hosted transport rather than detaching it.
        await mgr2.stop_session(sid)
        assert _wait_gone(child_pid)
        assert mgr2._host_index.get(sid) is None
        db2.close()
    finally:
        _kill(child_pid, host_pid)


@pytest.mark.asyncio
async def test_failed_hosted_start_reaps_host_and_child(
    tmp_path: Path, hosted_child: dict[str, Any],
) -> None:
    hosted_child["extra_env"] = {"HOSTED_FAIL_NEW_SESSION": "1"}
    db = Database(tmp_path / "s.db")
    mgr = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
    child_pid = None
    try:
        session = await asyncio.wait_for(mgr.start_session(_TARGETS["ssh"]()), timeout=30)

        assert session.status is SessionStatus.FAILED
        assert hosted_child["env_out"].exists()  # the hosted child really ran
        assert session.event_log is not None
        cleanup = [e.data for e in session.event_log.get_events() if e.event == "failed_launch_cleanup"]
        assert len(cleanup) == 1 and cleanup[0]["reaped"] is True
        child_pid = cleanup[0]["pid"]
        assert child_pid and not _pid_alive(child_pid)
        assert mgr._host_index is not None and mgr._host_index.get(session.session_id) is None
    finally:
        _kill(child_pid)
        db.close()


def _sleeper() -> Any:
    import subprocess

    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


class _Index:
    def __init__(self, record: Any) -> None:
        self.record = record
        self.removed: list[str] = []

    def get(self, session_id: str) -> Any:
        return self.record

    def remove(self, session_id: str) -> None:
        self.removed.append(session_id)


def _custody(child: Any, host: Any, starts: dict[int, str | None]) -> Any:
    from agent_bridge.hosted_transport_launch import HostedLaunchCustody
    from agent_bridge.session_host.spawner import SpawnedHost

    custody = HostedLaunchCustody()
    custody.spawned = SpawnedHost(
        local_port=0, host_pid=host.pid, child_pid=child.pid, protocol_version=1,
    )
    custody._starts = dict(starts)
    return custody


@pytest.mark.asyncio
async def test_reap_refuses_retained_pids_whose_identity_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retained pid now naming another process (pid reuse) is never signalled."""
    unlocked: list[str] = []
    monkeypatch.setattr("agent_bridge.bridge_lock.remove_sync", unlocked.append)
    child, host = _sleeper(), _sleeper()
    try:
        custody = _custody(child, host, {child.pid: "stale-start", host.pid: "stale-start"})
        index = _Index(None)

        result = await custody.reap(MagicMock(_host_index=index), "sid-reused", "start failed")

        assert child.poll() is None and host.poll() is None
        assert result is not None and sorted(result["identity_refused"]) == sorted([child.pid, host.pid])
    finally:
        _kill(child.pid, host.pid)
        child.wait(5)
        host.wait(5)


@pytest.mark.asyncio
async def test_reap_only_terminates_what_this_custody_spawned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Owner validation: the custody's own Host and child are the only candidates."""
    from zdd.diagnostics import process_start_time

    from agent_bridge.hosted_transport_launch import HostedLaunchCustody

    unlocked: list[str] = []
    monkeypatch.setattr("agent_bridge.bridge_lock.remove_sync", unlocked.append)
    child, host, bystander = _sleeper(), _sleeper(), _sleeper()
    try:
        assert await HostedLaunchCustody().reap(MagicMock(), "sid-none", "nothing spawned") is None

        custody = _custody(child, host, {p.pid: process_start_time(p.pid) for p in (child, host)})
        # The index now names a different Host for this session: leave it be.
        index = _Index(MagicMock(host_pid=bystander.pid))

        result = await custody.reap(MagicMock(_host_index=index), "sid-own", "start failed")

        assert child.wait(5) is not None and host.wait(5) is not None
        assert bystander.poll() is None
        assert result is not None and result["reaped"] is True and "identity_refused" not in result
        assert index.removed == [] and unlocked == []
    finally:
        _kill(child.pid, host.pid, bystander.pid)
        for proc in (child, host, bystander):
            proc.wait(5)


@pytest.mark.parametrize("identity", ["recorded", "stale", "missing"])
def test_record_reap_of_a_hosted_transport_is_bound_to_its_recorded_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identity: str,
) -> None:
    """Stop/idle/end reaps of a hosted record signal only its own launched pids."""
    from types import SimpleNamespace

    from agent_remote_driver.session_host import osutil
    from zdd.diagnostics import process_start_time

    plain_kills: list[int] = []
    real_kill_pid = osutil.kill_pid

    def kill_pid(pid: int, force: bool = False) -> None:
        plain_kills.append(pid)
        real_kill_pid(pid, force=force)

    monkeypatch.setattr(osutil, "kill_pid", kill_pid)
    monkeypatch.setattr("agent_bridge.bridge_lock.remove_sync", lambda sid: None)
    child, host, bystander = _sleeper(), _sleeper(), _sleeper()
    db = Database(tmp_path / "s.db")
    try:
        mgr = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
        starts_by_identity: dict[str, dict[int, str | None]] = {
            "recorded": {p.pid: process_start_time(p.pid) for p in (child, host)},
            "stale": {child.pid: "stale-start", host.pid: "stale-start"},
            "missing": {},
        }
        starts = starts_by_identity[identity]
        rec = SimpleNamespace(
            session_id="s-own", host_pid=host.pid, child_pid=child.pid, boundary="local",
            extra={
                "hosted_transport": "ssh",
                **({"child_process_start": starts[child.pid],
                    "host_process_start": starts[host.pid]} if starts else {}),
            },
        )

        refused = mgr._reap_host_record(rec, "explicit stop of a hosted transport")

        # Only a platform without identity-bound signalling (no pidfd) falls
        # back to a start-time-checked kill, and only of the recorded pids.
        fallback = identity == "recorded" and sys.platform == "darwin"
        assert set(plain_kills) <= ({child.pid, host.pid} if fallback else set())
        assert bystander.poll() is None
        if identity == "recorded":
            assert refused == []
            assert child.wait(5) is not None and host.wait(5) is not None
        else:
            assert sorted(refused) == sorted([child.pid, host.pid])
            assert child.poll() is None and host.poll() is None
    finally:
        _kill(child.pid, host.pid, bystander.pid)
        for proc in (child, host, bystander):
            proc.wait(5)
        db.close()


@pytest.mark.parametrize(("recorded", "killed"), [("same", True), ("stale", False), (None, False)])
def test_start_time_checked_kill_only_where_identity_signalling_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, recorded: str | None, killed: bool,
) -> None:
    from agent_bridge.hosted_transport_launch import terminate_retained

    monkeypatch.setattr(
        "zdd.diagnostics.terminate_pid_if_identity",
        lambda pid, start, **_: {"killed": False, "method": "pidfd-unavailable"},
    )
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: "same")
    kills: list[int] = []
    monkeypatch.setattr(
        "agent_remote_driver.session_host.osutil.kill_pid", lambda pid, force=False: kills.append(pid),
    )

    outcome = terminate_retained(4242, recorded)

    assert kills == ([4242] if killed else [])
    assert outcome == ("start-time-checked-kill" if killed else "start-time-mismatch")


_SSH_REFUSED = "ssh: connect to host mesh-host port 22: Connection refused"


@pytest.mark.asyncio
async def test_hosted_child_exit_during_startup_surfaces_its_stderr(
    tmp_path: Path, hosted_child: dict[str, Any],
) -> None:
    hosted_child["extra_env"] = {"HOSTED_STDERR": _SSH_REFUSED}
    db = Database(tmp_path / "s.db")
    mgr = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
    child_pid = None
    try:
        session = await asyncio.wait_for(mgr.start_session(_TARGETS["ssh"]()), timeout=30)

        assert session.status is SessionStatus.FAILED
        assert session.event_log is not None
        events = session.event_log.get_events()
        child_log = [e.data["text"] for e in events if e.event == "acp_child_log"]
        assert _SSH_REFUSED in child_log
        assert any(_SSH_REFUSED in e.data["message"] for e in events if e.event == "error")
        cleanup = [e.data for e in events if e.event == "failed_launch_cleanup"]
        assert len(cleanup) == 1 and cleanup[0]["reaped"] is True
        child_pid = cleanup[0]["pid"]
    finally:
        _kill(child_pid)
        db.close()


@pytest.mark.asyncio
async def test_hosted_launch_timeout_marker_carries_the_child_stderr_tail(
    tmp_path: Path, hosted_child: dict[str, Any],
) -> None:
    from agent_bridge.models import PhasedTimeouts

    hosted_child["extra_env"] = {"HOSTED_STDERR": _SSH_REFUSED, "HOSTED_STALL": "30"}
    db = Database(tmp_path / "s.db")
    mgr = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"),
                         timeouts=PhasedTimeouts(session_start=2.0))
    child_pid = None
    try:
        session = await asyncio.wait_for(mgr.start_session(_TARGETS["command"]()), timeout=30)

        assert session.status is SessionStatus.FAILED
        assert session.event_log is not None
        events = session.event_log.get_events()
        markers = [e.data for e in events if e.event == "acp_launch_timeout"]
        assert len(markers) == 1 and _SSH_REFUSED in markers[0]["stderr_tail"]
        cleanup = [e.data for e in events if e.event == "failed_launch_cleanup"]
        assert len(cleanup) == 1 and cleanup[0]["reaped"] is True
        child_pid = cleanup[0]["pid"]
    finally:
        _kill(child_pid)
        db.close()


@pytest.mark.asyncio
async def test_hosted_command_child_does_not_inherit_the_bridge_virtualenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.posix_fd_state import scrub_posix_fd_state

    script = tmp_path / "fake_agent.py"
    script.write_text(_FAKE_AGENT_SRC)
    env_out = tmp_path / "child-env.json"
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "bridge-venv"))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "bridge-home"))
    # Even a session id the bridge inherited must not suppress the child's own.
    monkeypatch.setenv("AGENT_BRIDGE_SESSION_ID", "outer-session")

    async def prepare_command(target: SpawnTarget) -> tuple[list[str], dict[str, str]]:
        env = dict(os.environ)
        env.pop("VIRTUAL_ENV")
        env.pop("PYTHONHOME")
        env.pop("AGENT_BRIDGE_SESSION_ID")
        scrub_posix_fd_state(env)
        env.update(HOSTED_MARKER="scrubbed", HOSTED_ENV_OUT=str(env_out))
        return [sys.executable, str(script)], env

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    monkeypatch.setattr("agent_bridge.transport.prepare_command_launch", prepare_command)
    db = Database(tmp_path / "s.db")
    mgr = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
    pids: list[int | None] = []
    try:
        session = await asyncio.wait_for(mgr.start_session(_TARGETS["command"]()), timeout=30)
        assert mgr._host_index is not None
        rec = mgr._host_index.get(session.session_id)
        assert rec is not None
        pids += [rec.child_pid, rec.host_pid]

        assert json.loads(env_out.read_text()) == {
            "HOSTED_MARKER": "scrubbed", "AGENT_BRIDGE_SESSION_ID": session.session_id,
            "VIRTUAL_ENV": None, "PYTHONHOME": None,
        }
        await mgr.stop_session(session.session_id)
    finally:
        _kill(*pids)
        db.close()


@pytest.mark.asyncio
async def test_hosted_ssh_client_starts_where_its_config_was_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = tmp_path / "fake_agent.py"
    script.write_text(_FAKE_AGENT_SRC)
    cwd_out = tmp_path / "child-cwd.txt"
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path / "config"))
    checked: list[Any] = []

    async def direct_stdio_command(
        host: str, remote_cmd: str, *, port_forwards: Any = (), cwd: Any = None,
    ) -> tuple[list[str], dict[str, str]]:
        checked.append(cwd)
        return [sys.executable, str(script)], {**os.environ, "HOSTED_CWD_OUT": str(cwd_out)}

    manager = MagicMock()
    manager.direct_stdio_command = direct_stdio_command
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    monkeypatch.setattr(
        "agent_bridge.transport.prepare_ssh_launch",
        AsyncMock(return_value=(manager, "copilot --acp", ["-R 21000:127.0.0.1:7001"])),
    )
    # Run the test from elsewhere so the bridge's own cwd cannot stand in.
    monkeypatch.chdir(tmp_path)
    db = Database(tmp_path / "s.db")
    mgr = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
    pids: list[int | None] = []
    try:
        session = await asyncio.wait_for(mgr.start_session(_TARGETS["ssh"]()), timeout=30)
        assert mgr._host_index is not None
        rec = mgr._host_index.get(session.session_id)
        assert rec is not None
        pids += [rec.child_pid, rec.host_pid]
        assert session.status == SessionStatus.IDLE

        assert len(checked) == 1 and isinstance(checked[0], str) and os.path.isabs(checked[0])
        assert os.path.samefile(checked[0], tmp_path / "config")
        assert os.path.samefile(cwd_out.read_text(), checked[0])
        await mgr.stop_session(session.session_id)
    finally:
        _kill(*pids)
        db.close()


# ---------------------------------------------------------------------------
# Resume paths connect through the Host as well
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resume_of_stopped_hosted_session_relaunches_under_a_host(
    tmp_path: Path, hosted_child: dict[str, Any],
) -> None:
    db = Database(tmp_path / "s.db")
    mgr = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
    pids: list[int | None] = []
    try:
        session = await asyncio.wait_for(mgr.start_session(_TARGETS["ssh"]()), timeout=30)
        sid = session.session_id
        assert mgr._host_index is not None
        first = mgr._host_index.get(sid)
        pids += [first.child_pid, first.host_pid]
        await mgr.stop_session(sid)
        assert _wait_gone(first.child_pid)

        resumed = await asyncio.wait_for(mgr.resume_session(sid), timeout=30)

        assert resumed.status == SessionStatus.IDLE
        second = mgr._host_index.get(sid)
        assert second is not None and second.extra.get("hosted_transport") == "ssh"
        pids += [second.child_pid, second.host_pid]
        assert second.child_pid != first.child_pid and _pid_alive(second.child_pid)
        assert [kind for kind, _ in hosted_child["prepared"]] == ["ssh", "ssh"]
        await mgr.stop_session(sid)
        assert _wait_gone(second.child_pid)
    finally:
        _kill(*pids)
        db.close()


# ---------------------------------------------------------------------------
# Resync replaces a far-side Host through its venue, never a local Host
# ---------------------------------------------------------------------------


def _codespace_resync_session(session_manager: SessionManager) -> tuple[Any, Any]:
    from agent_bridge.session_host.host_index import HostRecord
    from agent_bridge.session_manager import Session

    target = SpawnTarget(type="command", spawn_command=list(_CODESPACE_COMMAND),
                         codespace={"name": "cs-one", "repo": "org/repo"})
    session = Session("s1", "one", target, "codespace:cs-one")
    session.acp_session_id = "acp-1"
    session.status = SessionStatus.IDLE
    session.event_log = MagicMock()
    session.event_log.rebuild.return_value = 0
    session_manager._sessions["s1"] = session
    session_manager.db.create_session(
        "s1", "one", "codespace:cs-one", "/workspace", "command", "idle", 1.0,
        acp_session_id="acp-1", target_json=target.to_json(),
    )
    record = HostRecord(session_id="s1", port=4100, host_pid=900, child_pid=901,
                        boundary="codespace", endpoint={"host_alias": "cs-one"})
    session_manager._host_index.register(record)
    return session, record


@pytest.fixture
def codespace_resync(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    from agent_bridge import venue_launch_policy as vlp
    from agent_bridge.hosted_transport_launch import HostedLaunchCustody

    monkeypatch.setattr(vlp, "codespace_launch_refusal", lambda name: None)
    monkeypatch.setattr("agent_bridge.hosting_policy.require_session_hosting", AsyncMock())
    local = AssertionError("a CodeSpace transport must not run under a local Host")
    monkeypatch.setattr("agent_bridge.hosted_transport_launch.prepare_hosted_launch",
                        AsyncMock(side_effect=local))
    monkeypatch.setattr(HostedLaunchCustody, "spawn", AsyncMock(side_effect=local))
    client = MagicMock(pid=None, shutdown=AsyncMock())
    mocks = {
        "remote_reap": AsyncMock(return_value=True),
        "kill_forward": MagicMock(),
        "local_reap": MagicMock(side_effect=AssertionError("remote records need a verified reap")),
        "relaunch": AsyncMock(return_value=(client, "acp-1")),
    }
    monkeypatch.setattr(session_manager, "_remote_reap", mocks["remote_reap"])
    monkeypatch.setattr(session_manager, "_kill_forward_sync", mocks["kill_forward"])
    monkeypatch.setattr(session_manager, "_reap_host_record", mocks["local_reap"])
    monkeypatch.setattr(session_manager, "_resume_via_new_remote_host", mocks["relaunch"])
    session, record = _codespace_resync_session(session_manager)
    return {**mocks, "session": session, "record": record, "client": client}


@pytest.mark.asyncio
async def test_codespace_resync_relaunches_its_far_side_host(
    session_manager: SessionManager, codespace_resync: dict[str, Any],
) -> None:
    await session_manager.resync_session("s1")

    record = codespace_resync["record"]
    codespace_resync["remote_reap"].assert_awaited_once()
    assert codespace_resync["remote_reap"].await_args.args[0].host_pid == record.host_pid
    codespace_resync["kill_forward"].assert_called_once_with("s1", release_container_lock=False)
    relaunch = codespace_resync["relaunch"]
    relaunch.assert_awaited_once()
    assert relaunch.await_args.kwargs == {
        "on_acp_event": relaunch.await_args.kwargs["on_acp_event"], "permission_callback": None,
        "load_existing": True, "suppress_replay": False, "keep_auto_approve": True,
    }
    assert session_manager._host_index.get("s1") is None  # no local record replaced it
    assert codespace_resync["session"].client is codespace_resync["client"]
    assert codespace_resync["session"].status is SessionStatus.IDLE


@pytest.mark.asyncio
async def test_inconclusive_remote_reap_keeps_the_far_side_record(
    session_manager: SessionManager, codespace_resync: dict[str, Any],
) -> None:
    from agent_bridge.session_manager import RemoteHostRecoveryPendingError

    codespace_resync["remote_reap"].return_value = False

    with pytest.raises(RemoteHostRecoveryPendingError):
        await session_manager.resync_session("s1")

    kept = session_manager._host_index.get("s1")
    assert kept is not None and (kept.boundary, kept.host_pid) == ("codespace", 900)
    codespace_resync["kill_forward"].assert_not_called()
    codespace_resync["relaunch"].assert_not_awaited()
    assert codespace_resync["session"].status is SessionStatus.STOPPED


# ---------------------------------------------------------------------------
# Stopping a hosted child the bridge may not signal (a sudo-wrapped elevated
# launch runs as root): the stop kills its Host, the child's stdin closes, and
# the outcome is reported rather than assumed.
# ---------------------------------------------------------------------------

_EOF_CHILD = "import sys, time; sys.stdin.read(); time.sleep(0.3)"
_EOF_IGNORING_CHILD = "import time; time.sleep(30)"


def _spawn_fake_host(child_src: str) -> tuple[Any, int]:
    import subprocess

    host_src = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', {child_src!r}], stdin=subprocess.PIPE)\n"
        "print(p.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    host = subprocess.Popen([sys.executable, "-c", host_src], stdout=subprocess.PIPE, text=True)
    assert host.stdout is not None
    return host, int(host.stdout.readline())


@pytest.mark.skipif(sys.platform == "win32", reason="Windows elevation uses the user-level relay")
@pytest.mark.asyncio
@pytest.mark.parametrize(("child_src", "exits"), [(_EOF_CHILD, True), (_EOF_IGNORING_CHILD, False)])
async def test_stop_of_an_unsignalable_hosted_child_reports_whether_it_exited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    child_src: str, exits: bool,
) -> None:
    from types import SimpleNamespace

    from agent_bridge import hosted_transport_launch as htl
    from agent_bridge.events import EventLog

    host, child_pid = _spawn_fake_host(child_src)
    real_kill = os.kill

    def kill_as_another_user(pid: int, sig: int) -> None:
        if pid == child_pid:
            real_kill(pid, 0)
            raise PermissionError(1, "Operation not permitted")
        real_kill(pid, sig)

    monkeypatch.setattr(os, "kill", kill_as_another_user)
    monkeypatch.setattr(htl, "ELEVATED_EXIT_GRACE_S", 3.0)
    caplog.set_level(logging.WARNING, logger="agent-bridge")
    db = Database(tmp_path / "s.db")
    try:
        mgr = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
        from zdd.diagnostics import process_start_time

        rec = SimpleNamespace(
            session_id="s1", host_pid=host.pid, child_pid=child_pid, boundary="local",
            extra={
                "hosted_transport": "command",
                "host_process_start": process_start_time(host.pid),
                "child_process_start": process_start_time(child_pid),
            },
        )
        session = SimpleNamespace(event_log=EventLog())

        await mgr._reap_local_host(session, rec, "explicit stop of a hosted transport")

        host.wait(timeout=5)
        reaped = [e.data for e in session.event_log.get_events() if e.event == "hosted_transport_reaped"]
        assert reaped == [{
            "reason": "explicit stop of a hosted transport", "pid": child_pid,
            "exited": exits, "signal_denied": [child_pid],
        }]
        assert _pid_alive(child_pid) is not exits
        assert ("could not be signalled" in caplog.text) is not exits
    finally:
        monkeypatch.undo()
        _kill(child_pid, host.pid)
        with contextlib.suppress(Exception):
            host.wait(timeout=5)
        db.close()
