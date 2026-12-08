"""Tests for the CodeSpaceSpawner + remote endpoint descriptor (dotfiles #177).

Exercises the boundary-agnostic remote-Spawner orchestration against a fake
transport (no real ``gh``/ssh): ship-by-hash, detached launch, remote-port
read-back, ``-L`` forward stand-up, and the durable endpoint descriptor a
restarted frontend re-forwards from. The ssh/`gh` specifics live in
agent-codespaces and are covered there.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import traceback
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from ssh_manager import SSHConfig

from agent_remote_driver.session_host import bundle as bundle_mod
from agent_remote_driver.session_host import protocol as proto
from agent_bridge.session_host import endpoints as endpoints_mod
from agent_bridge.session_host import spawner as sp
from agent_bridge.session_host.endpoints import (
    endpoint_from_ssh_config,
    forward_from_endpoint,
    ssh_config_from_endpoint,
)
from agent_bridge.session_host.authority_read import READ_MARKER
from agent_bridge.session_host.remote_stop import STOP_MARKER

_HOST_SUPPORT = {
    "contract": "agent-remote-driver.session-host",
    "version": 1,
    "protocol_version": proto.PROTOCOL_VERSION,
    "modes": ["headless"],
    "headless_backends": ["native-acp"],
    "transports": ["tcp-frame"],
    "lifetime_policies": ["acp"],
}


def _stop_arguments(command: Any) -> dict[str, Any]:
    """The ``ARGS`` a far-side Host-owned stop command carries."""
    import ast
    import shlex

    words = shlex.split(command)
    assert words[:4] == ["python3", "-I", "-S", "-c"]
    prefix = words[4].split("\n", 1)[0]
    assert prefix.startswith("ARGS = ")
    arguments: dict[str, Any] = json.loads(ast.literal_eval(prefix[len("ARGS = "):]))
    return arguments


def _stop_output(state: Any = "gone", reason: Any = None) -> str:
    reason = reason or ("host exited" if state == "gone" else "host did not exit")
    return STOP_MARKER + json.dumps({"state": state, "reason": reason})


def _read_output(record: Any = None, status: str = "present") -> str:
    """One shared-reader reply: ``record`` present, or ``status`` with none."""
    if record is None:
        return READ_MARKER + json.dumps({"authority": status, "record": None})
    return READ_MARKER + json.dumps({"authority": "present", "record": json.dumps(record)})


class _FakeForward:
    """Stand-in for ssh_manager.LocalForward (no real ssh process)."""

    instances: list["_FakeForward"] = []

    def __init__(self, config: Any, remote_port: Any, *, local_port: Any = None, **kw: Any) -> None:
        self.config = config
        self.remote_port = remote_port
        self.local_port = local_port or 49555
        self.kw = kw
        self.refreshed = 0
        self.cancelled = False
        _FakeForward.instances.append(self)

    async def establish(self) -> int:
        return self.local_port

    async def refresh(self) -> int:
        self.refreshed += 1
        return self.local_port

    async def cancel(self) -> None:
        self.cancelled = True


class _FakeTransport:
    boundary = "codespace"

    def __init__(
        self,
        state: Any,
        *,
        exists: bool = False,
        reverse_forwards: Any = None,
        probe_result: Any = None,
        probe_error: Exception | None = None,
        preflight_result: Any = None,
        liveness: Any = "1:1",
        stop_state: Any = "gone",
        stop_tail: str = "",
    ) -> None:
        self._state = state
        self.exists = exists
        self._reverse_forwards = list(reverse_forwards or [])
        self.probe_result = probe_result
        self.probe_error = probe_error
        self.preflight_result = preflight_result
        self.liveness = liveness
        self.stop_state = stop_state
        self.stop_tail = stop_tail
        self.stops: list[dict[str, Any]] = []
        self.pushed: list[tuple[str, str]] = []
        self.runs: list[str] = []
        self.launched_session_id = ""

    async def push_file(self, local_path: Any, remote_path: Any) -> None:
        self.pushed.append((local_path, remote_path))

    async def path_exists(self, remote_path: Any) -> bool:
        return self.exists

    async def run(self, command: Any, *, timeout: Any = 60.0, raw_stdout: bool = False) -> Any:
        self.runs.append(command)
        if STOP_MARKER in command:
            self.stops.append(_stop_arguments(command))
            if self.stop_state == "gone":
                self.liveness = "0:0"
            out = _stop_output(self.stop_state) + self.stop_tail
            # As ssh-manager does, stdout is trimmed unless asked for raw.
            return (0, out if raw_stdout else out.rstrip(), "")
        if READ_MARKER in command:
            state = dict(self._state)
            state.setdefault("session_id", self.launched_session_id or "sess1")
            state.setdefault("nonce", "test-nonce")
            return (0, _read_output(state), "")
        if command.startswith("python3 -I -S "):
            return self.preflight_result or (0, json.dumps(_HOST_SUPPORT), "")
        if command.startswith("b=$(cat "):
            return (0, self.liveness, "")
        if "/dev/tcp/127.0.0.1/" in command:
            if self.probe_error is not None:
                raise self.probe_error
            return self.probe_result or (1, "", "refused")
        match = re.search(r"--session-id ([A-Za-z0-9_.-]+)", command)
        if match:
            self.launched_session_id = match.group(1)
        return (0, "launched", "")

    async def home_dir(self) -> Any:
        return "/home/vscode"

    async def is_running(self) -> Any:
        return True

    def ssh_config(self) -> Any:
        return SSHConfig(host_alias="cs.box", user="vscode",
                         config_file="/tmp/cs.config")

    def reverse_forwards(self) -> Any:
        return list(self._reverse_forwards)

    def endpoint_extra(self) -> Any:
        return {"codespace": "cs-foo", "repo": "org/repo"}


@pytest.fixture(autouse=True)
def _reset_forward() -> Iterator[None]:
    _FakeForward.instances.clear()
    _FakeRelay.instances.clear()
    _FakeRelay.start_error = None
    yield
    _FakeForward.instances.clear()
    _FakeRelay.instances.clear()
    _FakeRelay.start_error = None


def _patch_common(monkeypatch: pytest.MonkeyPatch) -> None:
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
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session_id: Any, relay_ready: Any,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    _patch_common(monkeypatch)
    checkout = tmp_path / "absent-checkout"
    events = []
    serving = False

    class Relay:
        async def start(self) -> None:
            events.append("relay-start")

        async def stop(self) -> None:
            events.append("relay-stop")

    async def ready(*a: Any, **kw: Any) -> None:
        nonlocal serving
        if not relay_ready:
            raise endpoints_mod.CredentialRelayReadinessError("not serving")
        serving = True
        events.append("relay-ready")

    async def run(command: Any, **kw: Any) -> Any:
        return 0, json.dumps(_HOST_SUPPORT), ""

    async def script(command: Any, **kw: Any) -> Any:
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

    def provision(name: Any = "", phase: Any = "all") -> Any:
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
    def build_launch(*a: Any, **kw: Any) -> str:
        events.append("child")
        return "LAUNCH"

    monkeypatch.setattr(sp, "build_remote_launch", build_launch)
    owner = sp.CodeSpaceSpawner(transport, provision_prelude="export SYNTHETIC_LAUNCH_ENV=ready;\n")
    monkeypatch.setattr(owner, "_authority_path", AsyncMock(return_value="/state/host.json"))
    monkeypatch.setattr(owner, "_poll_state", AsyncMock(return_value={
        "port": 22001, "pid": 101, "child_pid": 102,
    }))

    async def prepare(argv: Any) -> Any:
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
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: Any, hook_creates_checkout: Any, workspace_kind: Any,
    permitted_provider_hosting: Any,  # no live GitHub CodeSpace lookup from a unit test
) -> None:
    import os
    import shlex
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from agent_procutil import no_window_flags
    from agent_bridge.session_status import SessionStatus
    from agent_bridge.transport import SpawnTarget

    _patch_common(monkeypatch)
    checkout = tmp_path / "hook-created"
    events = []
    relay_ready = False

    async def run(command: Any, **kwargs: Any) -> Any:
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

    async def provision(command: Any, **kwargs: Any) -> Any:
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
        async def start(self) -> None:
            events.append("relay-start")

        async def stop(self) -> None:
            events.append("relay-stop")

    async def ready(*a: Any, **kwargs: Any) -> None:
        nonlocal relay_ready
        relay_ready = True
        events.append("relay-ready")

    async def prepare(target: Any, transport: Any, workspace: Any, **kwargs: Any) -> Any:
        assert checkout.is_dir()
        assert workspace == "/runtime/hook-created"
        events.append("prepare")
        return []

    def launch(bundle: Any, state: Any, log: Any, argv: Any, **kwargs: Any) -> Any:
        assert kwargs["cwd"] == "/runtime/hook-created"
        assert argv[-1] == "SYNTHETIC_PRELUDE;cd /runtime/hook-created && copilot --acp"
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

    async def connect(target: Any, *, spawner: Any, remote_child_argv: Any, remote_cwd: Any, session_id: Any, **kwargs: Any) -> Any:
        assert target.cwd == remote_cwd == "/runtime/hook-created"
        spawned = await spawner.spawn(remote_child_argv, cwd=remote_cwd, session_id=session_id)
        await spawned.aclose()
        return SimpleNamespace(is_running=False), "acp"

    monkeypatch.setattr(session_manager, "_connect_via_session_host", connect)
    target = SpawnTarget(type="command", codespace={
        "name": "synthetic", "repo": "example/project", "workspace_folder": "/workspaces/conventional",
        "acp_command": (
            'cd "${CODESPACE_VSCODE_FOLDER:-.}" && copilot --acp'
            if workspace_kind == "dynamic" else "cd /runtime/hook-created && copilot --acp"
        ),
    })
    try:
        if mode == "fresh":
            session = await session_manager.start_session(target)
            assert session.status == (SessionStatus.IDLE if hook_creates_checkout else SessionStatus.FAILED)
        else:
            import asyncio
            session = SimpleNamespace(
                session_id="replacement", target=target, event_log=SimpleNamespace(append=lambda *a: None),
                mcp_servers=[], acp_session_id="old-acp", model_override=None, effort_override=None,
                _codespace_ownership_lock=asyncio.Lock(),
            )
            session_manager._sessions[session.session_id] = session
            operation = session_manager._resume_via_new_remote_host(
                session, on_acp_event=lambda *a: None, permission_callback = None,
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
@pytest.mark.parametrize("receipt", ["gone", "pending", "garbled"])
@pytest.mark.parametrize("retain_on_error", [False, True])
async def test_cancellation_after_submission_requires_confirmed_identity_cleanup(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stage: Any, receipt: Any, retain_on_error: Any,
) -> None:
    import asyncio
    import contextlib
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
        async def run(self, command: Any, **kwargs: Any) -> Any:
            if command == "SUBMIT":
                events.append("submitted")
                if stage == "submission":
                    entered.set()
                    await never.wait()
                return 0, "", ""
            if STOP_MARKER in command:
                arguments = _stop_arguments(command)
                assert "test-nonce" not in command
                assert arguments["nonce_sha256"] == hashlib.sha256(b"test-nonce").hexdigest()
                assert (arguments["path"], arguments["session_id"]) == (
                    "/state/host.json", "cancelled",
                )
                events.append("identity-cleanup")
                if receipt == "garbled":
                    return 0, STOP_MARKER + "{", ""
                return 0, _stop_output(receipt), ""
            return await super().run(command, **kwargs)

    transport = Transport({}, exists=True, reverse_forwards=["12001:127.0.0.1:12002"])
    owner = sp.CodeSpaceSpawner(transport, require_relay_ready=stage == "relay")
    monkeypatch.setattr(owner, "_authority_path", AsyncMock(return_value="/state/host.json"))
    monkeypatch.setattr(sp, "_resolve_provision_command", lambda *a: None)
    monkeypatch.setattr(sp, "build_remote_launch", lambda *a, **kw: "SUBMIT")

    class Relay(_FakeRelay):
        async def stop(self) -> None:
            await super().stop()
            if stage == "relay" and receipt == "garbled":
                raise asyncio.CancelledError

    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", Relay)
    readiness_calls = []

    async def ready(*a: Any, **kwargs: Any) -> None:
        readiness_calls.append(True)
        if stage == "relay" and len(readiness_calls) > 1:
            entered.set()
            await never.wait()

    class Forward(_FakeForward):
        async def establish(self) -> Any:
            if stage == "forward":
                entered.set()
                await never.wait()
            return await super().establish()

    monkeypatch.setattr("ssh_manager.LocalForward", Forward)
    monkeypatch.setattr(endpoints_mod, "wait_for_relay_serving", ready)

    async def prepare(argv: Any) -> Any:
        if stage == "prelaunch":
            entered.set()
            await never.wait()
        return argv

    async def poll(*a: Any, **kw: Any) -> Any:
        events.append("poll")
        if stage == "poll":
            entered.set()
            await never.wait()
        return {"port": 22001, "pid": 101, "child_pid": 102}

    owner.prepare_child = prepare
    monkeypatch.setattr(owner, "_poll_state", poll)

    async def start() -> None:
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
        unconfirmed = stage != "prelaunch" and receipt != "gone"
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
@pytest.mark.parametrize(("state_kind", "reason"), [
    ("missing", "authority absent"),
    ("wrong-nonce", "authority names a different launch"),
])
async def test_submitted_launch_cleanup_refuses_absent_or_different_identity(
    tmp_path: Path, state_kind: Any, reason: Any,
) -> None:
    import shlex
    from types import SimpleNamespace
    from agent_procutil import no_window_flags
    from agent_bridge.session_host.remote_stop import parse_stop_verdict

    authority = tmp_path / "authority.json"
    if state_kind == "wrong-nonce":
        authority.write_text(json.dumps({"session_id": "expected", "nonce": "different"}))
    reasons = []

    async def run(command: Any, **kwargs: Any) -> Any:
        script = shlex.split(command)[4]
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-c", script], capture_output=True, text=True,
            timeout=10, creationflags=no_window_flags(),
        )
        reasons.append(parse_stop_verdict(result.returncode, result.stdout).reason)
        return result.returncode, result.stdout, result.stderr

    owner = sp.CodeSpaceSpawner(SimpleNamespace(run=run))
    assert not await owner._abort_remote_launch(
        str(authority), "expected", expected_nonce="this-launch",
    )
    assert reasons == [reason]
    assert authority.exists() == (state_kind == "wrong-nonce")


@pytest.mark.asyncio
async def test_launch_cleanup_without_a_nonce_asks_nothing() -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    run = AsyncMock()
    owner = sp.CodeSpaceSpawner(SimpleNamespace(run=run))

    assert not await owner._abort_remote_launch("/state/host.json", "s", expected_nonce=None)
    run.assert_not_awaited()


class _FakeRelay:
    """Stand-in for ssh_manager.SupervisedRelayForward."""

    instances: list["_FakeRelay"] = []
    start_error: Exception | None = None

    def __init__(self, config: Any, relay_port: Any, *, serving_probe: Any = None, **kw: Any) -> None:
        self.config = config
        self.relay_port = relay_port
        self.serving_probe = serving_probe
        self.kw = kw
        self.started = 0
        self.stopped = 0
        self.is_alive = False
        _FakeRelay.instances.append(self)

    async def start(self) -> None:
        if _FakeRelay.start_error is not None:
            raise _FakeRelay.start_error
        self.started += 1
        self.is_alive = True

    async def stop(self) -> None:
        self.stopped += 1
        self.is_alive = False


# -- build_remote_launch --------------------------------------------------
def test_build_remote_launch_shape() -> None:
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


def test_build_remote_launch_threads_reap_bounds() -> None:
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


# -- spawn happy path -----------------------------------------------------
@pytest.mark.asyncio
async def test_codespace_spawner_ships_launches_forwards(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    state = {"pid": 111, "child_pid": 222, "port": 51000,
             "protocol_version": proto.PROTOCOL_VERSION}
    t = _FakeTransport(state)
    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot", "--acp", "--stdio"], session_id="sess1",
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
    monkeypatch: pytest.MonkeyPatch,
    cleanup_confirmed: Any,
) -> None:
    _patch_common(monkeypatch)

    class PollFailureTransport(_FakeTransport):
        async def run(self, command: Any, *, timeout: Any = 60.0, raw_stdout: bool = False) -> Any:
            if READ_MARKER in command:
                raise ConnectionError("transport dropped after launch")
            if STOP_MARKER in command and not cleanup_confirmed:
                self.runs.append(command)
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
    stops = [_stop_arguments(c) for c in transport.runs if STOP_MARKER in c]
    # One request; a confirmed stop leaves the authority file in place.
    assert len(stops) == 1


@pytest.mark.asyncio
async def test_codespace_spawner_recovers_remote_authority_record(monkeypatch: pytest.MonkeyPatch) -> None:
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
@pytest.mark.parametrize("liveness", ["0:1", "1:0", "0:0"])
@pytest.mark.parametrize("stop_state", ["gone", "pending"])
async def test_remote_authority_stops_asymmetric_survivor_through_its_host(
    monkeypatch: pytest.MonkeyPatch,
    liveness: Any,
    stop_state: Any,
) -> None:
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
    t = _FakeTransport(state, liveness=liveness, stop_state=stop_state)

    expected = sp.RemoteHostDeadError if stop_state == "gone" else ConnectionError
    with pytest.raises(expected) as raised:
        await sp.CodeSpaceSpawner(t).recover_record("sess1")
    if stop_state == "pending":
        assert not isinstance(raised.value, sp.RemoteHostDeadError)
        assert "could not verify death" in str(raised.value)
    assert not any("kill " in command for command in t.runs)
    assert [stop["pids"] for stop in t.stops] == [[111, 222]]
    assert t.stops[0]["nonce_sha256"] == hashlib.sha256(b"secure-nonce").hexdigest()
    assert t.stops[0]["boot"] == "boot-one"


@pytest.mark.asyncio
@pytest.mark.parametrize(("liveness", "stop_state", "expected", "checked"), [
    ("1:0", "gone", ConnectionError, False),
    ("0:1", "gone", ConnectionError, False),
    ("0:0", "gone", sp.RemoteHostDeadError, True),
    # Dead roots, but a descendant still lives in the Host's session.
    ("0:0", "pending", ConnectionError, True),
])
async def test_remote_authority_without_a_nonce_never_stops_a_survivor(
    monkeypatch: pytest.MonkeyPatch, liveness: Any, stop_state: Any, expected: Any,
    checked: bool,
) -> None:
    _patch_common(monkeypatch)
    state = {
        "version": 2, "session_id": "sess1", "pid": 111, "child_pid": 222, "port": 51000,
        "nonce": "", "state": "stopped", "boot_id": "boot-one",
        "host_start_ticks": "100", "child_start_ticks": "101",
    }
    t = _FakeTransport(state, liveness=liveness, stop_state=stop_state)

    with pytest.raises(expected) as raised:
        await sp.CodeSpaceSpawner(t).recover_record("sess1")

    assert type(raised.value) is expected
    if stop_state == "pending":
        assert "could not verify death" in str(raised.value)
    # Without a nonce nothing is asked to stop: at most a read-only check that
    # the recorded processes and the Host's whole session are gone.
    assert t.stops == ([{
        "marker": STOP_MARKER, "path": "", "session_id": "sess1", "nonce_sha256": "",
        "pids": [111, 222], "wait": 10.0, "boot": "boot-one",
    }] if checked else [])


@pytest.mark.asyncio
async def test_remote_authority_preserves_host_for_terminal_replay(monkeypatch: pytest.MonkeyPatch) -> None:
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
    assert transport.stops == []


@pytest.mark.asyncio
async def test_poll_state_ignores_stale_replacement_record() -> None:
    class StaleThenLive(_FakeTransport):
        def __init__(self) -> None:
            super().__init__({})
            self.polls = 0

        async def run(self, command: Any, *, timeout: Any = 60.0, raw_stdout: bool = False) -> Any:
            if READ_MARKER in command:
                self.polls += 1
                nonce = "old" if self.polls == 1 else "new"
                return (0, _read_output({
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
async def test_remote_authority_malformed_liveness_is_inconclusive(monkeypatch: pytest.MonkeyPatch) -> None:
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

    assert t.stops == []


@pytest.mark.asyncio
async def test_remote_authority_read_failure_is_inconclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)

    class FailedReadTransport(_FakeTransport):
        async def run(self, command: Any, *, timeout: Any = 60.0, raw_stdout: bool = False) -> Any:
            if READ_MARKER in command:
                return (255, "", "ssh transport failed")
            return await super().run(command, timeout=timeout)

    with pytest.raises(ConnectionError, match="read failed"):
        await sp.CodeSpaceSpawner(FailedReadTransport({})).recover_record("sess1")


@pytest.mark.asyncio
async def test_codespace_spawner_skips_ship_on_cache_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    state = {"pid": 11, "child_pid": 12, "port": 51000}
    t = _FakeTransport(state, exists=True)
    await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )
    assert t.pushed == []  # already present -> no re-ship


@pytest.mark.asyncio
async def test_codespace_spawner_fails_fast_on_bundle_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    state = {"pid": 11, "child_pid": 12, "port": 51000}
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
    pytest.param("[" * 32000 + "]" * 32000, id="deeply-nested"),
    # Strict JSON: the repeated name is refused, not read as its last value.
    pytest.param('{"contract": "unrelated", ' + json.dumps(_HOST_SUPPORT)[1:], id="repeated-name"),
    pytest.param(json.dumps(_HOST_SUPPORT)[:-1] + ', "extra": Infinity}', id="non-finite"),
])
async def test_remote_support_refusal_precedes_provision_and_launch(monkeypatch: pytest.MonkeyPatch, support: Any) -> None:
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
async def test_remote_preflight_executes_relocated_current_core(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from agent_procutil import no_window_flags
    from agent_bridge.session_host import bundle as legacy_bundle

    archive, digest = bundle_mod.build_session_host_bundle(tmp_path / "construction")
    _patch_common(monkeypatch)
    monkeypatch.setattr(bundle_mod, "build_session_host_bundle", lambda: (archive, digest))

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("fresh remote launch selected the legacy receiving export")

    monkeypatch.setattr(legacy_bundle, "build_session_host_bundle", forbidden)
    monkeypatch.setattr(sp, "_resolve_provision_command", lambda *args: None)
    staged = tmp_path / "receiving" / archive.name
    preflights = []

    class Transport(_FakeTransport):
        async def push_file(self, local_path: Any, remote_path: Any) -> None:
            staged.parent.mkdir()
            shutil.copyfile(local_path, staged)
            archive.unlink()
            await super().push_file(local_path, remote_path)

        async def run(self, command: Any, *, timeout: Any = 60.0, raw_stdout: bool = False) -> Any:
            if command.startswith("python3 -I -S ") and "--support-json" in command:
                assert staged.name in command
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
async def test_codespace_spawner_refresh_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    state = {"pid": 11, "child_pid": 12, "port": 51000}
    t = _FakeTransport(state)
    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )
    await spawned.refresh_endpoint()
    assert _FakeForward.instances[-1].refreshed == 1


@pytest.mark.asyncio
async def test_codespace_spawner_splits_relay_from_local_forward(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 11, "child_pid": 12, "port": 51000}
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
async def test_codespace_spawner_gates_relay_reconnect_on_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    t = _FakeTransport(
        {"pid": 11, "child_pid": 12, "port": 51000},
        reverse_forwards=["9857:127.0.0.1:9857"],
    )

    async def reconnect_allowed() -> Any:
        return True

    setattr(t, "reconnect_allowed", reconnect_allowed)

    await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(["copilot"], session_id="s")

    assert _FakeRelay.instances[-1].kw["reconnect_gate"] is reconnect_allowed


@pytest.mark.asyncio
async def test_codespace_spawner_no_relay_when_no_reverse_forward(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 11, "child_pid": 12, "port": 51000}
    t = _FakeTransport(state)

    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )

    assert spawned.relay == []
    assert _FakeRelay.instances == []


@pytest.mark.asyncio
async def test_codespace_spawner_refresh_does_not_touch_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 11, "child_pid": 12, "port": 51000}
    t = _FakeTransport(state, reverse_forwards=["9857:127.0.0.1:9857"])
    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )

    await spawned.refresh_endpoint()

    assert _FakeForward.instances[-1].refreshed == 1
    assert _FakeRelay.instances[0].started == 1
    assert _FakeRelay.instances[0].stopped == 0


@pytest.mark.asyncio
async def test_spawned_host_aclose_stops_relay_and_forward(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 11, "child_pid": 12, "port": 51000}
    t = _FakeTransport(state, reverse_forwards=["9857:127.0.0.1:9857"])
    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )

    await spawned.aclose()

    assert _FakeRelay.instances[0].stopped == 1
    assert _FakeForward.instances[-1].cancelled is True


@pytest.mark.asyncio
async def test_relay_start_failure_does_not_break_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    _FakeRelay.start_error = RuntimeError("bind failed")
    state = {"pid": 11, "child_pid": 12, "port": 51000}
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
    monkeypatch: pytest.MonkeyPatch,
    failure: Any,
) -> None:
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    if failure == "start":
        _FakeRelay.start_error = RuntimeError("reverse-forward failed")

    state = {"pid": 11, "child_pid": 12, "port": 51000}
    transport = _FakeTransport(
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
    assert len(transport.stops) == 1


@pytest.mark.asyncio
async def test_required_relay_disabled_path_remains_auth_light(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 11, "child_pid": 12, "port": 51000}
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
async def test_relay_serving_probe_checks_far_side_port(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 11, "child_pid": 12, "port": 51000}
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
async def test_relay_serving_probe_false_on_unserved_port(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 11, "child_pid": 12, "port": 51000}
    t = _FakeTransport(state, reverse_forwards=["9857:127.0.0.1:9857"])
    await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot"], session_id="s",
    )

    assert await _FakeRelay.instances[0].serving_probe() is False


@pytest.mark.asyncio
async def test_relay_serving_probe_transport_error_is_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _FakeRelay)
    state = {"pid": 11, "child_pid": 12, "port": 51000}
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
async def test_codespace_spawner_launch_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_common(monkeypatch)

    class _FailTransport(_FakeTransport):
        async def run(self, command: Any, *, timeout: Any = 60.0, raw_stdout: bool = False) -> Any:
            self.runs.append(command)
            if command.startswith("python3 -I -S "):
                return (0, json.dumps(_HOST_SUPPORT), "")
            if "setsid nohup" in command:
                return (1, "", "python3: not found")
            return (0, "", "")

    t = _FailTransport({"pid": 11, "child_pid": 12, "port": 1})
    with pytest.raises(RuntimeError, match="launch failed"):
        await sp.CodeSpaceSpawner(t, ready_timeout=2).spawn(
            ["copilot"], session_id="s",
        )


@pytest.mark.asyncio
async def test_a_blank_line_after_a_partial_launchs_stop_verdict_is_unconfirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stop after a failed launch reads its reply untrimmed: output after
    the verdict, a blank line included, leaves the stop unconfirmed."""
    _patch_common(monkeypatch)

    class _StartedThenFails(_FakeTransport):
        async def run(self, command: Any, *, timeout: Any = 60.0, raw_stdout: bool = False) -> Any:
            if "setsid nohup" in command:
                self.runs.append(command)
                raise ConnectionError("ssh: connection reset while reading output")
            return await super().run(command, timeout=timeout, raw_stdout=raw_stdout)

    t = _StartedThenFails({"pid": 11, "child_pid": 12, "port": 1}, stop_tail="\n\n")
    with pytest.raises(sp.RemoteSpawnCleanupPendingError):
        await sp.CodeSpaceSpawner(t, ready_timeout=2).spawn(["copilot"], session_id="s")
    assert len(t.stops) == 1


