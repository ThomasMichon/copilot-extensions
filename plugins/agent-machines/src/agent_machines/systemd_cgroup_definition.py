"""Pure comparison of the cgroup portion of a canonical user Service."""

from __future__ import annotations

from dataclasses import dataclass

from .systemd_referenced_reader import FrozenValue, FrozenVariant

_INFINITY = 0xFFFFFFFFFFFFFFFF
_ACCOUNTING = (
    "CPUAccounting", "IOAccounting", "BlockIOAccounting",
    "MemoryAccounting", "TasksAccounting", "IPAccounting",
)
_OBSERVATIONS = {
    "ControlGroup": "s",
    **dict.fromkeys((
        "ControlGroupId", "MemoryCurrent", "MemoryPeak", "MemorySwapCurrent",
        "MemorySwapPeak", "MemoryZSwapCurrent", "MemoryAvailable", "CPUUsageNSec",
        "TasksCurrent", "IPIngressBytes", "IPIngressPackets", "IPEgressBytes",
        "IPEgressPackets", "IOReadBytes", "IOReadOperations", "IOWriteBytes",
        "IOWriteOperations",
    ), "t"),
    "EffectiveCPUs": "ay",
    "EffectiveMemoryNodes": "ay",
}
_CONFIGURATION = {
    **{
        name: FrozenVariant("t", _INFINITY)
        for name in (
            "CPUWeight", "StartupCPUWeight", "CPUShares", "StartupCPUShares",
            "CPUQuotaPerSecUSec", "CPUQuotaPeriodUSec", "IOWeight", "StartupIOWeight",
            "BlockIOWeight", "StartupBlockIOWeight", "MemoryHigh", "StartupMemoryHigh",
            "MemoryMax", "StartupMemoryMax", "MemorySwapMax", "StartupMemorySwapMax",
            "MemoryZSwapMax", "StartupMemoryZSwapMax", "MemoryLimit",
        )
    },
    **{
        name: FrozenVariant("t", 0)
        for name in (
            "DefaultMemoryLow", "DefaultStartupMemoryLow", "DefaultMemoryMin",
            "MemoryMin", "MemoryLow", "StartupMemoryLow",
        )
    },
    **{
        name: FrozenVariant("as", ())
        for name in (
            "DelegateControllers", "IPIngressFilterPath", "IPEgressFilterPath",
            "DisableControllers",
        )
    },
    **{
        name: FrozenVariant("a(st)", ())
        for name in (
            "IODeviceWeight", "IOReadBandwidthMax", "IOWriteBandwidthMax",
            "IOReadIOPSMax", "IOWriteIOPSMax", "IODeviceLatencyTargetUSec",
            "BlockIODeviceWeight", "BlockIOReadBandwidth", "BlockIOWriteBandwidth",
        )
    },
    **{
        name: FrozenVariant("ay", b"")
        for name in (
            "AllowedCPUs", "StartupAllowedCPUs", "AllowedMemoryNodes",
            "StartupAllowedMemoryNodes",
        )
    },
    "Slice": FrozenVariant("s", "app.slice"),
    "Delegate": FrozenVariant("b", False),
    "DelegateSubgroup": FrozenVariant("s", ""),
    "DevicePolicy": FrozenVariant("s", "auto"),
    "DeviceAllow": FrozenVariant("a(ss)", ()),
    "IPAddressAllow": FrozenVariant("a(iayu)", ()),
    "IPAddressDeny": FrozenVariant("a(iayu)", ()),
    "ManagedOOMSwap": FrozenVariant("s", "auto"),
    "ManagedOOMMemoryPressure": FrozenVariant("s", "auto"),
    "ManagedOOMMemoryPressureLimit": FrozenVariant("u", 0),
    "ManagedOOMPreference": FrozenVariant("s", "none"),
    "BPFProgram": FrozenVariant("a(ss)", ()),
    "SocketBindAllow": FrozenVariant("a(iiqq)", ()),
    "SocketBindDeny": FrozenVariant("a(iiqq)", ()),
    "RestrictNetworkInterfaces": FrozenVariant("(bas)", (False, ())),
    "NFTSet": FrozenVariant("a(iiss)", ()),
    "CoredumpReceive": FrozenVariant("b", False),
}
CGROUP_PROPERTIES = frozenset(
    _CONFIGURATION.keys() | _OBSERVATIONS.keys() | set(_ACCOUNTING)
    | {"TasksMax", "MemoryPressureWatch", "MemoryPressureThresholdUSec"}
)


