"""Boundary tables for the mesh SSH spawner's restart-time inputs.

Every value the spawner reads back from the host index or the far-side
authority file is checked at the boundary: ``bool`` is never an ``int``,
ports and PIDs are range-checked, and a malformed value is the inconclusive
class (never an uncaught ``TypeError``/``KeyError``) whose message names the
field but never echoes the value.
"""

from __future__ import annotations

import json
import math
from types import SimpleNamespace
from typing import Any

import pytest
from ssh_manager import SSHConfig

from agent_bridge.session_host.endpoints import endpoint_from_ssh_config, ssh_config_from_endpoint
from agent_bridge.session_host.ssh_destination import SshEndpointError, pinned_config
from agent_bridge.session_host.ssh_endpoint import validate_mesh_endpoint
from agent_bridge.session_host.ssh_probe import MAX_PID
from agent_bridge.session_host.ssh_spawner import (
    _recovered_fields,
    ssh_spawner_from_endpoint,
    stop_mesh_host_record,
)
from agent_bridge.session_host.ssh_transport import REMOTE_DIR_SUFFIX

MACHINE_ID = "0123456789abcdef0123456789abcdef"
DESTINATION = {
    "hostname": "machine-a.example", "port": "22", "user": "u", "machine_id": MACHINE_ID,
}
_MARK = "zz-private-value"


def _endpoint() -> dict[str, Any]:
    config = pinned_config(SSHConfig(host_alias="mesh-a", user="u"), DESTINATION)
    endpoint = endpoint_from_ssh_config(
        config, 4242, 0, kind="ssh", reverse_forwards=["4100:127.0.0.1:4100"],
        extra={
            "mesh_host": "mesh-a", "remote_dir": f"/home/u/{REMOTE_DIR_SUFFIX}",
            "ssh_destination": dict(DESTINATION),
        },
    )
    # The host index stores JSON, so tests start from the round-tripped form.
    loaded: dict[str, Any] = json.loads(json.dumps(endpoint))
    return loaded


def _set(path: str, value: Any) -> Any:
    def mutate(endpoint: dict[str, Any]) -> None:
        *parents, name = path.split(".")
        target = endpoint
        for parent in parents:
            target = target[parent]
        target[name] = value
    return mutate


def _drop(path: str) -> Any:
    def mutate(endpoint: dict[str, Any]) -> None:
        *parents, name = path.split(".")
        target = endpoint
        for parent in parents:
            target = target[parent]
        target.pop(name)
    return mutate


def _options(update: dict[str, Any], *drop: str) -> Any:
    def mutate(endpoint: dict[str, Any]) -> None:
        options = dict(endpoint["ssh"]["extra_options"])
        for key in drop:
            options.pop(key)
        options.update(update)
        endpoint["ssh"]["extra_options"] = options
    return mutate


