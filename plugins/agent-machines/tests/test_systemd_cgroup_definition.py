"""Cgroup-only synthetic controls, not native or integrated retirement acceptance."""

from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from agent_machines.systemd_cgroup_definition import CGroupDefaults, cgroup_properties_match
from agent_machines.systemd_referenced_reader import FrozenValue, FrozenVariant

INFINITY = 0xFFFFFFFFFFFFFFFF
DEFAULTS = CGroupDefaults(
    cpu_accounting=True, io_accounting=False, block_io_accounting=True,
    memory_accounting=True, tasks_accounting=True, ip_accounting=False,
    tasks_max=12345, memory_pressure_watch="auto", memory_pressure_threshold_usec=23456,
)


def properties(defaults: CGroupDefaults = DEFAULTS) -> dict[str, FrozenVariant]:
    return {
        "Delegate": FrozenVariant("b", False),
        "DelegateControllers": FrozenVariant("as", ()),
        "DelegateSubgroup": FrozenVariant("s", ""),
        "CPUAccounting": FrozenVariant("b", defaults.cpu_accounting),
        "CPUWeight": FrozenVariant("t", INFINITY),
        "StartupCPUWeight": FrozenVariant("t", INFINITY),
        "CPUShares": FrozenVariant("t", INFINITY),
        "StartupCPUShares": FrozenVariant("t", INFINITY),
        "CPUQuotaPerSecUSec": FrozenVariant("t", INFINITY),
        "CPUQuotaPeriodUSec": FrozenVariant("t", INFINITY),
        "AllowedCPUs": FrozenVariant("ay", b""),
        "StartupAllowedCPUs": FrozenVariant("ay", b""),
        "AllowedMemoryNodes": FrozenVariant("ay", b""),
        "StartupAllowedMemoryNodes": FrozenVariant("ay", b""),
        "IOAccounting": FrozenVariant("b", defaults.io_accounting),
        "IOWeight": FrozenVariant("t", INFINITY),
        "StartupIOWeight": FrozenVariant("t", INFINITY),
        "IODeviceWeight": FrozenVariant("a(st)", ()),
        "IOReadBandwidthMax": FrozenVariant("a(st)", ()),
        "IOWriteBandwidthMax": FrozenVariant("a(st)", ()),
        "IOReadIOPSMax": FrozenVariant("a(st)", ()),
        "IOWriteIOPSMax": FrozenVariant("a(st)", ()),
        "IODeviceLatencyTargetUSec": FrozenVariant("a(st)", ()),
        "BlockIOAccounting": FrozenVariant("b", defaults.block_io_accounting),
        "BlockIOWeight": FrozenVariant("t", INFINITY),
        "StartupBlockIOWeight": FrozenVariant("t", INFINITY),
        "BlockIODeviceWeight": FrozenVariant("a(st)", ()),
        "BlockIOReadBandwidth": FrozenVariant("a(st)", ()),
        "BlockIOWriteBandwidth": FrozenVariant("a(st)", ()),
        "MemoryAccounting": FrozenVariant("b", defaults.memory_accounting),
        "DefaultMemoryLow": FrozenVariant("t", 0),
        "DefaultStartupMemoryLow": FrozenVariant("t", 0),
        "DefaultMemoryMin": FrozenVariant("t", 0),
        "MemoryMin": FrozenVariant("t", 0),
        "MemoryLow": FrozenVariant("t", 0),
        "StartupMemoryLow": FrozenVariant("t", 0),
        "MemoryHigh": FrozenVariant("t", INFINITY),
        "StartupMemoryHigh": FrozenVariant("t", INFINITY),
        "MemoryMax": FrozenVariant("t", INFINITY),
        "StartupMemoryMax": FrozenVariant("t", INFINITY),
        "MemorySwapMax": FrozenVariant("t", INFINITY),
        "StartupMemorySwapMax": FrozenVariant("t", INFINITY),
        "MemoryZSwapMax": FrozenVariant("t", INFINITY),
        "StartupMemoryZSwapMax": FrozenVariant("t", INFINITY),
        "MemoryLimit": FrozenVariant("t", INFINITY),
        "DevicePolicy": FrozenVariant("s", "auto"),
        "DeviceAllow": FrozenVariant("a(ss)", ()),
        "TasksAccounting": FrozenVariant("b", defaults.tasks_accounting),
        "TasksMax": FrozenVariant("t", defaults.tasks_max),
        "IPAccounting": FrozenVariant("b", defaults.ip_accounting),
        "IPAddressAllow": FrozenVariant("a(iayu)", ()),
        "IPAddressDeny": FrozenVariant("a(iayu)", ()),
        "IPIngressFilterPath": FrozenVariant("as", ()),
        "IPEgressFilterPath": FrozenVariant("as", ()),
        "DisableControllers": FrozenVariant("as", ()),
        "ManagedOOMSwap": FrozenVariant("s", "auto"),
        "ManagedOOMMemoryPressure": FrozenVariant("s", "auto"),
        "ManagedOOMMemoryPressureLimit": FrozenVariant("u", 0),
        "ManagedOOMPreference": FrozenVariant("s", "none"),
        "BPFProgram": FrozenVariant("a(ss)", ()),
        "SocketBindAllow": FrozenVariant("a(iiqq)", ()),
        "SocketBindDeny": FrozenVariant("a(iiqq)", ()),
        "RestrictNetworkInterfaces": FrozenVariant("(bas)", (False, ())),
        "MemoryPressureWatch": FrozenVariant("s", defaults.memory_pressure_watch),
        "MemoryPressureThresholdUSec": FrozenVariant("t", defaults.memory_pressure_threshold_usec),
        "NFTSet": FrozenVariant("a(iiss)", ()),
        "CoredumpReceive": FrozenVariant("b", False),
        "Slice": FrozenVariant("s", "app.slice"),
        "ControlGroup": FrozenVariant("s", ""),
        "ControlGroupId": FrozenVariant("t", 0),
        "MemoryCurrent": FrozenVariant("t", INFINITY),
        "MemoryPeak": FrozenVariant("t", INFINITY),
        "MemorySwapCurrent": FrozenVariant("t", INFINITY),
        "MemorySwapPeak": FrozenVariant("t", INFINITY),
        "MemoryZSwapCurrent": FrozenVariant("t", INFINITY),
        "MemoryAvailable": FrozenVariant("t", INFINITY),
        "CPUUsageNSec": FrozenVariant("t", INFINITY),
        "EffectiveCPUs": FrozenVariant("ay", b""),
        "EffectiveMemoryNodes": FrozenVariant("ay", b""),
        "TasksCurrent": FrozenVariant("t", INFINITY),
        "IPIngressBytes": FrozenVariant("t", INFINITY),
        "IPIngressPackets": FrozenVariant("t", INFINITY),
        "IPEgressBytes": FrozenVariant("t", INFINITY),
        "IPEgressPackets": FrozenVariant("t", INFINITY),
        "IOReadBytes": FrozenVariant("t", INFINITY),
        "IOReadOperations": FrozenVariant("t", INFINITY),
        "IOWriteBytes": FrozenVariant("t", INFINITY),
        "IOWriteOperations": FrozenVariant("t", INFINITY),
    }


