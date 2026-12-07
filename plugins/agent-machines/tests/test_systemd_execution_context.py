"""Synthetic execution-context controls, not native or retirement acceptance."""

from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from agent_machines.systemd_execution_context import (
    ExecContextDefaults,
    ResourceLimit,
    execution_context_properties_match,
)
from agent_machines.systemd_referenced_reader import FrozenValue, FrozenVariant

INFINITY = 0xFFFFFFFFFFFFFFFF
LIMIT_NAMES = (
    "CPU", "FSIZE", "DATA", "STACK", "CORE", "RSS", "NOFILE", "AS",
    "NPROC", "MEMLOCK", "LOCKS", "SIGPENDING", "MSGQUEUE", "NICE", "RTPRIO", "RTTIME",
)
DEFAULTS = ExecContextDefaults(
    umask=0o027,
    resource_limits=tuple(
        ResourceLimit(name, 100 + i, 200 + i) for i, name in enumerate(LIMIT_NAMES)
    ),
    oom_score_adjust=25, coredump_filter=0x33, nice=3,
    io_scheduling_class=2, io_scheduling_priority=4,
    cpu_scheduling_policy=0, cpu_scheduling_priority=0, timer_slack_nsec=50000,
    standard_output="journal", standard_error="inherit", word_bits=64, seccomp=True,
)
DIRECTORY = "/home/example/.agent-machines"
ENVIRONMENT = (
    "PATH=/home/example/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
)


