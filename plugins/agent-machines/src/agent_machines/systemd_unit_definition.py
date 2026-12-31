"""Pure common Unit comparison for the supported canonical user-unit graph."""

from __future__ import annotations

from pathlib import PurePosixPath
import re

from .systemd_referenced_reader import FrozenValue, FrozenVariant

_EMPTY_RELATIONS = (
    "Requisite", "Wants", "BindsTo", "PartOf", "Upholds", "RequiredBy",
    "RequisiteOf", "BoundBy", "UpheldBy", "ConsistsOf", "ConflictedBy",
    "OnSuccess", "OnSuccessOf", "OnFailure", "OnFailureOf", "PropagatesReloadTo",
    "ReloadPropagatedFrom", "PropagatesStopTo", "StopPropagatedFrom",
    "JoinsNamespaceOf", "SliceOf",
)
_OBSERVATIONS = {
    **dict.fromkeys((
        "AccessSELinuxContext", "ActiveState", "FreezerState", "SubState",
        "UnitFileState", "UnitFilePreset",
    ), "s"),
    **dict.fromkeys((
        "CanStart", "CanStop", "CanReload", "CanIsolate", "CanFreeze",
        "NeedDaemonReload", "ConditionResult", "AssertResult",
    ), "b"),
    **dict.fromkeys(("CanClean", "Markers", "Refs"), "as"),
    **{
        name + suffix: "t"
        for name in (
            "StateChangeTimestamp", "InactiveExitTimestamp", "ActiveEnterTimestamp",
            "ActiveExitTimestamp", "InactiveEnterTimestamp", "ConditionTimestamp",
            "AssertTimestamp",
        )
        for suffix in ("", "Monotonic")
    },
    "Job": "(uo)",
    "InvocationID": "ay",
    "ActivationDetails": "a(ss)",
}
_INFINITY = 0xFFFFFFFFFFFFFFFF


def _uint(value: FrozenValue, maximum: int) -> bool:
    return type(value) is int and 0 <= value <= maximum


def _strings(value: FrozenValue) -> bool:
    return isinstance(value, tuple) and all(
        isinstance(item, str) and "\0" not in item for item in value
    )


def _valid_observation(signature: str, value: FrozenValue) -> bool:
    if signature == "s":
        return isinstance(value, str) and "\0" not in value
    if signature == "b":
        return type(value) is bool
    if signature == "t":
        return _uint(value, _INFINITY)
    if signature == "as":
        return _strings(value)
    if signature == "ay":
        return (
            isinstance(value, (bytes, tuple)) and len(value) in (0, 16)
            and all(_uint(item, 255) for item in value)
        )
    if not isinstance(value, tuple):
        return False
    if signature == "(uo)":
        return (
            len(value) == 2 and _uint(value[0], 0xFFFFFFFF)
            and isinstance(value[1], str)
            and re.fullmatch(r"/(?:[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)*)?", value[1]) is not None
        )
    return signature == "a(ss)" and all(
        isinstance(row, tuple) and len(row) == 2 and _strings(row) for row in value
    )


def _same_value(actual: FrozenValue, expected: FrozenValue) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, tuple) and isinstance(expected, tuple):
        return len(actual) == len(expected) and all(
            _same_value(left, right) for left, right in zip(actual, expected)
        )
    return actual == expected


def _path(value: str) -> bool:
    return (
        "\0" not in value and len(value) <= 4096
        and value.startswith("/") and ".." not in PurePosixPath(value).parts
        and str(PurePosixPath(value)) == value
    )


def literal_working_directory(value: str) -> str | None:
    if "%" in value.replace("%%", ""):
        return None
    directory = value.replace("%%", "%")
    return directory if _path(directory) else None


def _rendered_fields(rendered: str, service: bool) -> tuple[str, str] | None:
    section = ""
    unit_sections = private_sections = 0
    unit: dict[str, str] = {}
    directories: list[str] = []
    for line in rendered.splitlines():
        if line.startswith("[") and line.endswith("]"):
            section = line
            unit_sections += section == "[Unit]"
            private_sections += section == ("[Service]" if service else "[Timer]")
        elif line:
            name, separator, value = line.partition("=")
            if section == "[Unit]":
                if not separator or name in unit:
                    return None
                unit[name] = value
            elif section == "[Service]" and name == "WorkingDirectory" and separator:
                directories.append(value)
    if (
        unit_sections != 1 or private_sections != 1
        or set(unit) != {"Description"} or not unit["Description"]
        or "\0" in unit["Description"]
    ):
        return None
    if not service:
        return unit["Description"], ""
    directory = literal_working_directory(directories[0]) if len(directories) == 1 else None
    return None if directory is None else (unit["Description"], directory)