def matches(values: dict[str, FrozenVariant], defaults: CGroupDefaults = DEFAULTS) -> bool:
    return cgroup_properties_match(tuple(values.items()), defaults=defaults)


@pytest.mark.parametrize("watch", ["off", "auto", "on", "skip"])
def test_effective_manager_defaults_are_explicit_inputs(watch: str) -> None:
    defaults = replace(
        DEFAULTS, cpu_accounting=False, io_accounting=True, block_io_accounting=False,
        memory_accounting=False, tasks_accounting=False, ip_accounting=True,
        tasks_max=INFINITY, memory_pressure_watch=watch, memory_pressure_threshold_usec=76543,
    )
    assert matches(properties())
    assert matches(properties(defaults), defaults)
    assert not matches(properties(defaults))


@pytest.mark.parametrize(("name", "replacement"), [
    ("Delegate", True), ("DelegateControllers", ("cpu",)), ("DelegateSubgroup", "foreign"),
    ("CPUAccounting", False), ("CPUWeight", 100), ("StartupCPUWeight", 100),
    ("CPUShares", 1024), ("StartupCPUShares", 1024),
    ("CPUQuotaPerSecUSec", 100000), ("CPUQuotaPeriodUSec", 100000),
    ("AllowedCPUs", b"\x01"), ("StartupAllowedCPUs", (1,)),
    ("AllowedMemoryNodes", b"\x01"), ("StartupAllowedMemoryNodes", (1,)),
    ("IOAccounting", True), ("IOWeight", 100), ("StartupIOWeight", 100),
    ("IODeviceWeight", (("/dev/example", 100),)),
    ("IOReadBandwidthMax", (("/dev/example", 100),)),
    ("IOWriteBandwidthMax", (("/dev/example", 100),)),
    ("IOReadIOPSMax", (("/dev/example", 100),)),
    ("IOWriteIOPSMax", (("/dev/example", 100),)),
    ("IODeviceLatencyTargetUSec", (("/dev/example", 100),)),
    ("BlockIOAccounting", False), ("BlockIOWeight", 100), ("StartupBlockIOWeight", 100),
    ("BlockIODeviceWeight", (("/dev/example", 100),)),
    ("BlockIOReadBandwidth", (("/dev/example", 100),)),
    ("BlockIOWriteBandwidth", (("/dev/example", 100),)),
    ("MemoryAccounting", False), ("DefaultMemoryLow", 1), ("DefaultStartupMemoryLow", 1),
    ("DefaultMemoryMin", 1), ("MemoryMin", 1), ("MemoryLow", 1), ("StartupMemoryLow", 1),
    ("MemoryHigh", 100), ("StartupMemoryHigh", 100), ("MemoryMax", 100),
    ("StartupMemoryMax", 100), ("MemorySwapMax", 0), ("StartupMemorySwapMax", 0),
    ("MemoryZSwapMax", 0), ("StartupMemoryZSwapMax", 0), ("MemoryLimit", 100),
    ("DevicePolicy", "closed"), ("DeviceAllow", (("/dev/example", "rw"),)),
    ("TasksAccounting", False), ("TasksMax", 1), ("IPAccounting", True),
    ("IPAddressAllow", ((2, b"\x7f\0\0\0", 8),)),
    ("IPAddressDeny", ((2, b"\x7f\0\0\0", 8),)),
    ("IPIngressFilterPath", ("/example/filter",)), ("IPEgressFilterPath", ("/example/filter",)),
    ("DisableControllers", ("cpu",)), ("ManagedOOMSwap", "kill"),
    ("ManagedOOMMemoryPressure", "kill"), ("ManagedOOMMemoryPressureLimit", 1),
    ("ManagedOOMPreference", "avoid"), ("BPFProgram", (("ingress", "/example/filter"),)),
    ("SocketBindAllow", ((2, 6, 1, 80),)), ("SocketBindDeny", ((2, 6, 1, 80),)),
    ("RestrictNetworkInterfaces", (True, ())),
    ("RestrictNetworkInterfaces", (False, ("eth0",))),
    ("MemoryPressureWatch", "on"), ("MemoryPressureThresholdUSec", 1),
    ("NFTSet", ((2, 0, "table", "set"),)), ("CoredumpReceive", True),
    ("Slice", "foreign.slice"),
])
def test_each_changed_configuration_refuses(name: str, replacement: FrozenValue) -> None:
    values = properties()
    values[name] = replace(values[name], value=replacement)
    assert not matches(values)