_BAD_ENDPOINTS: dict[str, tuple[Any, str]] = {
    "remote-port-missing": (_drop("remote_port"), "remote_port"),
    "remote-port-bool": (_set("remote_port", True), "remote_port"),
    "remote-port-text": (_set("remote_port", "4242"), "remote_port"),
    "remote-port-float": (_set("remote_port", 4242.0), "remote_port"),
    "remote-port-zero": (_set("remote_port", 0), "remote_port"),
    "remote-port-high": (_set("remote_port", 65536), "remote_port"),
    "local-port-bool": (_set("local_port", False), "local_port"),
    "local-port-negative": (_set("local_port", -1), "local_port"),
    "local-port-null": (_set("local_port", None), "local_port"),
    "remote-dir-missing": (_drop("remote_dir"), "remote_dir"),
    "remote-dir-relative": (_set("remote_dir", f"{_MARK}/dir"), "remote_dir"),
    "remote-dir-dotdot": (_set("remote_dir", f"/home/{_MARK}/../x"), "remote_dir"),
    "remote-dir-unnormalized": (_set("remote_dir", f"/home/{_MARK}//x"), "remote_dir"),
    "remote-dir-list": (_set("remote_dir", ["/home/u"]), "remote_dir"),
    "mesh-host-option": (_set("mesh_host", f"-o{_MARK}"), "mesh_host"),
    "mesh-host-space": (_set("mesh_host", f"a {_MARK}"), "mesh_host"),
    "forwards-text": (_set("reverse_forwards", f"{_MARK}"), "reverse_forwards"),
    "forwards-mismatched": (_set("reverse_forwards", ["4100:127.0.0.1:4101"]), "reverse_forwards"),
    "forwards-remote-host": (_set("reverse_forwards", [f"4100:{_MARK}:4100"]), "reverse_forwards"),
    "forwards-zero": (_set("reverse_forwards", ["0:127.0.0.1:0"]), "reverse_forwards"),
    "forwards-object": (_set("reverse_forwards", {"4100": 4100}), "reverse_forwards"),
    "destination-text": (_set("ssh_destination", _MARK), "ssh_destination"),
    "destination-no-machine": (_drop("ssh_destination.machine_id"), "ssh_destination"),
    "destination-bad-port": (_set("ssh_destination.port", "x"), "ssh_destination"),
    "destination-missing": (_drop("ssh_destination"), "ssh_destination"),
    "ssh-list": (_set("ssh", [_MARK]), "ssh"),
    "alias-missing": (_drop("ssh.host_alias"), "ssh.host_alias"),
    "alias-option": (_set("ssh.host_alias", f"-o{_MARK}"), "ssh.host_alias"),
    "alias-bool": (_set("ssh.host_alias", True), "ssh.host_alias"),
    "user-newline": (_set("ssh.user", f"u\n{_MARK}"), "ssh.user"),
    "user-missing": (_drop("ssh.user"), "ssh.user"),
    "user-not-destination": (_set("ssh.user", _MARK), "ssh.user"),
    "port-not-destination": (_set("ssh.port", 2222), "ssh.port"),
    "hostname-number": (_set("ssh.hostname", 7), "ssh.hostname"),
    # A mesh launch never records these: every ssh process re-reads the
    # profile by alias and config file, so a recorded value is not ours.
    "hostname-supplied": (_set("ssh.hostname", "machine-a.example"), "ssh.hostname"),
    "identity-supplied": (_set("ssh.identity_file", f"/k/{_MARK}"), "ssh.identity_file"),
    "proxy-supplied": (_set("ssh.proxy_command", f"nc {_MARK} 22"), "ssh.proxy_command"),
    "port-bool": (_set("ssh.port", True), "ssh.port"),
    "port-float": (_set("ssh.port", 22.0), "ssh.port"),
    "port-padded": (_set("ssh.port", " 22"), "ssh.port"),
    "port-signed": (_set("ssh.port", "+22"), "ssh.port"),
    "port-high": (_set("ssh.port", 65536), "ssh.port"),
    "port-text": (_set("ssh.port", _MARK), "ssh.port"),
    "identity-empty": (_set("ssh.identity_file", ""), "ssh.identity_file"),
    "proxy-newline": (_set("ssh.proxy_command", f"nc\n{_MARK}"), "ssh.proxy_command"),
    "config-list": (_set("ssh.config_file", [_MARK]), "ssh.config_file"),
    "options-list": (_set("ssh.extra_options", [_MARK]), "ssh.extra_options"),
    "options-key-space": (_set("ssh.extra_options", {"Bad Key": "x"}), "ssh.extra_options"),
    "options-value-number": (_set("ssh.extra_options", {"Port": 22}), "ssh.extra_options"),
    "options-value-newline": (
        _set("ssh.extra_options", {"HostName": f"a\n{_MARK}"}), "ssh.extra_options",
    ),
    # OpenSSH keeps the first of any case-insensitive spelling, so a second
    # spelling, a missing or altered pin, or an option the bridge never
    # records could steer a reattached forward off its pinned machine.
    "options-hostname-twice": (_options({"hostname": _MARK}), "ssh.extra_options"),
    "options-port-twice": (_options({"PORT": "2222"}), "ssh.extra_options"),
    "options-pin-missing": (_options({}, "HostName"), "ssh.extra_options"),
    "options-pin-altered": (_options({"HostName": _MARK}), "ssh.extra_options"),
    "options-port-malformed": (_options({"Port": f"0x16{_MARK}"}), "ssh.extra_options"),
    "options-port-number": (_options({"Port": 22}), "ssh.extra_options"),
    "options-null": (_set("ssh.extra_options", None), "ssh.extra_options"),
    "options-missing": (_drop("ssh.extra_options"), "ssh.extra_options"),
    "options-pin-unrecorded": (_options({"HostKeyAlias": _MARK}), "ssh.extra_options"),
    "options-user": (_options({"user": _MARK}), "ssh.extra_options"),
    "options-clear-forwardings": (
        _options({"clearallforwardings": "no"}), "ssh.extra_options",
    ),
    "options-control-path": (_options({"controlpath": _MARK}), "ssh.extra_options"),
    "options-control-master": (_options({"ControlMaster": "yes"}), "ssh.extra_options"),
    "options-control-persist": (_options({"controlPersist": "yes"}), "ssh.extra_options"),
    "options-batch-mode": (_options({"batchmode": "no"}), "ssh.extra_options"),
    "options-unpinned": (_options({"ForwardX11": ""}), "ssh.extra_options"),
    "options-identity-file": (_options({"IdentityFile": _MARK}), "ssh.extra_options"),
    "options-local-forward": (
        _options({"LocalForward": f"1 {_MARK}:1"}), "ssh.extra_options",
    ),
    "options-key-assignment": (_options({f"HostName={_MARK}": ""}), "ssh.extra_options"),
    "options-key-empty": (_options({"": _MARK}), "ssh.extra_options"),
}


