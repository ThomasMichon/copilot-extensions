"""Mesh SSH forward and relay diagnostics stay out of logs.

A forward or credential relay rebuilt from a recorded mesh Session Host
endpoint opts in to ssh-manager's ``redact_diagnostics``, and the bridge's
own reattach, forward and relay-start warnings name the exception type, never
raw ssh stderr, the destination or a traceback. A CodeSpace Host keeps its
full diagnostics.
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import ssh_manager.relay_channel as relay_mod
from ssh_manager import SSHConfig
from ssh_manager.redaction import RedactedSSHConnectionError
from ssh_manager.relay_channel import SupervisedRelayForward, _SettleResult

from agent_bridge.session_host import endpoints as endpoints_mod
from agent_bridge.session_host.endpoints import endpoint_from_ssh_config
from agent_bridge.session_host.ssh_destination import pinned_config
from agent_bridge.session_host.ssh_endpoint import validate_mesh_endpoint
from agent_bridge.session_host.ssh_transport import REMOTE_DIR_SUFFIX
from agent_bridge.session_manager import Session
from agent_bridge.transport import SpawnTarget

SECRET = "sk-SECRETtoken0123456789"
HOST = "secret-mesh-host.example"
MACHINE_ID = "0123456789abcdef0123456789abcdef"
DESTINATION = {"hostname": HOST, "port": "22", "user": "u", "machine_id": MACHINE_ID}


class _Proc:
    pid = 4242
    returncode: int | None = 255
    stderr: asyncio.StreamReader | None = None


def _endpoint(kind: str) -> dict[str, Any]:
    if kind == "ssh":
        config = pinned_config(SSHConfig(host_alias="mesh-a", user="u"), DESTINATION)
        extra: dict[str, Any] = {
            "mesh_host": "mesh-a", "remote_dir": f"/home/u/{REMOTE_DIR_SUFFIX}",
            "ssh_destination": dict(DESTINATION),
        }
    else:
        config = SSHConfig(host_alias="cs.box", user="vscode")
        extra = {"codespace": "cs-foo"}
    return endpoint_from_ssh_config(
        config, 4242, 0, kind=kind, reverse_forwards=["4100:127.0.0.1:4100"], extra=extra,
    )


def _rendered(caplog: pytest.LogCaptureFixture) -> str:
    parts: list[str] = []
    for record in caplog.records:
        parts.append(record.getMessage())
        if record.exc_info and record.exc_info[1] is not None:
            parts.append("".join(traceback.format_exception(record.exc_info[1])))
    return "\n".join(parts)


def _assert_type_only(caplog: pytest.LogCaptureFixture, redact: bool) -> str:
    rendered = _rendered(caplog)
    assert "ConnectionError" in rendered
    assert (SECRET in rendered) is not redact
    if redact:
        assert HOST not in rendered
        assert not any(entry.exc_info for entry in caplog.records)
    return rendered


@pytest.mark.parametrize(("kind", "redact"), [("ssh", True), ("codespace", False)])
def test_endpoint_rebuilt_forward_and_relays_redact_only_for_mesh(
    kind: str, redact: bool,
) -> None:
    endpoint = _endpoint(kind)
    forward = endpoints_mod.forward_from_endpoint(endpoint)
    relays = endpoints_mod.relay_forwards_from_endpoint(endpoint)

    assert getattr(forward, "_redact") is redact
    assert relays and all(getattr(relay, "_redact") is redact for relay in relays)


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "redact"), [("ssh", True), ("codespace", False)])
async def test_reattach_forward_failure_logs_only_the_type_for_mesh(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, kind: str, redact: bool,
) -> None:
    class _Failing:
        async def establish(self) -> int:
            raise ConnectionError(f"ssh said {SECRET}")

        async def cancel(self) -> None:
            return None

    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.forward_from_endpoint", lambda _e: _Failing(),
    )
    caplog.set_level(logging.DEBUG)
    record = SimpleNamespace(session_id="s1", boundary=kind, endpoint=_endpoint(kind), port=0)

    with pytest.raises(ConnectionError):
        await session_manager._ensure_forward(record)

    _assert_type_only(caplog, redact)


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "redact"), [("ssh", True), ("codespace", False)])
async def test_failed_relay_start_logs_stay_value_free_only_for_mesh(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, kind: str, redact: bool,
) -> None:
    async def spawn(*_args: Any, **_kwargs: Any) -> _Proc:
        return _Proc()

    async def settled(_self: SupervisedRelayForward, _proc: Any) -> _SettleResult:
        return _SettleResult(False, f"Warning: remote port forwarding failed {SECRET}", True)

    async def no_wait(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("agent_bridge.relay_state.get_live_relay_port", lambda: 9857)
    monkeypatch.setattr(relay_mod, "create_ssh_subprocess", spawn)
    monkeypatch.setattr(relay_mod, "process_identity", lambda pid: f"id-{pid}")
    monkeypatch.setattr(SupervisedRelayForward, "_wait_settled", settled)
    monkeypatch.setattr(SupervisedRelayForward, "_terminate", no_wait)
    monkeypatch.setattr(SupervisedRelayForward, "_sleep", no_wait)
    caplog.set_level(logging.DEBUG)
    endpoint = _endpoint(kind)
    if kind == "ssh":
        endpoint = validate_mesh_endpoint(endpoint)

    # A relay that never comes up stays non-fatal (auth-light) either way.
    await session_manager._replace_relays_from_endpoint("s1", endpoint)

    assert "s1" not in session_manager._relays
    assert "stage=start" in _assert_type_only(caplog, redact)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("boundary", "kind", "redact"),
    [("ssh", "ssh", True), ("codespace", "codespace", False), ("container", "ssh", True)],
)
async def test_failed_reattach_logs_only_the_type_for_mesh(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, boundary: str, kind: str, redact: bool,
) -> None:
    # Either marker classifies the record as mesh, so a record whose boundary
    # disagrees with its ``ssh`` endpoint still logs only the type.
    monkeypatch.setattr(session_manager, "_ensure_forward", AsyncMock())
    monkeypatch.setattr(
        "agent_remote_driver.session_host.client.SessionHostClient.connect",
        AsyncMock(side_effect=ConnectionError(f"ssh said {SECRET} via {HOST}")),
    )
    caplog.set_level(logging.DEBUG)
    session = Session("s1", "one", SpawnTarget(type="command"), "local")
    session.acp_session_id = "acp-1"
    record = SimpleNamespace(
        session_id="s1", boundary=boundary, endpoint=_endpoint(kind), port=1234,
        host_pid=111, child_pid=222, nonce="nonce",
    )

    attached = await session_manager._reattach_one(record, session, new_status=session.status)

    assert attached is False
    _assert_type_only(caplog, redact)


class _ProbeProc:
    pid = 4343
    returncode: int | None = None

    async def communicate(self) -> tuple[bytes, bytes]:
        raise ConnectionError(f"proxy said {SECRET} via {HOST}")


class _StartedRelay:
    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


def _chain_text(exc: BaseException) -> str:
    return "".join(traceback.format_exception(exc))


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "redact"), [("ssh", True), ("codespace", False)])
async def test_relay_serving_probes_launch_and_fail_value_free_only_for_mesh(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, kind: str, redact: bool,
) -> None:
    launches: list[dict[str, Any]] = []
    callbacks: list[Any] = []

    async def spawn(*_args: Any, **kwargs: Any) -> _ProbeProc:
        launches.append(kwargs)
        return _ProbeProc()

    async def failed_cleanup(_proc: Any) -> None:
        raise RuntimeError(f"cleanup said {SECRET}")

    def relays(_endpoint: Any, **kwargs: Any) -> list[_StartedRelay]:
        callbacks.append(kwargs["serving_probe_for_port"])
        return [_StartedRelay()]

    monkeypatch.setattr("agent_bridge.relay_state.get_live_relay_port", lambda: 9857)
    monkeypatch.setattr(endpoints_mod, "create_ssh_subprocess", spawn)
    monkeypatch.setattr(endpoints_mod, "terminate_ssh_process_tree", failed_cleanup)
    monkeypatch.setattr(endpoints_mod, "relay_forwards_from_endpoint", relays)
    monkeypatch.setattr(session_manager._timeouts, "session_host_ready", 0.05)
    caplog.set_level(logging.DEBUG)
    endpoint = _endpoint(kind)
    if kind == "ssh":
        endpoint = validate_mesh_endpoint(endpoint)

    # The strict readiness probe fails; its whole chain stays value-free.
    with pytest.raises(endpoints_mod.CredentialRelayReadinessError) as raised:
        await session_manager._replace_relays_from_endpoint(
            "s1", endpoint, require_ready=True,
        )
    # The supervisor's fail-open serving callback treats a failure as serving.
    assert await callbacks[0](4100)() is True

    assert launches
    assert all((kw.get("redact_diagnostics") is True) is redact for kw in launches)
    chain = _chain_text(raised.value)
    rendered = _rendered(caplog)
    assert "SSH probe cleanup failed" in rendered
    for text in (chain, rendered):
        assert (SECRET in text) is not redact
    if redact:
        assert HOST not in chain + rendered
        assert "RuntimeError" in rendered
        assert not any(entry.exc_info for entry in caplog.records)


@pytest.mark.asyncio
async def test_a_strict_mesh_serving_probe_failure_carries_no_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def spawn(*_args: Any, **_kwargs: Any) -> _ProbeProc:
        return _ProbeProc()

    async def cleanup(_proc: Any) -> None:
        return None

    monkeypatch.setattr(endpoints_mod, "create_ssh_subprocess", spawn)
    monkeypatch.setattr(endpoints_mod, "terminate_ssh_process_tree", cleanup)
    probe = endpoints_mod.endpoint_serving_probe_factory(
        validate_mesh_endpoint(_endpoint("ssh")), fail_open=False, timeout=1.0,
    )(4100)

    with pytest.raises(RedactedSSHConnectionError) as raised:
        await probe()

    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert SECRET not in _chain_text(raised.value)
    assert HOST not in _chain_text(raised.value)
