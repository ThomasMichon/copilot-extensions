"""The bridge's far-side Session Host v2 launch (design section 6.1).

Each case drives :func:`far_side_launch.launch_v2` against a scripted far
side and a real Host index, and checks the one thing that matters for
custody: what is journalled when the launch ends. A refusal before the
intent journals nothing; every outcome after it keeps the ``launching``
record unless the handshake proved the Host, and the forward is settled
exactly once on every path that does not hand it to the caller.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
from pathlib import Path
from typing import Any, cast

import pytest

from agent_bridge.session_host import far_side_client, far_side_launch, far_side_v2
from agent_bridge.session_host import host_record_v2
from agent_bridge.session_host.far_side_launch import (
    FarSideLaunchPendingError,
    FarSideLaunchRefused,
    launch_v2,
    resolve_far_side_protocol,
)
from agent_bridge.session_host.host_index import HostIndex, HostIndexFenceError, HostRecord
from agent_bridge.session_host.spawner import RemoteSpawnCleanupPendingError

_SID = "sid-1"
_LAUNCH = "0123456789abcdef0123456789abcdef"
_BOOT = "00000000-0000-4000-8000-000000000001"
_PIDNS = "pid:[4026532001]"
_SECRET = "5e" * 32
_GENERATION = "d" * 32
_VENUE = {"kind": "container", "id": "abc", "pid_mode": ""}
_V2_SUPPORT = {"host_auth": [1, 2], "registration": 2}


def _line(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _prepare(**changes: Any) -> tuple[int, str, str]:
    value = {
        "contract": far_side_v2.PREPARE, "version": 2, "uid": 1000,
        "instance": {
            "boot_id": _BOOT, "pidns": _PIDNS, "init_start": 17,
            "dir_token": "b" * 32, "machine_id": "c" * 32,
        },
        "hints": [], "claims": [], "unreadable": [], "complete": True,
    }
    value.update(changes)
    return 0, "motd\n" + _line(value) + "\n", ""


def _ready(**changes: Any) -> tuple[int, str, str]:
    value = {
        "contract": far_side_v2.READY, "version": 2, "launch_id": _LAUNCH, "boot_id": _BOOT,
        "port": 40000, "host_pid": 4242, "host_start_ticks": 123456, "host_sid": 4242,
    }
    value.update(changes)
    return 0, far_side_v2.READY_PREFIX + _line(value) + "\n", ""


def _launch_error(code: str, rc: int) -> tuple[int, str, str]:
    return rc, _line({"contract": far_side_v2.LAUNCH_ERROR, "version": 2, "error": code}), ""


def _route(remote: int, local: int) -> dict[str, Any]:
    return {
        "kind": "container", "remote_port": remote, "local_port": local,
        "reverse_forwards": [], "ssh": {"host_alias": "venue.example"},
    }


class _FarSide:
    """A scripted far side: ``run`` holds no process, so there is nothing to settle."""

    boundary = "container"

    def __init__(self, *, prepare: Any = None, launch: Any = None) -> None:
        self.prepare = prepare if prepare is not None else _prepare()
        self.launch = launch if launch is not None else _ready()
        self.calls: list[tuple[str, bytes | None]] = []

    async def run(
        self, command: str, *, timeout: float = 60.0, input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        self.calls.append((command, input_bytes))
        reply = self.prepare if "--prepare-launch" in command else self.launch
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            result: tuple[int, str, str] = await reply()
            return result
        return reply


class _Forward:
    def __init__(self, config: Any, remote_port: int, *, fail: BaseException | None = None) -> None:
        self.remote_port = remote_port
        self.fail = fail
        self.cancels = 0

    async def establish(self) -> int:
        if self.fail is not None:
            raise self.fail
        return 49555

    async def cancel(self) -> None:
        self.cancels += 1


class _Harness:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.index = HostIndex(tmp_path / "hosts" / "index.json")
        self.far = _FarSide()
        self.forwards: list[_Forward] = []
        self.forward_fail: BaseException | None = None
        self.identities: list[dict[str, Any]] = []
        self.inspected: list[tuple[Any, ...]] = []
        self.result: dict[str, Any] = {
            "state": "responsive", "rtt_s": 0.01, "generation": _GENERATION,
            "snapshot": {"child_pid": 4243},
        }
        monkeypatch.setattr(far_side_v2, "new_launch_id", lambda: _LAUNCH)
        monkeypatch.setattr(far_side_v2, "new_launch_secret", lambda: _SECRET)
        monkeypatch.setattr(far_side_client, "inspect", self._inspect)

    async def _inspect(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.inspected.append(args)
        return self.result

    async def _identity(self) -> dict[str, Any]:
        return dict(self.identities.pop(0) if self.identities else _VENUE)

    def _forward(self, config: Any, remote_port: int) -> _Forward:
        forward = _Forward(config, remote_port, fail=self.forward_fail)
        self.forwards.append(forward)
        return forward

    async def launch(self, **overrides: Any) -> far_side_launch.LaunchedV2:
        kwargs: dict[str, Any] = {
            "bundle": "/home/u/.cache/session-host-abc.pyz", "session_id": _SID,
            "child_argv": ["copilot", "--acp"], "boundary": "container", "config": object(),
            "endpoint_for": lambda remote, local: _route(remote, local),
            "runtime_identity": self._identity, "forward_factory": self._forward,
        }
        kwargs.update(overrides)
        return await launch_v2(self.far, self.index, **kwargs)

    async def journalled(self) -> dict[str, HostRecord]:
        launches: dict[str, HostRecord] = await asyncio.to_thread(self.index.v2_launches)
        return launches

    def launches(self) -> list[tuple[str, bytes | None]]:
        return [call for call in self.far.calls if "--launch-v2" in call[0]]


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Harness:
    return _Harness(tmp_path, monkeypatch)


async def _pending(harness: _Harness, **overrides: Any) -> str:
    with pytest.raises(FarSideLaunchPendingError) as caught:
        await harness.launch(**overrides)
    assert isinstance(caught.value, RemoteSpawnCleanupPendingError)
    return caught.value.code


async def _launching(harness: _Harness) -> HostRecord:
    launches = await harness.journalled()
    assert list(launches) == [_SID]
    record = launches[_SID]
    assert record.launch_state == host_record_v2.LAUNCHING
    assert record.launch_id == _LAUNCH and record.launch_secret == _SECRET
    return record


# -- protocol selection ---------------------------------------------------------


@pytest.mark.parametrize(("setting", "env", "support", "boundary", "expected"), [
    (2, {}, _V2_SUPPORT, "container", 2),
    (2, {}, _V2_SUPPORT, "codespace", 2),
    (1, {}, _V2_SUPPORT, "container", 1),
    (True, {}, _V2_SUPPORT, "container", 1),
    ("2", {}, _V2_SUPPORT, "container", 1),
    (2, {}, _V2_SUPPORT, "ssh", 1),
    (2, {}, _V2_SUPPORT, "local", 1),
    (2, {}, {"host_auth": [1], "registration": 2}, "container", 1),
    (2, {}, {"host_auth": [True, 2], "registration": 2}, "container", 1),
    (2, {}, {"host_auth": [2], "registration": 1}, "container", 1),
    (2, {}, None, "container", 1),
    (1, {far_side_launch.PROTOCOL_ENV: "2"}, _V2_SUPPORT, "container", 2),
    (2, {far_side_launch.PROTOCOL_ENV: " 1 "}, _V2_SUPPORT, "container", 1),
    (2, {far_side_launch.PROTOCOL_ENV: "yes"}, _V2_SUPPORT, "container", 2),
    (1, {far_side_launch.PROTOCOL_ENV: "2"}, {"host_auth": [1]}, "container", 1),
    (1, {far_side_launch.PROTOCOL_ENV: "2"}, _V2_SUPPORT, "ssh", 1),
])
def test_v2_is_chosen_only_when_asked_for_and_offered(
    setting: object, env: dict[str, str], support: object, boundary: object, expected: int,
) -> None:
    assert resolve_far_side_protocol(setting, env, support, boundary) == expected


def test_far_side_builders_forward_the_protocol_and_journal() -> None:
    from agent_bridge.session_host.codespace_transport import build_codespace_spawner
    from agent_bridge.session_host.container_transport import build_container_spawner

    journal = object()
    target: dict[str, Any] = {
        "name": "odsp-web-1",
        "ssh": {"host_alias": "agent-container-odsp-web-1"},
        "provider_command": ["python", "-m", "agent_containers"],
    }
    prepared = {**target, "state_command": ["provider", "session-host-state", "odsp-web-1"]}
    selected = [
        build_container_spawner(target, prepared=prepared, far_side_protocol=2, journal=journal),
        build_codespace_spawner("cs", far_side_protocol=2, journal=journal),
    ]
    defaults = [build_container_spawner(target, prepared=prepared), build_codespace_spawner("cs")]

    assert [(s._far_side_protocol, s._journal) for s in selected] == [(2, journal)] * 2
    assert [(s._far_side_protocol, s._journal) for s in defaults] == [(1, None)] * 2


# -- refusals before the intent journal nothing -----------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("prepare", "code"), [
    ((2, _line({"contract": far_side_v2.REGISTRATION_ERROR, "version": 2,
                "error": "instance-unreadable"}), ""), "prepare-instance-unreadable"),
    ((0, "not json", ""), "prepare-"),
    (_prepare(uid=True), "prepare-"),
    (_prepare(complete=False), "incomplete"),
    (_prepare(unreadable=[_LAUNCH]), "foreign-launch"),
])
async def test_a_prepare_refusal_journals_nothing(
    harness: _Harness, prepare: tuple[int, str, str], code: str,
) -> None:
    harness.far.prepare = prepare
    with pytest.raises(FarSideLaunchRefused) as caught:
        await harness.launch()
    assert caught.value.code.startswith(code)
    assert not isinstance(caught.value, RemoteSpawnCleanupPendingError)
    assert harness.launches() == []
    assert await harness.journalled() == {}


@pytest.mark.asyncio
async def test_a_route_that_cannot_be_built_or_journalled_is_refused(
    harness: _Harness,
) -> None:
    def unbuildable(remote: int, local: int) -> dict[str, Any]:
        raise ValueError("no ssh config")

    with pytest.raises(FarSideLaunchRefused) as caught:
        await harness.launch(endpoint_for=unbuildable)
    assert caught.value.code == "route" and harness.far.calls == []
    with pytest.raises(FarSideLaunchRefused) as caught:
        await harness.launch(endpoint_for=lambda remote, local: {"kind": "container"})
    assert caught.value.code == "reserve-invalid"
    assert harness.launches() == [] and await harness.journalled() == {}


@pytest.mark.asyncio
async def test_bad_launch_arguments_are_refused_before_the_intent(harness: _Harness) -> None:
    with pytest.raises(FarSideLaunchRefused) as caught:
        await harness.launch(child_argv=[])
    assert caught.value.code == "launch-bad-arguments"
    assert harness.launches() == [] and await harness.journalled() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "refused"), [
    ("lock", True), ("reserved", False), ("retiring", False), ("read", False), ("flush", False),
])
async def test_a_reservation_refusal_never_launches(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, reason: str, refused: bool,
) -> None:
    def refuse(record: HostRecord) -> HostRecord:
        raise HostIndexFenceError(reason)

    monkeypatch.setattr(harness.index, "reserve_launch", refuse)
    expected = FarSideLaunchRefused if refused else FarSideLaunchPendingError
    with pytest.raises(expected) as caught:
        await harness.launch()
    assert isinstance(caught.value, (FarSideLaunchRefused, FarSideLaunchPendingError))
    assert caught.value.code == f"reserve-{reason}"
    assert harness.launches() == []


@pytest.mark.asyncio
async def test_another_launch_keeps_the_session_reserved(harness: _Harness) -> None:
    await asyncio.to_thread(
        harness.index.register,
        HostRecord(session_id=_SID, port=5555, host_pid=10, child_pid=11),
    )
    assert await _pending(harness) == "reserve-reserved"
    assert harness.launches() == []


# -- after the intent the record is kept until the handshake proves the Host -------


@pytest.mark.asyncio
async def test_a_proven_launch_goes_live(harness: _Harness) -> None:
    launched = await harness.launch()
    live = launched.record
    assert (await harness.journalled())[_SID] == live
    assert live.launch_state == host_record_v2.LIVE
    assert (live.port, live.host_pid, live.child_pid) == (40000, 4242, 4243)
    assert (live.host_start_ticks, live.host_sid, live.host_generation) == (
        123456, 4242, _GENERATION,
    )
    assert live.endpoint == _route(40000, 49555)
    assert live.instance_scope == "start" and live.p3_eligible
    assert live.runtime_identity == _VENUE
    assert launched.local_port == 49555 and launched.forward is harness.forwards[0]
    assert harness.forwards[0].remote_port == 40000 and harness.forwards[0].cancels == 0
    host, port, auth, expected = harness.inspected[0]
    assert (host, port) == ("127.0.0.1", 49555)
    assert auth == far_side_v2.make_auth(_SECRET, _SID, _LAUNCH)
    assert (expected.port, expected.host_pid) == (40000, 4242)


@pytest.mark.asyncio
async def test_the_secret_goes_on_stdin_only(
    harness: _Harness, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    harness.far.launch = _ready(port=99999)  # Unproven, so the warning paths log too.
    await _pending(harness)
    [(command, stdin)] = harness.launches()
    assert stdin == (_SECRET + "\n").encode()
    assert _SECRET not in command and _SECRET not in caplog.text
    words = shlex.split(command)
    assert words[:2] == ["bash", "-lc"] and "--launch-v2" in words[2]


@pytest.mark.asyncio
@pytest.mark.parametrize(("launch", "code"), [
    (RuntimeError("ssh dropped"), "launch-exec"),
    (_launch_error("busy", 4), "launch-busy"),
    (_launch_error("fenced", 3), "launch-fenced"),
    (_launch_error("busy", 2), "launch-unknown"),
    ((255, "", "connection reset"), "launch-unknown"),
    (_ready(launch_id="f" * 32), "launch-unknown"),
    (_ready(boot_id="00000000-0000-4000-8000-000000000002"), "launch-unknown"),
])
async def test_an_unproven_launch_keeps_its_record(
    harness: _Harness, launch: Any, code: str,
) -> None:
    harness.far.launch = launch
    assert await _pending(harness) == code
    await _launching(harness)
    assert harness.forwards == []


@pytest.mark.asyncio
async def test_a_forward_failure_keeps_the_record(harness: _Harness) -> None:
    harness.forward_fail = OSError("bind")
    assert await _pending(harness) == "forward"
    await _launching(harness)
    assert harness.forwards[0].cancels == 1 and harness.inspected == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["invalid", "rejected", "unavailable", "timed_out", 7])
async def test_a_handshake_that_proves_nothing_keeps_the_record(
    harness: _Harness, state: object,
) -> None:
    harness.result = {"state": state, "reason": "x"}
    code = await _pending(harness)
    assert code == f"inspect-{state if isinstance(state, str) else 'invalid'}"
    await _launching(harness)
    assert harness.forwards[0].cancels == 1


@pytest.mark.asyncio
async def test_a_venue_restart_across_the_launch_is_never_p3(harness: _Harness) -> None:
    other = {**_VENUE, "id": "def"}
    harness.identities = [_VENUE, _VENUE, other]
    live = (await harness.launch()).record
    assert not live.p3_eligible and live.runtime_identity == {}


@pytest.mark.asyncio
async def test_a_venue_restart_across_prepare_pins_nothing(harness: _Harness) -> None:
    harness.identities = [_VENUE, {**_VENUE, "id": "def"}]
    record = (await harness.launch()).record
    assert not record.p3_eligible and record.runtime_identity == {}
    assert record.instance_scope == "weak"


@pytest.mark.asyncio
@pytest.mark.parametrize(("refusal", "code"), [
    (HostIndexFenceError("superseded"), "advance-superseded"),
    (HostIndexFenceError("flush"), "advance-flush"),
    (ValueError("backwards"), "advance-invalid"),
])
async def test_an_advance_refusal_is_pending(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, refusal: Exception, code: str,
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> HostRecord:
        raise refusal

    monkeypatch.setattr(harness.index, "advance_launch", refuse)
    assert await _pending(harness) == code
    await _launching(harness)
    assert harness.forwards[0].cancels == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("result", "code"), [
    ({"state": "responsive", "generation": "not-hex", "snapshot": {}}, "advance-invalid"),
    ({"state": "responsive", "generation": _GENERATION, "snapshot": None}, "internal"),
])
async def test_a_malformed_handshake_result_is_pending(
    harness: _Harness, result: dict[str, Any], code: str,
) -> None:
    harness.result = result
    assert await _pending(harness) == code
    await _launching(harness)
    assert harness.forwards[0].cancels == 1


@pytest.mark.asyncio
async def test_a_cancelled_launch_keeps_its_record(harness: _Harness) -> None:
    started = asyncio.Event()

    async def hang() -> tuple[int, str, str]:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    harness.far.launch = hang
    task = asyncio.ensure_future(harness.launch())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _launching(harness)


@pytest.mark.asyncio
async def test_a_cancellation_during_the_handshake_settles_the_forward_once(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    inspecting = asyncio.Event()
    release = asyncio.Event()

    async def hang(*args: Any, **kwargs: Any) -> dict[str, Any]:
        inspecting.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def slow_cancel(forward: _Forward) -> None:
        forward.cancels += 1
        await release.wait()

    monkeypatch.setattr(far_side_client, "inspect", hang)
    monkeypatch.setattr(_Forward, "cancel", slow_cancel)
    task = asyncio.ensure_future(harness.launch())
    await inspecting.wait()
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()  # A second cancellation does not abandon the teardown.
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert harness.forwards[0].cancels == 1
    await _launching(harness)


# -- the spawner's v2 branch --------------------------------------------------------


_V1_SUPPORT = {
    "contract": "agent-remote-driver.session-host", "version": 1,
    "modes": ["headless"], "headless_backends": ["native-acp"],
    "transports": ["tcp-frame"], "lifetime_policies": ["acp"],
}


class _Venue(_FarSide):
    """The far side as the spawner sees it: a container with one credential relay."""

    def __init__(self, harness: _Harness, *, support: dict[str, Any]) -> None:
        super().__init__()
        self._harness = harness
        self.support = support
        self.v1_launches: list[str] = []

    async def run(
        self, command: str, *, timeout: float = 60.0, input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        if command.endswith("--support-json"):
            return 0, json.dumps(self.support), ""
        if "/dev/tcp/127.0.0.1/" in command:
            return 1, "", "refused"
        if "--prepare-launch" in command or "--launch-v2" in command:
            return await super().run(command, timeout=timeout, input_bytes=input_bytes)
        self.v1_launches.append(command)
        raise RuntimeError("the v1 launch is not under test")

    async def path_exists(self, remote_path: str) -> bool:
        return True

    async def push_file(self, local_path: str, remote_path: str) -> None:
        raise AssertionError("the bundle is cached")

    async def home_dir(self) -> str:
        return "/home/u"

    def ssh_config(self) -> Any:
        from ssh_manager import SSHConfig

        return SSHConfig(host_alias="venue.example", user="u")

    def reverse_forwards(self) -> list[str]:
        return ["9857:127.0.0.1:9857"]

    def endpoint_extra(self) -> dict[str, Any]:
        return {"container": "abc"}

    async def runtime_identity(self) -> dict[str, Any]:
        return await self._harness._identity()


class _Relay:
    instances: list["_Relay"] = []

    def __init__(self, config: Any, relay_port: int, **kwargs: Any) -> None:
        self.relay_port = relay_port
        self.started = self.stopped = 0
        _Relay.instances.append(self)

    async def start(self) -> None:
        self.started += 1

    async def stop(self) -> None:
        self.stopped += 1


@pytest.fixture
def venue(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> _Venue:
    from agent_bridge.session_host import endpoints
    from agent_remote_driver.session_host import bundle
    from agent_remote_driver.session_host import protocol

    _Relay.instances.clear()
    monkeypatch.setattr(
        bundle, "build_session_host_bundle",
        lambda *a, **k: (Path("/cache/session-host-abc123.pyz"), "abc123"),
    )
    monkeypatch.setattr("ssh_manager.LocalForward", harness._forward)
    monkeypatch.setattr(endpoints, "SupervisedRelayForward", _Relay)
    monkeypatch.delenv(far_side_launch.PROTOCOL_ENV, raising=False)
    support = {**_V1_SUPPORT, "protocol_version": protocol.PROTOCOL_VERSION, **_V2_SUPPORT}
    harness.far = _Venue(harness, support=support)
    return harness.far


def _spawner(harness: _Harness, **kwargs: Any) -> Any:
    from agent_bridge.session_host.spawner import CodeSpaceSpawner, RemoteTransport

    options: dict[str, Any] = {
        "remote_dir": "/home/u/.cache/agent-bridge/session-host", "ready_timeout": 5,
        "far_side_protocol": 2, "journal": harness.index,
    }
    options.update(kwargs)
    # The scripted far side implements only the calls a v2 launch makes.
    return CodeSpaceSpawner(cast(RemoteTransport, harness.far), **options)


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{"journal": None}, {"far_side_protocol": 1}])
async def test_the_spawner_keeps_v1_unless_journalled_v2_is_selected(
    harness: _Harness, venue: _Venue, options: dict[str, Any],
) -> None:
    with pytest.raises(RuntimeError):
        await _spawner(harness, **options).spawn(["copilot", "--acp"], session_id=_SID)
    assert "setsid" in venue.v1_launches[0] and harness.launches() == []
    assert not any("--prepare-launch" in command for command, _ in venue.calls)
    assert await harness.journalled() == {}


@pytest.mark.asyncio
async def test_the_spawner_returns_a_journalled_v2_host(
    harness: _Harness, venue: _Venue,
) -> None:
    spawner = _spawner(harness)
    spawned = await spawner.spawn(["copilot", "--acp"], session_id=_SID)
    record = (await harness.journalled())[_SID]
    assert spawned.v2 == record and record.launch_state == host_record_v2.LIVE
    assert spawned.nonce == "" and spawned.state_file == ""
    assert (spawned.local_port, spawned.host_pid, spawned.child_pid) == (49555, 4242, 4243)
    assert spawned.endpoint == record.endpoint
    assert spawned.endpoint["kind"] == "container"
    assert spawned.endpoint["reverse_forwards"] == ["9857:127.0.0.1:9857"]
    assert spawned.forward is harness.forwards[0] and harness.forwards[0].cancels == 0
    assert [relay.started for relay in _Relay.instances] == [1]
    assert spawned.relay == _Relay.instances and venue.v1_launches == []
    # A v2 Host stays journalled until a verified stop releases it.
    assert await spawner.abort_spawned(spawned, _SID) is False
    assert (await harness.journalled())[_SID] == record


@pytest.mark.asyncio
async def test_a_required_relay_that_is_not_ready_keeps_the_live_host(
    harness: _Harness, venue: _Venue,
) -> None:
    with pytest.raises(FarSideLaunchPendingError) as caught:
        await _spawner(harness, require_relay_ready=True, relay_ready_timeout=0.01).spawn(
            ["copilot", "--acp"], session_id=_SID,
        )
    assert caught.value.code == "relay"
    assert (await harness.journalled())[_SID].launch_state == host_record_v2.LIVE
    assert harness.forwards[0].cancels == 1
    assert [relay.stopped >= 1 for relay in _Relay.instances] == [True]


def test_a_v2_launch_is_never_registered_again() -> None:
    from types import MethodType, SimpleNamespace

    from agent_bridge.session_host_launch_custody import _SessionHostLaunchCustodyMixin

    class _Index:
        def register(self, record: Any) -> None:
            raise AssertionError("a journalled v2 record is never re-registered")

    owner: Any = SimpleNamespace(_host_index=_Index())
    owner._host_record = MethodType(_SessionHostLaunchCustodyMixin._host_record, owner)
    record = object()
    spawned = SimpleNamespace(v2=record)
    mixin: Any = _SessionHostLaunchCustodyMixin
    assert mixin._registration_job(owner, spawned, _SID, None) == (record, None)
    assert mixin._register_host_launch(owner, spawned, _SID) is record


class _HeldStop:
    """Make every relay's ``stop`` wait for ``release``; ``stopped`` counts the finished ones."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.stopping = asyncio.Event()
        self.release = asyncio.Event()
        held = self

        async def stop(relay: _Relay) -> None:
            held.stopping.set()
            await held.release.wait()
            relay.stopped += 1

        monkeypatch.setattr(_Relay, "stop", stop)