def test_accounting_observations_do_not_claim_inactivity() -> None:
    values = properties()
    values.update({
        "ControlGroup": FrozenVariant("s", "/user.slice/app.slice/example.service"),
        "ControlGroupId": FrozenVariant("t", 123),
        "MemoryCurrent": FrozenVariant("t", 4096),
        "CPUUsageNSec": FrozenVariant("t", 123456),
        "TasksCurrent": FrozenVariant("t", 3),
        "IPIngressBytes": FrozenVariant("t", 42),
        "IOWriteOperations": FrozenVariant("t", 15),
        "EffectiveCPUs": FrozenVariant("ay", b"\x03"),
        "EffectiveMemoryNodes": FrozenVariant("ay", (1, 255)),
    })
    assert matches(values)
    for name in (
        "AllowedCPUs", "StartupAllowedCPUs", "AllowedMemoryNodes", "StartupAllowedMemoryNodes",
    ):
        values[name] = FrozenVariant("ay", ())
    assert matches(values)


@pytest.mark.parametrize(("name", "variant"), [
    ("CPUAccounting", FrozenVariant("b", 1)),
    ("MemoryLow", FrozenVariant("t", False)),
    ("MemoryMax", FrozenVariant("t", -1)),
    ("DeviceAllow", FrozenVariant("a(ss)", cast(FrozenValue, []))),
    ("RestrictNetworkInterfaces", FrozenVariant("(bas)", (0, ()))),
    ("AllowedCPUs", FrozenVariant("ay", "")),
    ("EffectiveCPUs", FrozenVariant("ay", (True,))),
    ("EffectiveMemoryNodes", FrozenVariant("ay", (256,))),
    ("EffectiveMemoryNodes", FrozenVariant("ay", (-1,))),
    ("EffectiveMemoryNodes", FrozenVariant("ay", (1.0,))),
    ("EffectiveMemoryNodes", FrozenVariant("ay", cast(FrozenValue, [1]))),
    ("ControlGroup", FrozenVariant("s", "bad\0path")),
    ("ControlGroupId", FrozenVariant("t", True)),
    ("TasksCurrent", FrozenVariant("t", -1)),
    ("MemoryCurrent", FrozenVariant("t", 2**64)),
    ("CPUUsageNSec", FrozenVariant("t", 1.0)),
    ("IOReadBytes", FrozenVariant("u", 0)),
    ("ManagedOOMMemoryPressureLimit", FrozenVariant("t", 0)),
    ("Slice", FrozenVariant("o", "app.slice")),
])
def test_wrong_types_signatures_and_ranges_refuse(name: str, variant: FrozenVariant) -> None:
    values = properties()
    values[name] = variant
    assert not matches(values)


