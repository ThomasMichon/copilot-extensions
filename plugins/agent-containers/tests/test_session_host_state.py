"""The extended ``session-host-state`` reply and its engine-ID bracket."""

from __future__ import annotations

import argparse
import json
import subprocess
from typing import Any
from unittest.mock import patch

import pytest

from agent_containers import session_host_state
from agent_containers.__main__ import main
from agent_containers.lifecycle import ContainerNotFoundError

FULL_ID = "a" * 64
OTHER_ID = "b" * 64


class _Drivers:
    class RetiredIncarnation(RuntimeError):
        pass

    def __init__(self, owners: dict[str, str] | None = None) -> None:
        self.owners = owners or {}

    def discover(self, config: object, *, member: str) -> None:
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


@pytest.mark.parametrize("engines", [["ENGINE-1", "ENGINE-2"], ["ENGINE-1", None],
                                     [None, "ENGINE-1"]])
def test_an_engine_change_across_the_query_fails_it(engines: list[str | None]) -> None:
    with (
        patch.object(session_host_state, "_engine_id", side_effect=engines),
        patch("agent_containers.lifecycle._docker",
              _docker(_completed(0, json.dumps([_doc()])))),
        pytest.raises(RuntimeError, match="engine changed"),
    ):
        session_host_state.run(_args(FULL_ID), _Drivers(), object())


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
])
def test_engine_id_reads_only_a_well_formed_id(
    result: subprocess.CompletedProcess[str] | Exception, expected: str | None,
) -> None:
    with patch("agent_containers.lifecycle._docker", side_effect=[result]):
        assert session_host_state._engine_id() == expected