@pytest.mark.asyncio
async def test_a_blank_line_after_a_recorded_hosts_stop_verdict_is_unconfirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded Host's stop reads its reply untrimmed: output after the
    verdict, a blank line included, never confirms the Host dead."""
    _patch_common(monkeypatch)
    state = {
        "version": 2, "session_id": "sess1", "pid": 111, "child_pid": 222, "port": 51000,
        "nonce": "secure-nonce", "state": "running", "boot_id": "boot-one",
        "host_start_ticks": "100", "child_start_ticks": "101",
    }
    t = _FakeTransport(state, liveness="1:0", stop_tail="\n\n")
    with pytest.raises(ConnectionError, match="could not verify death") as raised:
        await sp.CodeSpaceSpawner(t).recover_record("sess1")
    assert not isinstance(raised.value, sp.RemoteHostDeadError)
    assert len(t.stops) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["ssh", "mesh", "", None, ["codespace"]])
async def test_a_launch_over_an_unsupported_boundary_touches_nothing(
    monkeypatch: pytest.MonkeyPatch, boundary: Any,
) -> None:
    """Only CodeSpace and container launches are supported: any other boundary
    (mesh SSH included) is refused before a file is shipped or a command run,
    carrying no context from an exception the caller is handling."""
    _patch_common(monkeypatch)
    t = _FakeTransport({"pid": 11, "child_pid": 12, "port": 51000})
    t.boundary = boundary
    spawner = sp.CodeSpaceSpawner(t, ready_timeout=5)
    try:
        raise ValueError("caller secret")
    except ValueError:
        with pytest.raises(sp.RemoteLaunchUnsupportedError) as caught:
            await spawner.spawn(["copilot"], session_id="s")
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert caught.value.__suppress_context__
    assert "caller secret" not in "".join(traceback.format_exception(caught.value))
    assert t.runs == [] and t.pushed == [] and not _FakeForward.instances


_RECORD_SENTINEL = "RECORD-SENTINEL-2e8a"


def _assert_unchained(error: BaseException) -> None:
    """Neither a parser error naming a far-side value nor the caller's own
    handled exception rides along on the value-free error."""
    assert error.__cause__ is None and error.__context__ is None
    rendered = "".join(traceback.format_exception(error))
    assert _RECORD_SENTINEL not in rendered and "caller secret" not in rendered


class _ReadReplyTransport(_FakeTransport):
    """Answers the shared reader with a fixed reply, or fails the read."""

    def __init__(self, state: Any, *, read: Any = None, **kwargs: Any) -> None:
        super().__init__(state, **kwargs)
        self.read = read

    async def run(self, command: Any, *, timeout: Any = 60.0, raw_stdout: bool = False) -> Any:
        if READ_MARKER in command and isinstance(self.read, Exception):
            raise self.read
        if READ_MARKER in command and self.read is not None:
            return self.read
        return await super().run(command, timeout=timeout, raw_stdout=raw_stdout)


_RECOVERY_BRANCHES: dict[str, tuple[dict[str, Any], dict[str, Any], type[Exception], str]] = {
    # The shared reader's non-answers.
    "unreadable": ({}, {"read": (0, _read_output(status="unreadable"), "")},
                   ConnectionError, "read failed"),
    "malformed": ({}, {"read": (0, _read_output(status="malformed"), "")},
                  ConnectionError, "read failed"),
    "read-transport": ({}, {"read": (255, "", _RECORD_SENTINEL)}, ConnectionError, "read failed"),
    "read-raises": ({}, {"read": ConnectionError("transport dropped")},
                    ConnectionError, "transport dropped"),
    # A refused field never names its far-side value.
    "invalid-port": ({"port": f"51000{_RECORD_SENTINEL}"}, {}, ConnectionError,
                     "authority record is invalid"),
    "invalid-child": ({"child_pid": [_RECORD_SENTINEL]}, {}, ConnectionError,
                      "authority record is invalid"),
    "invalid-protocol": ({"protocol_version": _RECORD_SENTINEL}, {}, ConnectionError,
                         "authority record is invalid"),
    "invalid-created": ({"created_at": _RECORD_SENTINEL}, {}, ConnectionError,
                        "authority record is invalid"),
    "invalid-forwards": ({"reverse_forwards": 7}, {}, ConnectionError,
                         "authority record is invalid"),
    # Process and port fields are checked by type with the readiness poll's
    # bounds, never coerced: a text or float PID is not this launch's.
    "text-pid": ({"pid": "111"}, {}, ConnectionError, "authority record is invalid"),
    "float-child": ({"child_pid": 222.0}, {}, ConnectionError, "authority record is invalid"),
    "pid-one": ({"child_pid": 1}, {}, ConnectionError, "authority record is invalid"),
    "pid-past-limit": ({"pid": 2**40}, {"liveness": "0:0"}, ConnectionError,
                       "authority record is invalid"),
    "port-past-limit": ({"port": 65536}, {}, ConnectionError, "authority record is invalid"),
    # Adoption metadata the index could not persist is never adopted.
    "nan-created": ({"created_at": "NaN"}, {}, ConnectionError, "authority record is invalid"),
    "infinite-created": ({"created_at": "1e999"}, {}, ConnectionError,
                         "authority record is invalid"),
    "overflowing-created": ({"created_at": 10**400}, {}, ConnectionError,
                            "authority record is invalid"),
    "bool-created": ({"created_at": True}, {}, ConnectionError, "authority record is invalid"),
    "text-protocol": ({"protocol_version": "2"}, {}, ConnectionError,
                      "authority record is invalid"),
    "bool-protocol": ({"protocol_version": True}, {}, ConnectionError,
                      "authority record is invalid"),
    "text-forward": ({"reverse_forwards": [7]}, {}, ConnectionError,
                     "authority record is invalid"),
    # The record's own fields never reach a refusal.
    "mismatch": ({"session_id": _RECORD_SENTINEL}, {}, ConnectionError, "authority mismatch"),
    "unknown-state": ({"state": _RECORD_SENTINEL}, {}, ConnectionError, "state is unknown"),
    "unsecured": ({"nonce": ""}, {}, ConnectionError, "is unsecured"),
    "no-identity": ({"boot_id": ""}, {}, ConnectionError, "lacks process identity"),
    "inconclusive": ({}, {"liveness": _RECORD_SENTINEL}, ConnectionError, "inconclusive"),
    # Adoption-only metadata is never read for a launch the stop proves gone.
    "dead-invalid-protocol": ({"protocol_version": _RECORD_SENTINEL}, {"liveness": "0:0"},
                              sp.RemoteHostDeadError, "is dead"),
    "dead-invalid-created": ({"created_at": _RECORD_SENTINEL}, {"liveness": "0:0"},
                             sp.RemoteHostDeadError, "is dead"),
    "dead-nan-created": ({"created_at": "NaN"}, {"liveness": "0:0"},
                         sp.RemoteHostDeadError, "is dead"),
    "dead-invalid-forwards": ({"reverse_forwards": 7}, {"liveness": "1:0"},
                              sp.RemoteHostDeadError, "is dead"),
    "no-nonce-survivor": ({"nonce": "", "state": "stopped"}, {"liveness": "1:0"},
                          ConnectionError, "has no launch nonce"),
    "cleanup-pending": ({}, {"liveness": "1:0", "stop_state": "pending"}, ConnectionError,
                        "could not verify death"),
    "dead": ({}, {"liveness": "0:0"}, sp.RemoteHostDeadError, "is dead"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("overrides", "transport", "expected", "message"),
                         list(_RECOVERY_BRANCHES.values()), ids=list(_RECOVERY_BRANCHES))
async def test_every_recovery_failure_is_unchained_inside_a_callers_handler(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any], transport: dict[str, Any],
    expected: type[Exception], message: str,
) -> None:
    """Startup recovery runs inside the caller's ``except`` and logs with the
    traceback: no failure carries that exception or a far-side value."""
    _patch_common(monkeypatch)
    state = {
        "version": 2, "session_id": "sess1", "pid": 111, "child_pid": 222, "port": 51000,
        "nonce": "secure-nonce", "state": "running", "boot_id": "boot-one",
        "host_start_ticks": "100", "child_start_ticks": "101", **overrides,
    }
    t = _ReadReplyTransport(state, **transport)
    try:
        raise ValueError("caller secret")
    except ValueError:
        with pytest.raises(expected, match=message) as caught:
            await sp.CodeSpaceSpawner(t).recover_record("sess1")
    assert type(caught.value) is expected
    _assert_unchained(caught.value)


@pytest.mark.parametrize("stamp", [math.inf, -math.inf, math.nan])
def test_adoption_refuses_a_non_finite_created_at_without_the_decoder(stamp: float) -> None:
    """The strict decoder already refuses non-finite numbers; adoption keeps
    the index's finite ``created_at`` contract without relying on that."""
    assert sp._adoption_metadata({"created_at": stamp}) is None
    assert sp._adoption_metadata({"created_at": 1.5, "reverse_forwards": ["", "9:h:9"]}) == (
        1, 1.5, ["9:h:9"])


