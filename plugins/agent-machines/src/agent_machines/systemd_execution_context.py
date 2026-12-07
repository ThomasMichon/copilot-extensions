"""Pure comparison of a canonical user Service's exposed execution context."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
import re

from .systemd_referenced_reader import FrozenValue, FrozenVariant

_INFINITY = 0xFFFFFFFFFFFFFFFF
_LIMITS = frozenset((
    "CPU", "FSIZE", "DATA", "STACK", "CORE", "RSS", "NOFILE", "AS",
    "NPROC", "MEMLOCK", "LOCKS", "SIGPENDING", "MSGQUEUE", "NICE", "RTPRIO", "RTTIME",
))
_OUTPUT_MODES = frozenset((
    "inherit", "null", "tty", "kmsg", "kmsg+console", "journal", "journal+console",
    "socket", "fd", "file", "append", "truncate",
))
_IMAGE_POLICY = (
    "root=verity+signed+encrypted+unprotected+absent:"
    "usr=verity+signed+encrypted+unprotected+absent:"
    "home=encrypted+unprotected+absent:srv=encrypted+unprotected+absent:"
    "tmp=encrypted+unprotected+absent:var=encrypted+unprotected+absent"
)
_FIXED = {
    **{
        name: FrozenVariant("s", "")
        for name in (
            "RootDirectory", "RootImage", "RootHashPath", "RootHashSignaturePath",
            "RootVerity", "StandardInputFileDescriptorName", "TTYPath", "SyslogIdentifier",
            "LogNamespace", "User", "Group", "PAMName", "UtmpIdentifier", "Personality",
            "NetworkNamespacePath", "IPCNamespacePath",
        )
    },
    **{
        name: FrozenVariant("as", ())
        for name in (
            "PassEnvironment", "UnsetEnvironment", "ExtensionDirectories", "ImportCredential",
            "SupplementaryGroups", "ReadWritePaths", "ReadOnlyPaths", "InaccessiblePaths",
            "ExecPaths", "NoExecPaths", "ExecSearchPath", "SystemCallArchitectures",
            "RuntimeDirectory", "StateDirectory", "CacheDirectory", "LogsDirectory",
            "ConfigurationDirectory",
        )
    },
    **{
        name: FrozenVariant("b", False)
        for name in (
            "RootEphemeral", "CPUAffinityFromNUMA", "CPUSchedulingResetOnFork", "NonBlocking",
            "TTYReset", "TTYVHangup", "TTYVTDisallocate", "DynamicUser", "SetLoginEnvironment",
            "RemoveIPC", "PrivateTmp", "PrivateDevices", "ProtectClock",
            "ProtectKernelTunables", "ProtectKernelModules", "ProtectKernelLogs",
            "ProtectControlGroups", "PrivateNetwork", "PrivateUsers", "PrivateMounts",
            "PrivateIPC", "SameProcessGroup", "NoNewPrivileges", "LockPersonality",
            "MemoryDenyWriteExecute", "RestrictRealtime", "RestrictSUIDSGID",
            "MountAPIVFS", "ProtectHostname", "MemoryKSM",
        )
    },
    **{
        name: FrozenVariant("ay", b"")
        for name in (
            "RootHash", "RootHashSignature", "CPUAffinity", "NUMAMask", "StandardInputData",
        )
    },
    **{
        name: FrozenVariant("a(ss)", ())
        for name in (
            "RootImageOptions", "LoadCredential", "LoadCredentialEncrypted", "TemporaryFileSystem",
        )
    },
    **{
        name: FrozenVariant("(bs)", (False, ""))
        for name in ("SELinuxContext", "AppArmorProfile", "SmackProcessLabel")
    },
    **{
        name: FrozenVariant("(bas)", (False, ()))
        for name in (
            "SystemCallFilter", "SystemCallLog", "RestrictAddressFamilies", "RestrictFileSystems",
        )
    },
    **{
        name: FrozenVariant("a(say)", ())
        for name in ("SetCredential", "SetCredentialEncrypted")
    },
    **{
        name: FrozenVariant("a(ssbt)", ())
        for name in ("BindPaths", "BindReadOnlyPaths")
    },
    **{
        name: FrozenVariant("a(sst)", ())
        for name in (
            "RuntimeDirectorySymlink", "StateDirectorySymlink",
            "CacheDirectorySymlink", "LogsDirectorySymlink",
        )
    },
    **{
        name + "DirectoryMode": FrozenVariant("u", 0o755)
        for name in ("Runtime", "State", "Cache", "Logs", "Configuration")
    },
    **{
        name + "ImagePolicy": FrozenVariant("s", _IMAGE_POLICY)
        for name in ("Root", "Mount", "Extension")
    },
    "EnvironmentFiles": FrozenVariant("a(sb)", ()),
    "ExtensionImages": FrozenVariant("a(sba(ss))", ()),
    "MountImages": FrozenVariant("a(ssba(ss))", ()),
    "NUMAPolicy": FrozenVariant("i", -1),
    "StandardInput": FrozenVariant("s", "null"),
    "TTYRows": FrozenVariant("q", 0xFFFF),
    "TTYColumns": FrozenVariant("q", 0xFFFF),
    "SyslogPriority": FrozenVariant("i", 30),
    "SyslogLevelPrefix": FrozenVariant("b", True),
    "SyslogLevel": FrozenVariant("i", 6),
    "SyslogFacility": FrozenVariant("i", 3),
    "LogLevelMax": FrozenVariant("i", -1),
    "LogRateLimitIntervalUSec": FrozenVariant("t", 0),
    "LogRateLimitBurst": FrozenVariant("u", 0),
    "LogExtraFields": FrozenVariant("aay", ()),
    "LogFilterPatterns": FrozenVariant("a(bs)", ()),
    "SecureBits": FrozenVariant("i", 0),
    "CapabilityBoundingSet": FrozenVariant("t", _INFINITY),
    "AmbientCapabilities": FrozenVariant("t", 0),
    "MountFlags": FrozenVariant("t", 0),
    "ProtectHome": FrozenVariant("s", "no"),
    "ProtectSystem": FrozenVariant("s", "no"),
    "UtmpMode": FrozenVariant("s", "init"),
    "IgnoreSIGPIPE": FrozenVariant("b", True),
    "RuntimeDirectoryPreserve": FrozenVariant("s", "no"),
    "TimeoutCleanUSec": FrozenVariant("t", _INFINITY),
    "KeyringMode": FrozenVariant("s", "inherit"),
    "ProtectProc": FrozenVariant("s", "default"),
    "ProcSubset": FrozenVariant("s", "all"),
}
_INHERITED = {
    "UMask": "u", "OOMScoreAdjust": "i", "CoredumpFilter": "t", "Nice": "i",
    "IOSchedulingClass": "i", "IOSchedulingPriority": "i",
    "CPUSchedulingPolicy": "i", "CPUSchedulingPriority": "i", "TimerSlackNSec": "t",
}
EXECUTION_CONTEXT_PROPERTIES = frozenset(
    _FIXED.keys() | _INHERITED.keys()
    | {f"Limit{name}{suffix}" for name in _LIMITS for suffix in ("", "Soft")}
    | {
        "Environment", "WorkingDirectory", "StandardOutput", "StandardError",
        "StandardOutputFileDescriptorName", "StandardErrorFileDescriptorName",
        "RestrictNamespaces", "SystemCallErrorNumber",
    }
)


@dataclass(frozen=True)
class ResourceLimit:
    """One effective manager resource default, infinity normalized to UINT64_MAX."""

    name: str
    soft: int
    hard: int


@dataclass(frozen=True)
class ExecContextDefaults:
    """Addressed user-manager/process defaults and an explicit systemd build profile."""

    umask: int
    resource_limits: tuple[ResourceLimit, ...]
    oom_score_adjust: int
    coredump_filter: int
    nice: int
    io_scheduling_class: int
    io_scheduling_priority: int
    cpu_scheduling_policy: int
    cpu_scheduling_priority: int
    timer_slack_nsec: int
    standard_output: str
    standard_error: str
    word_bits: int
    seccomp: bool


def _uint(value: object, maximum: int = _INFINITY) -> bool:
    return type(value) is int and 0 <= value <= maximum


def _same(actual: FrozenValue, expected: FrozenValue) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, tuple) and isinstance(expected, tuple):
        return len(actual) == len(expected) and all(
            _same(left, right) for left, right in zip(actual, expected)
        )
    return actual == expected


def _defaults_valid(defaults: ExecContextDefaults) -> bool:
    if not isinstance(defaults, ExecContextDefaults):
        return False
    if (
        not _uint(defaults.umask, 0o777)
        or not _uint(defaults.coredump_filter)
        or not _uint(defaults.timer_slack_nsec)
        or type(defaults.word_bits) is not int or defaults.word_bits not in (32, 64)
        or type(defaults.seccomp) is not bool
        or not isinstance(defaults.standard_output, str)
        or defaults.standard_output not in _OUTPUT_MODES
        or not isinstance(defaults.standard_error, str)
        or defaults.standard_error not in _OUTPUT_MODES
    ):
        return False
    for value, minimum, maximum in (
        (defaults.oom_score_adjust, -1000, 1000), (defaults.nice, -20, 19),
        (defaults.io_scheduling_class, 0, 3), (defaults.io_scheduling_priority, 0, 7),
        (defaults.cpu_scheduling_policy, 0, 0x7FFFFFFF),
        (defaults.cpu_scheduling_priority, 0, 99),
    ):
        if type(value) is not int or not minimum <= value <= maximum:
            return False
    if not isinstance(defaults.resource_limits, tuple):
        return False
    names: set[str] = set()
    for limit in defaults.resource_limits:
        if (
            not isinstance(limit, ResourceLimit) or not isinstance(limit.name, str)
            or limit.name not in _LIMITS or limit.name in names
            or not _uint(limit.soft) or not _uint(limit.hard) or limit.soft > limit.hard
        ):
            return False
        names.add(limit.name)
    return names == _LIMITS


def execution_context_properties_match(
    properties: tuple[tuple[str, FrozenVariant], ...],
    *,
    expected_working_directory: str,
    expected_environment: tuple[str, ...],
    defaults: ExecContextDefaults,
) -> bool:
    """Compare the 173 GetAll-visible properties of systemd 255's bus_exec_vtable.

    Expected directory and decoded Environment assignments come from an already
    admitted canonical user oneshot rendering, including historical no-PATH
    forms. This is not a unit-file parser. Defaults must come independently from
    the addressed manager/process, not the unit being compared. The 16 resource
    defaults carry both soft and hard limits; umask, OOM, scheduling, coredump,
    timer slack and output modes are not assumed universal host constants.
    Build word size and seccomp support select architecture/build-dependent
    initial values. Five hidden obsolete aliases are not GetAll properties.

    Missing, duplicate, extra, malformed or changed values refuse. Some stored
    fields are not exposed (for example file-backed stdio paths), and getters
    can mask defaults. A match is not complete stored-definition/file/manager
    binding, inactivity, ownership or retirement permission. This pure unwired
    helper performs no I/O and must not veto an incoming installation.
    """
    if (
        not _defaults_valid(defaults)
        or not isinstance(expected_working_directory, str)
        or any(c in expected_working_directory for c in "\0\n\r%")
        or not expected_working_directory.startswith("/")
        or expected_working_directory.startswith("//")
        or ".." in PurePosixPath(expected_working_directory).parts
        or str(PurePosixPath(expected_working_directory)) != expected_working_directory
        or not isinstance(expected_environment, tuple)
        or any(
            not isinstance(entry, str) or any(c in entry for c in "\0\n\r%")
            or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", entry) is None
            for entry in expected_environment
        )
        or len({entry.split("=", 1)[0] for entry in expected_environment})
        != len(expected_environment)
    ):
        return False
    values = dict(properties)
    if len(values) != len(properties) or values.keys() != EXECUTION_CONTEXT_PROPERTIES:
        return False
    inherited = (
        defaults.umask, defaults.oom_score_adjust, defaults.coredump_filter, defaults.nice,
        defaults.io_scheduling_class, defaults.io_scheduling_priority,
        defaults.cpu_scheduling_policy, defaults.cpu_scheduling_priority, defaults.timer_slack_nsec,
    )
    expected = {
        **_FIXED,
        **{
            name: FrozenVariant(signature, value)
            for (name, signature), value in zip(_INHERITED.items(), inherited)
        },
        **{
            f"Limit{limit.name}{suffix}": FrozenVariant("t", value)
            for limit in defaults.resource_limits
            for suffix, value in (("", limit.hard), ("Soft", limit.soft))
        },
        "WorkingDirectory": FrozenVariant("s", expected_working_directory),
        "Environment": FrozenVariant("as", expected_environment),
        "RestrictNamespaces": FrozenVariant("t", (1 << defaults.word_bits) - 1),
        "SystemCallErrorNumber": FrozenVariant("i", 2147483646 if defaults.seccomp else 0),
    }
    for stream, mode in (("Output", defaults.standard_output), ("Error", defaults.standard_error)):
        expected["Standard" + stream] = FrozenVariant("s", mode)
        expected["Standard" + stream + "FileDescriptorName"] = FrozenVariant(
            "s", ("stdout" if stream == "Output" else "stderr") if mode == "fd" else "",
        )
    for name, actual in values.items():
        wanted = expected[name]
        if not isinstance(actual, FrozenVariant) or actual.signature != wanted.signature:
            return False
        if wanted.signature == "ay":
            if not (_same(actual.value, b"") or _same(actual.value, ())):
                return False
        elif not _same(actual.value, wanted.value):
            return False
    return True