@pytest.mark.parametrize(
    ("mutate", "field"), list(_BAD_ENDPOINTS.values()), ids=list(_BAD_ENDPOINTS),
)
def test_malformed_mesh_endpoint_fields_are_inconclusive_and_value_free(
    mutate: Any, field: str,
) -> None:
    endpoint = _endpoint()
    mutate(endpoint)

    with pytest.raises(SshEndpointError) as caught:
        validate_mesh_endpoint(endpoint)

    assert isinstance(caught.value, ValueError)
    assert isinstance(caught.value, ConnectionError)
    assert field in str(caught.value)
    assert _MARK not in str(caught.value)


@pytest.mark.parametrize("endpoint", [None, "ssh", ["ssh"], {"kind": "codespace"}])
def test_non_mesh_endpoints_are_rejected(endpoint: Any) -> None:
    with pytest.raises(SshEndpointError):
        validate_mesh_endpoint(endpoint)


def test_validation_normalizes_a_canonical_port_string_without_mutating() -> None:
    endpoint = _endpoint()
    endpoint["ssh"]["port"] = "22"

    checked = validate_mesh_endpoint(endpoint)

    assert checked["ssh"]["port"] == 22
    assert endpoint["ssh"]["port"] == "22"
    assert validate_mesh_endpoint(_endpoint()) == _endpoint()


def test_validation_accepts_exactly_the_recorded_pins() -> None:
    destination = {**DESTINATION, "hostkeyalias": "machine-a"}
    config = pinned_config(
        SSHConfig(host_alias="mesh-a", user="u", extra_options={"hostkeyalias": "x"}),
        destination,
    )
    endpoint = json.loads(json.dumps(endpoint_from_ssh_config(
        config, 4242, 0, kind="ssh",
        extra={
            "mesh_host": "mesh-a", "remote_dir": f"/home/u/{REMOTE_DIR_SUFFIX}",
            "ssh_destination": destination,
        },
    )))

    checked = validate_mesh_endpoint(endpoint)

    assert checked["ssh"]["extra_options"] == {
        "HostName": "machine-a.example", "Port": "22", "HostKeyAlias": "machine-a",
    }


def test_consumers_get_pins_derived_from_the_recorded_destination() -> None:
    # The stored pins may use any spelling; the checked copy carries the ones
    # derived from ssh_destination, so a rebuilt forward never reads the
    # serialized copy.
    endpoint = _endpoint()
    endpoint["ssh"]["extra_options"] = {"port": "22", "hostname": "machine-a.example"}

    checked = validate_mesh_endpoint(endpoint)

    derived = {"HostName": "machine-a.example", "Port": "22"}
    assert checked["ssh"]["extra_options"] == derived
    assert ssh_config_from_endpoint(checked).extra_options == derived
    assert endpoint["ssh"]["extra_options"] == {"port": "22", "hostname": "machine-a.example"}


# -- stop record fields ------------------------------------------------------


_GOOD_RECORD = {"session_id": "s1", "state_file": "/home/u/state.json", "nonce": "n"}
_BAD_RECORDS: dict[str, tuple[str, Any]] = {
    "session-int": ("session_id", 1),
    "session-empty": ("session_id", ""),
    "session-null": ("session_id", None),
    "state-list": ("state_file", ["/home/u/state.json"]),
    "state-empty": ("state_file", ""),
    "nonce-int": ("nonce", 123),
    "nonce-bool": ("nonce", True),
    "nonce-null": ("nonce", None),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "value"), list(_BAD_RECORDS.values()), ids=list(_BAD_RECORDS),
)
async def test_stop_refuses_a_record_it_could_not_have_written(
    monkeypatch: pytest.MonkeyPatch, name: str, value: Any,
) -> None:
    def no_transport(endpoint: Any) -> Any:
        raise AssertionError("a malformed record must not reach the far side")

    monkeypatch.setattr(
        "agent_bridge.session_host.ssh_transport.ssh_transport_from_endpoint", no_transport,
    )
    record = SimpleNamespace(**{**_GOOD_RECORD, name: value})

    assert await stop_mesh_host_record(record, _endpoint()) is False


@pytest.mark.asyncio
async def test_stop_refuses_a_malformed_endpoint_before_any_ssh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_transport(endpoint: Any) -> Any:
        raise AssertionError("a malformed endpoint must not reach the far side")

    monkeypatch.setattr(
        "agent_bridge.session_host.ssh_transport.ssh_transport_from_endpoint", no_transport,
    )
    endpoint = _endpoint()
    endpoint["ssh"]["port"] = True

    assert await stop_mesh_host_record(SimpleNamespace(**_GOOD_RECORD), endpoint) is False