def properties(
    defaults: ExecContextDefaults = DEFAULTS,
    directory: str = DIRECTORY,
    environment: tuple[str, ...] = ENVIRONMENT,
) -> dict[str, FrozenVariant]:
    result = {
        "Environment": FrozenVariant("as", environment),
        "EnvironmentFiles": FrozenVariant("a(sb)", ()),
        "PassEnvironment": FrozenVariant("as", ()),
        "UnsetEnvironment": FrozenVariant("as", ()),
        "UMask": FrozenVariant("u", defaults.umask),
        "WorkingDirectory": FrozenVariant("s", directory),
        "RootDirectory": FrozenVariant("s", ""),
        "RootImage": FrozenVariant("s", ""),
        "RootImageOptions": FrozenVariant("a(ss)", ()),
        "RootHash": FrozenVariant("ay", b""),
        "RootHashPath": FrozenVariant("s", ""),
        "RootHashSignature": FrozenVariant("ay", b""),
        "RootHashSignaturePath": FrozenVariant("s", ""),
        "RootVerity": FrozenVariant("s", ""),
        "RootEphemeral": FrozenVariant("b", False),
        "ExtensionDirectories": FrozenVariant("as", ()),
        "ExtensionImages": FrozenVariant("a(sba(ss))", ()),
        "MountImages": FrozenVariant("a(ssba(ss))", ()),
        "OOMScoreAdjust": FrozenVariant("i", defaults.oom_score_adjust),
        "CoredumpFilter": FrozenVariant("t", defaults.coredump_filter),
        "Nice": FrozenVariant("i", defaults.nice),
        "IOSchedulingClass": FrozenVariant("i", defaults.io_scheduling_class),
        "IOSchedulingPriority": FrozenVariant("i", defaults.io_scheduling_priority),
        "CPUSchedulingPolicy": FrozenVariant("i", defaults.cpu_scheduling_policy),
        "CPUSchedulingPriority": FrozenVariant("i", defaults.cpu_scheduling_priority),
        "CPUAffinity": FrozenVariant("ay", b""),
        "CPUAffinityFromNUMA": FrozenVariant("b", False),
        "NUMAPolicy": FrozenVariant("i", -1),
        "NUMAMask": FrozenVariant("ay", b""),
        "TimerSlackNSec": FrozenVariant("t", defaults.timer_slack_nsec),
        "CPUSchedulingResetOnFork": FrozenVariant("b", False),
        "NonBlocking": FrozenVariant("b", False),
        "StandardInput": FrozenVariant("s", "null"),
        "StandardInputFileDescriptorName": FrozenVariant("s", ""),
        "StandardInputData": FrozenVariant("ay", b""),
        "StandardOutput": FrozenVariant("s", defaults.standard_output),
        "StandardOutputFileDescriptorName": FrozenVariant(
            "s", "stdout" if defaults.standard_output == "fd" else "",
        ),
        "StandardError": FrozenVariant("s", defaults.standard_error),
        "StandardErrorFileDescriptorName": FrozenVariant(
            "s", "stderr" if defaults.standard_error == "fd" else "",
        ),
        "TTYPath": FrozenVariant("s", ""),
        "TTYReset": FrozenVariant("b", False),
        "TTYVHangup": FrozenVariant("b", False),
        "TTYVTDisallocate": FrozenVariant("b", False),
        "TTYRows": FrozenVariant("q", 65535),
        "TTYColumns": FrozenVariant("q", 65535),
        "SyslogPriority": FrozenVariant("i", 30),
        "SyslogIdentifier": FrozenVariant("s", ""),
        "SyslogLevelPrefix": FrozenVariant("b", True),
        "SyslogLevel": FrozenVariant("i", 6),
        "SyslogFacility": FrozenVariant("i", 3),
        "LogLevelMax": FrozenVariant("i", -1),
        "LogRateLimitIntervalUSec": FrozenVariant("t", 0),
        "LogRateLimitBurst": FrozenVariant("u", 0),
        "LogExtraFields": FrozenVariant("aay", ()),
        "LogFilterPatterns": FrozenVariant("a(bs)", ()),
        "LogNamespace": FrozenVariant("s", ""),
        "SecureBits": FrozenVariant("i", 0),
        "CapabilityBoundingSet": FrozenVariant("t", INFINITY),
        "AmbientCapabilities": FrozenVariant("t", 0),
        "User": FrozenVariant("s", ""),
        "Group": FrozenVariant("s", ""),
        "DynamicUser": FrozenVariant("b", False),
        "SetLoginEnvironment": FrozenVariant("b", False),
        "RemoveIPC": FrozenVariant("b", False),
        "SetCredential": FrozenVariant("a(say)", ()),
        "SetCredentialEncrypted": FrozenVariant("a(say)", ()),
        "LoadCredential": FrozenVariant("a(ss)", ()),
        "LoadCredentialEncrypted": FrozenVariant("a(ss)", ()),
        "ImportCredential": FrozenVariant("as", ()),
        "SupplementaryGroups": FrozenVariant("as", ()),
        "PAMName": FrozenVariant("s", ""),
        "ReadWritePaths": FrozenVariant("as", ()),
        "ReadOnlyPaths": FrozenVariant("as", ()),
        "InaccessiblePaths": FrozenVariant("as", ()),
        "ExecPaths": FrozenVariant("as", ()),
        "NoExecPaths": FrozenVariant("as", ()),
        "ExecSearchPath": FrozenVariant("as", ()),
        "MountFlags": FrozenVariant("t", 0),
        "PrivateTmp": FrozenVariant("b", False),
        "PrivateDevices": FrozenVariant("b", False),
        "ProtectClock": FrozenVariant("b", False),
        "ProtectKernelTunables": FrozenVariant("b", False),
        "ProtectKernelModules": FrozenVariant("b", False),
        "ProtectKernelLogs": FrozenVariant("b", False),
        "ProtectControlGroups": FrozenVariant("b", False),
        "PrivateNetwork": FrozenVariant("b", False),
        "PrivateUsers": FrozenVariant("b", False),
        "PrivateMounts": FrozenVariant("b", False),
        "PrivateIPC": FrozenVariant("b", False),
        "ProtectHome": FrozenVariant("s", "no"),
        "ProtectSystem": FrozenVariant("s", "no"),
        "SameProcessGroup": FrozenVariant("b", False),
        "UtmpIdentifier": FrozenVariant("s", ""),
        "UtmpMode": FrozenVariant("s", "init"),
        "SELinuxContext": FrozenVariant("(bs)", (False, "")),
        "AppArmorProfile": FrozenVariant("(bs)", (False, "")),
        "SmackProcessLabel": FrozenVariant("(bs)", (False, "")),
        "IgnoreSIGPIPE": FrozenVariant("b", True),
        "NoNewPrivileges": FrozenVariant("b", False),
        "SystemCallFilter": FrozenVariant("(bas)", (False, ())),
        "SystemCallArchitectures": FrozenVariant("as", ()),
        "SystemCallErrorNumber": FrozenVariant("i", 2147483646 if defaults.seccomp else 0),
        "SystemCallLog": FrozenVariant("(bas)", (False, ())),
        "Personality": FrozenVariant("s", ""),
        "LockPersonality": FrozenVariant("b", False),
        "RestrictAddressFamilies": FrozenVariant("(bas)", (False, ())),
        "RuntimeDirectorySymlink": FrozenVariant("a(sst)", ()),
        "RuntimeDirectoryPreserve": FrozenVariant("s", "no"),
        "RuntimeDirectoryMode": FrozenVariant("u", 0o755),
        "RuntimeDirectory": FrozenVariant("as", ()),
        "StateDirectorySymlink": FrozenVariant("a(sst)", ()),
        "StateDirectoryMode": FrozenVariant("u", 0o755),
        "StateDirectory": FrozenVariant("as", ()),
        "CacheDirectorySymlink": FrozenVariant("a(sst)", ()),
        "CacheDirectoryMode": FrozenVariant("u", 0o755),
        "CacheDirectory": FrozenVariant("as", ()),
        "LogsDirectorySymlink": FrozenVariant("a(sst)", ()),
        "LogsDirectoryMode": FrozenVariant("u", 0o755),
        "LogsDirectory": FrozenVariant("as", ()),
        "ConfigurationDirectoryMode": FrozenVariant("u", 0o755),
        "ConfigurationDirectory": FrozenVariant("as", ()),
        "TimeoutCleanUSec": FrozenVariant("t", INFINITY),
        "MemoryDenyWriteExecute": FrozenVariant("b", False),
        "RestrictRealtime": FrozenVariant("b", False),
        "RestrictSUIDSGID": FrozenVariant("b", False),
        "RestrictNamespaces": FrozenVariant("t", (1 << defaults.word_bits) - 1),
        "RestrictFileSystems": FrozenVariant("(bas)", (False, ())),
        "BindPaths": FrozenVariant("a(ssbt)", ()),
        "BindReadOnlyPaths": FrozenVariant("a(ssbt)", ()),
        "TemporaryFileSystem": FrozenVariant("a(ss)", ()),
        "MountAPIVFS": FrozenVariant("b", False),
        "KeyringMode": FrozenVariant("s", "inherit"),
        "ProtectProc": FrozenVariant("s", "default"),
        "ProcSubset": FrozenVariant("s", "all"),
        "ProtectHostname": FrozenVariant("b", False),
        "MemoryKSM": FrozenVariant("b", False),
        "NetworkNamespacePath": FrozenVariant("s", ""),
        "IPCNamespacePath": FrozenVariant("s", ""),
    }
    for limit in defaults.resource_limits:
        result[f"Limit{limit.name}"] = FrozenVariant("t", limit.hard)
        result[f"Limit{limit.name}Soft"] = FrozenVariant("t", limit.soft)
    policy = (
        "root=verity+signed+encrypted+unprotected+absent:"
        "usr=verity+signed+encrypted+unprotected+absent:"
        "home=encrypted+unprotected+absent:srv=encrypted+unprotected+absent:"
        "tmp=encrypted+unprotected+absent:var=encrypted+unprotected+absent"
    )
    for name in ("RootImagePolicy", "MountImagePolicy", "ExtensionImagePolicy"):
        result[name] = FrozenVariant("s", policy)
    return result


