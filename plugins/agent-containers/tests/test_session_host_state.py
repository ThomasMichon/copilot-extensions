"""The extended ``session-host-state`` reply and its engine-ID bracket."""

from __future__ import annotations

import argparse
import json
import queue
import subprocess
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from agent_containers import runtime_drivers, session_host_state
from agent_containers.__main__ import main
from agent_containers.config import ContainersConfig, FleetConfig
from agent_containers.lifecycle import ContainerNotFoundError

FULL_ID = "a" * 64
OTHER_ID = "b" * 64


class _Drivers:
    class RetiredIncarnation(RuntimeError):
        pass

    def __init__(self, owners: dict[str, str] | None = None) -> None:
        self.owners = owners or {}

    def discover(self, config: object, *, member: str, fallback_timeout: float) -> None:
        return None

    def owner_of(self, name: str) -> str | None:
        return self.owners.get(name)

    def prepared_handle(self, name: str, instance: str, runtime: str | None) -> str:
        return instance

    def inspect_pinned(self, name: str, instance: str | None) -> dict[str, Any] | None:
        return None


def _args(pinned: str | None = None) -> argparse.Namespace:
    return argparse.Namespace(
        name="example-web-1", expected_instance=None, expected_runtime=None,
        expected_container_id=pinned,
    )


def _completed(rc: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout, stderr)


def _doc(container_id: str = FULL_ID, status: str = "running") -> dict[str, Any]:
    return {
        "Id": container_id,
        "State": {"Status": status, "StartedAt": "2026-01-01T00:00:00.1Z"},
        "HostConfig": {"PidMode": ""},
    }


def _run(capsys: pytest.CaptureFixture[str], args: argparse.Namespace,
         drivers: _Drivers | None = None) -> dict[str, Any]:
    assert session_host_state.run(args, drivers or _Drivers(), object()) == 0
    reply: dict[str, Any] = json.loads(capsys.readouterr().out)
    return reply


def _docker(inspect: subprocess.CompletedProcess[str]) -> Any:
    def fake(argv: list[str], *, timeout: int) -> subprocess.CompletedProcess[str]:
        assert argv[:3] == ["inspect", "--type", "container"]
        return inspect
    return fake


def test_pinned_running_container_reports_every_field(capsys: pytest.CaptureFixture[str]) -> None:
    with (
        patch.object(session_host_state, "_engine_id", return_value="ENGINE-1"),
        patch("agent_containers.lifecycle._docker",
              _docker(_completed(0, json.dumps([_doc()])))),
    ):
        reply = _run(capsys, _args(FULL_ID))
    assert reply == {
        "name": "example-web-1", "state": "running", "running": True,
        "container_id": FULL_ID, "started_at": "2026-01-01T00:00:00.1Z",
        "status": "running", "pid_mode": "", "engine_id": "ENGINE-1",
    }


@pytest.mark.parametrize("prefix", [
    "Error: No such object: ", "Error: No such container: ",
    "Error response from daemon: No such container: ",
])
def test_pinned_removed_container_is_missing_on_that_engine(capsys: pytest.CaptureFixture[str], prefix: str) -> None:
    with (
        patch.object(session_host_state, "_engine_id", return_value="ENGINE-1"),
        patch("agent_containers.lifecycle._docker",
              _docker(_completed(1, "[]", prefix + FULL_ID))),
    ):
        reply = _run(capsys, _args(FULL_ID))
    assert reply["status"] == "missing" and reply["container_id"] is None
    assert reply["running"] is False and reply["engine_id"] == "ENGINE-1"


def test_an_engine_change_across_the_query_fails_it() -> None:
    with (
        patch.object(session_host_state, "_engine_id", side_effect=["ENGINE-1", "ENGINE-2"]),
        patch("agent_containers.lifecycle._docker",
              _docker(_completed(0, json.dumps([_doc()])))),
        pytest.raises(RuntimeError, match="engine changed"),
    ):
        session_host_state.run(_args(FULL_ID), _Drivers(), object())


@pytest.mark.parametrize("engines", [["ENGINE-1", None], [None]])
def test_an_unanswered_engine_read_omits_engine_id_and_keeps_the_reply(
    capsys: pytest.CaptureFixture[str], engines: list[str | None],
) -> None:
    # A first read that did not answer skips the second: no bracket is possible.
    with (
        patch.object(session_host_state, "_engine_id", side_effect=engines) as read,
        patch("agent_containers.lifecycle._docker",
              _docker(_completed(0, json.dumps([_doc()])))),
    ):
        reply = _run(capsys, _args(FULL_ID))
    assert read.call_count == len(engines)
    assert "engine_id" not in reply
    assert reply["container_id"] == FULL_ID and reply["running"] is True


