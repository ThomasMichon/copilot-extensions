"""Pure Timer matching controls; these do not qualify a native manager."""

from __future__ import annotations

from types import ModuleType

import pytest

from agent_machines import fleet_update_tasks, self_update_tasks
from agent_machines.self_update_state import TIER_SPECS as SELF_TIERS
from agent_machines.systemd_referenced_reader import FrozenValue, FrozenVariant
from agent_machines.systemd_timer_definition import timer_properties_match_rendered

ACCURACY = 60_000_000
TIMER = self_update_tasks.render_linux_timer_unit("watchdog")
SERVICE = SELF_TIERS["watchdog"].task_name + ".service"


def properties(
    *, service: str = SERVICE, calendar: str | None = None,
) -> dict[str, FrozenVariant]:
    return {
        "Unit": FrozenVariant("s", service),
        "TimersMonotonic": FrozenVariant("a(stt)", () if calendar else (
            ("OnUnitActiveUSec", 3_600_000_000, 99),
            ("OnBootUSec", 300_000_000, 88),
        )),
        "TimersCalendar": FrozenVariant(
            "a(sst)", (("OnCalendar", calendar, 77),) if calendar else (),
        ),
        "OnClockChange": FrozenVariant("b", False),
        "OnTimezoneChange": FrozenVariant("b", False),
        "NextElapseUSecRealtime": FrozenVariant("t", 123),
        "NextElapseUSecMonotonic": FrozenVariant("t", 456),
        "LastTriggerUSec": FrozenVariant("t", 789),
        "LastTriggerUSecMonotonic": FrozenVariant("t", 987),
        "Result": FrozenVariant("s", "success"),
        "AccuracyUSec": FrozenVariant("t", ACCURACY),
        "RandomizedDelayUSec": FrozenVariant("t", 0),
        "FixedRandomDelay": FrozenVariant("b", False),
        "Persistent": FrozenVariant("b", True),
        "WakeSystem": FrozenVariant("b", False),
        "RemainAfterElapse": FrozenVariant("b", True),
    }


def matches(
    values: dict[str, FrozenVariant], *, body: str = TIMER, accuracy: int = ACCURACY,
) -> bool:
    return timer_properties_match_rendered(
        tuple(values.items()), rendered_timer=body, service_name=SERVICE,
        default_accuracy_usec=accuracy,
    )


@pytest.mark.parametrize("tasks", [self_update_tasks, fleet_update_tasks])
def test_actual_canonical_renderers(tasks: ModuleType) -> None:
    for tier, spec in tasks.TIER_SPECS.items():
        body = tasks.render_linux_timer_unit(tier)
        calendar = next((
            line.removeprefix("OnCalendar=")
            for line in body.splitlines() if line.startswith("OnCalendar=")
        ), None)
        service = spec.task_name + ".service"
        assert timer_properties_match_rendered(
            tuple(properties(service=service, calendar=calendar).items()),
            rendered_timer=body, service_name=service, default_accuracy_usec=ACCURACY,
        )


@pytest.mark.parametrize(("name", "replacement"), [
    ("Unit", FrozenVariant("s", "foreign.service")),
    ("OnClockChange", FrozenVariant("b", True)),
    ("OnTimezoneChange", FrozenVariant("b", True)),
    ("AccuracyUSec", FrozenVariant("t", ACCURACY + 1)),
    ("RandomizedDelayUSec", FrozenVariant("t", 1)),
    ("FixedRandomDelay", FrozenVariant("b", True)),
    ("Persistent", FrozenVariant("b", False)),
    ("WakeSystem", FrozenVariant("b", True)),
    ("RemainAfterElapse", FrozenVariant("b", False)),
    ("TimersCalendar", FrozenVariant("a(sst)", (("OnCalendar", "*-*-* 03:00:00", 0),))),
    ("TimersMonotonic", FrozenVariant("a(stt)", (("OnBootUSec", 300_000_000, 0),))),
    ("TimersMonotonic", FrozenVariant("a(stt)", (
        ("OnBootUSec", 300_000_000, 0), ("OnUnitActiveUSec", 3_600_000_001, 0),
    ))),
    ("TimersMonotonic", FrozenVariant("a(stt)", (
        ("OnBootUSec", 300_000_000, 0), ("OnUnitActiveUSec", 3_600_000_000, 0),
        ("OnBootUSec", 300_000_000, 0),
    ))),
])
def test_foreign_cached_timer_options_refuse(name: str, replacement: FrozenVariant) -> None:
    values = properties()
    values[name] = replacement
    assert not matches(values)