async def _cancel_while_held(task: asyncio.Future[Any], held: _HeldStop) -> BaseException:
    """Cancel ``task`` twice while a relay stop is held; the one exception it then ends in."""
    await held.stopping.wait()
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()  # Neither cancellation abandons the stop.
    held.release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    return caught.value


@pytest.mark.asyncio
async def test_a_cancellation_while_an_optional_relay_stops_is_not_lost(
    harness: _Harness, venue: _Venue, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail(relay: _Relay) -> None:
        raise OSError("relay supervisor")

    monkeypatch.setattr(_Relay, "start", fail)
    held = _HeldStop(monkeypatch)
    task = asyncio.ensure_future(_spawner(harness).spawn(["copilot", "--acp"], session_id=_SID))
    await _cancel_while_held(task, held)
    assert [relay.stopped for relay in _Relay.instances] == [1]
    assert harness.forwards[0].cancels == 1
    assert (await harness.journalled())[_SID].launch_state == host_record_v2.LIVE


@pytest.mark.asyncio
async def test_a_cancellation_during_cleanup_after_a_failure_ends_in_one_cancellation(
    harness: _Harness, venue: _Venue, monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = _HeldStop(monkeypatch)
    spawner = _spawner(harness, require_relay_ready=True, relay_ready_timeout=0.01)
    task = asyncio.ensure_future(spawner.spawn(["copilot", "--acp"], session_id=_SID))
    cancelled = await _cancel_while_held(task, held)
    # The failure keeps its classification as the cause of the cancellation.
    assert isinstance(cancelled.__cause__, FarSideLaunchPendingError)
    assert cancelled.__cause__.code == "relay"
    assert [relay.stopped for relay in _Relay.instances] == [1]
    assert harness.forwards[0].cancels == 1
    assert (await harness.journalled())[_SID].launch_state == host_record_v2.LIVE


@pytest.mark.asyncio
async def test_a_cancellation_during_the_cleanup_of_a_cancellation_settles_every_holder(
    harness: _Harness, venue: _Venue, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_host import endpoints

    probing = asyncio.Event()

    async def wait_for_serving(probe: Any, *, timeout: float) -> None:
        probing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(endpoints, "wait_for_relay_serving", wait_for_serving)
    held = _HeldStop(monkeypatch)
    spawner = _spawner(harness, require_relay_ready=True, relay_ready_timeout=30)
    task = asyncio.ensure_future(spawner.spawn(["copilot", "--acp"], session_id=_SID))
    await probing.wait()
    task.cancel()
    cancelled = await _cancel_while_held(task, held)
    assert cancelled.__cause__ is None
    assert [relay.stopped for relay in _Relay.instances] == [1]
    assert harness.forwards[0].cancels == 1


@pytest.mark.asyncio
async def test_a_launch_lost_before_its_proof_leaves_a_route_to_the_host(
    harness: _Harness, venue: _Venue, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_host.endpoints import ssh_config_from_endpoint

    at_launch: list[dict[str, HostRecord]] = []
    inspecting = asyncio.Event()

    async def launch() -> tuple[int, str, str]:
        at_launch.append(await harness.journalled())
        return _ready()

    async def hang(*args: Any, **kwargs: Any) -> dict[str, Any]:
        inspecting.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    venue.launch = launch
    monkeypatch.setattr(far_side_client, "inspect", hang)
    task = asyncio.ensure_future(_spawner(harness).spawn(["copilot", "--acp"], session_id=_SID))
    await inspecting.wait()
    task.cancel()  # The bridge loses the launch after its exec, before the handshake.
    with pytest.raises(asyncio.CancelledError):
        await task
    record = await _launching(harness)
    assert at_launch == [{_SID: record}]  # The route was durable before the exec.
    route = record.endpoint
    assert route["kind"] == "container" and route["container"] == "abc"
    assert (route["remote_port"], route["local_port"]) == (0, 0)
    assert route["reverse_forwards"] == ["9857:127.0.0.1:9857"]
    config = ssh_config_from_endpoint(route)
    assert (config.host_alias, config.user) == ("venue.example", "u")
