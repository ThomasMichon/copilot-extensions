"""Absence requires non-loading messages and complete, stable search evidence."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

if sys.platform != "linux":
    pytest.skip("native Linux account-manager observation", allow_module_level=True)
pytest.importorskip("dbus_next", reason="Linux-only declared D-Bus dependency")
from dbus_next.message import Message
from dbus_next.constants import MessageFlag, MessageType
from dbus_next.signature import Variant

from worktree_manager import automatic_updates_absence as absence
from worktree_manager.automatic_updates_policy import PolicyError


class Bus:
    def __init__(self, path: Path) -> None:
        self.paths = [str(path)]
        self.owner = ":1.42"
        self.account = os.getuid()
        self.loaded: set[str] = set()
        self.error: str | None = None
        self.on_unit: Callable[[str], None] | None = None
        self.calls: list[Message] = []
        self.connected = False
        self.closed = False
        self.waited = False

    async def connect(self) -> Bus:
        self.connected = True
        return self

    async def call(self, request: Message) -> Message:
        self.calls.append(request)
        request.serial = len(self.calls)
        kind, signature = MessageType.METHOD_RETURN, ""
        body: list[Any] = []
        error: str | None = None
        if request.member == "GetNameOwner":
            signature, body = "s", [self.owner]
        elif request.member == "GetConnectionUnixUser":
            signature, body = "u", [self.account]
        elif request.member == "Get":
            assert request.body == ["org.freedesktop.systemd1.Manager", "UnitPath"]
            signature, body = "v", [Variant("as", self.paths)]
        elif request.member == "GetUnit":
            name = request.body[0]
            if self.on_unit is not None:
                self.on_unit(name)
            if name in self.loaded:
                signature, body = "o", ["/org/freedesktop/systemd1/unit/example"]
            else:
                kind, signature, body = MessageType.ERROR, "s", ["not loaded"]
                error = self.error or "org.freedesktop.systemd1.NoSuchUnit"
        else:
            pytest.fail(f"unexpected manager method: {request.member}")
        if error is not None:
            return Message(
                message_type=kind, sender=request.destination, reply_serial=request.serial,
                signature=signature, body=body, error_name=error,
            )
        return Message(
            message_type=kind, sender=request.destination, reply_serial=request.serial,
            signature=signature, body=body,
        )

    def disconnect(self) -> None:
        self.closed = True

    async def wait_for_disconnect(self) -> None:
        self.waited = True


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bus:
    directory = tmp_path / ".config/systemd/user"
    directory.mkdir(parents=True)
    bus = Bus(directory)
    monkeypatch.setattr(absence, "_new_bus", lambda uid: bus)
    return bus


def observe(home: Path) -> list[str]:
    return asyncio.run(absence._observe(home, home / "config"))


def test_absence_uses_exact_non_loading_methods_and_leaves_files_untouched(
    tmp_path: Path, manager: Bus,
) -> None:
    before = list(tmp_path.rglob("*"))
    assert observe(tmp_path) == []
    assert [call.body[0] for call in manager.calls if call.member == "GetUnit"] == [
        "agent-machines-fleet-update-sweep.service",
        "agent-machines-fleet-update-sweep.timer",
        "agent-machines-self-update-sweep.service",
        "agent-machines-self-update-sweep.timer",
    ]
    assert all(call.flags & MessageFlag.NO_AUTOSTART for call in manager.calls)
    assert {call.member for call in manager.calls} == {
        "GetNameOwner", "GetConnectionUnixUser", "Get", "GetUnit",
    }
    assert manager.closed and manager.waited
    assert list(tmp_path.rglob("*")) == before


def test_loaded_self_timer_is_not_inferred_idle_or_absent(
    tmp_path: Path, manager: Bus,
) -> None:
    manager.loaded.add("agent-machines-self-update-sweep.timer")
    assert observe(tmp_path) == [
        "agent-machines-self-update-sweep.timer (loaded; absence is not verified)",
    ]
    assert manager.closed and manager.waited


def test_access_failure_is_not_no_such_unit(tmp_path: Path, manager: Bus) -> None:
    manager.error = "org.freedesktop.DBus.Error.AccessDenied"
    with pytest.raises(PolicyError, match="absence is unknown"):
        observe(tmp_path)
    assert manager.closed and manager.waited


def test_another_account_cannot_supply_absence(tmp_path: Path, manager: Bus) -> None:
    manager.account += 1
    with pytest.raises(PolicyError, match="another account"):
        observe(tmp_path)
    assert not any(call.member == "GetUnit" for call in manager.calls)
    assert manager.closed and manager.waited


@pytest.mark.parametrize("change", ["owner", "paths", "files"])
def test_changed_search_evidence_refuses_instead_of_reporting_absence(
    tmp_path: Path, manager: Bus, change: str,
) -> None:
    def mutate(name: str) -> None:
        manager.on_unit = None
        if change == "owner":
            manager.owner = ":1.99"
        elif change == "paths":
            manager.paths = [str(tmp_path / "different")]
        else:
            (tmp_path / ".config/systemd/user" / name).write_text("changed", encoding="utf-8")

    manager.on_unit = mutate
    with pytest.raises(PolicyError, match="changed"):
        observe(tmp_path)
    assert manager.closed and manager.waited


@pytest.mark.parametrize("shape", ["stored", "drop-in", "activation", "alias"])
def test_local_legacy_artifacts_block_without_starting_a_manager_connection(
    tmp_path: Path, manager: Bus, shape: str,
) -> None:
    directory = tmp_path / ".config/systemd/user"
    name = "agent-machines-fleet-update-sweep.timer"
    if shape == "stored":
        path = directory / name
        path.write_text("owned timer", encoding="utf-8")
    elif shape == "drop-in":
        path = directory / (name + ".d")
        path.mkdir()
    else:
        path = directory / "other.timer"
        if shape == "activation":
            path = directory / "timers.target.wants" / name
            path.parent.mkdir()
        path.symlink_to("../" + name)
    assert str(path) in observe(tmp_path)
    assert not manager.connected


def test_manager_search_path_shadow_is_not_hidden_by_empty_home(
    tmp_path: Path, manager: Bus,
) -> None:
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    artifact = shadow / "agent-machines-self-update-sweep.service"
    artifact.write_text("legacy service", encoding="utf-8")
    manager.paths.append(str(shadow))
    assert observe(tmp_path) == [str(artifact)]
    assert manager.closed and manager.waited


def test_dangling_configuration_ancestor_is_unknown_not_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".config").symlink_to(tmp_path / "unavailable", target_is_directory=True)
    monkeypatch.setattr(
        absence, "_new_bus", lambda uid: pytest.fail("unavailable files need no bus query"),
    )
    with pytest.raises(OSError):
        observe(tmp_path)


def test_explicit_bus_does_not_inherit_ambient_session_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dbus_next.aio import message_bus
    calls: list[dict[str, Any]] = []
    sentinel = object()

    def create(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return sentinel

    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/unrelated")
    monkeypatch.setattr(message_bus, "MessageBus", create)
    assert absence._new_bus(1234) is sentinel
    assert calls[0]["bus_address"] == "unix:path=/run/user/1234/bus"
    assert calls[0]["negotiate_unix_fd"] is False


def test_private_parser_refuses_unknown_syntax_before_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        absence, "_new_bus", lambda uid: pytest.fail("syntax must not reach the manager"),
    )
    with pytest.raises(SystemExit) as raised:
        absence.main(["--home", str(tmp_path), "--config", str(tmp_path), "--mutate"])
    assert raised.value.code == 2


def test_real_helper_json_round_trips_into_the_enrollment_consumer(
    tmp_path: Path, manager: Bus, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payloads: list[dict[str, Any]] = []

    def exchange(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        code = absence.main(argv[-4:])
        captured = capsys.readouterr()
        payloads.append(json.loads(captured.out))
        return subprocess.CompletedProcess(argv, code, captured.out, captured.err)

    monkeypatch.setattr(absence, "run_caller_owned", exchange)
    assert absence.read_linux_absence(tmp_path, tmp_path / "config") == []
    assert len(payloads) == 1 and payloads[0]["blockers"] == []
    assert manager.closed and manager.waited
