"""Synthetic common Unit controls, not native systemd qualification."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import cast

import pytest

from agent_machines import fleet_update_tasks, self_update_tasks
from agent_machines.scheduler_retirement import owned_linux_service_bodies
from agent_machines.systemd_referenced_reader import FrozenValue, FrozenVariant
from agent_machines.systemd_unit_definition import unit_properties_match_rendered

HOME = PurePosixPath("/example/home")
NAME = "example.service"
DIRECTORY = str(HOME / ".agent-machines")
DESCRIPTION = "Canonical scheduler"
BODY = (
    f"[Unit]\nDescription={DESCRIPTION}\n\n[Service]\n"
    f"Type=oneshot\nWorkingDirectory={DIRECTORY}\nExecStart=/example/command\n"
)
INTERVAL = 10_000_000
BURST = 5


def properties(
    *, name: str = NAME, description: str = DESCRIPTION, directory: str = DIRECTORY,
) -> dict[str, FrozenVariant]:
    """Supply a synthetic complete systemd 255 common interface."""
    service = name.endswith(".service")
    peer = name.rsplit(".", 1)[0] + (".timer" if service else ".service")
    result = {
        key: FrozenVariant("as", ())
        for key in (
            "Requisite", "Wants", "BindsTo", "PartOf", "Upholds", "RequiredBy",
            "RequisiteOf", "BoundBy", "UpheldBy", "ConsistsOf", "ConflictedBy",
            "OnSuccess", "OnSuccessOf", "OnFailure", "OnFailureOf", "PropagatesReloadTo",
            "ReloadPropagatedFrom", "PropagatesStopTo", "StopPropagatedFrom",
            "JoinsNamespaceOf", "SliceOf", "DropInPaths", "Documentation",
            "CanClean", "Markers", "Refs", "WantedBy",
        )
    }
    result.update({
        key: FrozenVariant("b", False)
        for key in (
            "StopWhenUnneeded", "RefuseManualStart", "RefuseManualStop",
            "AllowIsolate", "SurviveFinalKillSignal", "IgnoreOnIsolate",
            "Transient", "Perpetual", "CanReload", "CanIsolate", "CanFreeze",
            "NeedDaemonReload", "ConditionResult", "AssertResult",
        )
    })
    result.update({
        key: FrozenVariant("s", "")
        for key in (
            "Following", "SourcePath", "JobTimeoutRebootArgument", "RebootArgument",
            "AccessSELinuxContext",
        )
    })
    result.update({
        key: FrozenVariant("t", 0)
        for base in (
            "StateChangeTimestamp", "InactiveExitTimestamp", "ActiveEnterTimestamp",
            "ActiveExitTimestamp", "InactiveEnterTimestamp", "ConditionTimestamp", "AssertTimestamp",
        )
        for key in (base, base + "Monotonic")
    })
    result.update({
        "Id": FrozenVariant("s", name),
        "Names": FrozenVariant("as", (name,)),
        "Description": FrozenVariant("s", description),
        "LoadState": FrozenVariant("s", "loaded"),
        "ActiveState": FrozenVariant("s", "inactive"),
        "FreezerState": FrozenVariant("s", "running"),
        "SubState": FrozenVariant("s", "dead"),
        "FragmentPath": FrozenVariant("s", f"/example/units/{name}"),
        "UnitFileState": FrozenVariant("s", "static" if service else "disabled"),
        "UnitFilePreset": FrozenVariant("s", "enabled"),
        "CanStart": FrozenVariant("b", True),
        "CanStop": FrozenVariant("b", True),
        "Job": FrozenVariant("(uo)", (0, "/")),
        "DefaultDependencies": FrozenVariant("b", True),
        "OnSuccessJobMode": FrozenVariant("s", "fail"),
        "OnFailureJobMode": FrozenVariant("s", "replace"),
        "JobTimeoutUSec": FrozenVariant("t", 0xFFFFFFFFFFFFFFFF),
        "JobRunningTimeoutUSec": FrozenVariant("t", 0xFFFFFFFFFFFFFFFF),
        "JobTimeoutAction": FrozenVariant("s", "none"),
        "Conditions": FrozenVariant("a(sbbsi)", ()),
        "Asserts": FrozenVariant("a(sbbsi)", ()),
        "LoadError": FrozenVariant("(ss)", ("", "")),
        "StartLimitIntervalUSec": FrozenVariant("t", INTERVAL),
        "StartLimitBurst": FrozenVariant("u", BURST),
        "StartLimitAction": FrozenVariant("s", "none"),
        "FailureAction": FrozenVariant("s", "none"),
        "FailureActionExitStatus": FrozenVariant("i", -1),
        "SuccessAction": FrozenVariant("s", "none"),
        "SuccessActionExitStatus": FrozenVariant("i", -1),
        "InvocationID": FrozenVariant("ay", b""),
        "CollectMode": FrozenVariant("s", "inactive"),
        "ActivationDetails": FrozenVariant("a(ss)", ()),
        "Requires": FrozenVariant("as", ("app.slice", "basic.target") if service else ()),
        "Conflicts": FrozenVariant("as", ("shutdown.target",)),
        "Before": FrozenVariant(
            "as", ("shutdown.target",) if service else (peer, "shutdown.target", "timers.target"),
        ),
        "After": FrozenVariant("as", (peer, "app.slice", "basic.target") if service else ()),
        "RequiresMountsFor": FrozenVariant("as", (directory,) if service else ()),
        "Triggers": FrozenVariant("as", () if service else (peer,)),
        "TriggeredBy": FrozenVariant("as", (peer,) if service else ()),
    })
    return result


def matches(values: dict[str, FrozenVariant], *, body: str = BODY, name: str = NAME) -> bool:
    return unit_properties_match_rendered(
        tuple(values.items()), unit_name=name, rendered_unit=body,
        fragment_path=f"/example/units/{name}",
        default_start_limit_interval_usec=INTERVAL, default_start_limit_burst=BURST,
    )


@pytest.mark.parametrize("tasks", [self_update_tasks, fleet_update_tasks])
def test_current_canonical_service_and_timer_renderers(tasks: ModuleType) -> None:
    for tier, spec in tasks.TIER_SPECS.items():
        for suffix in ("service", "timer"):
            service = suffix == "service"
            name = spec.task_name + "." + suffix
            body = (
                tasks.render_linux_service_unit(tier, home=HOME)
                if service else tasks.render_linux_timer_unit(tier)
            )
            values = properties(
                name=name, description=tasks.task_description(tier),
                directory=tasks.task_working_directory(HOME),
            )
            assert matches(values, body=body, name=name)


@pytest.mark.parametrize(("kind", "tasks"), [("self", self_update_tasks), ("fleet", fleet_update_tasks)])
def test_every_supported_historical_service_body(kind: str, tasks: ModuleType) -> None:
    for tier, spec in tasks.TIER_SPECS.items():
        name = spec.task_name + ".service"
        for body in owned_linux_service_bodies(kind, tasks, tier, home=cast(Path, HOME)):
            description = next(
                line.removeprefix("Description=")
                for line in body.splitlines() if line.startswith("Description=")
            )
            values = properties(
                name=name, description=description, directory=tasks.task_working_directory(HOME),
            )
            assert matches(values, body=body, name=name)


def test_timer_enrollment_is_not_confused_with_foreign_dependencies() -> None:
    name = "example.timer"
    body = f"[Unit]\nDescription={DESCRIPTION}\n\n[Timer]\nPersistent=true\n"
    values = properties(name=name)
    assert matches(values, body=body, name=name)
    values["WantedBy"] = FrozenVariant("as", ("timers.target",))
    assert matches(values, body=body, name=name)
    values["WantedBy"] = FrozenVariant("as", ("timers.target", "foreign.target"))
    assert not matches(values, body=body, name=name)


@pytest.mark.parametrize(("name", "replacement"), [
    ("Id", FrozenVariant("s", "foreign.service")),
    ("Names", FrozenVariant("as", (NAME, "alias.service"))),
    ("Following", FrozenVariant("s", "foreign.service")),
    ("Description", FrozenVariant("s", "Foreign scheduler")),
    ("LoadState", FrozenVariant("s", "not-found")),
    ("FragmentPath", FrozenVariant("s", "/foreign/example.service")),
    ("SourcePath", FrozenVariant("s", "/example/generator")),
    ("DropInPaths", FrozenVariant("as", ("/example/override.conf",))),
    ("Documentation", FrozenVariant("as", ("https://example.com",))),
    ("DefaultDependencies", FrozenVariant("b", False)),
    ("OnSuccessJobMode", FrozenVariant("s", "replace")),
    ("OnFailureJobMode", FrozenVariant("s", "fail")),
    ("JobTimeoutUSec", FrozenVariant("t", 1)),
    ("JobRunningTimeoutUSec", FrozenVariant("t", 1)),
    ("JobTimeoutAction", FrozenVariant("s", "exit")),
    ("JobTimeoutRebootArgument", FrozenVariant("s", "foreign")),
    ("Conditions", FrozenVariant("a(sbbsi)", (("ConditionPathExists", False, False, "/x", 0),))),
    ("Asserts", FrozenVariant("a(sbbsi)", (("AssertPathExists", False, False, "/x", 1),))),
    ("LoadError", FrozenVariant("(ss)", ("error", "failed"))),
    ("StartLimitIntervalUSec", FrozenVariant("t", INTERVAL + 1)),
    ("StartLimitBurst", FrozenVariant("u", BURST + 1)),
    ("StartLimitAction", FrozenVariant("s", "exit")),
    ("FailureAction", FrozenVariant("s", "exit")),
    ("FailureActionExitStatus", FrozenVariant("i", 1)),
    ("SuccessAction", FrozenVariant("s", "exit")),
    ("SuccessActionExitStatus", FrozenVariant("i", 1)),
    ("RebootArgument", FrozenVariant("s", "foreign")),
    ("CollectMode", FrozenVariant("s", "inactive-or-failed")),
])
def test_foreign_cached_configuration_refuses(name: str, replacement: FrozenVariant) -> None:
    values = properties()
    values[name] = replacement
    assert not matches(values)


@pytest.mark.parametrize("name", [
    "StopWhenUnneeded", "RefuseManualStart", "RefuseManualStop", "AllowIsolate",
    "SurviveFinalKillSignal", "IgnoreOnIsolate", "Transient", "Perpetual",
])
def test_foreign_lifecycle_flags_refuse(name: str) -> None:
    values = properties()
    values[name] = FrozenVariant("b", True)
    assert not matches(values)


def test_every_dependency_and_mount_requirement_is_compared_without_guessing_origin() -> None:
    original = properties()
    for name, variant in original.items():
        if variant.signature != "as" or name in {"CanClean", "Markers", "Refs"}:
            continue
        assert isinstance(variant.value, tuple)
        values = {**original, name: FrozenVariant("as", (*variant.value, "foreign.mount"))}
        assert not matches(values), name
    values = {**original, "After": FrozenVariant("as", ("app.slice", "basic.target"))}
    assert not matches(values)


def test_missing_unknown_duplicate_and_wrongly_typed_properties_refuse() -> None:
    original = properties()
    for name in original:
        values = original.copy()
        del values[name]
        assert not matches(values), name
        values[name] = FrozenVariant("v", original[name])
        assert not matches(values), name
    assert not matches({**original, "UnknownOption": FrozenVariant("b", False)})
    assert not matches({**original, "OnSuccesJobMode": FrozenVariant("s", "fail")})
    assert not unit_properties_match_rendered(
        (*original.items(), ("Id", original["Id"])), unit_name=NAME, rendered_unit=BODY,
        fragment_path="/example/units/example.service",
        default_start_limit_interval_usec=INTERVAL, default_start_limit_burst=BURST,
    )


def test_changing_observations_do_not_claim_inactivity_or_reload_freshness() -> None:
    values = properties()
    values.update({
        "ActiveState": FrozenVariant("s", "active"),
        "SubState": FrozenVariant("s", "running"),
        "CanFreeze": FrozenVariant("b", True),
        "CanClean": FrozenVariant("as", ("state",)),
        "NeedDaemonReload": FrozenVariant("b", True),
        "Job": FrozenVariant("(uo)", (42, "/org/freedesktop/systemd1/job/42")),
        "Refs": FrozenVariant("as", (":1.12", ":1.12")),
        "InvocationID": FrozenVariant("ay", bytes(range(16))),
        "StateChangeTimestamp": FrozenVariant("t", 0xFFFFFFFFFFFFFFFF),
        "ActivationDetails": FrozenVariant("a(ss)", (("name", "value"),)),
    })
    assert matches(values)


@pytest.mark.parametrize(("name", "signature", "value"), [
    ("RefuseManualStop", "b", 0),
    ("StartLimitBurst", "u", True),
    ("CanStart", "b", 1),
    ("ActiveState", "s", 1),
    ("Refs", "as", (1,)),
    ("Refs", "as", ("bad\0name",)),
    ("Job", "(uo)", (True, "/")),
    ("Job", "(uo)", (0x100000000, "/")),
    ("Job", "(uo)", (0, "//invalid")),
    ("Job", "(uo)", (0,)),
    ("InvocationID", "ay", b"short"),
    ("InvocationID", "ay", (True,) * 16),
    ("ActivationDetails", "a(ss)", (("name", 1),)),
    ("StateChangeTimestamp", "t", -1),
    ("StateChangeTimestamp", "t", 0x10000000000000000),
    ("Names", "as", (NAME, NAME)),
])
def test_malformed_typed_values_refuse(name: str, signature: str, value: FrozenValue) -> None:
    assert not matches({**properties(), name: FrozenVariant(signature, value)})


@pytest.mark.parametrize("body", [
    BODY.replace("Description=", "Documentation="),
    BODY.replace("\n\n[Service]", "\nWants=foreign.target\n\n[Service]"),
    BODY.replace("[Unit]", "[Other]"),
    BODY + "\n[Unit]\n",
    BODY.replace(f"WorkingDirectory={DIRECTORY}", "WorkingDirectory=relative"),
    BODY.replace(f"WorkingDirectory={DIRECTORY}", f"WorkingDirectory={DIRECTORY}/../other"),
])
def test_unsupported_canonical_common_form_refuses(body: str) -> None:
    assert not matches(properties(), body=body)


@pytest.mark.parametrize(("interval", "burst"), [
    (-1, BURST), (True, BURST), (0x10000000000000000, BURST),
    (INTERVAL, True), (INTERVAL, -1), (INTERVAL, 0x100000000),
])
def test_invalid_manager_defaults_refuse(interval: int, burst: int) -> None:
    assert not unit_properties_match_rendered(
        tuple(properties().items()), unit_name=NAME, rendered_unit=BODY,
        fragment_path="/example/units/example.service",
        default_start_limit_interval_usec=interval, default_start_limit_burst=burst,
    )


@pytest.mark.parametrize("name", ["example@instance.service", "foreign.socket", "../example.service"])
def test_unsupported_unit_identity_refuses(name: str) -> None:
    assert not matches(properties(), name=name)