@dataclass(frozen=True)
class CGroupDefaults:
    """Effective defaults of the addressed manager, including resolved TasksMax."""

    cpu_accounting: bool
    io_accounting: bool
    block_io_accounting: bool
    memory_accounting: bool
    tasks_accounting: bool
    ip_accounting: bool
    tasks_max: int
    memory_pressure_watch: str
    memory_pressure_threshold_usec: int


def _uint(value: FrozenValue, maximum: int = _INFINITY) -> bool:
    return type(value) is int and 0 <= value <= maximum


def _observed(signature: str, value: FrozenValue) -> bool:
    if signature == "s":
        return isinstance(value, str) and "\0" not in value
    if signature == "ay":
        return isinstance(value, (bytes, tuple)) and all(_uint(item, 255) for item in value)
    return _uint(value)


def _same(actual: FrozenValue, expected: FrozenValue) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, tuple) and isinstance(expected, tuple):
        return len(actual) == len(expected) and all(
            _same(left, right) for left, right in zip(actual, expected)
        )
    return actual == expected


def cgroup_properties_match(
    properties: tuple[tuple[str, FrozenVariant], ...], *, defaults: CGroupDefaults,
) -> bool:
    """Compare exactly the systemd 255 cgroup/configuration-accounting projection.

    This covers bus_cgroup_vtable and bus_unit_cgroup_vtable, both composed into
    the Service interface. The supported canonical user Service uses app.slice,
    no explicit resource limits, delegation, filters or device/network policies.
    Six accounting booleans, resolved TasksMax and memory-pressure defaults must
    come from the addressed manager, not assumed host constants.

    Missing, duplicate, extra, malformed or changed configuration refuses.
    Usage counters, effective CPU/node masks and cgroup path/id are only typed
    observations: a match does not establish inactivity or resource admission.
    Getters can hide stored fields (DelegateControllers is empty when delegation
    is off); this exposed-value comparison is not stored-definition proof.
    Other Service contexts, common Unit properties, file/manager binding and
    fresh mutation admission remain separate. This unwired helper performs no
    I/O, grants no ownership or retirement permission and must not turn an
    unmatched outgoing registration into an incoming-installation veto.
    """
    if not isinstance(defaults, CGroupDefaults):
        return False
    accounting = (
        defaults.cpu_accounting, defaults.io_accounting, defaults.block_io_accounting,
        defaults.memory_accounting, defaults.tasks_accounting, defaults.ip_accounting,
    )
    if (
        any(type(value) is not bool for value in accounting)
        or not _uint(defaults.tasks_max)
        or not isinstance(defaults.memory_pressure_watch, str)
        or defaults.memory_pressure_watch not in {"off", "auto", "on", "skip"}
        or not _uint(defaults.memory_pressure_threshold_usec)
    ):
        return False
    values = dict(properties)
    if len(values) != len(properties) or values.keys() != CGROUP_PROPERTIES:
        return False
    expected = {
        **_CONFIGURATION,
        **{name: FrozenVariant("b", value) for name, value in zip(_ACCOUNTING, accounting)},
        "TasksMax": FrozenVariant("t", defaults.tasks_max),
        "MemoryPressureWatch": FrozenVariant("s", defaults.memory_pressure_watch),
        "MemoryPressureThresholdUSec": FrozenVariant("t", defaults.memory_pressure_threshold_usec),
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
        else:
            wanted = expected[name]
            if variant.signature != wanted.signature:
                return False
            if wanted.signature == "ay":
                if not (_same(variant.value, b"") or _same(variant.value, ())):
                    return False
            elif not _same(variant.value, wanted.value):
                return False
    return True