class _SlowDocker:
    """``subprocess.run`` on a fake clock: ``info`` answers after ``info_delays``
    seconds each (``None`` hangs until killed at its timeout), ``inspect`` after
    ``inspect_delay``."""

    def __init__(self, info_delays: list[float | None], inspect_delay: float) -> None:
        self.now = 0.0
        self.info_delays = info_delays
        self.inspect_delay = inspect_delay
        self.info_timeouts: list[float] = []
        self.info_elapsed = 0.0

    def clock(self) -> float:
        return self.now

    def run(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        timeout = float(kwargs["timeout"])
        if argv[1] == "info":
            self.info_timeouts.append(timeout)
            delay = self.info_delays.pop(0)
            spent = timeout if delay is None or delay > timeout else delay
            self.now += spent
            self.info_elapsed += spent
            if spent == timeout:
                raise subprocess.TimeoutExpired(argv, timeout)
            return _completed(0, "ENGINE-1\n")
        assert argv[1] == "inspect" and timeout >= self.inspect_delay
        self.now += self.inspect_delay
        return _completed(0, json.dumps([_doc()]))


# ContainerTransport.is_running() stops waiting for the provider after 45 s;
# leave room for interpreter start-up and configuration. No runtime-driver
# fleet is configured here, so discovery adds nothing.
_BRIDGE_PROVIDER_DEADLINE_S = 45.0
_START_UP_ALLOWANCE_S = 10.0


@pytest.mark.parametrize("owned", [False, True], ids=["unrelated", "owning"])
def test_state_query_budgets_unrelated_discovery_but_not_owning_driver(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, owned: bool,
) -> None:
    config = ContainersConfig(fleets={"external": FleetConfig(driver="synthetic")})
    args = _args()
    args.name = "external-1" if owned else "plain-docker"
    docker = _SlowDocker([1.0, None], inspect_delay=30.0)
    waits: list[float] = []

    def exhausted(
        _config: ContainersConfig, fleets: dict[str, FleetConfig], *,
        timeout: float, failures: dict[str, str],
    ) -> list[object]:
        assert list(fleets) == ["external"]
        waits.append(timeout)
        docker.now += timeout + 1.0  # one bounded settlement allowance
        failures["external"] = "driver did not answer"
        return []

    monkeypatch.setattr(runtime_drivers, "_query_fleets", exhausted)
    monkeypatch.setattr(session_host_state, "_clock", docker.clock)
    monkeypatch.setattr("agent_containers.lifecycle.subprocess.run", docker.run)
    if owned:
        with pytest.raises(RuntimeError, match="Runtime driver for 'external-1' is unavailable"):
            session_host_state.run(args, runtime_drivers, config)
        assert waits == [runtime_drivers.DISCOVERY_TIMEOUT]
        assert not docker.info_timeouts and not capsys.readouterr().out
    else:
        assert session_host_state.run(args, runtime_drivers, config) == 0
        reply = json.loads(capsys.readouterr().out)
        assert reply["container_id"] == FULL_ID and reply["running"] is True
        assert docker.info_elapsed == 4.0
        assert docker.now <= _BRIDGE_PROVIDER_DEADLINE_S - 5.0


def test_staggered_driver_results_do_not_renew_settlement_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = ContainersConfig(fleets={
        name: FleetConfig(driver="synthetic") for name in ("first", "second", "last")
    })
    arrivals = [(2.25, "first"), (2.75, "second"), (3.5, "last")]
    failures: dict[str, str] = {}
    elapsed = 0.0

    class Mailbox:
        def get(self, *, timeout: float) -> tuple[str, list[object], RuntimeError]:
            nonlocal elapsed
            arrival, name = arrivals[0]
            if arrival > elapsed + timeout:
                elapsed += timeout
                raise queue.Empty
            arrivals.pop(0)
            elapsed = arrival
            return name, [], RuntimeError("late result")

    with monkeypatch.context() as scoped:
        scoped.setattr(time, "monotonic", lambda: elapsed)
        scoped.setattr(queue, "Queue", Mailbox)
        scoped.setattr(runtime_drivers, "driver_for_fleet", lambda *_args: object())
        scoped.setattr(runtime_drivers, "threading", SimpleNamespace(
            Thread=lambda **_kwargs: SimpleNamespace(start=lambda: None),
        ))
        assert runtime_drivers._query_fleets(
            config, config.fleets, timeout=2.0, failures=failures,
        ) == []
    assert elapsed == 3.0
    assert failures == {
        "first": "late result", "second": "late result", "last": "did not answer within 2s",
    }


@pytest.mark.parametrize(("info_delays", "reads", "engine"), [
    ([None], 1, None),            # the first read hangs: the second is not attempted
    ([3.9], 1, None),             # a slow answer leaves too little for the second read
    ([1.0, None], 2, None),       # the second read hangs within what is left
    ([0.2, 0.2], 2, "ENGINE-1"),  # prompt reads still bracket the inspect
])
def test_a_slow_docker_info_still_returns_the_inspect_result_in_time(
    capsys: pytest.CaptureFixture[str], info_delays: list[float | None], reads: int,
    engine: str | None,
) -> None:
    docker = _SlowDocker(info_delays, inspect_delay=session_host_state._INSPECT_TIMEOUT_S)
    with (
        patch.object(session_host_state, "_clock", docker.clock),
        patch("agent_containers.lifecycle.subprocess.run", docker.run),
    ):
        reply = _run(capsys, _args(FULL_ID))
    assert reply["container_id"] == FULL_ID and reply["running"] is True
    assert reply["status"] == "running" and reply.get("engine_id") == engine
    assert len(docker.info_timeouts) == reads
    assert docker.info_elapsed <= session_host_state._ENGINE_ID_BUDGET_S
    assert docker.now <= _BRIDGE_PROVIDER_DEADLINE_S - _START_UP_ALLOWANCE_S


@pytest.mark.parametrize("inspect", [
    _completed(0, json.dumps([_doc(OTHER_ID)])),  # answered for another id
    _completed(0, "[]"),
    _completed(0, "not json"),
    _completed(1, "", "Cannot connect to the Docker daemon"),
    _completed(1, "", "Error: No such container: " + OTHER_ID),
])
def test_an_unproven_pinned_answer_fails_the_query(
    inspect: subprocess.CompletedProcess[str],
) -> None:
    with (
        patch.object(session_host_state, "_engine_id", return_value="ENGINE-1"),
        patch("agent_containers.lifecycle._docker", _docker(inspect)),
        pytest.raises(RuntimeError),
    ):
        session_host_state.run(_args(FULL_ID), _Drivers(), object())


@pytest.mark.parametrize("pinned", ["A" * 64, "a" * 63, "a" * 12, "", "g" * 64])
def test_a_pinned_id_must_be_a_full_lowercase_hex_id(pinned: str) -> None:
    with pytest.raises(ValueError, match="full 64-hex"):
        session_host_state.run(_args(pinned), _Drivers(), object())


def test_the_cli_refuses_a_short_pinned_id(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["session-host-state", "example-web-1",
                 "--expected-container-id", "abc123"]) == 1
    assert "full 64-hex" in capsys.readouterr().err


def test_an_absent_name_is_not_an_absent_instance(capsys: pytest.CaptureFixture[str]) -> None:
    with (
        patch.object(session_host_state, "_engine_id", return_value="ENGINE-1"),
        patch("agent_containers.lifecycle.inspect_container",
              side_effect=ContainerNotFoundError("gone")),
    ):
        reply = _run(capsys, _args())
    assert reply["status"] is None and "engine_id" not in reply
    assert reply["state"] == "missing" and reply["running"] is False


def test_a_short_container_id_carries_no_engine_identity(capsys: pytest.CaptureFixture[str]) -> None:
    with (
        patch.object(session_host_state, "_engine_id", return_value="ENGINE-1"),
        patch("agent_containers.lifecycle.inspect_container", return_value=_doc("abc123")),
    ):
        reply = _run(capsys, _args())
    assert reply["status"] == "running" and "engine_id" not in reply


@pytest.mark.parametrize("owner", ["example-web-1", FULL_ID])
def test_a_driver_member_has_no_engine_identity(capsys: pytest.CaptureFixture[str], owner: str) -> None:
    engine = patch.object(session_host_state, "_engine_id",
                          side_effect=AssertionError("driver members are not Docker"))
    with engine:
        reply = _run(capsys, _args(FULL_ID), _Drivers({owner: "fleet"}))
    assert "engine_id" not in reply and reply["status"] is None


def test_an_unreadable_engine_id_is_omitted(capsys: pytest.CaptureFixture[str]) -> None:
    with (
        patch.object(session_host_state, "_engine_id", return_value=None),
        patch("agent_containers.lifecycle._docker",
              _docker(_completed(0, json.dumps([_doc()])))),
    ):
        reply = _run(capsys, _args(FULL_ID))
    assert "engine_id" not in reply and reply["container_id"] == FULL_ID


@pytest.mark.parametrize(("result", "expected"), [
    (_completed(0, "ABCD:EFGH:1234\n"), "ABCD:EFGH:1234"),
    (_completed(0, "0f8a2c4e-1b2d-4c3e-9f00-123456789abc"), "0f8a2c4e-1b2d-4c3e-9f00-123456789abc"),
    (_completed(1, "ABCD"), None),
    (_completed(0, ""), None),
    (_completed(0, "two words"), None),
    (RuntimeError("docker missing"), None),
    (PermissionError("not executable"), None),
])
def test_engine_id_reads_only_a_well_formed_id(
    result: subprocess.CompletedProcess[str] | Exception, expected: str | None,
) -> None:
    with patch("agent_containers.lifecycle._docker", side_effect=[result]):
        assert session_host_state._engine_id() == expected
