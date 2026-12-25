"""Boundary table for a recorded mesh SSH Session Host endpoint.

A restarted bridge rebuilds a mesh Host's ``-L`` forward and credential
relays from the endpoint stored in the host index, so every field is checked
at that boundary: ``bool`` is never an ``int``, ports are range-checked, the
SSH options must be exactly the pins derived from the recorded destination,
the SSH target is only a profile alias, and a malformed value is the
inconclusive class (never an uncaught ``TypeError``/``KeyError``) whose
message names the field but never echoes the value.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from ssh_manager import SSHConfig

from agent_bridge.session_host.endpoints import endpoint_from_ssh_config, ssh_config_from_endpoint
from agent_bridge.session_host.host_index import HostIndex, HostIndexFenceError, HostRecord
from agent_bridge.session_host.host_inventory import HostInventoryError, read_inventory
from agent_bridge.session_host.ssh_destination import (
    SshDestinationError,
    SshEndpointError,
    pinned_config,
)
from agent_bridge.session_host.ssh_endpoint import (
    boundary_label,
    checked_mesh_endpoint,
    is_mesh_ssh,
    validate_mesh_endpoint,
)
from agent_bridge.session_host.ssh_transport import (
    REMOTE_DIR_SUFFIX,
    MeshSshTransport,
    ssh_transport_from_endpoint,
)

MACHINE_ID = "0123456789abcdef0123456789abcdef"
DESTINATION = {
    "hostname": "machine-a.example", "port": "22", "user": "u", "machine_id": MACHINE_ID,
}
_MARK = "zz-private-value"


def _endpoint() -> dict[str, Any]:
    config = pinned_config(SSHConfig(host_alias="mesh-a"), DESTINATION)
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
    "mesh-host-user": (_set("mesh_host", f"{_MARK}@mesh-a"), "mesh_host"),
    "forwards-text": (_set("reverse_forwards", f"{_MARK}"), "reverse_forwards"),
    "forwards-mismatched": (_set("reverse_forwards", ["4100:127.0.0.1:4101"]), "reverse_forwards"),
    "forwards-remote-host": (_set("reverse_forwards", [f"4100:{_MARK}:4100"]), "reverse_forwards"),
    "forwards-zero": (_set("reverse_forwards", ["0:127.0.0.1:0"]), "reverse_forwards"),
    "forwards-object": (_set("reverse_forwards", {"4100": 4100}), "reverse_forwards"),
    "destination-text": (_set("ssh_destination", _MARK), "ssh_destination"),
    "destination-no-machine": (_drop("ssh_destination.machine_id"), "ssh_destination"),
    "destination-bad-port": (_set("ssh_destination.port", "x"), "ssh_destination"),
    "destination-missing": (_drop("ssh_destination"), "ssh_destination"),
    # OpenSSH may expand ``%`` tokens and ``${VAR}`` in a ``-o`` value.
    "destination-hostname-token": (_set("ssh_destination.hostname", "%h.x"), "ssh_destination"),
    "destination-user-variable": (_set("ssh_destination.user", "${USER}"), "ssh_destination"),
    "ssh-list": (_set("ssh", [_MARK]), "ssh"),
    "alias-missing": (_drop("ssh.host_alias"), "ssh.host_alias"),
    "alias-option": (_set("ssh.host_alias", f"-o{_MARK}"), "ssh.host_alias"),
    "alias-bool": (_set("ssh.host_alias", True), "ssh.host_alias"),
    "alias-user": (_set("ssh.host_alias", f"{_MARK}@mesh-a"), "ssh.host_alias"),
    "user-newline": (_set("ssh.user", f"u\n{_MARK}"), "ssh.user"),
    "user-not-destination": (_set("ssh.user", _MARK), "ssh.user"),
    "user-composed": (_set("ssh.user", f"u@{_MARK}"), "ssh.user"),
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
    # The SSH target is only a profile name: no -F override is ever rebuilt.
    "config-supplied": (_set("ssh.config_file", f"/home/u/{_MARK}"), "ssh.config_file"),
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


@pytest.mark.parametrize("port", [22, "22", None])
def test_a_legacy_user_and_port_are_accepted_and_never_build_the_target(port: Any) -> None:
    # A record written before the login user was pinned carries ssh.user (and
    # possibly ssh.port) and pins without User. Both must equal the recorded
    # destination; the checked copy drops them and carries the User pin.
    endpoint = _endpoint()
    endpoint["ssh"]["user"] = "u"
    endpoint["ssh"]["port"] = port
    endpoint["ssh"]["extra_options"] = {"HostName": "machine-a.example", "Port": "22"}

    checked = validate_mesh_endpoint(endpoint)

    assert checked["ssh"]["host_alias"] == "mesh-a"
    assert (checked["ssh"]["user"], checked["ssh"]["port"]) == (None, None)
    assert checked["ssh"]["config_file"] is None
    assert checked["ssh"]["extra_options"] == {
        "HostName": "machine-a.example", "Port": "22", "User": "u",
    }
    assert ssh_config_from_endpoint(checked).ssh_target == "mesh-a"
    assert endpoint["ssh"]["user"] == "u" and endpoint["ssh"]["port"] == port
    assert validate_mesh_endpoint(_endpoint()) == _endpoint()


def test_validation_accepts_exactly_the_recorded_pins() -> None:
    destination = {**DESTINATION, "hostkeyalias": "machine-a"}
    config = pinned_config(
        SSHConfig(host_alias="mesh-a", extra_options={"hostkeyalias": "x"}),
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
        "HostName": "machine-a.example", "Port": "22", "User": "u",
        "HostKeyAlias": "machine-a",
    }


def test_consumers_get_pins_derived_from_the_recorded_destination() -> None:
    # The stored pins may use any spelling; the checked copy carries the ones
    # derived from ssh_destination, so a rebuilt forward never reads the
    # serialized copy.
    endpoint = _endpoint()
    endpoint["ssh"]["extra_options"] = {
        "port": "22", "hostname": "machine-a.example", "USER": "u",
    }

    checked = validate_mesh_endpoint(endpoint)

    derived = {"HostName": "machine-a.example", "Port": "22", "User": "u"}
    assert checked["ssh"]["extra_options"] == derived
    assert ssh_config_from_endpoint(checked).extra_options == derived
    assert endpoint["ssh"]["extra_options"] == {
        "port": "22", "hostname": "machine-a.example", "USER": "u",
    }


# -- profile names only ----------------------------------------------------------

# Every ssh command the bridge runs for a far-side Session Host targets only
# an SSH profile name, as in ``ssh borealis``: nothing OpenSSH could read as a
# login user, port, option, token, path or a second argument.
_FORBIDDEN_ALIASES: dict[str, Any] = {
    "user-at": f"{_MARK}@mesh-a",
    "space": f"mesh-a {_MARK}",
    "tab": f"mesh-a\t{_MARK}",
    "newline": f"mesh-a\n{_MARK}",
    "trailing-newline": "mesh-a\n",
    "leading-dash": f"-o{_MARK}",
    "leading-dot": f".{_MARK}",
    "leading-underscore": f"_{_MARK}",
    "colon-port": f"{_MARK}:22",
    "percent-token": f"{_MARK}%h",
    "slash": f"{_MARK}/mesh-a",
    "dollar": f"${{{_MARK}}}",
    "empty": "",
    "bool": True,
    "number": 7,
}


@pytest.mark.parametrize("alias", list(_FORBIDDEN_ALIASES.values()), ids=list(_FORBIDDEN_ALIASES))
def test_a_non_profile_alias_is_refused_at_launch(alias: Any) -> None:
    from agent_bridge.session_host.ssh_transport import far_side_ssh_supported
    from agent_bridge.transport import SpawnTarget

    with pytest.raises(ValueError) as raised:
        MeshSshTransport(alias)
    assert _MARK not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    target = SpawnTarget(type="ssh", host=alias)
    assert far_side_ssh_supported(target) is False
    if isinstance(alias, str):
        with pytest.raises(SshDestinationError) as pinned:
            pinned_config(SSHConfig(host_alias=alias), DESTINATION)
        assert _MARK not in str(pinned.value)


@pytest.mark.parametrize("alias", list(_FORBIDDEN_ALIASES.values()), ids=list(_FORBIDDEN_ALIASES))
@pytest.mark.parametrize("field", ["ssh.host_alias", "mesh_host"])
def test_a_non_profile_alias_is_refused_on_rebuild(alias: Any, field: str) -> None:
    endpoint = _endpoint()
    _set(field, alias)(endpoint)

    with pytest.raises(SshEndpointError) as checked:
        validate_mesh_endpoint(endpoint)
    assert field in str(checked.value) and _MARK not in str(checked.value)
    if field == "ssh.host_alias":
        with pytest.raises(SshEndpointError) as rebuilt:
            ssh_transport_from_endpoint(endpoint, manager=object())  # type: ignore[arg-type]
        assert _MARK not in str(rebuilt.value)


@pytest.mark.parametrize(
    "override", [{"user": "u"}, {"port": 22}, {"config_file": "/home/u/.ssh/config"}],
)
def test_the_transport_takes_no_user_port_or_config_override(override: dict[str, Any]) -> None:
    with pytest.raises(TypeError):
        MeshSshTransport("mesh-a", **override)


@pytest.mark.parametrize(
    "config",
    [
        SSHConfig(host_alias="mesh-a", user="u"),
        SSHConfig(host_alias="mesh-a", port=22),
        SSHConfig(host_alias="mesh-a", config_file="/home/u/.ssh/config"),
    ],
    ids=["user", "port", "config-file"],
)
def test_pinned_config_refuses_anything_beyond_the_profile_name(config: SSHConfig) -> None:
    with pytest.raises(SshDestinationError):
        pinned_config(config, DESTINATION)


def _assert_bare_alias_argv(argv: list[str], alias: str = "mesh-a") -> None:
    """``argv`` targets ``alias`` alone and pins the login user with ``-o``."""
    assert alias in argv
    assert not any("@" in arg for arg in argv)
    assert not {"-p", "-l", "-F"} & set(argv)
    assert "User=u" in argv and "HostName=machine-a.example" in argv and "Port=22" in argv


@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy-user-port"])
def test_every_rebuilt_ssh_argv_targets_the_bare_alias(legacy: bool) -> None:
    from ssh_manager.forward import build_forward_ssh_args, build_remote_exec_args

    endpoint = _endpoint()
    if legacy:
        endpoint["ssh"].update(user="u", port="22")
        endpoint["ssh"]["extra_options"] = {"HostName": "machine-a.example", "Port": "22"}
    config = ssh_config_from_endpoint(validate_mesh_endpoint(endpoint))

    forward = build_forward_ssh_args(
        config, 1, 4242, reverse_forwards=["4100:127.0.0.1:4100"],
    )
    relay = build_forward_ssh_args(
        config, None, None, reverse_forwards=["4100:127.0.0.1:4100"],
        exit_on_forward_failure=True,
    )
    probe = build_remote_exec_args(config, "true")

    for argv in (forward, relay):
        _assert_bare_alias_argv(argv)
        assert argv[-1] == "mesh-a"
    _assert_bare_alias_argv(probe)
    assert probe[probe.index("mesh-a") + 1:] == ["true"]


# -- mesh classification -------------------------------------------------------

# A mesh launch records ``ssh`` as both its boundary and its endpoint kind. A
# record with only one of them is not one the bridge writes.
_MISMATCHED: dict[str, tuple[str, Any]] = {
    "container-boundary-ssh-kind": ("container", None),
    "codespace-boundary-ssh-kind": ("codespace", None),
    "ssh-boundary-no-kind": ("ssh", _drop("kind")),
    "ssh-boundary-codespace-kind": ("ssh", _set("kind", "codespace")),
}


def _mismatched(case: str) -> tuple[str, dict[str, Any]]:
    boundary, mutate = _MISMATCHED[case]
    endpoint = _endpoint()
    _options({"HostName": _MARK})(endpoint)
    endpoint["ssh_destination"]["hostname"] = _MARK
    if mutate is not None:
        mutate(endpoint)
    return boundary, endpoint


@pytest.mark.parametrize(
    ("boundary", "endpoint", "mesh"),
    [
        ("ssh", {"kind": "ssh"}, True),
        ("container", {"kind": "ssh"}, True),
        ("ssh", {}, True),
        ("ssh", None, True),
        ("codespace", {"kind": "codespace"}, False),
        ("container", "ssh", False),
        (None, None, False),
    ],
)
def test_either_marker_classifies_a_record_as_mesh(
    boundary: Any, endpoint: Any, mesh: bool,
) -> None:
    assert is_mesh_ssh(boundary, endpoint) is mesh


@pytest.mark.parametrize("case", sorted(_MISMATCHED))
def test_disagreeing_markers_are_inconclusive_without_naming_values(case: str) -> None:
    boundary, endpoint = _mismatched(case)

    assert is_mesh_ssh(boundary, endpoint)
    with pytest.raises(SshEndpointError) as raised:
        checked_mesh_endpoint(boundary, endpoint)

    assert _MARK not in str(raised.value)


def test_agreeing_markers_return_the_checked_endpoint() -> None:
    assert checked_mesh_endpoint("ssh", _endpoint()) == validate_mesh_endpoint(_endpoint())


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


# -- far-side stop -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_malformed_mesh_endpoint_leaves_the_stop_unconfirmed_without_ssh(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    launches: list[object] = []

    async def no_ssh(*_args: Any, **_kwargs: Any) -> Any:
        launches.append(1)
        raise AssertionError("a malformed mesh endpoint must not launch ssh")

    monkeypatch.setattr("agent_bridge.session_host.remote_reap.create_ssh_subprocess", no_ssh)
    endpoint = _endpoint()
    _options({"HostName": _MARK})(endpoint)
    record = SimpleNamespace(
        session_id="s1", boundary="ssh", nonce="n", state_file="/home/u/state.json",
        host_pid=10, child_pid=11,
    )

    with caplog.at_level("INFO"):
        assert await session_manager._remote_reap_far_side(record, endpoint) is False

    assert launches == []
    assert "malformed mesh endpoint" in caplog.text
    assert _MARK not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(_MISMATCHED))
async def test_attach_refuses_disagreeing_markers_before_forwarding(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, case: str,
) -> None:
    def no_forward(endpoint: Any) -> Any:
        raise AssertionError("an unchecked endpoint must not start a forward")

    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.forward_from_endpoint", no_forward,
    )
    boundary, endpoint = _mismatched(case)
    record = SimpleNamespace(session_id="s1", boundary=boundary, endpoint=endpoint, port=0)

    with caplog.at_level("DEBUG"), pytest.raises(SshEndpointError):
        await session_manager._ensure_forward(record)

    assert "s1" not in session_manager._forwards
    assert _MARK not in caplog.text
    assert not any(entry.exc_info for entry in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(_MISMATCHED))
async def test_stop_with_disagreeing_markers_is_unconfirmed_without_ssh(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, case: str,
) -> None:
    launches: list[object] = []

    async def no_ssh(*_args: Any, **_kwargs: Any) -> Any:
        launches.append(1)
        raise AssertionError("disagreeing markers must not launch ssh")

    monkeypatch.setattr("agent_bridge.session_host.remote_reap.create_ssh_subprocess", no_ssh)
    boundary, endpoint = _mismatched(case)
    record = SimpleNamespace(
        session_id="s1", boundary=boundary, nonce="n", state_file="/home/u/state.json",
        host_pid=10, child_pid=11,
    )

    with caplog.at_level("INFO"):
        assert await session_manager._remote_reap_far_side(record, endpoint) is False

    assert launches == []
    assert "malformed mesh endpoint" in caplog.text
    assert _MARK not in caplog.text


# -- classification comes before every shortcut ---------------------------------

# A ``local`` boundary or an empty endpoint is the forward no-op only for a
# non-mesh record; either marker naming ``ssh`` still requires the checks.
_SHORTCUT_BYPASSES: dict[str, tuple[str, dict[str, Any]]] = {
    "local-boundary-ssh-kind": ("local", {"kind": "ssh", "remote_port": 4242}),
    "ssh-boundary-empty-endpoint": ("ssh", {}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(_SHORTCUT_BYPASSES))
async def test_the_local_shortcut_never_skips_mesh_validation(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    def no_forward(endpoint: Any) -> Any:
        raise AssertionError("an unchecked endpoint must not start a forward")

    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.forward_from_endpoint", no_forward,
    )
    boundary, endpoint = _SHORTCUT_BYPASSES[case]
    record = SimpleNamespace(session_id="s1", boundary=boundary, endpoint=endpoint, port=4242)

    with pytest.raises(SshEndpointError):
        await session_manager._ensure_forward(record)

    assert "s1" not in session_manager._forwards


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(_SHORTCUT_BYPASSES))
async def test_reattach_never_dials_the_recorded_port_of_a_mismarked_record(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from agent_bridge.session_manager import Session
    from agent_bridge.transport import SpawnTarget

    connect = AsyncMock(side_effect=AssertionError("a mismarked record must not be dialled"))
    monkeypatch.setattr(
        "agent_remote_driver.session_host.client.SessionHostClient.connect", connect,
    )
    boundary, endpoint = _SHORTCUT_BYPASSES[case]
    session = Session("s1", "one", SpawnTarget(type="command"), "local")
    session.acp_session_id = "acp-1"
    record = SimpleNamespace(
        session_id="s1", boundary=boundary, endpoint=endpoint, port=4242,
        host_pid=111, child_pid=222, nonce="nonce",
    )

    attached = await session_manager._reattach_one(record, session, new_status=session.status)

    assert attached is False
    connect.assert_not_awaited()


def _stored(boundary: str, endpoint: dict[str, Any]) -> dict[str, Any]:
    return asdict(HostRecord(
        session_id="s2", port=4242, host_pid=10, child_pid=11, nonce="n",
        boundary=boundary, endpoint=endpoint,
    ))


_STORED_MISMARKED: dict[str, tuple[str, dict[str, Any]]] = {
    **_SHORTCUT_BYPASSES,
    "ssh-boundary-codespace-kind": ("ssh", {"kind": "codespace"}),
    "container-boundary-ssh-kind": ("container", {"kind": "ssh"}),
}


def _index_with(tmp_path: Path, row: dict[str, Any]) -> HostIndex:
    path = tmp_path / "hosts.json"
    HostIndex(path).register(HostRecord(session_id="s1", port=5555, host_pid=20, child_pid=21))
    raw = json.loads(path.read_text())
    raw["hosts"]["s2"] = row
    path.write_text(json.dumps(raw))
    return HostIndex(path)


@pytest.mark.parametrize("case", sorted(_STORED_MISMARKED))
def test_a_stored_row_with_disagreeing_markers_is_unknown_storage(
    tmp_path: Path, case: str,
) -> None:
    row = _stored(*_STORED_MISMARKED[case])
    index = _index_with(tmp_path, row)

    assert index.get("s2") is None
    with pytest.raises(HostIndexFenceError) as admitted:
        index.admit("s2")
    assert admitted.value.reason == "read"
    applied: list[str] = []
    with pytest.raises(HostIndexFenceError) as fenced:
        index.fenced_launch(
            "s2", None, retire=True, allow_absent=True, apply=lambda: applied.append("x"),
        )
    assert fenced.value.reason == "read" and applied == []
    index.register(HostRecord(session_id="s3", port=6000, host_pid=60, child_pid=61))
    assert json.loads(index._path.read_text())["hosts"]["s2"] == row
    with pytest.raises(HostInventoryError):
        read_inventory(index._path)


@pytest.mark.parametrize(
    ("boundary", "endpoint"),
    [("ssh", {"kind": "ssh"}), ("local", {}), ("codespace", {"kind": "codespace"}),
     ("codespace", {}), ("container", {"kind": "container"})],
)
def test_agreeing_and_legacy_rows_still_decode(
    tmp_path: Path, boundary: str, endpoint: dict[str, Any],
) -> None:
    index = _index_with(tmp_path, _stored(boundary, endpoint))

    record = index.get("s2")
    assert record is not None and record.boundary == boundary
    assert index.admit("s2") == record
    assert [rec.session_id for rec in read_inventory(index._path).records] == ["s1", "s2"]


@pytest.mark.parametrize(
    ("boundary", "endpoint", "label"),
    [
        ("local", {}, "local"), ("codespace", {"kind": "codespace"}, "codespace"),
        ("container", {}, "container"), ("ssh", {}, "ssh"),
        ("local", {"kind": "ssh"}, "ssh"), (f"x-{_MARK}", {"kind": "ssh"}, "ssh"),
        (f"x-{_MARK}", {}, "unrecognized"), (17, None, "unrecognized"),
    ],
)
def test_boundary_label_is_a_closed_vocabulary(boundary: Any, endpoint: Any, label: str) -> None:
    assert boundary_label(boundary, endpoint) == label
