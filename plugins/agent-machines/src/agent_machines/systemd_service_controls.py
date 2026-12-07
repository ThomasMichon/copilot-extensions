"""Pure comparison of Service-owned controls and KillContext, not a whole Service."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath

from .systemd_referenced_reader import FrozenValue, FrozenVariant

_INFINITY = 0xFFFFFFFFFFFFFFFF
_COMMAND_PHASES = (
    "ExecCondition", "ExecStartPre", "ExecStart", "ExecStartPost",
    "ExecReload", "ExecStop", "ExecStopPost",
)
_OBSERVATIONS = {
    **dict.fromkeys((
        "MainPID", "ControlPID", "NFileDescriptorStore", "UID", "GID",
        "NRestarts", "ExecMainPID",
    ), "u"),
    **dict.fromkeys(("StatusErrno", "ExecMainCode", "ExecMainStatus"), "i"),
    **dict.fromkeys(("StatusText", "Result", "ReloadResult", "CleanResult"), "s"),
    **{
        name + suffix: "t"
        for name in ("WatchdogTimestamp", "ExecMainStartTimestamp", "ExecMainExitTimestamp")
        for suffix in ("", "Monotonic")
    },
}
_CONFIGURATION = {
    "Type": FrozenVariant("s", "oneshot"),
    "ExitType": FrozenVariant("s", "main"),
    "Restart": FrozenVariant("s", "no"),
    "RestartMode": FrozenVariant("s", "normal"),
    "PIDFile": FrozenVariant("s", ""),
    "NotifyAccess": FrozenVariant("s", "none"),
    "RestartSteps": FrozenVariant("u", 0),
    "RestartMaxDelayUSec": FrozenVariant("t", _INFINITY),
    "TimeoutStartUSec": FrozenVariant("t", _INFINITY),
    "TimeoutStartFailureMode": FrozenVariant("s", "terminate"),
    "TimeoutStopFailureMode": FrozenVariant("s", "terminate"),
    "RuntimeMaxUSec": FrozenVariant("t", _INFINITY),
    "RuntimeRandomizedExtraUSec": FrozenVariant("t", 0),
    "RootDirectoryStartOnly": FrozenVariant("b", False),
    "RemainAfterExit": FrozenVariant("b", False),
    "GuessMainPID": FrozenVariant("b", True),
    "RestartPreventExitStatus": FrozenVariant("(aiai)", ((), ())),
    "RestartForceExitStatus": FrozenVariant("(aiai)", ((), ())),
    "SuccessExitStatus": FrozenVariant("(aiai)", ((), ())),
    "BusName": FrozenVariant("s", ""),
    "FileDescriptorStoreMax": FrozenVariant("u", 0),
    "FileDescriptorStorePreserve": FrozenVariant("s", "restart"),
    "USBFunctionDescriptors": FrozenVariant("s", ""),
    "USBFunctionStrings": FrozenVariant("s", ""),
    "OpenFile": FrozenVariant("a(sst)", ()),
    "ReloadSignal": FrozenVariant("i", 1),
    "KillMode": FrozenVariant("s", "control-group"),
    "KillSignal": FrozenVariant("i", 15),
    "RestartKillSignal": FrozenVariant("i", 15),
    "FinalKillSignal": FrozenVariant("i", 9),
    "SendSIGKILL": FrozenVariant("b", True),
    "SendSIGHUP": FrozenVariant("b", False),
    "WatchdogSignal": FrozenVariant("i", 6),
}
SERVICE_CONTROL_PROPERTIES = frozenset(
    _CONFIGURATION.keys() | _OBSERVATIONS.keys()
    | {
        "RestartUSec", "RestartUSecNext", "TimeoutStopUSec", "TimeoutAbortUSec",
        "OOMPolicy", "WatchdogUSec",
    }
    | {phase + suffix for phase in _COMMAND_PHASES for suffix in ("", "Ex")}
)


@dataclass(frozen=True)
class ServiceControlDefaults:
    """Effective defaults supplied by the addressed user manager, not host constants."""

    restart_usec: int
    timeout_stop_usec: int
    timeout_abort_usec: int
    oom_policy: str


def _uint(value: FrozenValue, maximum: int = _INFINITY) -> bool:
    return type(value) is int and 0 <= value <= maximum


def _observed(signature: str, value: FrozenValue) -> bool:
    if signature == "s":
        return isinstance(value, str) and "\0" not in value
    if signature == "i":
        return type(value) is int and -(2**31) <= value < 2**31
    return _uint(value, 0xFFFFFFFF if signature == "u" else _INFINITY)


def _same(actual: FrozenValue, expected: FrozenValue) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, tuple) and isinstance(expected, tuple):
        return len(actual) == len(expected) and all(
            _same(left, right) for left, right in zip(actual, expected)
        )
    return actual == expected


def _command_matches(
    variant: FrozenVariant, argv: tuple[str, ...], *, extended: bool,
) -> bool:
    signature = "a(sasasttttuii)" if extended else "a(sasbttttuii)"
    if variant.signature != signature or not isinstance(variant.value, tuple):
        return False
    if len(variant.value) != 1:
        return False
    command = variant.value[0]
    if not isinstance(command, tuple) or len(command) != 10:
        return False
    expected: FrozenValue = (argv[0], argv, () if extended else False)
    if not _same(command[:3], expected):
        return False
    return (
        all(_uint(value) for value in command[3:7])
        and _uint(command[7], 0xFFFFFFFF)
        and all(_observed("i", value) for value in command[8:])
    )


def service_control_properties_match(
    properties: tuple[tuple[str, FrozenVariant], ...],
    *,
    expected_argv: tuple[str, ...],
    defaults: ServiceControlDefaults,
) -> bool:
    """Compare only the complete systemd 255 Service-owned and KillContext tables.

    The caller supplies exactly this projection of a Service GetAll result and
    the command parts from an already recognized canonical oneshot definition.
    No unit-file command parser is used. Unresolved environment/specifier
    expansion is unsupported. Restart, stop/abort timeout and OOM defaults must
    come from the addressed manager; oneshot start timeout is infinite.

    Missing, duplicate, extra, malformed or foreign controls refuse. Every
    command phase and both command encodings are checked, including flags.
    Execution results, PIDs and timestamps are typed observations, not activity
    admission. WatchdogUSec reports the last-start/runtime override (initially
    infinity), and NotifyAccess can also be overridden at runtime. Matching
    those exposed values does not prove the stored WatchdogSec/NotifyAccess
    directives. The execution and cgroup contexts, common Unit properties,
    stored-definition binding and mutation admission remain separate requirements.
    This pure, unwired helper grants no ownership or retirement permission and
    an unmatched outgoing registration must not veto an incoming installation.
    """
    if (
        not isinstance(expected_argv, tuple) or not expected_argv
        or any(
            not isinstance(part, str) or any(c in part for c in "\0\n\r$%") or part == ";"
            for part in expected_argv
        )
        or not expected_argv[0].startswith("/")
        or expected_argv[0].startswith("//")
        or not PurePosixPath(expected_argv[0]).name
        or ".." in PurePosixPath(expected_argv[0]).parts
        or str(PurePosixPath(expected_argv[0])) != expected_argv[0]
        or not isinstance(defaults, ServiceControlDefaults)
        or not all(_uint(value) for value in (
            defaults.restart_usec, defaults.timeout_stop_usec, defaults.timeout_abort_usec,
        ))
        or defaults.oom_policy not in {"continue", "stop", "kill"}
    ):
        return False
    values = dict(properties)
    if len(values) != len(properties) or values.keys() != SERVICE_CONTROL_PROPERTIES:
        return False
    expected = {
        **_CONFIGURATION,
        "RestartUSec": FrozenVariant("t", defaults.restart_usec),
        "RestartUSecNext": FrozenVariant("t", defaults.restart_usec),
        "TimeoutStopUSec": FrozenVariant("t", defaults.timeout_stop_usec),
        "TimeoutAbortUSec": FrozenVariant("t", defaults.timeout_abort_usec),
        "OOMPolicy": FrozenVariant("s", defaults.oom_policy),
    }
    for name, variant in values.items():
        if not isinstance(variant, FrozenVariant):
            return False
        if name in _OBSERVATIONS:
            if (
                variant.signature != _OBSERVATIONS[name]
                or not _observed(variant.signature, variant.value)
            ):
                return False
        elif name == "WatchdogUSec":
            if (
                variant.signature != "t" or not _uint(variant.value)
                or variant.value not in (0, _INFINITY)
            ):
                return False
        elif name in expected:
            wanted = expected[name]
            if variant.signature != wanted.signature or not _same(variant.value, wanted.value):
                return False
        elif name in {"ExecStart", "ExecStartEx"}:
            if not _command_matches(variant, expected_argv, extended=name.endswith("Ex")):
                return False
        else:
            signature = "a(sasasttttuii)" if name.endswith("Ex") else "a(sasbttttuii)"
            if variant.signature != signature or not _same(variant.value, ()):
                return False
    return True
