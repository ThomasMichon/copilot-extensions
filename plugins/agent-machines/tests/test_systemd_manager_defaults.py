"""Independent manager-property inputs, not unit-derived or native qualification."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
import os
from pathlib import Path
import sys
from typing import cast

import pytest

from agent_machines import systemd_manager_defaults as defaults
from agent_machines import systemd_manager_reader as reader
from agent_machines.systemd_process_defaults import ProcessDefaults
from agent_machines.systemd_referenced_reader import FrozenVariant

if sys.platform != "linux":
    pytest.skip("Linux D-Bus dependency is platform selected", allow_module_level=True)

from dbus_fast.aio import MessageBus

from .test_systemd_execution_context import LIMIT_NAMES
from .test_systemd_execution_context import DEFAULTS as EXEC_DEFAULTS
from .test_systemd_cgroup_definition import DEFAULTS as CGROUP_DEFAULTS
from agent_machines.systemd_execution_context import ResourceLimit
from agent_machines.systemd_service_controls import ServiceControlDefaults

PROCESS = ProcessDefaults(12345, 9876, "x86-64", 64, 0x33, 4, 2, 6, 0, 0, (1, 2, 3, 4, 5, 6), 0o022)


def fixture_defaults() -> defaults.ManagerDefaults:
    return defaults.ManagerDefaults(
        PROCESS, ServiceControlDefaults(100_000, 90_000_000, 80_000_000, "stop"),
        replace(
            EXEC_DEFAULTS, umask=0o022, oom_score_adjust=-100, nice=4,
            io_scheduling_priority=6, timer_slack_nsec=60000,
            resource_limits=tuple(
                ResourceLimit(name, 100 + i, 200 + i) for i, name in enumerate(LIMIT_NAMES)
            ),
        ),
        replace(
            CGROUP_DEFAULTS, memory_accounting=False, memory_pressure_threshold_usec=200_000,
        ),
        60_000_000, 10_000_000, 5, "255.4 (fixture)", "+PAM +SECCOMP -APPARMOR", 60000,
    )


def properties() -> dict[str, FrozenVariant]:
    result = {
        "Version": FrozenVariant("s", "255.4 (fixture)"),
        "Features": FrozenVariant("s", "+PAM +SECCOMP -APPARMOR"),
        "Architecture": FrozenVariant("s", "x86-64"),
        "DefaultRestartUSec": FrozenVariant("t", 100_000),
        "DefaultTimeoutStopUSec": FrozenVariant("t", 90_000_000),
        "DefaultTimeoutAbortUSec": FrozenVariant("t", 80_000_000),
        "DefaultOOMPolicy": FrozenVariant("s", "stop"),
        "DefaultOOMScoreAdjust": FrozenVariant("i", -100),
        "TimerSlackNSec": FrozenVariant("t", 60000),
        "DefaultStandardOutput": FrozenVariant("s", "journal"),
        "DefaultStandardError": FrozenVariant("s", "inherit"),
        "DefaultTasksMax": FrozenVariant("t", 12345),
        "DefaultMemoryPressureWatch": FrozenVariant("s", "auto"),
        "DefaultMemoryPressureThresholdUSec": FrozenVariant("t", 200_000),
        "DefaultTimerAccuracyUSec": FrozenVariant("t", 60_000_000),
        "DefaultStartLimitIntervalUSec": FrozenVariant("t", 10_000_000),
        "DefaultStartLimitBurst": FrozenVariant("u", 5),
        **{
            f"Default{name}Accounting": FrozenVariant("b", index % 2 == 0)
            for index, name in enumerate(("CPU", "IO", "BlockIO", "Memory", "Tasks", "IP"))
        },
        **{
            f"DefaultLimit{name}{suffix}": FrozenVariant("t", index + offset)
            for index, name in enumerate(LIMIT_NAMES)
            for suffix, offset in (("Soft", 100), ("", 200))
        },
    }
    return result


@pytest.fixture
def query(monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, FrozenVariant]], defaults.ManagerDefaults]:
    manager = reader.ManagerObservation(
        Path("/fixture/bus"), os.getuid(), "a" * 32, ":1.5", PROCESS.pid, ("/fixture",), (),
    )
    monkeypatch.setattr(defaults, "read_process_defaults", lambda observed: PROCESS)

    def run(values: dict[str, FrozenVariant]) -> defaults.ManagerDefaults:
        async def read(
            bus: MessageBus, owner: str, path: str, interface: str,
        ) -> tuple[tuple[str, FrozenVariant], ...]:
            assert owner == manager.manager_owner and path == reader._MANAGER_PATH
            assert interface == reader._MANAGER_INTERFACE
            return tuple(values.items())

        monkeypatch.setattr(defaults, "_path_properties", read)
        return asyncio.run(defaults.read_manager_defaults(cast(MessageBus, object()), manager))

    return run


def test_defaults_come_from_manager_and_addressed_process(
    query: Callable[[dict[str, FrozenVariant]], defaults.ManagerDefaults],
) -> None:
    value = query(properties())
    assert value == fixture_defaults()
    assert value.process == PROCESS
    assert value.execution.umask == 0o022
    assert value.execution.oom_score_adjust == -100 and value.execution.nice == 4
    assert value.execution.io_scheduling_priority == 6 and value.execution.timer_slack_nsec == 60000
    assert value.service.timeout_abort_usec == 80_000_000
    assert value.execution.resource_limits[0].soft == 100
    assert value.execution.resource_limits[-1].hard == 215
    assert value.cgroup.cpu_accounting and not value.cgroup.io_accounting
    assert value.start_limit_burst == 5


@pytest.mark.parametrize("mask", [0o002, 0o077])
def test_user_umask_comes_from_addressed_process(
    query: Callable[[dict[str, FrozenVariant]], defaults.ManagerDefaults],
    monkeypatch: pytest.MonkeyPatch, mask: int,
) -> None:
    observed = replace(PROCESS, umask=mask)
    monkeypatch.setattr(defaults, "read_process_defaults", lambda manager: observed)
    value = query(properties())
    assert value.process.umask == mask
    assert value.execution.umask == mask


@pytest.mark.parametrize("raw,expected", [
    (0, 0), (2**31 - 1, 2**31 - 1),
    (2**64 - 2**31, 0), (2**64 + 3_000_000_000 - 2**32, 0), (2**64 - 1, 0),
])
def test_timer_slack_uses_v255_signed_service_getter(
    query: Callable[[dict[str, FrozenVariant]], defaults.ManagerDefaults],
    raw: int, expected: int,
) -> None:
    values = properties()
    values["TimerSlackNSec"] = FrozenVariant("t", raw)
    observed = query(values)
    assert observed.execution.timer_slack_nsec == expected
    assert observed.raw_timer_slack_nsec == raw


@pytest.mark.parametrize("name,value", [
    ("Version", FrozenVariant("s", "256")),
    ("Version", FrozenVariant("s", "2550")),
    ("Features", FrozenVariant("s", "+PAM")),
    ("Features", FrozenVariant("s", "+SECCOMP -SECCOMP")),
    ("Architecture", FrozenVariant("s", "arm64")),
    ("DefaultLimitCPUSoft", FrozenVariant("t", True)),
    ("DefaultStartLimitBurst", FrozenVariant("t", 5)),
    ("DefaultRestartUSec", FrozenVariant("t", -1)),
    ("DefaultOOMScoreAdjust", FrozenVariant("i", 2**31)),
    ("DefaultStandardOutput", FrozenVariant("s", "bad\0mode")),
    ("TimerSlackNSec", FrozenVariant("t", 2**31)),
    ("TimerSlackNSec", FrozenVariant("t", 2**64 - 2**31 - 1)),
])
def test_bad_independent_default_refuses(
    query: Callable[[dict[str, FrozenVariant]], defaults.ManagerDefaults],
    name: str, value: FrozenVariant,
) -> None:
    values = properties()
    values[name] = value
    with pytest.raises(reader.ManagerReadError):
        query(values)


def test_missing_manager_default_is_not_sourced_from_a_unit(
    query: Callable[[dict[str, FrozenVariant]], defaults.ManagerDefaults],
) -> None:
    values = properties()
    del values["DefaultTimerAccuracyUSec"]
    with pytest.raises(reader.ManagerReadError, match="DefaultTimerAccuracyUSec"):
        query(values)
