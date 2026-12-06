"""Mesh SSH forward and relay diagnostics stay out of logs.

A mesh Session Host's ``-L`` forward and credential relay opt in to
ssh-manager's ``redact_diagnostics``: a failed relay start names its stage and
exception type, never raw ssh stderr, the destination or a traceback. A
CodeSpace Host keeps its full diagnostics.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import ssh_manager.relay_channel as relay_mod
from agent_remote_driver.session_host import bundle as bundle_mod
from agent_remote_driver.session_host import protocol as proto
from ssh_manager import SSHConfig
from ssh_manager.relay_channel import SupervisedRelayForward, _SettleResult

from agent_bridge.session_host import endpoints as endpoints_mod
from agent_bridge.session_host import spawner as sp
from agent_bridge.session_host.endpoints import endpoint_from_ssh_config
from agent_bridge.session_host.ssh_destination import pinned_config
from agent_bridge.session_host.ssh_spawner import MeshSshSpawner, _default_forward
from agent_bridge.session_host.ssh_transport import REMOTE_DIR_SUFFIX

SECRET = "sk-SECRETtoken0123456789"
HOST = "secret-mesh-host.example"
MACHINE_ID = "0123456789abcdef0123456789abcdef"
DESTINATION = {"hostname": HOST, "port": "22", "user": "u", "machine_id": MACHINE_ID}
_HOST_SUPPORT = {
    "contract": "agent-remote-driver.session-host",
    "version": 1,
    "protocol_version": proto.PROTOCOL_VERSION,
    "modes": ["headless"],
    "headless_backends": ["native-acp"],
    "transports": ["tcp-frame"],
    "lifetime_policies": ["acp"],
}


class _Proc:
    pid = 4242
    returncode: int | None = 255
    stderr: asyncio.StreamReader | None = None


class _FakeForward:
    instances: list[_FakeForward] = []

    def __init__(self, config: SSHConfig, remote_port: int, **kw: Any) -> None:
        self.kw = kw
        _FakeForward.instances.append(self)

    async def establish(self) -> int:
        return 49555

    async def refresh(self) -> int:
        return 49555

    async def cancel(self) -> None:
        return None


class _Transport:
    def __init__(self, boundary: str) -> None:
        self.boundary = boundary
        self.launched = ""

    async def push_file(self, local_path: str, remote_path: str) -> None:
        return None

    async def path_exists(self, remote_path: str) -> bool:
        return False

    async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
        if command.startswith("python3 -I -S "):
            return 0, json.dumps(_HOST_SUPPORT), ""
        if command.startswith("cat ") or command.startswith("if test -f "):
            return 0, json.dumps({
                "pid": 1, "child_pid": 2, "port": 51000,
                "session_id": self.launched, "nonce": "test-nonce",
            }), ""
        match = re.search(r"--session-id ([A-Za-z0-9_.-]+)", command)
        if match:
            self.launched = match.group(1)
        return 0, "launched", ""

    async def home_dir(self) -> str:
        return "/home/u"

    async def is_running(self) -> bool:
        return True

    def ssh_config(self) -> SSHConfig:
        return SSHConfig(host_alias=HOST, user=f"user-{SECRET}")

    def reverse_forwards(self) -> list[str]:
        return ["9857:127.0.0.1:9857"]

    def endpoint_extra(self) -> dict[str, Any]:
        return {}


class _RedactingSpawner(sp.CodeSpaceSpawner):
    redact_ssh_diagnostics = True


@pytest.fixture(autouse=True)
def _reset_forward() -> None:
    _FakeForward.instances.clear()


def _patch_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    async def spawn(*_args: Any, **_kwargs: Any) -> _Proc:
        return _Proc()

    async def settled(_self: SupervisedRelayForward, _proc: Any) -> _SettleResult:
        return _SettleResult(False, f"Warning: remote port forwarding failed {SECRET}", True)

    async def no_wait(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(sp, "new_nonce", lambda: "test-nonce")
    monkeypatch.setattr(sp, "_resolve_provision_command", lambda *_a: None)
    monkeypatch.setattr(
        bundle_mod, "build_session_host_bundle",
        lambda *_a, **_k: (Path("session-host-abc123.pyz"), "abc123"),
    )
    monkeypatch.setattr("ssh_manager.LocalForward", _FakeForward)
    monkeypatch.setattr("agent_bridge.relay_state.get_live_relay_port", lambda: None)
    monkeypatch.setattr(relay_mod, "create_ssh_subprocess", spawn)
    monkeypatch.setattr(relay_mod, "process_identity", lambda pid: f"id-{pid}")
    monkeypatch.setattr(SupervisedRelayForward, "_wait_settled", settled)
    monkeypatch.setattr(SupervisedRelayForward, "_terminate", no_wait)
    monkeypatch.setattr(SupervisedRelayForward, "_sleep", no_wait)


def _rendered(caplog: pytest.LogCaptureFixture) -> str:
    parts: list[str] = []
    for record in caplog.records:
        parts.append(record.getMessage())
        if record.exc_info and record.exc_info[1] is not None:
            parts.append("".join(traceback.format_exception(record.exc_info[1])))
    return "\n".join(parts)


@pytest.mark.asyncio
@pytest.mark.parametrize("redact", [True, False])
async def test_failed_relay_start_logs_stay_value_free_only_for_mesh(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, redact: bool,
) -> None:
    _patch_spawn(monkeypatch)
    caplog.set_level(logging.DEBUG)
    if redact:
        spawner: sp.CodeSpaceSpawner = _RedactingSpawner(_Transport("ssh"), ready_timeout=5)
    else:
        spawner = sp.CodeSpaceSpawner(_Transport("codespace"), ready_timeout=5)

    spawned = await spawner.spawn(["copilot"], session_id="s")

    # A relay that never comes up stays non-fatal (auth-light) either way.
    assert spawned.local_port == 49555
    assert spawned.relay == []
    # Non-redacting spawners keep the pre-existing LocalForward call shape.
    assert _FakeForward.instances[0].kw == ({"redact_diagnostics": True} if redact else {})
    rendered = _rendered(caplog)
    assert "stage=start" in rendered and "ConnectionError" in rendered
    if redact:
        assert SECRET not in rendered and HOST not in rendered
        assert not any(entry.exc_info for entry in caplog.records)
    else:
        # The CodeSpace path keeps its stderr diagnostics and traceback.
        assert SECRET in rendered


def test_mesh_spawner_and_its_default_forward_opt_in_to_redaction() -> None:
    assert MeshSshSpawner.redact_ssh_diagnostics is True
    assert sp.CodeSpaceSpawner.redact_ssh_diagnostics is False
    forward = _default_forward(SSHConfig(host_alias="h"), 4242)
    assert getattr(forward, "_redact") is True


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

    rendered = _rendered(caplog)
    assert "ConnectionError" in rendered
    assert (SECRET in rendered) is not redact
    if redact:
        assert not any(entry.exc_info for entry in caplog.records)
