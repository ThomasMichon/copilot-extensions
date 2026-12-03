"""Tests for the CodeSpaceSpawner + remote endpoint descriptor (dotfiles #177).

Exercises the boundary-agnostic remote-Spawner orchestration against a fake
transport (no real ``gh``/ssh): ship-by-hash, detached launch, remote-port
read-back, ``-L`` forward stand-up, and the durable endpoint descriptor a
restarted frontend re-forwards from. The ssh/`gh` specifics live in
agent-codespaces and are covered there.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from ssh_manager import SSHConfig

from agent_remote_driver.session_host import bundle as bundle_mod
from agent_bridge.session_host import endpoints as endpoints_mod
from agent_bridge.session_host import protocol as proto
from agent_bridge.session_host import spawner as sp
from agent_bridge.session_host.endpoints import (
    endpoint_from_ssh_config,
    forward_from_endpoint,
    ssh_config_from_endpoint,
)

_HOST_SUPPORT = {
    "contract": "agent-remote-driver.session-host",
    "version": 1,
    "protocol_version": proto.PROTOCOL_VERSION,
    "modes": ["headless"],
    "headless_backends": ["native-acp"],
    "transports": ["tcp-frame"],
    "lifetime_policies": ["acp"],
}


class _FakeForward:
    """Stand-in for ssh_manager.LocalForward (no real ssh process)."""

    instances: list["_FakeForward"] = []

    def __init__(self, config, remote_port, *, local_port=None, **kw):
        self.config = config
        self.remote_port = remote_port
        self.local_port = local_port or 49555
        self.kw = kw
        self.refreshed = 0
        self.cancelled = False
        _FakeForward.instances.append(self)

    async def establish(self):
        return self.local_port

    async def refresh(self):
        self.refreshed += 1
        return self.local_port

    async def cancel(self):
        self.cancelled = True


class _FakeTransport:
    boundary = "codespace"

    def __init__(
        self,
        state,
        *,
        exists=False,
        reverse_forwards=None,
        probe_result=None,
        probe_error: Exception | None = None,
        preflight_result=None,
        liveness="1:1",
    ):
        self._state = state
        self.exists = exists
        self._reverse_forwards = list(reverse_forwards or [])
        self.probe_result = probe_result
        self.probe_error = probe_error
        self.preflight_result = preflight_result
        self.liveness = liveness
        self.pushed: list[tuple[str, str]] = []
        self.runs: list[str] = []
        self.launched_session_id = ""

    async def push_file(self, local_path, remote_path):
        self.pushed.append((local_path, remote_path))

    async def path_exists(self, remote_path):
        return self.exists

    async def run(self, command, *, timeout=60.0):
        self.runs.append(command)
        if command.startswith("python3 -I -S "):
            return self.preflight_result or (0, json.dumps(_HOST_SUPPORT), "")
        if command.startswith("cat ") or command.startswith("if test -f "):
            state = dict(self._state)
            state.setdefault("session_id", self.launched_session_id or "sess1")
            state.setdefault("nonce", "test-nonce")
            return (0, json.dumps(state), "")
        if command.startswith("b=$(cat "):
            return (0, self.liveness, "")
        if "/dev/tcp/127.0.0.1/" in command:
            if self.probe_error is not None:
                raise self.probe_error
            return self.probe_result or (1, "", "refused")
        if "kill -TERM --" in command:
            self.liveness = "0:0"
            return (0, "", "")
        match = re.search(r"--session-id ([A-Za-z0-9_.-]+)", command)
        if match:
            self.launched_session_id = match.group(1)
        return (0, "launched", "")

    async def home_dir(self):
        return "/home/vscode"

    async def is_running(self):
        return True

    def ssh_config(self):
        return SSHConfig(host_alias="cs.box", user="vscode",
                         config_file="/tmp/cs.config")

    def reverse_forwards(self):
        return list(self._reverse_forwards)

    def endpoint_extra(self):
        return {"codespace": "cs-foo", "repo": "org/repo"}


@pytest.fixture(autouse=True)
def _reset_forward():
    _FakeForward.instances.clear()
    _FakeRelay.instances.clear()
    _FakeRelay.start_error = None
    yield
    _FakeForward.instances.clear()
    _FakeRelay.instances.clear()
    _FakeRelay.start_error = None


def _patch_common(monkeypatch):
    monkeypatch.setattr(sp, "new_nonce", lambda: "test-nonce")
    monkeypatch.setattr(
        bundle_mod, "build_session_host_bundle",
        lambda *a, **k: (Path("/tmp/session-host-abc123.pyz"), "abc123"),
    )
    monkeypatch.setattr("ssh_manager.LocalForward", _FakeForward)


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", ["fresh-hook", "replacement-hook"])
@pytest.mark.parametrize("relay_ready", [True, False])
async def test_cold_checkout_hook_runs_after_relay_with_launch_environment(
    monkeypatch, tmp_path, session_id, relay_ready,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    _patch_common(monkeypatch)
    checkout = tmp_path / "absent-checkout"
    events = []
    serving = False

    class Relay:
        async def start(self):
            events.append("relay-start")

        async def stop(self):
            events.append("relay-stop")

    async def ready(*a, **kw):
        nonlocal serving
        if not relay_ready:
            raise endpoints_mod.CredentialRelayReadinessError("not serving")
        serving = True
        events.append("relay-ready")

    async def run(command, **kw):
        return 0, json.dumps(_HOST_SUPPORT), ""

    async def script(command, **kw):
        if "HELPERS" in command:
            events.append("helpers")
        if "HOOKS" in command:
            if not serving:
                events.append("hook-without-relay")
                return 1, "", "credential relay unavailable"
            assert "SYNTHETIC_LAUNCH_ENV" in command
            (checkout / ".git").mkdir(parents=True)
            events.append("authenticated-hook")
        return 0, "", ""

    def provision(name="", phase="all"):
        return {"helpers": "HELPERS", "hooks": "HOOKS", "all": "HELPERS; HOOKS"}[phase]

    transport = SimpleNamespace(
        boundary="codespace", codespace_name="synthetic", path_exists=AsyncMock(return_value=True),
        run=run, run_script=script, ssh_config=lambda: SSHConfig(host_alias="synthetic"),
        reverse_forwards=lambda: ["12001:127.0.0.1:12002"],
    )
    relay = Relay()
    monkeypatch.setattr(sp, "_resolve_provision_command", provision)
    monkeypatch.setattr(endpoints_mod, "relay_forwards_from_ssh_config", lambda *a, **kw: [relay])
    monkeypatch.setattr(endpoints_mod, "wait_for_relay_serving", ready)
    monkeypatch.setattr(sp, "build_remote_launch", lambda *a, **kw: events.append("child") or "LAUNCH")
    owner = sp.CodeSpaceSpawner(transport, provision_prelude="export SYNTHETIC_LAUNCH_ENV=ready;\n")
    monkeypatch.setattr(owner, "_authority_path", AsyncMock(return_value="/state/host.json"))
    monkeypatch.setattr(owner, "_poll_state", AsyncMock(return_value={
        "port": 22001, "pid": 101, "child_pid": 102,
    }))

    async def prepare(argv):
        assert (checkout / ".git").is_dir(), "checkout hook ran before authenticated relay"
        events.append("prepare")
        return argv

    owner.prepare_child = prepare
    if not relay_ready:
        with pytest.raises(endpoints_mod.CredentialRelayReadinessError, match="not serving"):
            await owner.spawn(["copilot", "--acp"], session_id=session_id)
        assert events == ["helpers", "relay-start", "relay-stop"]
        assert not checkout.exists()
        return
    spawned = await owner.spawn(["copilot", "--acp"], session_id=session_id)
    assert events == ["helpers", "relay-start", "relay-ready", "authenticated-hook", "prepare", "child"]
    await spawned.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fresh", "replacement"])
@pytest.mark.parametrize("hook_creates_checkout", [True, False])
@pytest.mark.parametrize("workspace_kind", ["dynamic", "literal"])
async def test_dynamic_hook_created_checkout_full_start_sequence(
    session_manager, monkeypatch, tmp_path, mode, hook_creates_checkout, workspace_kind,
    permitted_provider_hosting,  # no live GitHub CodeSpace lookup from a unit test
):
    import os
    import shlex
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from agent_procutil import no_window_flags
    from agent_bridge.models import SessionStatus
    from agent_bridge.transport import SpawnTarget

    _patch_common(monkeypatch)
    checkout = tmp_path / "hook-created"
    events = []
    relay_ready = False

    async def run(command, **kwargs):
        if command.startswith("python3 -I -S "):
            return 0, json.dumps(_HOST_SUPPORT), ""
        if command.startswith("bash -lc "):
            script = shlex.split(command)[2]
            if script.startswith(("export ", "python3 -c ")):
                events.append("intended-path")
                _exports, _separator, reader = script.partition(" && ")
                if not _separator:
                    reader = script
                argv = shlex.split(reader)
                env = {**os.environ, "CODESPACE_VSCODE_FOLDER": str(checkout)}
                result = subprocess.run(
                    [sys.executable, *argv[1:]], env=env, capture_output=True,
                    text=True, timeout=10, creationflags=no_window_flags(),
                )
                return result.returncode, "/runtime/hook-created\n" if not result.returncode else "", result.stderr
            if "git -C" in script:
                events.append("checkout-validation")
                result = subprocess.run(
                    ["git", "-C", str(checkout), "rev-parse", "--show-toplevel"],
                    capture_output=True, text=True, timeout=10, creationflags=no_window_flags(),
                )
                return result.returncode, result.stdout, result.stderr
        return 0, "", ""

    async def provision(command, **kwargs):
        if command == "HELPERS":
            events.append("helpers")
        else:
            assert relay_ready and "SYNTHETIC_PRELUDE;" in command
            events.append("authenticated-hook")
            if hook_creates_checkout:
                subprocess.run(
                    ["git", "init", "--quiet", str(checkout)], check=True,
                    timeout=10, creationflags=no_window_flags(),
                )
        return 0, "", ""

    class Relay:
        async def start(self):
            events.append("relay-start")

        async def stop(self):
            events.append("relay-stop")

    async def ready(*a, **kwargs):
        nonlocal relay_ready
        relay_ready = True
        events.append("relay-ready")

    async def prepare(target, transport, workspace, **kwargs):
        assert checkout.is_dir()
        assert workspace == "/runtime/hook-created"
        events.append("prepare")
        return []

    def launch(bundle, state, log, argv, **kwargs):
        assert kwargs["cwd"] == "/runtime/hook-created"
        assert shlex.split(argv[-1].split(";", 1)[1]) == [
            "cd", "/runtime/hook-created", "&&", "copilot", "--acp",
            "--agent", "provider default", "--agent", "session's agent; $(false)",
        ]
        events.append("child")
        return "LAUNCH"

    transport = SimpleNamespace(
        boundary="codespace", codespace_name="synthetic", path_exists=AsyncMock(return_value=True),
        run=run, run_script=provision, ssh_config=lambda: SSHConfig(host_alias="synthetic"),
        reverse_forwards=lambda: ["12001:127.0.0.1:12002"],
    )
    owner = sp.CodeSpaceSpawner(transport, provision_prelude="SYNTHETIC_PRELUDE;")
    monkeypatch.setattr(sp, "_resolve_provision_command",
                        lambda name="", phase="all": "HELPERS" if phase == "helpers" else "HOOKS")
    monkeypatch.setattr(sp, "build_remote_launch", launch)
    monkeypatch.setattr(owner, "_authority_path", AsyncMock(return_value="/state/host.json"))
    monkeypatch.setattr(owner, "_poll_state", AsyncMock(return_value={
        "port": 22001, "pid": 101, "child_pid": 102,
    }))
    monkeypatch.setattr(endpoints_mod, "relay_forwards_from_ssh_config", lambda *a, **kw: [Relay()])
    monkeypatch.setattr(endpoints_mod, "wait_for_relay_serving", ready)
    monkeypatch.setattr("agent_bridge.venue_plugins.resolve_controller_cwd", AsyncMock(return_value=None))
    monkeypatch.setattr("agent_bridge.venue_plugins.prepare_venue_plugins", prepare)
    monkeypatch.setattr("agent_bridge.session_host.codespace_transport.build_codespace_spawner",
                        lambda *a, **kw: owner)
    monkeypatch.setattr("agent_bridge.session_manager._claim_codespace", lambda *a, **kw: ("ok", ""))
    monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", lambda *a: True)
    monkeypatch.setattr("agent_bridge.session_manager._resolve_relay_launch_env",
                        lambda *a: ("SYNTHETIC_PRELUDE;", 12001))
    locks = tmp_path / "locks"
    locks.mkdir()
    monkeypatch.setattr("ssh_manager.locks.locks_dir", lambda: locks)

    async def connect(target, *, spawner, remote_child_argv, remote_cwd, session_id, **kwargs):
        assert target.cwd == remote_cwd == "/runtime/hook-created"
        spawned = await spawner.spawn(remote_child_argv, cwd=remote_cwd, session_id=session_id)
        await spawned.aclose()
        return SimpleNamespace(is_running=False), "acp"

    monkeypatch.setattr(session_manager, "_connect_via_session_host", connect)
    target = SpawnTarget(type="command", copilot_args=["--agent", "provider default"], codespace={
        "name": "synthetic", "repo": "example/project", "workspace_folder": "/workspaces/conventional",
        "acp_command": (
            'cd "${CODESPACE_VSCODE_FOLDER:-.}" && copilot --acp'
            if workspace_kind == "dynamic" else "cd /runtime/hook-created && copilot --acp"
        ),
    })
    try:
        if mode == "fresh":
            session = await session_manager.start_session(
                target, copilot_args=["--agent", "session's agent; $(false)"],
            )
            assert target.copilot_args == ["--agent", "provider default"]
            assert session.status == (SessionStatus.IDLE if hook_creates_checkout else SessionStatus.FAILED)
        else:
            import asyncio
            target.copilot_args += ["--agent", "session's agent; $(false)"]
            session = SimpleNamespace(
                session_id="replacement", target=target, event_log=SimpleNamespace(append=lambda *a: None),
                mcp_servers=[], acp_session_id="old-acp", model_override=None, effort_override=None,
                _codespace_ownership_lock=asyncio.Lock(),
            )
            session_manager._sessions[session.session_id] = session
            operation = session_manager._resume_via_new_remote_host(
                session, on_acp_event=lambda *a: None, permission_callback=None,
            )
            if hook_creates_checkout:
                assert await operation
            else:
                with pytest.raises(RuntimeError, match="checkout"):
                    await operation
        assert events[:5] == ["intended-path", "helpers", "relay-start", "relay-ready", "authenticated-hook"]
        assert "checkout-validation" in events
        assert ("child" in events) == hook_creates_checkout
        assert ("prepare" in events) == hook_creates_checkout
        if not hook_creates_checkout:
            assert not session_manager._codespace_lock_sessions
    finally:
        for session_id in list(session_manager._codespace_lock_sessions):
            session_manager._release_codespace_lock(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["prelaunch", "submission", "poll", "forward", "relay"])
@pytest.mark.parametrize("receipt", ["__REAPED__", "__ABSENT__", "__UNCERTAIN__"])
@pytest.mark.parametrize("retain_on_error", [False, True])
async def test_cancellation_after_submission_requires_confirmed_identity_cleanup(
    session_manager, monkeypatch, tmp_path, stage, receipt, retain_on_error,
):
    import asyncio
    import contextlib
    import shlex
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from ssh_manager import TargetLock
    from agent_bridge.session_host.codespace_transport import codespace_launch_ownership

    _patch_common(monkeypatch)
    entered = asyncio.Event()
    never = asyncio.Event()
    events = []
    locks = tmp_path / "locks"
    locks.mkdir()
    monkeypatch.setattr("ssh_manager.locks.locks_dir", lambda: locks)
    core = SimpleNamespace(_claim_codespace=Mock(return_value=("ok", "")),
                           _release_codespace_claim=Mock(return_value=True))

    class Transport(_FakeTransport):
        async def run(self, command, **kwargs):
            if command == "SUBMIT":
                events.append("submitted")
                if stage == "submission":
                    entered.set()
                    await never.wait()
                return 0, "", ""
            if command.startswith("python3 -c "):
                script = shlex.split(command)[2]
                assert "start_ticks" in script and 'state.get("session_id")' in script
                assert "expected_nonce" in script and "test-nonce" in script
                events.append("identity-cleanup")
                return 0, receipt, ""
            return await super().run(command, **kwargs)

    transport = Transport({}, exists=True, reverse_forwards=["12001:127.0.0.1:12002"])
    owner = sp.CodeSpaceSpawner(transport, require_relay_ready=stage == "relay")
    monkeypatch.setattr(owner, "_authority_path", AsyncMock(return_value="/state/host.json"))
    monkeypatch.setattr(sp, "_resolve_provision_command", lambda *a: None)
    monkeypatch.setattr(sp, "build_remote_launch", lambda *a, **kw: "SUBMIT")

    class Relay(_FakeRelay):
        async def stop(self):
            await super().stop()
            if stage == "relay" and receipt == "__UNCERTAIN__":
                raise asyncio.CancelledError

    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", Relay)
    readiness_calls = []

    async def ready(*a, **kwargs):
        readiness_calls.append(True)
        if stage == "relay" and len(readiness_calls) > 1:
            entered.set()
            await never.wait()

    class Forward(_FakeForward):
        async def establish(self):
            if stage == "forward":
                entered.set()
                await never.wait()
            return await super().establish()

    monkeypatch.setattr("ssh_manager.LocalForward", Forward)
    monkeypatch.setattr(endpoints_mod, "wait_for_relay_serving", ready)

    async def prepare(argv):
        if stage == "prelaunch":
            entered.set()
            await never.wait()
        return argv

    async def poll(*a, **kw):
        events.append("poll")
        if stage == "poll":
            entered.set()
            await never.wait()
        return {"port": 22001, "pid": 101, "child_pid": 102}

    owner.prepare_child = prepare
    monkeypatch.setattr(owner, "_poll_state", poll)

    async def start():
        async with codespace_launch_ownership(
            session_manager, "cancelled", {"name": "synthetic"}, "/task/owner", core,
            retain_on_error=retain_on_error,
        ) as enter_connect:
            enter_connect()
            await owner.spawn(["copilot"], session_id="cancelled")

    task = asyncio.create_task(start())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        unconfirmed = stage != "prelaunch" and receipt != "__REAPED__"
        expected = sp.RemoteSpawnCleanupPendingError if unconfirmed else asyncio.CancelledError
        with pytest.raises(expected) as captured:
            await task
        assert events.count("identity-cleanup") == int(stage != "prelaunch")
        assert bool(session_manager._codespace_lock_sessions) == unconfirmed
        assert (TargetLock("synthetic", directory=locks).read_holder() is not None) == unconfirmed
        assert core._release_codespace_claim.call_count == int(not unconfirmed)
        if unconfirmed:
            assert isinstance(captured.value.__cause__, asyncio.CancelledError)
        assert all(not relay.is_alive for relay in _FakeRelay.instances)
        if _FakeForward.instances:
            assert _FakeForward.instances[-1].cancelled
    finally:
        if not task.done():
            task.cancel()
        with contextlib.suppress(BaseException):
            await task
        session_manager._release_codespace_lock("cancelled")


@pytest.mark.asyncio
@pytest.mark.parametrize("state_kind", ["missing", "wrong-nonce"])
async def test_submitted_launch_cleanup_refuses_absent_or_different_identity(tmp_path, state_kind):
    import shlex
    from types import SimpleNamespace
    from agent_procutil import no_window_flags

    authority = tmp_path / "authority.json"
    if state_kind == "wrong-nonce":
        authority.write_text(json.dumps({"session_id": "expected", "nonce": "different"}))
    codes = []

    async def run(command, **kwargs):
        script = shlex.split(command)[2]
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, timeout=10,
            creationflags=no_window_flags(),
        )
        codes.append(result.returncode)
        return result.returncode, result.stdout, result.stderr

    owner = sp.CodeSpaceSpawner(SimpleNamespace(run=run))
    assert not await owner._abort_remote_launch(
        str(authority), "expected", expected_nonce="this-launch",
    )
    assert codes == [48 if state_kind == "missing" else 43]


class _FakeRelay:
    """Stand-in for ssh_manager.SupervisedRelayForward."""

    instances: list["_FakeRelay"] = []
    start_error: Exception | None = None

    def __init__(self, config, relay_port, *, serving_probe=None, **kw):
        self.config = config
        self.relay_port = relay_port
        self.serving_probe = serving_probe
        self.kw = kw
        self.started = 0
        self.stopped = 0
        self.is_alive = False
        _FakeRelay.instances.append(self)

    async def start(self):
        if _FakeRelay.start_error is not None:
            raise _FakeRelay.start_error
        self.started += 1
        self.is_alive = True

    async def stop(self):
        self.stopped += 1
        self.is_alive = False


# -- build_remote_launch --------------------------------------------------
def test_build_remote_launch_shape():
    cmd = sp.build_remote_launch(
        "/tmp/agent-bridge/session-host-abc.pyz",
        "/tmp/agent-bridge/host-s1.json",
        "/tmp/agent-bridge/host-s1.log",
        ["copilot", "--acp", "--stdio"],
        nonce="deadbeef",
        cwd="/workspaces/repo",
        session_id="s1",
        host_version="0.4.0-dev1",
        reverse_forwards=["9857:127.0.0.1:61234"],
    )
    assert "setsid nohup" in cmd
    assert "--mode headless --backend native-acp --lifetime-policy acp" in cmd
    assert "--state-file" in cmd
    assert "--cwd" in cmd
    assert "</dev/null" in cmd
    assert sp._NONCE_ENV in cmd
    assert "deadbeef" in cmd
    assert "--session-id s1" in cmd
    assert "--host-version 0.4.0-dev1" in cmd
    assert "--reverse-forward" in cmd
    assert "9857:127.0.0.1:61234" in cmd
    assert "chmod 700" in cmd
    assert "copilot" in cmd
    # reap bounds are threaded to the detached far-side host (#145)
    assert "--unexpected-reap-seconds" in cmd
    assert "--active-reap-seconds" in cmd
    # child argv comes after the `--` terminator
    assert "--" in cmd


def test_build_remote_launch_threads_reap_bounds():
    cmd = sp.build_remote_launch(
        "/tmp/agent-bridge/session-host-abc.pyz",
        "/tmp/agent-bridge/host-s1.json",
        "/tmp/agent-bridge/host-s1.log",
        ["copilot", "--acp", "--stdio"],
        unexpected_reap_seconds=45.0,
        active_reap_seconds=1800.0,
    )
    assert "--unexpected-reap-seconds 45.0" in cmd
    assert "--active-reap-seconds 1800.0" in cmd


def test_remote_launch_scopes_and_quotes_child_environment():
    import shlex

    child = ["bash", "-lc", "export RELAY_READY=1; copilot --acp"]
    environment = {"SESSION_SETTING": "space ' quote; $(false)\nnext", "EMPTY": "", "-OPTION": "literal"}
    command = sp.build_remote_launch(
        "/host.pyz", "/state/host.json", "/state/host.log", child,
        env=environment, nonce="host-nonce",
    )
    words = shlex.split(shlex.split(command)[2])
    separator = words.index("--")
    expected = ["env", "--", *(f"{key}={value}" for key, value in environment.items()), *child]
    assert words[separator + 1:separator + 1 + len(expected)] == expected
    assert not any(word.startswith("SESSION_SETTING=") for word in words[:separator])
    assert words[words.index("setsid") - 1] == f"{sp._NONCE_ENV}=host-nonce"
    assert child == ["bash", "-lc", "export RELAY_READY=1; copilot --acp"]


@pytest.mark.asyncio
async def test_prepared_child_settings_round_trip_through_native_shell(monkeypatch):
    import shlex
    from unittest.mock import AsyncMock

    from agent_procutil import no_window_flags
    from agent_bridge.session_host.codespace_transport import codespace_child_preparer
    from agent_bridge.session_manager import _append_plugin_dirs

    bash = shutil.which("bash")
    if sys.platform == "win32":
        git = shutil.which("git")
        bash = str(Path(git).resolve().parent.parent / "bin" / "bash.exe") if git else None
    if not bash or not Path(bash).is_file():
        pytest.skip("requires native Bash")
    transport = AsyncMock()
    transport.run.return_value = (0, "", "")
    value = "space ' quote; $(printf injected)\nnext"
    target = {"workspace_folder": "/workspaces/project", "acp_command": "printf '%s\\0' \"$SESSION_SETTING\""}
    prepare = codespace_child_preparer(
        target, transport, prelude="export RELAY_READY=1; ", controller_cwd=None,
        prepare_plugins=AsyncMock(return_value=["/prepared plugins"]),
        append_plugin_dirs=_append_plugin_dirs, copilot_args=["--agent", value, ""],
    )
    argv = await prepare([])
    # Avoid login-profile side effects in this local control; production uses -lc.
    argv[0:2] = [bash, "--noprofile", "--norc", "-c"]
    command = sp.build_remote_launch(
        "/host.pyz", "/host.json", "/host.log", argv, env={"SESSION_SETTING": value},
    )
    words = shlex.split(shlex.split(command)[2])
    start = words.index("--") + 1
    child = words[start:words.index("</dev/null")]
    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", shlex.join(child)],
        capture_output=True, timeout=10, creationflags=no_window_flags(),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.decode().split("\0") == [
        value, "--plugin-dir=/prepared plugins", "--agent", value, "", "",
    ]


@pytest.mark.asyncio
async def test_remote_connection_forwards_only_resolved_session_environment(
    session_manager, monkeypatch, permitted_provider_hosting,
):
    from unittest.mock import AsyncMock, MagicMock

    from agent_bridge.transport import SpawnTarget

    monkeypatch.setenv("CONTROLLER_ONLY", "must-not-cross-boundary")
    target = SpawnTarget(type="command", env={
        "SESSION_SETTING": "request wins", "AGENT_BRIDGE_SESSION_ID": "not-the-owner",
    }, codespace={"name": "synthetic", "repo": "example/project"})
    before = dict(target.env)
    spawner = MagicMock()
    spawner.prepare_child = None
    spawner.spawn = AsyncMock(side_effect=RuntimeError("recorded-before-host-launch"))
    with pytest.raises(RuntimeError, match="recorded-before-host-launch"):
        await session_manager._connect_via_session_host(
            target, tracker=MagicMock(), session_id="owning-session",
            on_acp_event=lambda *a: None, permission_callback=None,
            spawner=spawner, remote_child_argv=["bash", "-lc", "copilot --acp"],
            remote_cwd="/workspaces/project",
        )
    assert spawner.spawn.await_args.kwargs["env"] == {
        "SESSION_SETTING": "request wins", "AGENT_BRIDGE_SESSION_ID": "owning-session",
    }
    assert target.env == before


@pytest.mark.parametrize("environment", [{"": "x"}, {"BAD=KEY": "x"}, {"BAD\0KEY": "x"}, {"KEY": "x\0"}])
def test_remote_launch_rejects_invalid_environment(environment):
    with pytest.raises(ValueError, match="Invalid remote child environment"):
        sp.build_remote_launch("/host.pyz", "/host.json", "/host.log", ["copilot"], env=environment)


# -- spawn happy path -----------------------------------------------------
@pytest.mark.asyncio
async def test_codespace_spawner_ships_launches_forwards(monkeypatch):
    _patch_common(monkeypatch)
    state = {"pid": 111, "child_pid": 222, "port": 51000,
             "protocol_version": proto.PROTOCOL_VERSION}
    t = _FakeTransport(state)
    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot", "--acp", "--stdio"], session_id="sess1",
        env={"SESSION_SETTING": "session's value"},
    )

    assert spawned.local_port == 49555
    assert spawned.host_pid == 111
    assert spawned.child_pid == 222
    assert spawned.boundary == "codespace"
    assert spawned.nonce
    assert spawned.protocol_version == proto.PROTOCOL_VERSION
    # bundle shipped once (path_exists returned False)
    assert len(t.pushed) == 1
    # The staged archive is import-checked without site-packages before launch.
    assert any(c.startswith("python3 -I -S ") and "--support-json" in c for c in t.runs)
    # a detached launch ran, carrying the nonce via env
    assert any("setsid nohup" in c for c in t.runs)
    import shlex

    launch = next(c for c in t.runs if "setsid nohup" in c)
    words = shlex.split(shlex.split(launch)[2])
    separator = words.index("--")
    assert words[separator + 1:separator + 7] == [
        "env", "--", "SESSION_SETTING=session's value", "copilot", "--acp", "--stdio",
    ]
    assert any(sp._NONCE_ENV in c for c in t.runs)
    # endpoint descriptor is durable + carries the transport's extra
    ep = spawned.endpoint
    assert ep["kind"] == "codespace"
    assert ep["remote_port"] == 51000
    assert ep["local_port"] == 49555
    assert ep["codespace"] == "cs-foo"
    assert ep["ssh"]["config_file"] == "/tmp/cs.config"
    assert spawned.state_file == (
        "/home/vscode/.agent-bridge/session-hosts/host-sess1.json"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_confirmed", [True, False])
async def test_post_launch_failure_requires_confirmed_remote_cleanup(
    monkeypatch,
    cleanup_confirmed,
):
    _patch_common(monkeypatch)

    class PollFailureTransport(_FakeTransport):
        async def run(self, command, *, timeout=60.0):
            if command.startswith("cat "):
                raise ConnectionError("transport dropped after launch")
            if command.startswith("python3 -c "):
                self.runs.append(command)
                if cleanup_confirmed:
                    return 0, "__REAPED__", ""
                return 1, "", "cleanup unavailable"
            return await super().run(command, timeout=timeout)

    transport = PollFailureTransport({
        "pid": 111,
        "child_pid": 222,
        "port": 51000,
    })
    spawner = sp.CodeSpaceSpawner(transport, ready_timeout=0.1)

    expected = (
        ConnectionError
        if cleanup_confirmed
        else sp.RemoteSpawnCleanupPendingError
    )
    with pytest.raises(expected):
        await spawner.spawn(
            ["copilot", "--acp", "--stdio"],
            session_id="sess1",
        )
    assert any(command.startswith("python3 -c ") for command in transport.runs)
    assert any("os.unlink(path)" in command for command in transport.runs)


@pytest.mark.asyncio
async def test_codespace_spawner_recovers_remote_authority_record(monkeypatch):
    _patch_common(monkeypatch)
    state = {
        "version": 2,
        "session_id": "sess1",
        "pid": 111,
        "host_pid": 111,
        "child_pid": 222,
        "port": 51000,
        "protocol_version": proto.PROTOCOL_VERSION,
        "host_version": "0.4.0-dev1",
        "nonce": "secure-nonce",
        "created_at": 123.0,
        "state": "running",
        "child_executable": "bash",
        "cwd": "/workspaces/repo",
        "reverse_forwards": ["9857:127.0.0.1:61234"],
        "boot_id": "boot-one",
        "host_start_ticks": "100",
        "child_start_ticks": "101",
    }
    t = _FakeTransport(state)

    rec = await sp.CodeSpaceSpawner(t).recover_record("sess1")

    assert rec is not None
    assert rec.session_id == "sess1"
    assert rec.host_pid == 111
    assert rec.child_pid == 222
    assert rec.port == 0
    assert rec.nonce == "secure-nonce"
    assert rec.endpoint["remote_port"] == 51000
    assert rec.endpoint["local_port"] == 0
    assert rec.endpoint["reverse_forwards"] == ["9857:127.0.0.1:61234"]
    assert rec.extra["recovered_from_remote"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("liveness", ["0:1", "1:0"])
async def test_remote_authority_reaps_asymmetric_survivor(
    monkeypatch,
    liveness,
):
    _patch_common(monkeypatch)
    state = {
        "version": 2,
        "session_id": "sess1",
        "pid": 111,
        "child_pid": 222,
        "port": 51000,
        "nonce": "secure-nonce",
        "state": "running",
        "boot_id": "boot-one",
        "host_start_ticks": "100",
        "child_start_ticks": "101",
    }
    t = _FakeTransport(state, liveness=liveness)

    with pytest.raises(sp.RemoteHostDeadError):
        await sp.CodeSpaceSpawner(t).recover_record("sess1")
    assert any("kill -TERM -- -111" in command for command in t.runs)


@pytest.mark.asyncio
async def test_remote_authority_preserves_host_for_terminal_replay(monkeypatch):
    _patch_common(monkeypatch)
    state = {
        "version": 2,
        "session_id": "sess1",
        "pid": 111,
        "child_pid": 222,
        "port": 51000,
        "nonce": "secure-nonce",
        "state": "child_exited",
        "child_exit_code": 7,
        "boot_id": "boot-one",
        "host_start_ticks": "100",
        "child_start_ticks": "101",
    }
    transport = _FakeTransport(state, liveness="1:0")

    rec = await sp.CodeSpaceSpawner(transport).recover_record("sess1")

    assert rec is not None
    assert rec.session_id == "sess1"
    assert rec.host_pid == 111
    assert rec.child_pid == 222
    assert not any("kill -TERM -- -111" in command for command in transport.runs)


@pytest.mark.asyncio
async def test_poll_state_ignores_stale_replacement_record():
    class StaleThenLive(_FakeTransport):
        def __init__(self):
            super().__init__({})
            self.polls = 0

        async def run(self, command, *, timeout=60.0):
            if command.startswith("cat "):
                self.polls += 1
                nonce = "old" if self.polls == 1 else "new"
                return (0, json.dumps({
                    "session_id": "sess1",
                    "nonce": nonce,
                    "pid": 111,
                    "child_pid": 222,
                    "port": 51000,
                }), "")
            return await super().run(command, timeout=timeout)

    transport = StaleThenLive()
    spawner = sp.CodeSpaceSpawner(transport, ready_timeout=2.0)

    state = await spawner._poll_state(
        "/home/vscode/.agent-bridge/session-hosts/host-sess1.json",
        "/tmp/host.log",
        session_id="sess1",
        nonce="new",
    )

    assert state["nonce"] == "new"
    assert transport.polls == 2


@pytest.mark.asyncio
async def test_remote_authority_malformed_liveness_is_inconclusive(monkeypatch):
    _patch_common(monkeypatch)
    state = {
        "version": 2,
        "session_id": "sess1",
        "pid": 111,
        "child_pid": 222,
        "port": 51000,
        "nonce": "secure-nonce",
        "state": "running",
        "boot_id": "boot-one",
        "host_start_ticks": "100",
        "child_start_ticks": "101",
    }
    t = _FakeTransport(state, liveness="warning\n1:1")

    with pytest.raises(ConnectionError, match="inconclusive"):
        await sp.CodeSpaceSpawner(t).recover_record("sess1")

    assert not any("kill -TERM" in command for command in t.runs)


@pytest.mark.asyncio
async def test_remote_authority_read_failure_is_inconclusive(monkeypatch):
    _patch_common(monkeypatch)

    class FailedReadTransport(_FakeTransport):
        async def run(self, command, *, timeout=60.0):
            if command.startswith("if test -f "):
                return (255, "", "ssh transport failed")
            return await super().run(command, timeout=timeout)

    with pytest.raises(ConnectionError, match="read failed"):
        await sp.CodeSpaceSpawner(FailedReadTransport({})).recover_record("sess1")


@pytest.mark.asyncio
async def test_codespace_spawner_skips_ship_on_cache_hit(monkeypatch):
    _patch_common(monkeypatch)
    state = {"pid": 1, "child_pid": 2, "port": 51000}
    t = _FakeTransport(state, exists=True)
    await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )
    assert t.pushed == []  # already present -> no re-ship


@pytest.mark.asyncio
async def test_codespace_spawner_fails_fast_on_bundle_preflight(monkeypatch):
    _patch_common(monkeypatch)
    state = {"pid": 1, "child_pid": 2, "port": 51000}
    t = _FakeTransport(
        state,
        preflight_result=(1, "", "ModuleNotFoundError: missing_dependency"),
    )

    with pytest.raises(RuntimeError, match="bundle preflight failed") as exc_info:
        await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
            ["copilot"], session_id="s",
        )

    assert "missing_dependency" in str(exc_info.value)
    assert not any("setsid nohup" in command for command in t.runs)


@pytest.mark.asyncio
@pytest.mark.parametrize("support", [
    "not-json", "null", "[]",
    json.dumps({**_HOST_SUPPORT, "version": True}),
    json.dumps({**_HOST_SUPPORT, "protocol_version": True}),
    json.dumps({**_HOST_SUPPORT, "contract": "unrelated"}),
    json.dumps({**_HOST_SUPPORT, "lifetime_policies": ["legacy"]}),
    json.dumps({**_HOST_SUPPORT, "headless_backends": []}),
    json.dumps({**_HOST_SUPPORT, "modes": []}),
    json.dumps({**_HOST_SUPPORT, "transports": "tcp-frame"}),
])
async def test_remote_support_refusal_precedes_provision_and_launch(monkeypatch, support):
    _patch_common(monkeypatch)
    provision = []
    monkeypatch.setattr(sp, "_resolve_provision_command", lambda *a: provision.append(a))
    transport = _FakeTransport({}, preflight_result=(0, support, ""))
    with pytest.raises(RuntimeError, match="lacks required native ACP support"):
        await sp.CodeSpaceSpawner(transport).spawn(["copilot"], session_id="unsupported")
    assert not provision
    assert len(transport.runs) == 1
    assert not _FakeForward.instances
    assert not _FakeRelay.instances


@pytest.mark.asyncio
async def test_remote_preflight_executes_relocated_current_core(monkeypatch, tmp_path):
    from agent_procutil import no_window_flags
    from agent_bridge.session_host import bundle as legacy_bundle

    archive, digest = bundle_mod.build_session_host_bundle(tmp_path / "construction")
    _patch_common(monkeypatch)
    monkeypatch.setattr(bundle_mod, "build_session_host_bundle", lambda: (archive, digest))

    def forbidden(*args, **kwargs):
        raise AssertionError("fresh remote launch selected the legacy receiving export")

    monkeypatch.setattr(legacy_bundle, "build_session_host_bundle", forbidden)
    monkeypatch.setattr(sp, "_resolve_provision_command", lambda *args: None)
    staged = tmp_path / "receiving" / archive.name
    preflights = []

    class Transport(_FakeTransport):
        async def push_file(self, local_path, remote_path):
            staged.parent.mkdir()
            shutil.copyfile(local_path, staged)
            archive.unlink()
            await super().push_file(local_path, remote_path)

        async def run(self, command, *, timeout=60.0):
            if command.startswith("python3 -I -S "):
                assert staged.name in command and "--support-json" in command
                assert not archive.exists()
                result = subprocess.run(
                    [sys.executable, "-I", "-S", str(staged), "--support-json"],
                    cwd=staged.parent, capture_output=True, text=True, timeout=timeout,
                    env={**os.environ, "PYTHONPATH": "", "PATH": str(tmp_path / "no-guest-suite")},
                    creationflags=no_window_flags(),
                )
                preflights.append(json.loads(result.stdout))
                return result.returncode, result.stdout, result.stderr
            return await super().run(command, timeout=timeout)

    transport = Transport({"pid": 111, "child_pid": 222, "port": 51000})
    spawned = await sp.CodeSpaceSpawner(transport).spawn(["copilot"], session_id="fresh-core")
    try:
        assert preflights[0]["automatic_idle_retirement"]["availability"] == "unavailable"
        assert "acp" in preflights[0]["lifetime_policies"]
        launch = next(command for command in transport.runs if "setsid nohup" in command)
        assert "--lifetime-policy acp" in launch
        assert spawned.nonce == "test-nonce"
    finally:
        await spawned.aclose()
    assert _FakeForward.instances[-1].cancelled


@pytest.mark.asyncio
async def test_codespace_spawner_refresh_endpoint(monkeypatch):
    _patch_common(monkeypatch)
    state = {"pid": 1, "child_pid": 2, "port": 51000}
    t = _FakeTransport(state)
    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )
    await spawned.refresh_endpoint()
    assert _FakeForward.instances[-1].refreshed == 1


@pytest.mark.asyncio
async def test_codespace_spawner_splits_relay_from_local_forward(monkeypatch):
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 1, "child_pid": 2, "port": 51000}
    t = _FakeTransport(state, reverse_forwards=["9857:127.0.0.1:9857"])

    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )

    assert _FakeForward.instances[-1].kw.get("reverse_forwards") is None
    assert len(_FakeRelay.instances) == 1
    assert _FakeRelay.instances[0].relay_port == 9857
    assert _FakeRelay.instances[0].started == 1
    assert spawned.relay == [_FakeRelay.instances[0]]
    assert spawned.endpoint["reverse_forwards"] == ["9857:127.0.0.1:9857"]
    # Relays reconnect only through the transport's no-wake gate, when it has one.
    assert _FakeRelay.instances[0].kw["reconnect_gate"] is None


@pytest.mark.asyncio
async def test_codespace_spawner_gates_relay_reconnect_on_transport(monkeypatch):
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    t = _FakeTransport(
        {"pid": 1, "child_pid": 2, "port": 51000},
        reverse_forwards=["9857:127.0.0.1:9857"],
    )

    async def reconnect_allowed():
        return True

    t.reconnect_allowed = reconnect_allowed

    await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(["copilot"], session_id="s")

    assert _FakeRelay.instances[-1].kw["reconnect_gate"] is reconnect_allowed


@pytest.mark.asyncio
async def test_codespace_spawner_no_relay_when_no_reverse_forward(monkeypatch):
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 1, "child_pid": 2, "port": 51000}
    t = _FakeTransport(state)

    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )

    assert spawned.relay == []
    assert _FakeRelay.instances == []


@pytest.mark.asyncio
async def test_codespace_spawner_refresh_does_not_touch_relay(monkeypatch):
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 1, "child_pid": 2, "port": 51000}
    t = _FakeTransport(state, reverse_forwards=["9857:127.0.0.1:9857"])
    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )

    await spawned.refresh_endpoint()

    assert _FakeForward.instances[-1].refreshed == 1
    assert _FakeRelay.instances[0].started == 1
    assert _FakeRelay.instances[0].stopped == 0


@pytest.mark.asyncio
async def test_spawned_host_aclose_stops_relay_and_forward(monkeypatch):
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 1, "child_pid": 2, "port": 51000}
    t = _FakeTransport(state, reverse_forwards=["9857:127.0.0.1:9857"])
    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )

    await spawned.aclose()

    assert _FakeRelay.instances[0].stopped == 1
    assert _FakeForward.instances[-1].cancelled is True


@pytest.mark.asyncio
async def test_relay_start_failure_does_not_break_spawn(monkeypatch):
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    _FakeRelay.start_error = RuntimeError("bind failed")
    state = {"pid": 1, "child_pid": 2, "port": 51000}
    t = _FakeTransport(state, reverse_forwards=["9857:127.0.0.1:9857"])

    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )

    assert spawned.local_port == 49555
    assert spawned.relay == []
    assert _FakeRelay.instances[0].stopped == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["start", "serving"])
async def test_required_relay_failure_aborts_before_acp_ready(
    monkeypatch,
    failure,
):
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    if failure == "start":
        _FakeRelay.start_error = RuntimeError("reverse-forward failed")

    class CleanupTransport(_FakeTransport):
        async def run(self, command, *, timeout=60.0):
            if command.startswith("python3 -c "):
                self.runs.append(command)
                return 0, "__REAPED__", ""
            return await super().run(command, timeout=timeout)

    state = {"pid": 1, "child_pid": 2, "port": 51000}
    transport = CleanupTransport(
        state,
        reverse_forwards=["9857:127.0.0.1:61234"],
        probe_result=(
            (0, "OK\n", "")
            if failure == "start"
            else (1, "", "connection refused")
        ),
    )

    with pytest.raises(
        endpoints_mod.CredentialRelayReadinessError,
        match="credential relay",
    ):
        await sp.CodeSpaceSpawner(
            transport,
            ready_timeout=5,
            require_relay_ready=True,
            relay_ready_timeout=0.01,
        ).spawn(["copilot"], session_id="s")

    assert _FakeRelay.instances[0].stopped == 1
    assert _FakeForward.instances[-1].cancelled is True
    assert any(command.startswith("python3 -c ") for command in transport.runs)


@pytest.mark.asyncio
async def test_required_relay_disabled_path_remains_auth_light(monkeypatch):
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 1, "child_pid": 2, "port": 51000}
    transport = _FakeTransport(state)

    spawned = await sp.CodeSpaceSpawner(
        transport,
        ready_timeout=5,
        require_relay_ready=True,
    ).spawn(["copilot"], session_id="s")

    assert spawned.local_port == 49555
    assert spawned.relay == []
    assert _FakeRelay.instances == []


@pytest.mark.asyncio
async def test_relay_serving_probe_checks_far_side_port(monkeypatch):
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 1, "child_pid": 2, "port": 51000}
    t = _FakeTransport(
        state,
        reverse_forwards=["9857:127.0.0.1:9857"],
        probe_result=(0, "OK\n", ""),
    )
    await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )

    assert await _FakeRelay.instances[0].serving_probe() is True
    ran = next(c for c in t.runs if "/dev/tcp/127.0.0.1/9857" in c)
    # Same relay-protocol round-trip requirement as the endpoint-descriptor
    # probe (test_endpoint_serving_probe_serves): a bare TCP-accept check is
    # not sufficient.
    assert "ping" in ran
    assert "pong" in ran


@pytest.mark.asyncio
async def test_relay_serving_probe_false_on_unserved_port(monkeypatch):
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 1, "child_pid": 2, "port": 51000}
    t = _FakeTransport(state, reverse_forwards=["9857:127.0.0.1:9857"])
    await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )

    assert await _FakeRelay.instances[0].serving_probe() is False


@pytest.mark.asyncio
async def test_relay_serving_probe_transport_error_is_healthy(monkeypatch):
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 1, "child_pid": 2, "port": 51000}
    t = _FakeTransport(
        state,
        reverse_forwards=["9857:127.0.0.1:9857"],
        probe_error=RuntimeError("transport down"),
    )
    await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )

    assert await _FakeRelay.instances[0].serving_probe() is True


@pytest.mark.asyncio
async def test_codespace_spawner_launch_failure_raises(monkeypatch):
    _patch_common(monkeypatch)

    class _FailTransport(_FakeTransport):
        async def run(self, command, *, timeout=60.0):
            self.runs.append(command)
            if command.startswith("python3 -I -S "):
                return (0, json.dumps(_HOST_SUPPORT), "")
            if "setsid nohup" in command:
                return (1, "", "python3: not found")
            return (0, "", "")

    t = _FailTransport({"pid": 1, "child_pid": 2, "port": 1})
    with pytest.raises(RuntimeError, match="launch failed"):
        await sp.CodeSpaceSpawner(t, ready_timeout=2).spawn(
            ["copilot"], session_id="s",
        )


# -- endpoint descriptor codec (reattach without a live Spawner) ----------
def test_endpoint_roundtrip_rebuilds_forward():
    cfg = SSHConfig(host_alias="cs.box", user="vscode",
                    config_file="/tmp/cs.config",
                    extra_options={"StrictHostKeyChecking": "no"})
    ep = endpoint_from_ssh_config(
        cfg,
        51000,
        49555,
        kind="codespace",
        reverse_forwards=["9857:127.0.0.1:9857"],
        extra={"codespace": "cs-foo"},
    )
    # survives JSON (host index round-trip)
    ep = json.loads(json.dumps(ep))
    rebuilt = ssh_config_from_endpoint(ep)
    assert rebuilt.host_alias == "cs.box"
    assert rebuilt.user == "vscode"
    assert rebuilt.config_file == "/tmp/cs.config"
    assert rebuilt.extra_options["StrictHostKeyChecking"] == "no"

    fwd = forward_from_endpoint(ep)
    assert fwd.local_port == 49555
    assert fwd._remote_port == 51000
    assert fwd._reverse_forwards == []


def _probe_cfg() -> SSHConfig:
    return SSHConfig(
        host_alias="cs.box", user="vscode", port=22,
        identity_file="id_ed25519", config_file="/tmp/cs.config",
        extra_options={"ControlMaster": "auto", "StrictHostKeyChecking": "no"},
    )


def test_build_remote_exec_args_shape():
    from ssh_manager import build_remote_exec_args

    cfg = _probe_cfg()
    argv = build_remote_exec_args(cfg, "bash -lc 'echo hi'")
    assert argv[0] == "ssh"
    assert "-F" in argv and "-i" in argv
    assert "-T" in argv
    assert "-N" not in argv  # an exec, not a forward
    assert "ControlMaster" not in " ".join(argv)  # a probe never multiplexes
    assert argv[-1] == "bash -lc 'echo hi'"  # remote command is the last arg
    assert argv[-2] == cfg.ssh_target


def test_build_remote_exec_args_carries_required_reverse_forward():
    from ssh_manager import build_remote_exec_args

    cfg = _probe_cfg()
    spec = "127.0.0.1:9857:127.0.0.1:61234"
    cfg = replace(
        cfg,
        extra_options={
            **cfg.extra_options,
            "ExitOnForwardFailure": "no",
        },
    )
    argv = build_remote_exec_args(
        cfg,
        "copilot --acp --stdio",
        reverse_forwards=[spec],
    )

    assert ["-o", "ExitOnForwardFailure=yes"] == argv[
        argv.index("ExitOnForwardFailure=yes") - 1:
        argv.index("ExitOnForwardFailure=yes") + 1
    ]
    assert argv[argv.index("-R") + 1] == spec
    assert "ExitOnForwardFailure=no" not in argv
    assert argv[-2] == cfg.ssh_target
    assert argv[-1] == "copilot --acp --stdio"


class _FakeProbeProc:
    def __init__(self, returncode: int, stdout: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout

    async def communicate(self):
        return (self._stdout, b"")


def _relay_endpoint() -> dict:
    return endpoint_from_ssh_config(
        _probe_cfg(), 51000, 61000, kind="codespace",
        reverse_forwards=["50629:127.0.0.1:50629"],
    )


@pytest.mark.asyncio
async def test_endpoint_serving_probe_serves(monkeypatch):
    seen = {}

    async def fake_exec(*argv, **_kw):
        seen["argv"] = argv
        return _FakeProbeProc(0, b"OK\n")

    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.create_ssh_subprocess",
        fake_exec,
    )
    probe = endpoints_mod.endpoint_serving_probe_factory(_relay_endpoint())(50629)
    assert await probe() is True
    # The probe connects to the CS-side listen port AND performs a real
    # relay-protocol round-trip (send "ping", require "pong" back) -- a bare
    # TCP-accept check is not enough to prove a live relay is answering.
    argv_text = " ".join(str(a) for a in seen["argv"])
    assert "/dev/tcp/127.0.0.1/50629" in argv_text
    assert "ping" in argv_text
    assert "pong" in argv_text


@pytest.mark.asyncio
async def test_endpoint_serving_probe_false_on_unserved_port(monkeypatch):
    async def fake_exec(*_argv, **_kw):
        return _FakeProbeProc(124, b"")  # timeout/refused -> no OK

    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.create_ssh_subprocess",
        fake_exec,
    )
    probe = endpoints_mod.endpoint_serving_probe_factory(_relay_endpoint())(50629)
    assert await probe() is False


@pytest.mark.asyncio
async def test_endpoint_serving_probe_transport_error_is_healthy(monkeypatch):
    async def fake_exec(*_argv, **_kw):
        raise RuntimeError("ssh spawn failed")

    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.create_ssh_subprocess",
        fake_exec,
    )
    probe = endpoints_mod.endpoint_serving_probe_factory(_relay_endpoint())(50629)
    # a transport failure is a health hint, never a reason to churn the relay
    assert await probe() is True


def test_relay_ping_probe_command_round_trips_against_real_listener():
    """End-to-end proof (real bash, no fakes) that the probe script only
    passes when the far side actually speaks the relay protocol -- a bare
    TCP-accept is not sufficient. Mirrors the exact bug this probe exists to
    catch (dotfiles #855): a listener that accepts a connection but never
    answers.
    """
    from agent_bridge.session_host.endpoints import build_relay_ping_probe_command

    environment = os.environ.copy()
    bash = shutil.which("bash")
    if sys.platform == "win32":
        git = shutil.which("git")
        if not git:
            pytest.skip("requires native Git Bash on Windows")
        root = Path(git).resolve().parent.parent
        native_bash = root / "bin" / "bash.exe"
        if not native_bash.is_file():
            pytest.skip("requires native Git Bash on Windows")
        bash = str(native_bash)
        environment["PATH"] = os.pathsep.join(
            [str(root / "usr" / "bin"), str(root / "bin"), environment.get("PATH", "")]
        )
    if not bash:
        pytest.skip("requires native Bash sharing this process's network namespace")

    def _run_probe(port: int) -> subprocess.CompletedProcess:
        command = build_relay_ping_probe_command(port)
        return subprocess.run(
            [bash, "--noprofile", "--norc", "-c", command],
            capture_output=True, text=True, timeout=10, env=environment,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def _probe_listener(reply: bytes | None) -> subprocess.CompletedProcess:
        with socket.create_server(("127.0.0.1", 0)) as srv:
            srv.settimeout(5)
            requests = []
            finished = threading.Event()

            def serve() -> None:
                conn, _ = srv.accept()
                with conn:
                    conn.settimeout(5)
                    request = b""
                    while len(request) < 6:
                        chunk = conn.recv(6 - len(request))
                        if not chunk:
                            break
                        request += chunk
                    requests.append(request)
                    if reply is not None:
                        conn.sendall(reply)
                    else:
                        finished.wait(4)

            thread = threading.Thread(target=serve)
            thread.start()
            try:
                return _run_probe(srv.getsockname()[1])
            finally:
                finished.set()
                thread.join(timeout=5)
                assert not thread.is_alive()
                assert requests == [b"ping\n\n"]

    live_result = _probe_listener(b"pong\n\n")
    assert live_result.returncode == 0
    assert live_result.stdout.strip() == "OK"

    for reply in [None, b"not-a-relay\n\n"]:
        stale_result = _probe_listener(reply)
        assert stale_result.returncode != 0
        assert "OK" not in stale_result.stdout

    with socket.socket() as absent:
        absent.bind(("127.0.0.1", 0))
        missing_result = _run_probe(absent.getsockname()[1])
        assert missing_result.returncode != 0
        assert "OK" not in missing_result.stdout


# -- dispatch-path auth-helper (re)deploy (dotfiles #733 T2) ---------------
def _install_fake_provision_binstub(monkeypatch, recorder=None):
    """Resolve the dispatch-path provision command over the PROCESS BOUNDARY
    (#1643): make the ``agent-codespaces`` binstub present and its
    ``provision-command`` CLI print a sentinel command. There is **no** in-process
    ``agent_codespaces`` import fallback anymore -- the daemon runs from its own
    isolated venv and never imports a provider -- so the seam is exercised purely
    via ``shutil.which`` + ``subprocess.run``."""
    import shutil
    import subprocess

    _real_which = shutil.which
    monkeypatch.setattr(
        shutil, "which",
        lambda name, *a, **k: (
            "/bin/agent-codespaces" if name == "agent-codespaces"
            else _real_which(name, *a, **k)
        ),
    )

    _real_run = subprocess.run

    def _fake_run(argv, *a, **k):
        if (
            isinstance(argv, (list, tuple)) and len(argv) >= 2
            and argv[1] == "provision-command"
        ):
            if recorder is not None:
                recorder.append(1)
            return subprocess.CompletedProcess(
                list(argv), 0, "PROVISION_HELPERS_CMD", "",
            )
        return _real_run(argv, *a, **k)

    monkeypatch.setattr(subprocess, "run", _fake_run)


@pytest.mark.asyncio
async def test_codespace_dispatch_redeploys_auth_helpers(monkeypatch):
    """On the codespace boundary, spawn() re-asserts the ADO/git auth helpers
    (Stage-4 provision) BEFORE launching the dispatched agent, so a dispatched
    agent isn't left on a reboot-stale VS Code helper (#733 T2)."""
    _patch_common(monkeypatch)
    _install_fake_provision_binstub(monkeypatch)
    state = {"pid": 1, "child_pid": 2, "port": 51000,
             "protocol_version": proto.PROTOCOL_VERSION}
    t = _FakeTransport(state)
    await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot", "--acp", "--stdio"], session_id="s1",
    )
    assert "PROVISION_HELPERS_CMD" in t.runs
    # ...and it ran BEFORE the detached Host launch, so the dispatched agent sees
    # the fresh helper.
    launch_idx = next(i for i, c in enumerate(t.runs) if "setsid nohup" in c)
    assert t.runs.index("PROVISION_HELPERS_CMD") < launch_idx


@pytest.mark.asyncio
async def test_codespace_dispatch_sends_large_provision_script_over_stdin(monkeypatch):
    """#5441: with repo hooks the provision script can exceed the Windows
    command-line limit, so a transport offering ``run_script`` gets it over
    stdin -- never as one SSH argv element."""
    import shutil
    import subprocess

    _patch_common(monkeypatch)
    big = "echo provision\n" + "# pad\n" * 8000  # > 30 KB
    _real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: (
        "/bin/agent-codespaces" if name == "agent-codespaces" else _real_which(name, *a, **k)))
    _real_run = subprocess.run
    seen: list[list[str]] = []

    def _fake_run(argv, *a, **k):
        if isinstance(argv, (list, tuple)) and len(argv) >= 2 and argv[1] == "provision-command":
            seen.append(list(argv))
            return subprocess.CompletedProcess(list(argv), 0, big, "")
        return _real_run(argv, *a, **k)

    monkeypatch.setattr(subprocess, "run", _fake_run)
    state = {"pid": 1, "child_pid": 2, "port": 51000,
             "protocol_version": proto.PROTOCOL_VERSION}
    t = _FakeTransport(state)
    t.codespace_name = "cs-foo"
    scripts: list[str] = []

    async def run_script(script, *, timeout=60.0):
        scripts.append(script)
        return (0, "", "")

    t.run_script = run_script
    await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot", "--acp", "--stdio"], session_id="s3",
    )
    import shlex
    assert scripts == [big, f"bash -lc {shlex.quote(big)}"] and len(big) > 30_000
    assert big not in t.runs
    assert [argv[1:] for argv in seen] == [
        ["provision-command"],
        ["provision-command", "--codespace", "cs-foo", "--phase", "hooks"],
    ]