def matches(
    values: dict[str, FrozenVariant],
    defaults: ExecContextDefaults = DEFAULTS,
    directory: str = DIRECTORY,
    environment: tuple[str, ...] = ENVIRONMENT,
) -> bool:
    return execution_context_properties_match(
        tuple(values.items()), expected_working_directory=directory,
        expected_environment=environment, defaults=defaults,
    )


@pytest.mark.parametrize(("directory", "environment"), [
    (DIRECTORY, ENVIRONMENT), (DIRECTORY, ()),
    ("/home/example space/.agent-machines", ("PATH=/home/example space/.local/bin:/usr/bin",)),
])
def test_canonical_directory_and_decoded_environment_are_required(
    directory: str, environment: tuple[str, ...],
) -> None:
    values = properties(directory=directory, environment=environment)
    assert matches(values, directory=directory, environment=environment)
    assert not matches(values, directory="/other")
    assert not matches(values, environment=("PATH=/foreign",))


@pytest.mark.parametrize("name", sorted(properties()))
def test_each_changed_or_missing_property_refuses(name: str) -> None:
    values = properties()
    variant = values.pop(name)
    assert not matches(values)
    value = variant.value
    replacement: FrozenValue
    if type(value) is bool:
        replacement = not value
    elif type(value) is int:
        replacement = value - 1
    elif isinstance(value, str):
        replacement = "foreign"
    elif isinstance(value, bytes):
        replacement = b"\x01"
    else:
        replacement = ("foreign",)
    values[name] = replace(variant, value=replacement)
    assert not matches(values)


