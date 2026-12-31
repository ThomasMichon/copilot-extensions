"""Independent defaults for the supported systemd 255 user-manager profile."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import TYPE_CHECKING

from . import systemd_manager_reader as reader
from .systemd_cgroup_definition import CGroupDefaults
from .systemd_execution_context import ExecContextDefaults, ResourceLimit
from .systemd_process_defaults import ProcessDefaults, read_process_defaults
from .systemd_referenced_reader import FrozenVariant, _path_properties
from .systemd_service_controls import ServiceControlDefaults

if TYPE_CHECKING:
    from dbus_fast.aio import MessageBus

_LIMITS = (
    "CPU", "FSIZE", "DATA", "STACK", "CORE", "RSS", "NOFILE", "AS",
    "NPROC", "MEMLOCK", "LOCKS", "SIGPENDING", "MSGQUEUE", "NICE", "RTPRIO", "RTTIME",
)


@dataclass(frozen=True)
class ManagerDefaults:
    """Manager/process evidence, not proof that any unit uses those defaults."""

    process: ProcessDefaults
    service: ServiceControlDefaults
    execution: ExecContextDefaults
    cgroup: CGroupDefaults
    timer_accuracy_usec: int
    start_limit_interval_usec: int
    start_limit_burst: int
    version: str
    features: str
    raw_timer_slack_nsec: int


def _get(values: dict[str, FrozenVariant], name: str, signature: str) -> str | int | bool:
    value = values.get(name)
    expected_type = {"s": str, "t": int, "u": int, "i": int, "b": bool}[signature]
    if (
        not isinstance(value, FrozenVariant) or value.signature != signature
        or type(value.value) is not expected_type
    ):
        raise reader.ManagerReadError(f"invalid-manager-default: {name}")
    result = value.value
    assert isinstance(result, (str, int, bool))
    if isinstance(result, str):
        if "\0" in result:
            raise reader.ManagerReadError(f"invalid-manager-default: {name}")
    elif type(result) is int:
        lower, upper = (
            (-(2**31), 2**31 - 1) if signature == "i"
            else (0, 0xFFFFFFFF if signature == "u" else 0xFFFFFFFFFFFFFFFF)
        )
        if not lower <= result <= upper:
            raise reader.ManagerReadError(f"invalid-manager-default: {name}")
    return result


def _integer(values: dict[str, FrozenVariant], name: str, signature: str = "t") -> int:
    value = _get(values, name, signature)
    assert type(value) is int
    return value


def _string(values: dict[str, FrozenVariant], name: str) -> str:
    value = _get(values, name, "s")
    assert isinstance(value, str)
    return value


def _boolean(values: dict[str, FrozenVariant], name: str) -> bool:
    value = _get(values, name, "b")
    assert type(value) is bool
    return value


def _service_timer_slack(raw: int) -> int:
    # v255 exposes the manager's signed C-int result as uint64, but clamps the Service getter.
    if raw <= 2**31 - 1:
        return raw
    if raw >= 2**64 - 2**31:
        return 0
    raise reader.ManagerReadError("invalid-manager-default: TimerSlackNSec")


async def read_manager_defaults(
    bus: MessageBus, manager: reader.ManagerObservation,
) -> ManagerDefaults:
    """Read defaults from the pinned manager and its PID, without unit methods.

    The caller owns the connection, shared deadline, and before/after manager
    identity checks. Read again around the definition interval to reject changed
    defaults. Unsupported profiles refuse instead of borrowing observed unit values.
    """
    properties = await _path_properties(
        bus, manager.manager_owner, reader._MANAGER_PATH, reader._MANAGER_INTERFACE,
    )
    values = dict(properties)
    version = _string(values, "Version")
    features = _string(values, "Features")
    if re.match(r"^255(?:$|[.\s-])", version) is None:
        raise reader.ManagerReadError("unsupported-manager-version")
    seccomp = [feature for feature in features.split() if feature in ("+SECCOMP", "-SECCOMP")]
    if len(seccomp) != 1:
        raise reader.ManagerReadError("unsupported-manager-features")
    process = read_process_defaults(manager)
    if _string(values, "Architecture") != process.architecture:
        raise reader.ManagerReadError("manager-process-architecture-mismatch")
    service = ServiceControlDefaults(
        _integer(values, "DefaultRestartUSec"),
        _integer(values, "DefaultTimeoutStopUSec"),
        _integer(values, "DefaultTimeoutAbortUSec"),
        _string(values, "DefaultOOMPolicy"),
    )
    raw_timer_slack = _integer(values, "TimerSlackNSec")
    execution = ExecContextDefaults(
        # User-manager unit_init overrides exec_context_init with its process mask.
        umask=process.umask,
        resource_limits=tuple(ResourceLimit(
            name, _integer(values, f"DefaultLimit{name}Soft"),
            _integer(values, f"DefaultLimit{name}"),
        ) for name in _LIMITS),
        oom_score_adjust=_integer(values, "DefaultOOMScoreAdjust", "i"),
        coredump_filter=process.coredump_filter, nice=process.nice,
        io_scheduling_class=process.io_scheduling_class,
        io_scheduling_priority=process.io_scheduling_priority,
        cpu_scheduling_policy=process.cpu_scheduling_policy,
        cpu_scheduling_priority=process.cpu_scheduling_priority,
        timer_slack_nsec=_service_timer_slack(raw_timer_slack),
        standard_output=_string(values, "DefaultStandardOutput"),
        standard_error=_string(values, "DefaultStandardError"),
        word_bits=process.word_bits, seccomp=seccomp[0] == "+SECCOMP",
    )
    cgroup = CGroupDefaults(
        cpu_accounting=_boolean(values, "DefaultCPUAccounting"),
        io_accounting=_boolean(values, "DefaultIOAccounting"),
        block_io_accounting=_boolean(values, "DefaultBlockIOAccounting"),
        memory_accounting=_boolean(values, "DefaultMemoryAccounting"),
        tasks_accounting=_boolean(values, "DefaultTasksAccounting"),
        ip_accounting=_boolean(values, "DefaultIPAccounting"),
        tasks_max=_integer(values, "DefaultTasksMax"),
        memory_pressure_watch=_string(values, "DefaultMemoryPressureWatch"),
        memory_pressure_threshold_usec=_integer(values, "DefaultMemoryPressureThresholdUSec"),
    )
    return ManagerDefaults(
        process, service, execution, cgroup, _integer(values, "DefaultTimerAccuracyUSec"),
        _integer(values, "DefaultStartLimitIntervalUSec"),
        _integer(values, "DefaultStartLimitBurst", "u"), version, features, raw_timer_slack,
    )