@pytest.mark.asyncio
async def test_non_codespace_boundary_skips_helper_redeploy(monkeypatch):
    """The mesh (non-codespace) boundary must NOT run the codespace auth-helper
    (re)deploy -- it is codespace-specific (#733 T2)."""
    _patch_common(monkeypatch)
    calls: list[int] = []
    _install_fake_provision_binstub(monkeypatch, recorder=calls)
    state = {"pid": 1, "child_pid": 2, "port": 51000,
             "protocol_version": proto.PROTOCOL_VERSION}
    t = _FakeTransport(state)
    t.boundary = "mesh"
    await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot", "--acp", "--stdio"], session_id="s2",
    )
    assert "PROVISION_HELPERS_CMD" not in t.runs
    assert calls == []


@pytest.mark.asyncio
async def test_dispatch_helper_redeploy_missing_agent_codespaces_is_noop(monkeypatch):
    """When the ``agent-codespaces`` binstub is absent, the dispatch-path helper
    (re)deploy is silently skipped and the launch still proceeds (best-effort,
    #733 T2 / #1643 -- no in-process import fallback, so a missing binstub is the
    degrade condition)."""
    _patch_common(monkeypatch)
    import shutil
    _real_which = shutil.which
    monkeypatch.setattr(
        shutil, "which",
        lambda name, *a, **k: (
            None if name == "agent-codespaces" else _real_which(name, *a, **k)
        ),
    )
    state = {"pid": 1, "child_pid": 2, "port": 51000,
             "protocol_version": proto.PROTOCOL_VERSION}
    t = _FakeTransport(state)
    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot", "--acp", "--stdio"], session_id="s3",
    )
    assert any("setsid nohup" in c for c in t.runs)  # launch still happened
    assert spawned.host_pid == 1