def test_daily_schedule_is_not_confused_with_another_family_or_extra_trigger() -> None:
    body = self_update_tasks.render_linux_timer_unit("sweep")
    values = properties(calendar="*-*-* 03:00:00")
    assert matches(values, body=body)
    values["TimersCalendar"] = FrozenVariant("a(sst)", (("OnCalendar", "*-*-* 04:00:00", 77),))
    assert not matches(values, body=body)
    values["TimersCalendar"] = FrozenVariant("a(sst)", (
        ("OnCalendar", "*-*-* 03:00:00", 77), ("OnCalendar", "*-*-* 04:00:00", 88),
    ))
    assert not matches(values, body=body)
    values = properties(calendar="*-*-* 03:00:00")
    values["TimersMonotonic"] = FrozenVariant("a(stt)", (("OnActiveUSec", 1, 0),))
    assert not matches(values, body=body)


def test_observations_do_not_change_definition_and_manager_accuracy_is_explicit() -> None:
    values = properties()
    for name in (
        "NextElapseUSecRealtime", "NextElapseUSecMonotonic",
        "LastTriggerUSec", "LastTriggerUSecMonotonic",
    ):
        values[name] = FrozenVariant("t", 0xFFFFFFFFFFFFFFFF)
    values["Result"] = FrozenVariant("s", "resources")
    values["AccuracyUSec"] = FrozenVariant("t", 2_000_000)
    assert matches(values, accuracy=2_000_000)
    assert not matches(values)


@pytest.mark.parametrize("name", tuple(properties()))
def test_missing_or_wrongly_typed_property_refuses(name: str) -> None:
    values = properties()
    original = values.pop(name)
    assert not matches(values)
    values[name] = FrozenVariant("v", original)
    assert not matches(values)


def test_unknown_and_duplicate_properties_refuse() -> None:
    values = properties()
    values["ForeignOption"] = FrozenVariant("b", False)
    assert not matches(values)
    del values["ForeignOption"]
    assert not timer_properties_match_rendered(
        (*values.items(), ("Persistent", values["Persistent"])),
        rendered_timer=TIMER, service_name=SERVICE, default_accuracy_usec=ACCURACY,
    )


@pytest.mark.parametrize(("name", "signature", "value"), [
    ("Persistent", "b", 1),
    ("Unit", "s", 1),
    ("Unit", "s", "example\0.service"),
    ("AccuracyUSec", "t", True),
    ("LastTriggerUSec", "t", -1),
    ("LastTriggerUSec", "t", 0x10000000000000000),
    ("TimersMonotonic", "a(stt)", (("OnBootUSec", 300_000_000, True),)),
    ("TimersMonotonic", "a(stt)", (("OnBootUSec", "300000000", 0),)),
    ("TimersMonotonic", "a(stt)", (("OnBootUSec", 300_000_000),)),
    ("TimersCalendar", "a(sst)", (("OnCalendar", 1, 0),)),
    ("TimersCalendar", "a(sst)", ("invalid",)),
])
def test_malformed_typed_values_refuse(name: str, signature: str, value: FrozenValue) -> None:
    values = properties()
    values[name] = FrozenVariant(signature, value)
    assert not matches(values)


@pytest.mark.parametrize("body", [
    TIMER.replace("Persistent=true", "Persistent=false"),
    TIMER.replace("Persistent=true", "Persistent=true\nWakeSystem=true"),
    TIMER.replace("Persistent=true", "Persistent=true\nPersistent=true"),
    TIMER.replace("OnBootSec=5min", "OnBootSec=6min"),
    TIMER.replace("[Timer]", "[Other]"),
    TIMER + "\n[Timer]\n",
    self_update_tasks.render_linux_timer_unit("sweep").replace("03:00:00", "25:00:00"),
])
def test_unsupported_renderer_form_refuses_instead_of_silently_ignoring_it(body: str) -> None:
    assert not matches(properties(), body=body)


@pytest.mark.parametrize("accuracy", [-1, True, 0x10000000000000000])
def test_invalid_manager_default_refuses(accuracy: int) -> None:
    assert not matches(properties(), accuracy=accuracy)


@pytest.mark.parametrize("service", ["", "foreign.timer", "../example.service", "a" * 256 + ".service"])
def test_invalid_expected_service_refuses(service: str) -> None:
    assert not timer_properties_match_rendered(
        tuple(properties().items()), rendered_timer=TIMER, service_name=service,
        default_accuracy_usec=ACCURACY,
    )