# -- recovery expectations -----------------------------------------------------


_BAD_EXPECTATIONS: dict[str, dict[str, Any]] = {
    "host-pid-bool": {"host_pid": True},
    "host-pid-negative": {"host_pid": -1},
    "host-pid-too-high": {"host_pid": MAX_PID + 1},
    "child-pid-text": {"child_pid": "101"},
    "child-pid-float": {"child_pid": 101.0},
    "child-pid-false": {"child_pid": False},
    "session-int": {"session_id": 1},
    "session-empty": {"session_id": ""},
}


@pytest.mark.parametrize(
    "fields", list(_BAD_EXPECTATIONS.values()), ids=list(_BAD_EXPECTATIONS),
)
def test_expect_record_rejects_malformed_identity(fields: dict[str, Any]) -> None:
    spawner = ssh_spawner_from_endpoint(_endpoint())
    record = SimpleNamespace(**{"session_id": "s1", "host_pid": 100, "child_pid": 101, **fields})

    with pytest.raises(ValueError):
        spawner.expect_record(record)


@pytest.mark.parametrize(("host_pid", "child_pid"), [(None, None), (0, 0), (1, MAX_PID)])
def test_expect_record_accepts_unrecorded_and_in_range_pids(
    host_pid: int | None, child_pid: int | None,
) -> None:
    spawner = ssh_spawner_from_endpoint(_endpoint())

    spawner.expect_record(SimpleNamespace(session_id="s1", host_pid=host_pid, child_pid=child_pid))


# -- recovered authority fields ------------------------------------------------


_BAD_AUTHORITY: dict[str, tuple[str, Any]] = {
    "protocol-bool": ("protocol_version", True),
    "protocol-zero": ("protocol_version", 0),
    "protocol-text": ("protocol_version", "1"),
    "protocol-float": ("protocol_version", 1.0),
    "created-bool": ("created_at", False),
    "created-text": ("created_at", "1"),
    "created-nan": ("created_at", math.nan),
    "created-inf": ("created_at", math.inf),
    "created-negative": ("created_at", -1),
    "created-overflow": ("created_at", 10**400),
    "created-beyond-epoch-bound": ("created_at", 2**53 + 1),
    "forwards-text": ("reverse_forwards", "4100:127.0.0.1:4100"),
    "forwards-false": ("reverse_forwards", False),
    "forwards-number": ("reverse_forwards", [4100]),
    "forwards-mismatched": ("reverse_forwards", ["4100:127.0.0.1:4101"]),
    "forwards-remote": ("reverse_forwards", [f"4100:{_MARK}:4100"]),
    "forwards-high": ("reverse_forwards", ["70000:127.0.0.1:70000"]),
    "version-number": ("host_version", 1),
    "executable-list": ("child_executable", [_MARK]),
    "cwd-false": ("cwd", False),
    "cwd-nul": ("cwd", f"/w\0{_MARK}"),
}


@pytest.mark.parametrize(
    ("name", "value"), list(_BAD_AUTHORITY.values()), ids=list(_BAD_AUTHORITY),
)
def test_recovered_authority_fields_are_checked_and_value_free(name: str, value: Any) -> None:
    with pytest.raises(ConnectionError) as caught:
        _recovered_fields({name: value}, "s1")

    assert name in str(caught.value)
    assert _MARK not in str(caught.value)


def test_recovered_authority_defaults_only_absent_or_null_fields() -> None:
    nulls = dict.fromkeys(
        ("protocol_version", "created_at", "reverse_forwards", "host_version",
         "child_executable", "cwd"),
    )
    expected = {
        "protocol_version": 1, "created_at": 0.0, "reverse_forwards": [],
        "host_version": "", "child_executable": "", "cwd": "",
    }

    assert _recovered_fields({}, "s1") == expected
    assert _recovered_fields(nulls, "s1") == expected
    assert _recovered_fields(
        {"protocol_version": 2, "created_at": 5, "reverse_forwards": ["4100:127.0.0.1:4100"]},
        "s1",
    )["reverse_forwards"] == ["4100:127.0.0.1:4100"]


# -- reattach forward ----------------------------------------------------------


@pytest.mark.asyncio
async def test_reattach_refuses_a_malformed_mesh_endpoint_before_forwarding(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_forward(endpoint: Any) -> Any:
        raise AssertionError("a malformed endpoint must not start a forward")

    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.forward_from_endpoint", no_forward,
    )
    endpoint = _endpoint()
    endpoint["remote_port"] = "4242"
    record = SimpleNamespace(session_id="s1", boundary="ssh", endpoint=endpoint, port=0)

    with pytest.raises(SshEndpointError):
        await session_manager._ensure_forward(record)

    assert record.endpoint["remote_port"] == "4242"
    assert "s1" not in session_manager._forwards
