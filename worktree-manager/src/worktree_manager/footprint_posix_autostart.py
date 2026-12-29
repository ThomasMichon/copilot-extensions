"""Read-only evidence for the primary systemd units after a footprint switch."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import os
from pathlib import Path
import shlex
import stat
import subprocess
from typing import Any

from .footprint_migration_registration_backends import Systemctl, run_systemctl
from .footprint_migration_state import suite_root

_UNITS = ("agent-vault", "agent-bridge", "agent-dispatch", "agent-dispatch-supervisor")
_PROPERTIES = ("Id", "LoadState", "UnitFileState", "FragmentPath", "NeedDaemonReload", "DropInPaths")
_UNIT_BYTES = 64 * 1024
UnitReader = Callable[[Path, int], bytes | None]
_STARTUP_OVERRIDES = frozenset({
    "BASH_ENV", "ENV", "PYTHONHOME", "PYTHONPATH", "AGENT_RT_ROOT", "AGENT_RT_PY",
})
_FILESYSTEM_OVERRIDES = (
    "RootDirectory", "RootImage", "BindPaths", "BindReadOnlyPaths", "MountImages",
    "ExtensionImages", "ExtensionDirectories", "TemporaryFileSystem",
)


def _app(role: str) -> str:
    return "agent-dispatch" if role == "agent-dispatch-supervisor" else role


def _selected_unit(role: str, root: Path) -> str:
    identity = str(root)
    if role != "agent-bridge":
        identity = identity.replace("\\", "/").translate(str.maketrans(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz",
        ))
    return f"{role}-{hashlib.sha256(os.fsencode(identity)).hexdigest()[:12]}.service"


def _service_fields(unit: str) -> dict[str, list[str]]:
    entries: dict[str, list[str]] = {}
    section = ""
    for raw in unit.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
        elif section == "Service" and not line.startswith(("#", ";")):
            key, separator, value = line.partition("=")
            if separator:
                entries.setdefault(key.strip(), []).append(value.strip())
    return entries


def _environment(fields: dict[str, list[str]]) -> list[str]:
    assignments: list[str] = []
    for line in fields.get("Environment", []):
        if not line:
            assignments.clear()
        else:
            assignments.extend(shlex.split(line))
    return assignments


def _published_launcher(role: str, root: Path) -> Path | None:
    home = root.parent.parent.parent
    if role not in ("agent-bridge", "agent-vault") or root != suite_root(home) / "apps" / role:
        return None
    return home / ".local/bin" / role


def _target_matches(text: str, role: str, name: str, root: Path) -> bool:
    if any(line.rstrip().endswith("\\") for line in text.splitlines()):
        return False
    fields = _service_fields(text)
    workdirs = fields.get("WorkingDirectory", [])
    entries = fields.get("ExecStart", [])
    if len(workdirs) != 1 or len(entries) != 1 or any(
        fields.get(key) for key in ("ExecCondition", "ExecStartPre", "ExecStartPost", *_FILESYSTEM_OVERRIDES)
    ):
        return False
    if role == "agent-vault" and workdirs == [str(root).replace("%", "%%") + "/."]:
        return _selected_vault_target(fields, name, root, shlex.split(entries[0]))
    owner_root = str(root).replace("%", "%%") if role == "agent-bridge" else str(root)
    if workdirs[0] != owner_root + ("/." if role == "agent-bridge" else ""):
        return False
    argv = shlex.split(entries[0])
    launcher = _published_launcher(role, root)
    if role == "agent-bridge" and launcher is not None and argv == [str(launcher).replace("%", "%%"), "start"]:
        return (
            not fields.get("Environment")
            and fields.get("UnsetEnvironment") == [
                "AGENT_BRIDGE_INSTALL_DIR AGENT_BRIDGE_HOME AGENT_BRIDGE_CONFIG_DIR",
            ]
            and fields.get("KillMode") == ["process"]
        )
    owner_key = {
        "agent-vault": "AGENT_VAULT_HOME",
        "agent-bridge": "AGENT_BRIDGE_INSTALL_DIR",
    }.get(role, "AGENT_DISPATCH_INSTALL_DIR")
    owner_values = [
        value.partition("=")[2] for value in _environment(fields) if value.partition("=")[0] == owner_key
    ]
    if owner_values != [owner_root] or fields.get("UnsetEnvironment"):
        return False
    # Only the canonical simple launch forms qualify; don't interpret a shell
    # program or expand variables from a unit.
    if role == "agent-vault":
        if (
            len(argv) not in (9, 10)
            or argv[4:8] != ["--foreground", "--persistent", "--handoff-stdin", "--configuration-root"]
            or not Path(argv[8]).is_absolute()
            or argv[9:] not in ([], ["--native-default-owner"])
        ):
            return False
        for index, value in enumerate(argv):
            if index == 8:
                value = value.replace("%%", "").replace("$$", "")
            if "$" in value or "%" in value or "\n" in value or "\\" in value:
                return False
        return (
            argv[:2] == ["/bin/sh", str(root / "bin/vault-service.sh")]
            and Path(argv[2]).is_relative_to(root / "versions") and ".." not in Path(argv[2]).parts
            and argv[3] == str(root)
        )
    if any(any(character in value for character in ("\n", "\\", "$", "%")) for value in argv):
        return False
    if role == "agent-bridge":
        return argv == ["/bin/bash", "bin/start-agent-bridge"]
    if role == "agent-dispatch":
        return argv == [
            "/usr/bin/env", "AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch", "/bin/bash",
            str(root / "bin/runtime-gate.sh"), "serve",
        ]
    return argv == [str(root / "supervise-service.sh"), "--systemd-unit", name]


def _selected_vault_target(fields: dict[str, list[str]], name: str, root: Path, argv: list[str]) -> bool:
    launcher = root / "vault-foreground-boot.py"
    if (
        _published_launcher("agent-vault", root) is None
        or name != _selected_unit("agent-vault", root)
        or len(argv) not in (7, 8)
        or not Path(argv[0]).is_absolute()
        or argv[1:6] != [
            "-I", "-S", "-B", str(launcher).replace("%", "%%").replace("$", "$$"), "--configuration-root",
        ]
        or not Path(argv[6]).is_absolute()
        or any(char in argv[6].replace("%%", "").replace("$$", "") for char in "%$\r\n")
        or argv[7:] not in ([], ["--native-default-owner"])
        or fields.get("UnsetEnvironment") != [
            "AGENT_VAULT_HOME AGENT_VAULT_RUN_DIR AGENT_VAULT_CACHE_DIR AGENT_VAULT_CORE_RUN_DIR "
            "AGENT_VAULT_INSTALLATION_ID",
        ]
    ):
        return False
    bindings = [value.partition("=") for value in _environment(fields)]
    if len(bindings) != 5 or any(not delimiter for _, delimiter, _ in bindings):
        return False
    environment = {key: value for key, _, value in bindings}
    path = environment.get("AGENT_VAULT_CONFIG", "")
    literal = str(root).replace("%", "%%")
    return (
        environment == {
            "AGENT_VAULT_SYSTEMD_UNIT": name, "AGENT_VAULT_CONFIG": path,
            "AGENT_VAULT_SOCKET": f"{literal}/run/agent-vault.sock",
            "AGENT_VAULT_PID": f"{literal}/run/agent-vault-service.pid",
            "AGENT_VAULT_LOG": f"{literal}/logs/agent-vault-service.log",
        }
        and Path(path).is_absolute()
        and not any(char in path.replace("%%", "") for char in "%\r\n")
    )


def _startup_environment_observed(text: str, role: str, root: Path) -> bool:
    fields = _service_fields(text)
    keys = {item.partition("=")[0] for item in _environment(fields)}
    if keys & _STARTUP_OVERRIDES or any(key.startswith("LD_") for key in keys) or fields.get("PassEnvironment"):
        return False
    files = fields.get("EnvironmentFile", [])
    if not files:
        return True
    canonical = {"agent-dispatch": "service.env", "agent-dispatch-supervisor": "supervisor.env"}.get(role)
    if canonical is None or files != [f"-{root / canonical}"]:
        return False
    # Do not open potentially credential-bearing overrides. Only an absent
    # canonical optional file rules out file-based startup overrides.
    try:
        (root / canonical).lstat()
    except FileNotFoundError:
        return True
    return False


def _manager_rows(out: str) -> dict[str, dict[str, str]]:
    if len(out) > _UNIT_BYTES:
        raise ValueError("systemd evidence exceeds budget")
    result: dict[str, dict[str, str]] = {}
    for block in out.strip("\n").split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            key, separator, value = line.partition("=")
            if not separator or key not in _PROPERTIES or key in fields:
                raise ValueError("ambiguous systemd properties")
            fields[key] = value
        if not fields:
            continue
        name = fields.get("Id")
        if not name or name in result:
            raise ValueError("ambiguous systemd unit identity")
        result[name] = fields
    return result


def _target_status(
    role: str, name: str, root: Path, fragment: Path, fields: dict[str, str], read_unit: UnitReader,
    *, qualified_frontdoors: frozenset[tuple[Path, Path]] = frozenset(),
    vault_bootstrap: Path | None = None,
) -> str:
    if not fields:
        return "unobserved"
    if fields.get("LoadState") == "not-found":
        return "missing"
    if fields.get("LoadState") == "masked":
        return "masked"
    if fields.get("LoadState") != "loaded" or fields.get("FragmentPath") != str(fragment):
        return "foreign-or-unloaded"
    if fields.get("NeedDaemonReload") != "no" or fields.get("DropInPaths") != "":
        return "manager-evidence-incomplete"
    if not fields.get("UnitFileState"):
        return "unobserved"
    try:
        getuid = getattr(os, "getuid", None)
        if getuid is None or fragment.lstat().st_uid != getuid():
            return "foreign-owner"
        raw = read_unit(fragment, _UNIT_BYTES)
        if raw is None:
            return "unobserved"
        text = raw.decode("utf-8")
        if not _target_matches(text, role, name, root):
            return "target-mismatch"
        if not _startup_environment_observed(text, role, root):
            return "environment-unverified"
        launcher = _published_launcher(role, root)
        service = _service_fields(text)
        argv = shlex.split(service["ExecStart"][0])
        if role == "agent-vault" and _selected_vault_target(service, name, root, argv):
            if vault_bootstrap is None or argv[0] != str(vault_bootstrap).replace("%", "%%"):
                return "launcher-unverified"
        if launcher is not None and argv[0] == str(launcher).replace("%", "%%"):
            if (launcher, root) not in qualified_frontdoors:
                return "launcher-unverified"
            info = launcher.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != getuid() or info.st_mode & 0o022 or not os.access(launcher, os.X_OK):
                return "launcher-unverified"
    except (OSError, ValueError):
        return "unobserved"
    return "verified" if fields["UnitFileState"] == "enabled" else "not-persistently-enabled"


def inspect(
    home: Path, *, systemctl: Systemctl = run_systemctl, read_unit: UnitReader,
    qualified_frontdoors: frozenset[tuple[Path, Path]] = frozenset(),
    vault_bootstrap: Path | None = None,
) -> dict[str, Any]:
    """Verify default primary registrations, not named profiles or service readiness."""
    roots = suite_root(home) / "apps"
    unit_dir = home / ".config" / "systemd" / "user"
    queries = [(role, _selected_unit(role, roots / _app(role)), f"{role}.service") for role in _UNITS]
    names = [name for _role, current, previous in queries for name in (current, previous)]
    try:
        code, out = systemctl(["show", "--all", *(f"--property={key}" for key in _PROPERTIES), "--", *names])
        rows = _manager_rows(out)
        if (code != 0 and not rows) or rows.keys() - set(names):
            raise ValueError("systemd did not return admitted unit evidence")
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"state": "unavailable", "reason": "systemd-user-manager-unavailable"}
    report = []
    for role, name, legacy in queries:
        selected_row, legacy_row = rows.get(name, {}), rows.get(legacy, {})
        state = _target_status(
            role, name, roots / _app(role), unit_dir / name, selected_row, read_unit,
            qualified_frontdoors=qualified_frontdoors, vault_bootstrap=vault_bootstrap,
        )
        report.append({"role": role, "unit": name, "state": state, "legacy_unit": legacy,
                       "unit_file_state": _enablement(selected_row), "legacy_unit_state": _enablement(legacy_row)})
    return {"state": "observed" if len(rows) == len(names) else "partial",
            "scope": "primary-systemd-user-units", "units": report}


def _enablement(fields: dict[str, str]) -> str:
    return fields.get("UnitFileState") or (
        "not-found" if fields.get("LoadState") == "not-found" else "unobserved"
    )