def test_manager_process_and_build_defaults_are_not_host_constants() -> None:
    assert matches(properties())
    defaults = replace(
        DEFAULTS, umask=0o077, oom_score_adjust=-100, coredump_filter=0xFF, nice=-5,
        io_scheduling_class=1, io_scheduling_priority=7,
        cpu_scheduling_policy=2, cpu_scheduling_priority=50, timer_slack_nsec=12345,
        standard_output="fd", standard_error="fd", word_bits=32, seccomp=False,
        resource_limits=tuple(ResourceLimit(name, INFINITY, INFINITY) for name in LIMIT_NAMES),
    )
    values = properties(defaults)
    assert matches(values, defaults)
    assert not matches(values)
    values["StandardOutputFileDescriptorName"] = FrozenVariant("s", "")
    assert not matches(values, defaults)


@pytest.mark.parametrize(("name", "variant"), [
    ("PrivateTmp", FrozenVariant("b", 0)),
    ("UMask", FrozenVariant("u", True)),
    ("LogRateLimitBurst", FrozenVariant("u", False)),
    ("LimitCPUSoft", FrozenVariant("t", 100.0)),
    ("NUMAPolicy", FrozenVariant("u", -1)),
    ("TTYRows", FrozenVariant("u", 65535)),
    ("SyslogFacility", FrozenVariant("i", 24)),
    ("SystemCallFilter", FrozenVariant("(bas)", (0, ()))),
    ("SELinuxContext", FrozenVariant("(bs)", (0, ""))),
    ("RootHash", FrozenVariant("ay", "")),
    ("CPUAffinity", FrozenVariant("ay", (False,))),
    ("EnvironmentFiles", FrozenVariant("a(sb)", cast(FrozenValue, []))),
    ("Environment", FrozenVariant("as", cast(FrozenValue, list(ENVIRONMENT)))),
    ("RootImagePolicy", FrozenVariant("s", "")),
    ("StandardOutputFileDescriptorName", FrozenVariant("s", "stdout")),
])
def test_wrong_types_signatures_and_getter_default_guesses_refuse(
    name: str, variant: FrozenVariant,
) -> None:
    values = properties()
    values[name] = variant
    assert not matches(values)


