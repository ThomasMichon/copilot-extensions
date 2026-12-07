"""Pure Timer-interface comparison, not complete unit ownership or admission."""

from __future__ import annotations

import re

from .systemd_referenced_reader import FrozenValue, FrozenVariant

_SIGNATURES = {
    "Unit": "s",
    "TimersMonotonic": "a(stt)",
    "TimersCalendar": "a(sst)",
    "OnClockChange": "b",
    "OnTimezoneChange": "b",
    "NextElapseUSecRealtime": "t",
    "NextElapseUSecMonotonic": "t",
    "LastTriggerUSec": "t",
    "LastTriggerUSecMonotonic": "t",
    "Result": "s",
    "AccuracyUSec": "t",
    "RandomizedDelayUSec": "t",
    "FixedRandomDelay": "b",
    "Persistent": "b",
    "WakeSystem": "b",
    "RemainAfterElapse": "b",
}


def _uint64(value: FrozenValue) -> bool:
    return type(value) is int and 0 <= value <= 0xFFFFFFFFFFFFFFFF


def _valid_value(signature: str, value: FrozenValue) -> bool:
    if signature == "s":
        return isinstance(value, str) and "\0" not in value
    if signature == "b":
        return type(value) is bool
    if signature == "t":
        return _uint64(value)
    if not isinstance(value, tuple):
        return False
    return all(
        isinstance(row, tuple) and len(row) == 3
        and isinstance(row[0], str) and "\0" not in row[0]
        and (
            _uint64(row[1]) if signature == "a(stt)"
            else isinstance(row[1], str) and "\0" not in row[1]
        )
        and _uint64(row[2])
        for row in value
    )


def _rendered_schedule(rendered_timer: str) -> tuple[tuple[str, int | str], ...] | None:
    entries: dict[str, str] = {}
    in_timer = False
    sections = 0
    for line in rendered_timer.splitlines():
        if line.startswith("[") and line.endswith("]"):
            in_timer = line == "[Timer]"
            sections += in_timer
        elif in_timer and line:
            name, separator, value = line.partition("=")
            if not separator or name in entries:
                return None
            entries[name] = value
    if sections != 1:
        return None
    if entries == {"OnBootSec": "5min", "OnUnitActiveSec": "1h", "Persistent": "true"}:
        return (("OnBootUSec", 300_000_000), ("OnUnitActiveUSec", 3_600_000_000))
    calendar = entries.get("OnCalendar", "")
    if (
        set(entries) == {"OnCalendar", "Persistent"} and entries["Persistent"] == "true"
        and re.fullmatch(r"\*-\*-\* (?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]", calendar)
    ):
        return (("OnCalendar", calendar),)
    return None


def timer_properties_match_rendered(
    properties: tuple[tuple[str, FrozenVariant], ...],
    *,
    rendered_timer: str,
    service_name: str,
    default_accuracy_usec: int,
) -> bool:
    """Compare the complete supported Timer interface with a canonical renderer.

    The caller supplies the admitted canonical timer body, expected service and
    the addressed manager's DefaultTimerAccuracyUSec (the renderer omits it).
    Unknown/missing/duplicate properties and unsupported renderer forms refuse.
    Next-elapse and last-trigger timestamps describe execution, not recurrence.

    This function performs no I/O and has no scheduler callers. A match covers
    only the Timer interface, never the common Unit or Service definitions,
    file ownership, manager identity/freshness, inactivity or effect authority.
    Uncertainty here must not veto an incoming installation.
    """
    schedule = _rendered_schedule(rendered_timer)
    if (
        schedule is None or not _uint64(default_accuracy_usec)
        or not 1 <= len(service_name) <= 255
        or re.fullmatch(r"[A-Za-z0-9_:@.\\-]+\.service", service_name) is None
    ):
        return False
    values: dict[str, FrozenValue] = {}
    for name, variant in properties:
        if (
            name in values or name not in _SIGNATURES
            or variant.signature != _SIGNATURES[name]
            or not _valid_value(variant.signature, variant.value)
        ):
            return False
        values[name] = variant.value
    if values.keys() != _SIGNATURES.keys():
        return False
    expected: dict[str, FrozenValue] = {
        "Unit": service_name,
        "OnClockChange": False,
        "OnTimezoneChange": False,
        "AccuracyUSec": default_accuracy_usec,
        "RandomizedDelayUSec": 0,
        "FixedRandomDelay": False,
        "Persistent": True,
        "WakeSystem": False,
        "RemainAfterElapse": True,
    }
    if any(values[name] != value for name, value in expected.items()):
        return False
    calendar = len(schedule) == 1
    for name, wanted in (
        ("TimersCalendar", schedule if calendar else ()),
        ("TimersMonotonic", () if calendar else schedule),
    ):
        rows = values[name]
        assert isinstance(rows, tuple)
        actual = tuple((row[0], row[1]) for row in rows if isinstance(row, tuple))
        if sorted(actual) != sorted(wanted):
            return False
    return True