def _configured(
    name: str, description: str, directory: str, fragment: str,
    interval: int, burst: int,
) -> dict[str, FrozenVariant]:
    service = name.endswith(".service")
    peer = name.rsplit(".", 1)[0] + (".timer" if service else ".service")
    expected = {key: FrozenVariant("as", ()) for key in _EMPTY_RELATIONS}
    expected.update({
        key: FrozenVariant("b", False)
        for key in (
            "StopWhenUnneeded", "RefuseManualStart", "RefuseManualStop",
            "AllowIsolate", "SurviveFinalKillSignal", "IgnoreOnIsolate",
            "Transient", "Perpetual",
        )
    })
    expected.update({
        key: FrozenVariant("s", "")
        for key in ("Following", "SourcePath", "JobTimeoutRebootArgument", "RebootArgument")
    })
    expected.update({
        key: FrozenVariant("s", "none")
        for key in ("JobTimeoutAction", "StartLimitAction", "FailureAction", "SuccessAction")
    })
    expected.update({
        "Id": FrozenVariant("s", name),
        "Names": FrozenVariant("as", (name,)),
        "Description": FrozenVariant("s", description),
        "LoadState": FrozenVariant("s", "loaded"),
        "FragmentPath": FrozenVariant("s", fragment),
        "DropInPaths": FrozenVariant("as", ()),
        "Documentation": FrozenVariant("as", ()),
        "DefaultDependencies": FrozenVariant("b", True),
        "OnSuccessJobMode": FrozenVariant("s", "fail"),
        "OnFailureJobMode": FrozenVariant("s", "replace"),
        "JobTimeoutUSec": FrozenVariant("t", _INFINITY),
        "JobRunningTimeoutUSec": FrozenVariant("t", _INFINITY),
        "Conditions": FrozenVariant("a(sbbsi)", ()),
        "Asserts": FrozenVariant("a(sbbsi)", ()),
        "LoadError": FrozenVariant("(ss)", ("", "")),
        "StartLimitIntervalUSec": FrozenVariant("t", interval),
        "StartLimitBurst": FrozenVariant("u", burst),
        "FailureActionExitStatus": FrozenVariant("i", -1),
        "SuccessActionExitStatus": FrozenVariant("i", -1),
        "CollectMode": FrozenVariant("s", "inactive"),
        "Requires": FrozenVariant("as", ("basic.target", "app.slice") if service else ()),
        "Conflicts": FrozenVariant("as", ("shutdown.target",)),
        "Before": FrozenVariant(
            "as", ("shutdown.target",) if service else ("timers.target", "shutdown.target", peer),
        ),
        "After": FrozenVariant("as", ("basic.target", "app.slice", peer) if service else ()),
        "RequiresMountsFor": FrozenVariant("as", (directory,) if service else ()),
        "Triggers": FrozenVariant("as", () if service else (peer,)),
        "TriggeredBy": FrozenVariant("as", (peer,) if service else ()),
        "WantedBy": FrozenVariant("as", ()),
    })
    return expected


def unit_properties_match_rendered(
    properties: tuple[tuple[str, FrozenVariant], ...],
    *,
    unit_name: str,
    rendered_unit: str,
    fragment_path: str,
    default_start_limit_interval_usec: int,
    default_start_limit_burst: int,
) -> bool:
    """Compare the complete supported common Unit interface, without any I/O.

    Inputs must come from the admitted canonical file and addressed user manager.
    The supported graph has the ordinary non-instance app.slice/basic.target
    service dependencies, paired timer and shutdown ordering. Additional mount
    or foreign dependencies conservatively refuse; their origin is not guessed.
    A timer may be enabled through timers.target or disabled.

    State, capabilities, jobs, references, timestamps and reload hints are typed
    observations, not activity admission or definition freshness. A match does
    not cover Service/Timer properties, file ownership, endpoint identity or
    effect authority. Rebuild binding composes this with those checks; an unmatched
    outgoing unit must not veto an incoming installation.
    """
    if (
        re.fullmatch(r"[A-Za-z0-9_.\\-]+\.(?:service|timer)", unit_name) is None
        or not 1 <= len(unit_name) <= 255 or not _path(fragment_path)
        or PurePosixPath(fragment_path).name != unit_name
        or not _uint(default_start_limit_interval_usec, _INFINITY)
        or not _uint(default_start_limit_burst, 0xFFFFFFFF)
    ):
        return False
    fields = _rendered_fields(rendered_unit, unit_name.endswith(".service"))
    if fields is None:
        return False
    expected = _configured(
        unit_name, fields[0], fields[1], fragment_path,
        default_start_limit_interval_usec, default_start_limit_burst,
    )
    values = dict(properties)
    if len(values) != len(properties) or values.keys() != expected.keys() | _OBSERVATIONS.keys():
        return False
    for name, variant in values.items():
        if not isinstance(variant, FrozenVariant):
            return False
        if name in _OBSERVATIONS:
            if (
                variant.signature != _OBSERVATIONS[name]
                or not _valid_observation(variant.signature, variant.value)
            ):
                return False
            continue
        wanted = expected[name]
        if variant.signature != wanted.signature:
            return False
        if variant.signature == "as":
            actual, target = variant.value, wanted.value
            if not _strings(actual) or not isinstance(actual, tuple) or not isinstance(target, tuple):
                return False
            if name == "WantedBy" and unit_name.endswith(".timer") and actual == ("timers.target",):
                continue
            if len(actual) != len(target) or set(actual) != set(target):
                return False
        elif not _same_value(variant.value, wanted.value):
            return False
    return True