@pytest.mark.parametrize("defaults", [
    replace(DEFAULTS, umask=True), replace(DEFAULTS, umask=0o1000),
    replace(DEFAULTS, oom_score_adjust=1001), replace(DEFAULTS, nice=-21),
    replace(DEFAULTS, io_scheduling_class=4), replace(DEFAULTS, io_scheduling_priority=8),
    replace(DEFAULTS, cpu_scheduling_policy=False),
    replace(DEFAULTS, cpu_scheduling_priority=100),
    replace(DEFAULTS, coredump_filter=-1), replace(DEFAULTS, timer_slack_nsec=2**64),
    replace(DEFAULTS, word_bits=16), replace(DEFAULTS, word_bits=cast(int, 64.0)),
    replace(DEFAULTS, seccomp=cast(bool, 1)),
    replace(DEFAULTS, standard_output="foreign"),
    replace(DEFAULTS, standard_error=cast(str, [])),
    replace(DEFAULTS, resource_limits=DEFAULTS.resource_limits[:-1]),
    replace(DEFAULTS, resource_limits=DEFAULTS.resource_limits + DEFAULTS.resource_limits[:1]),
    replace(DEFAULTS, resource_limits=cast(tuple[ResourceLimit, ...], [])),
    replace(DEFAULTS, resource_limits=(ResourceLimit("FOREIGN", 0, 0),)),
    replace(DEFAULTS, resource_limits=(ResourceLimit("CPU", -1, 200),)),
    replace(DEFAULTS, resource_limits=(ResourceLimit("CPU", 1, True),)),
    replace(DEFAULTS, resource_limits=(ResourceLimit("CPU", 300, 200),)),
    replace(DEFAULTS, resource_limits=cast(tuple[ResourceLimit, ...], ("CPU",))),
])
def test_invalid_defaults_refuse(defaults: ExecContextDefaults) -> None:
    assert not matches(properties(), defaults)


@pytest.mark.parametrize(("directory", "environment"), [
    ("relative", ENVIRONMENT), ("!/home/example", ENVIRONMENT), ("~", ENVIRONMENT),
    ("//home/example", ENVIRONMENT), ("/home/../example", ENVIRONMENT),
    ("/home//example", ENVIRONMENT), ("/home/example/", ENVIRONMENT),
    ("/home/%u", ENVIRONMENT), ("/bad\0path", ENVIRONMENT),
    (DIRECTORY, ("PATH=%h/bin",)), (DIRECTORY, ("PATH=/usr/bin\n",)),
    (DIRECTORY, ("MISSING_EQUALS",)), (DIRECTORY, ("BAD KEY=value",)),
    (DIRECTORY, ("PATH=/bin", "PATH=/usr/bin")),
    (DIRECTORY, cast(tuple[str, ...], [*ENVIRONMENT])),
    (DIRECTORY, cast(tuple[str, ...], (None,))),
])
def test_unsupported_canonical_inputs_refuse(
    directory: str, environment: tuple[str, ...],
) -> None:
    assert not matches(properties(), directory=directory, environment=environment)


def test_empty_byte_arrays_accept_both_frozen_encodings_but_aliases_do_not() -> None:
    values = properties()
    for name in ("RootHash", "RootHashSignature", "CPUAffinity", "NUMAMask", "StandardInputData"):
        values[name] = FrozenVariant("ay", ())
    assert matches(values)
    for alias in (
        "Capabilities", "ReadWriteDirectories", "ReadOnlyDirectories",
        "InaccessibleDirectories", "IOScheduling", "ForeignProperty",
    ):
        assert not matches({**values, alias: FrozenVariant("s", "")})
    pairs = tuple(values.items())
    assert not execution_context_properties_match(
        pairs + pairs[:1], expected_working_directory=DIRECTORY,
        expected_environment=ENVIRONMENT, defaults=DEFAULTS,
    )
    values["WorkingDirectory"] = cast(FrozenVariant, DIRECTORY)
    assert not matches(values)
    assert not matches(properties(), cast(ExecContextDefaults, None))