@pytest.mark.asyncio
async def test_an_unreadable_authority_path_is_unchained_inside_a_callers_handler() -> None:
    spawner = sp.CodeSpaceSpawner(_FakeTransport({}))
    try:
        raise ValueError("caller secret")
    except ValueError:
        with pytest.raises(ConnectionError, match="authority path is invalid") as caught:
            await spawner._read_authority(f"relative/{_RECORD_SENTINEL}")
    _assert_unchained(caught.value)


# -- endpoint descriptor codec (reattach without a live Spawner) ----------
def test_endpoint_roundtrip_rebuilds_forward() -> None:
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


def test_build_remote_exec_args_shape() -> None:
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


def test_build_remote_exec_args_carries_required_reverse_forward() -> None:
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

    async def communicate(self) -> Any:
        return (self._stdout, b"")


def _relay_endpoint() -> dict[str, Any]:
    return endpoint_from_ssh_config(
        _probe_cfg(), 51000, 61000, kind="codespace",
        reverse_forwards=["50629:127.0.0.1:50629"],
    )


@pytest.mark.asyncio
async def test_endpoint_serving_probe_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}

    async def fake_exec(*argv: Any, **_kw: Any) -> Any:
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
async def test_endpoint_serving_probe_false_on_unserved_port(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_exec(*_argv: Any, **_kw: Any) -> Any:
        return _FakeProbeProc(124, b"")  # timeout/refused -> no OK

    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.create_ssh_subprocess",
        fake_exec,
    )
    probe = endpoints_mod.endpoint_serving_probe_factory(_relay_endpoint())(50629)
    assert await probe() is False