@pytest.mark.parametrize("defaults", [
    replace(DEFAULTS, cpu_accounting=cast(bool, 1)),
    replace(DEFAULTS, io_accounting=cast(bool, 0)),
    replace(DEFAULTS, block_io_accounting=cast(bool, None)),
    replace(DEFAULTS, memory_accounting=cast(bool, "yes")),
    replace(DEFAULTS, tasks_accounting=cast(bool, 1.0)),
    replace(DEFAULTS, ip_accounting=cast(bool, ())),
    replace(DEFAULTS, tasks_max=True),
    replace(DEFAULTS, tasks_max=-1),
    replace(DEFAULTS, tasks_max=2**64),
    replace(DEFAULTS, memory_pressure_watch="foreign"),
    replace(DEFAULTS, memory_pressure_watch=cast(str, [])),
    replace(DEFAULTS, memory_pressure_threshold_usec=False),
    replace(DEFAULTS, memory_pressure_threshold_usec=-1),
    replace(DEFAULTS, memory_pressure_threshold_usec=2**64),
])
def test_invalid_manager_defaults_refuse(defaults: CGroupDefaults) -> None:
    assert not matches(properties(), defaults)


def test_incomplete_duplicate_unknown_or_nonvariant_property_refuses() -> None:
    values = properties()
    values.pop("MemoryMax")
    assert not matches(values)
    values = properties()
    values["ForeignControl"] = FrozenVariant("b", False)
    assert not matches(values)
    pairs = tuple(properties().items())
    assert not cgroup_properties_match(pairs + pairs[:1], defaults=DEFAULTS)
    values = properties()
    values["Slice"] = cast(FrozenVariant, "app.slice")
    assert not matches(values)
    assert not matches(properties(), cast(CGroupDefaults, None))
