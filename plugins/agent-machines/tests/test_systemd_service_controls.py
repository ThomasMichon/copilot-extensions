"""Pure Service-control controls, not native systemd or whole-Service acceptance."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path, PurePosixPath
from types import ModuleType, SimpleNamespace
from typing import cast

import pytest

from agent_machines import fleet_update_tasks, self_update_tasks
from agent_machines.legacy_fleet_definitions import historical_manager_parts
from agent_machines.scheduler_retirement import owned_linux_service_bodies
from agent_machines.systemd_referenced_reader import FrozenValue, FrozenVariant
from agent_machines.systemd_service_controls import (
    ServiceControlDefaults,
    service_control_properties_match,
)

HOME = PurePosixPath("/example/home with spaces")
ARGV = ("/example/command", "update", "--auto")
DEFAULTS = ServiceControlDefaults(125_000, 91_000_000, 12_000_000, "stop")
INFINITY = 0xFFFFFFFFFFFFFFFF


def command(argv: tuple[str, ...] = ARGV, *, extended: bool = False) -> FrozenVariant:
    return FrozenVariant(
        "a(sasasttttuii)" if extended else "a(sasbttttuii)",
        ((argv[0], argv, () if extended else False, 0, 0, 0, 0, 0, 0, 0),),
    )


def properties(
    argv: tuple[str, ...] = ARGV, defaults: ServiceControlDefaults = DEFAULTS,
) -> dict[str, FrozenVariant]:
    result = {
        "Type": FrozenVariant("s", "oneshot"),
        "ExitType": FrozenVariant("s", "main"),
        "Restart": FrozenVariant("s", "no"),
        "RestartMode": FrozenVariant("s", "normal"),
        "PIDFile": FrozenVariant("s", ""),
        "NotifyAccess": FrozenVariant("s", "none"),
        "RestartUSec": FrozenVariant("t", defaults.restart_usec),
        "RestartSteps": FrozenVariant("u", 0),
        "RestartMaxDelayUSec": FrozenVariant("t", INFINITY),
        "RestartUSecNext": FrozenVariant("t", defaults.restart_usec),
        "TimeoutStartUSec": FrozenVariant("t", INFINITY),
        "TimeoutStopUSec": FrozenVariant("t", defaults.timeout_stop_usec),
        "TimeoutAbortUSec": FrozenVariant("t", defaults.timeout_abort_usec),
        "TimeoutStartFailureMode": FrozenVariant("s", "terminate"),
        "TimeoutStopFailureMode": FrozenVariant("s", "terminate"),
        "RuntimeMaxUSec": FrozenVariant("t", INFINITY),
        "RuntimeRandomizedExtraUSec": FrozenVariant("t", 0),
        "WatchdogUSec": FrozenVariant("t", 0),
        "WatchdogTimestamp": FrozenVariant("t", 0),
        "WatchdogTimestampMonotonic": FrozenVariant("t", 0),
        "RootDirectoryStartOnly": FrozenVariant("b", False),
        "RemainAfterExit": FrozenVariant("b", False),
        "GuessMainPID": FrozenVariant("b", True),
        "RestartPreventExitStatus": FrozenVariant("(aiai)", ((), ())),
        "RestartForceExitStatus": FrozenVariant("(aiai)", ((), ())),
        "SuccessExitStatus": FrozenVariant("(aiai)", ((), ())),
        "MainPID": FrozenVariant("u", 0),
        "ControlPID": FrozenVariant("u", 0),
        "BusName": FrozenVariant("s", ""),
        "FileDescriptorStoreMax": FrozenVariant("u", 0),
        "NFileDescriptorStore": FrozenVariant("u", 0),
        "FileDescriptorStorePreserve": FrozenVariant("s", "restart"),
        "StatusText": FrozenVariant("s", ""),
        "StatusErrno": FrozenVariant("i", 0),
        "Result": FrozenVariant("s", "success"),
        "ReloadResult": FrozenVariant("s", "success"),
        "CleanResult": FrozenVariant("s", "success"),
        "USBFunctionDescriptors": FrozenVariant("s", ""),
        "USBFunctionStrings": FrozenVariant("s", ""),
        "UID": FrozenVariant("u", 0xFFFFFFFF),
        "GID": FrozenVariant("u", 0xFFFFFFFF),
        "NRestarts": FrozenVariant("u", 0),
        "OOMPolicy": FrozenVariant("s", defaults.oom_policy),
        "OpenFile": FrozenVariant("a(sst)", ()),
        "ReloadSignal": FrozenVariant("i", 1),
        "ExecMainStartTimestamp": FrozenVariant("t", 0),
        "ExecMainStartTimestampMonotonic": FrozenVariant("t", 0),
        "ExecMainExitTimestamp": FrozenVariant("t", 0),
        "ExecMainExitTimestampMonotonic": FrozenVariant("t", 0),
        "ExecMainPID": FrozenVariant("u", 0),
        "ExecMainCode": FrozenVariant("i", 0),
        "ExecMainStatus": FrozenVariant("i", 0),
        "KillMode": FrozenVariant("s", "control-group"),
        "KillSignal": FrozenVariant("i", 15),
        "RestartKillSignal": FrozenVariant("i", 15),
        "FinalKillSignal": FrozenVariant("i", 9),
        "SendSIGKILL": FrozenVariant("b", True),
        "SendSIGHUP": FrozenVariant("b", False),
        "WatchdogSignal": FrozenVariant("i", 6),
    }
    for phase in (
        "ExecCondition", "ExecStartPre", "ExecStart", "ExecStartPost",
        "ExecReload", "ExecStop", "ExecStopPost",
    ):
        for extended in (False, True):
            variant = command(argv, extended=extended)
            result[phase + ("Ex" if extended else "")] = (
                variant if phase == "ExecStart" else FrozenVariant(variant.signature, ())
            )
    return result


def matches(
    values: dict[str, FrozenVariant], *, argv: tuple[str, ...] = ARGV,
    defaults: ServiceControlDefaults = DEFAULTS,
) -> bool:
    return service_control_properties_match(
        tuple(values.items()), expected_argv=argv, defaults=defaults,
    )


@pytest.mark.parametrize(("kind", "tasks"), [("self", self_update_tasks), ("fleet", fleet_update_tasks)])
def test_current_and_every_historical_command_helper(
    kind: str, tasks: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="linux"))
    for tier in tasks.TIER_SPECS:
        machine = 'quoted "node" \\path' if kind == "self" else None
        current = tuple(
            tasks._task_command_parts(tier, home=HOME, machine=machine)
            if kind == "self" else tasks._task_command_parts(tier, home=HOME)
        )
        candidates = [current]
        if kind == "fleet":
            candidates.extend(
                tuple(historical_manager_parts(
                    tasks, home=cast(Path, HOME), marked=marked, automatic=automatic,
                ))
                for marked, automatic in ((False, False), (True, False), (False, True))
            )
        for body in owned_linux_service_bodies(
            kind, tasks, tier, home=cast(Path, HOME), machine=machine,
        ):
            start = next(line[10:] for line in body.splitlines() if line.startswith("ExecStart="))
            argv = next(
                parts for parts in candidates
                if " ".join(tasks._systemd_quote(part) for part in parts) == start
            )
            assert matches(properties(argv), argv=argv)


@pytest.mark.parametrize("policy", ["continue", "stop", "kill"])
def test_effective_manager_defaults_are_inputs_not_universal_constants(policy: str) -> None:
    defaults = ServiceControlDefaults(0, INFINITY, 23, policy)
    values = properties(defaults=defaults)
    assert matches(values, defaults=defaults)
    assert not matches(values)


def test_observations_do_not_claim_the_service_is_inactive() -> None:
    values = properties()
    values.update({
        "MainPID": FrozenVariant("u", 123),
        "ControlPID": FrozenVariant("u", 124),
        "NRestarts": FrozenVariant("u", 8),
        "StatusText": FrozenVariant("s", "still running"),
        "StatusErrno": FrozenVariant("i", -5),
        "Result": FrozenVariant("s", "signal"),
        "ExecMainPID": FrozenVariant("u", 122),
        "ExecMainCode": FrozenVariant("i", 2),
        "ExecMainStatus": FrozenVariant("i", 15),
        "ExecMainStartTimestamp": FrozenVariant("t", 123456),
    })
    for extended in (False, True):
        values["ExecStart" + ("Ex" if extended else "")] = FrozenVariant(
            "a(sasasttttuii)" if extended else "a(sasbttttuii)",
            ((ARGV[0], ARGV, () if extended else False, 100, 90, 150, 140, 123, 2, 15),),
        )
    assert matches(values)


def test_watchdog_initial_sentinel_is_not_a_configured_interval() -> None:
    values = properties()
    values["WatchdogUSec"] = FrozenVariant("t", INFINITY)
    assert matches(values)
    values["WatchdogUSec"] = FrozenVariant("t", True)
    assert not matches(values)


@pytest.mark.parametrize(("name", "replacement"), [
    ("Type", FrozenVariant("s", "simple")),
    ("ExitType", FrozenVariant("s", "cgroup")),
    ("Restart", FrozenVariant("s", "always")),
    ("RestartMode", FrozenVariant("s", "direct")),
    ("PIDFile", FrozenVariant("s", "/example/foreign.pid")),
    ("NotifyAccess", FrozenVariant("s", "all")),
    ("RestartUSec", FrozenVariant("t", 1)),
    ("RestartSteps", FrozenVariant("u", 4)),
    ("RestartMaxDelayUSec", FrozenVariant("t", 10000000)),
    ("RestartUSecNext", FrozenVariant("t", 1)),
    ("TimeoutStartUSec", FrozenVariant("t", 90000000)),
    ("TimeoutStopUSec", FrozenVariant("t", 1)),
    ("TimeoutAbortUSec", FrozenVariant("t", 1)),
    ("TimeoutStartFailureMode", FrozenVariant("s", "kill")),
    ("TimeoutStopFailureMode", FrozenVariant("s", "abort")),
    ("RuntimeMaxUSec", FrozenVariant("t", 1)),
    ("RuntimeRandomizedExtraUSec", FrozenVariant("t", 1)),
    ("WatchdogUSec", FrozenVariant("t", 1)),
    ("RootDirectoryStartOnly", FrozenVariant("b", True)),
    ("RemainAfterExit", FrozenVariant("b", True)),
    ("GuessMainPID", FrozenVariant("b", False)),
    ("RestartPreventExitStatus", FrozenVariant("(aiai)", ((1,), ()))),
    ("RestartForceExitStatus", FrozenVariant("(aiai)", ((), (15,)))),
    ("SuccessExitStatus", FrozenVariant("(aiai)", ((1,), ()))),
    ("BusName", FrozenVariant("s", "org.example.Foreign")),
    ("FileDescriptorStoreMax", FrozenVariant("u", 1)),
    ("FileDescriptorStorePreserve", FrozenVariant("s", "yes")),
    ("USBFunctionDescriptors", FrozenVariant("s", "/example/descriptors")),
    ("USBFunctionStrings", FrozenVariant("s", "/example/strings")),
    ("OOMPolicy", FrozenVariant("s", "kill")),
    ("OpenFile", FrozenVariant("a(sst)", (("/example/file", "file", 0),))),
    ("ReloadSignal", FrozenVariant("i", 15)),
    ("KillMode", FrozenVariant("s", "process")),
    ("KillSignal", FrozenVariant("i", 9)),
    ("RestartKillSignal", FrozenVariant("i", 9)),
    ("FinalKillSignal", FrozenVariant("i", 15)),
    ("SendSIGKILL", FrozenVariant("b", False)),
    ("SendSIGHUP", FrozenVariant("b", True)),
    ("WatchdogSignal", FrozenVariant("i", 15)),
])
def test_foreign_cached_controls_refuse(name: str, replacement: FrozenVariant) -> None:
    values = properties()
    values[name] = replacement
    assert not matches(values)


@pytest.mark.parametrize("phase", [
    "ExecCondition", "ExecStartPre", "ExecStartPost", "ExecReload", "ExecStop", "ExecStopPost",
])
@pytest.mark.parametrize("extended", [False, True])
def test_all_other_command_phases_must_be_empty(phase: str, extended: bool) -> None:
    values = properties()
    values[phase + ("Ex" if extended else "")] = command(extended=extended)
    assert not matches(values)


@pytest.mark.parametrize(("index", "replacement"), [
    (0, "/example/foreign"),
    (1, (ARGV[0], "foreign")),
    (2, True),
    (3, True),
    (4, -1),
    (5, 2**64),
    (6, "0"),
    (7, 2**32),
    (8, 2**31),
    (9, False),
])
@pytest.mark.parametrize("extended", [False, True])
def test_command_configuration_flags_and_status_types(index: int, replacement: FrozenValue, extended: bool) -> None:
    values = properties()
    name = "ExecStartEx" if extended else "ExecStart"
    variant = values[name]
    assert isinstance(variant.value, tuple) and isinstance(variant.value[0], tuple)
    row = list(variant.value[0])
    row[index] = ("ignore-failure",) if extended and index == 2 else replacement
    values[name] = FrozenVariant(variant.signature, (tuple(row),))
    assert not matches(values)


@pytest.mark.parametrize(("name", "replacement"), [
    ("ExecStart", FrozenVariant("a(sasbttttuii)", ())),
    ("ExecStart", FrozenVariant("a(sasbttttuii)", ((ARGV[0],),))),
    ("ExecStartEx", FrozenVariant("a(sasbttttuii)", ())),
    ("Type", FrozenVariant("o", "oneshot")),
    ("RemainAfterExit", FrozenVariant("b", 0)),
    ("RestartSteps", FrozenVariant("u", False)),
    ("MainPID", FrozenVariant("u", True)),
    ("UID", FrozenVariant("u", -1)),
    ("NRestarts", FrozenVariant("u", 2**32)),
    ("StatusErrno", FrozenVariant("i", -(2**31) - 1)),
    ("StatusText", FrozenVariant("s", "bad\0text")),
    ("ExecMainStartTimestamp", FrozenVariant("t", 2**64)),
    ("Result", FrozenVariant("u", 0)),
])
def test_malformed_property_values_refuse(name: str, replacement: FrozenVariant) -> None:
    values = properties()
    values[name] = replacement
    assert not matches(values)


@pytest.mark.parametrize("mutation", ["missing", "extra", "duplicate", "not-variant", "two-starts"])
def test_incomplete_or_ambiguous_projection_refuses(mutation: str) -> None:
    values = properties()
    if mutation == "missing":
        del values["ExecStopEx"]
    elif mutation == "extra":
        values["Environment"] = FrozenVariant("as", ())
    elif mutation == "not-variant":
        values["Type"] = cast(FrozenVariant, "oneshot")
    elif mutation == "two-starts":
        variant = values["ExecStart"]
        assert isinstance(variant.value, tuple)
        values["ExecStart"] = FrozenVariant(variant.signature, variant.value * 2)
    pairs = tuple(values.items())
    if mutation == "duplicate":
        pairs += (pairs[0],)
    assert not service_control_properties_match(pairs, expected_argv=ARGV, defaults=DEFAULTS)


@pytest.mark.parametrize("argv", [
    (), ("relative",), ("/example/../command",), ("//example/command",),
    ("/example/command", "$NAME"), ("/example/command", "%h"),
    ("/example/command", ";"), ("/example/command", "bad\nvalue"),
])
def test_unresolved_or_unsupported_canonical_command_refuses(argv: tuple[str, ...]) -> None:
    assert not matches(properties(argv or ARGV), argv=argv)


@pytest.mark.parametrize("defaults", [
    replace(DEFAULTS, restart_usec=-1), replace(DEFAULTS, restart_usec=True),
    replace(DEFAULTS, timeout_stop_usec=2**64),
    replace(DEFAULTS, timeout_abort_usec=-1), replace(DEFAULTS, oom_policy="unknown"),
])
def test_invalid_manager_defaults_refuse(defaults: ServiceControlDefaults) -> None:
    assert not matches(properties(), defaults=defaults)