@pytest.mark.asyncio
async def test_endpoint_serving_probe_transport_error_is_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_exec(*_argv: Any, **_kw: Any) -> None:
        raise RuntimeError("ssh spawn failed")

    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.create_ssh_subprocess",
        fake_exec,
    )
    probe = endpoints_mod.endpoint_serving_probe_factory(_relay_endpoint())(50629)
    # a transport failure is a health hint, never a reason to churn the relay
    assert await probe() is True


def test_relay_ping_probe_command_round_trips_against_real_listener() -> None:
    """End-to-end proof (real bash, no fakes) that the probe script only
    passes when the far side actually speaks the relay protocol -- a bare
    TCP-accept is not sufficient. Mirrors the exact bug this probe exists to
    catch (dotfiles #855): a listener that accepts a connection but never
    answers.
    """
    from credential_relay.readiness import build_relay_ping_probe_command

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

    def _run_probe(port: int) -> subprocess.CompletedProcess[str]:
        command = build_relay_ping_probe_command(port)
        return subprocess.run(
            [bash, "--noprofile", "--norc", "-c", command],
            capture_output=True, text=True, timeout=10, env=environment,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def _probe_listener(reply: bytes | None) -> subprocess.CompletedProcess[str]:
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
def _install_fake_provision_binstub(monkeypatch: pytest.MonkeyPatch, recorder: Any = None) -> None:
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

    def _fake_run(argv: Any, *a: Any, **k: Any) -> Any:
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
async def test_codespace_dispatch_redeploys_auth_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    """On the codespace boundary, spawn() re-asserts the ADO/git auth helpers
    (Stage-4 provision) BEFORE launching the dispatched agent, so a dispatched
    agent isn't left on a reboot-stale VS Code helper (#733 T2)."""
    _patch_common(monkeypatch)
    _install_fake_provision_binstub(monkeypatch)
    state = {"pid": 11, "child_pid": 12, "port": 51000,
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
async def test_codespace_dispatch_sends_large_provision_script_over_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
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

    def _fake_run(argv: Any, *a: Any, **k: Any) -> Any:
        if isinstance(argv, (list, tuple)) and len(argv) >= 2 and argv[1] == "provision-command":
            seen.append(list(argv))
            return subprocess.CompletedProcess(list(argv), 0, big, "")
        return _real_run(argv, *a, **k)

    monkeypatch.setattr(subprocess, "run", _fake_run)
    state = {"pid": 11, "child_pid": 12, "port": 51000,
             "protocol_version": proto.PROTOCOL_VERSION}
    t = _FakeTransport(state)
    setattr(t, "codespace_name", "cs-foo")
    scripts: list[str] = []

    async def run_script(script: Any, *, timeout: Any = 60.0) -> Any:
        scripts.append(script)
        return (0, "", "")

    setattr(t, "run_script", run_script)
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
async def test_non_codespace_boundary_skips_helper_redeploy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-codespace boundary (container) must NOT run the codespace auth-helper
    (re)deploy -- it is codespace-specific (#733 T2)."""
    _patch_common(monkeypatch)
    calls: list[int] = []
    _install_fake_provision_binstub(monkeypatch, recorder=calls)
    state = {"pid": 11, "child_pid": 12, "port": 51000,
             "protocol_version": proto.PROTOCOL_VERSION}
    t = _FakeTransport(state)
    t.boundary = "container"
    await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot", "--acp", "--stdio"], session_id="s2",
    )
    assert "PROVISION_HELPERS_CMD" not in t.runs
    assert calls == []


@pytest.mark.asyncio
async def test_dispatch_helper_redeploy_missing_agent_codespaces_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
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
    state = {"pid": 11, "child_pid": 12, "port": 51000,
             "protocol_version": proto.PROTOCOL_VERSION}
    t = _FakeTransport(state)
    spawned = await sp.CodeSpaceSpawner(t, ready_timeout=5).spawn(
        ["copilot", "--acp", "--stdio"], session_id="s3",
    )
    assert any("setsid nohup" in c for c in t.runs)  # launch still happened
    assert spawned.host_pid == 11
