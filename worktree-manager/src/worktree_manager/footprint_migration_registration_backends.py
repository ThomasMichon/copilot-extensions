"""The OS registrations ``footprint migrate`` holds: list, capture, disable, enable.

Windows: the current user's scheduled tasks (outside ``\\Microsoft\\``) and its
``HKCU`` Run values. A Run value is disabled the way Task Manager's Startup tab
does it, through its ``StartupApproved`` entry, so the value itself is kept.
POSIX: systemd user units under ``~/.config/systemd/user``, where the legacy
installers write them. A unit is enabled while a ``*.wants``/``*.requires``
link names it; disabling removes exactly those links and stops an active timer,
socket or path unit, and enabling puts them back. Nothing here deletes a
registration.
"""

from __future__ import annotations

import base64
import importlib
import json
import os
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

TASK = "scheduled-task"
RUN_VALUE = "run-value"
SYSTEMD_UNIT = "systemd-unit"

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
_FILETIME_EPOCH_S = 11644473600
_TIMEOUT_S = 120.0
_ACTIVATORS = (".timer", ".socket", ".path")
_UNIT_TYPES = (".service", *_ACTIVATORS)
_COMMAND_KEYS = (
    "ExecStartPre", "ExecStart", "ExecStartPost", "ExecReload", "ExecStop", "ExecStopPost",
    "WorkingDirectory", "EnvironmentFile", "Environment",
)

# ``(script, environment) -> (exit code, stdout, stderr)``.
PowerShell = Callable[[str, Mapping[str, str]], tuple[int, str, str]]
# ``(arguments after 'systemctl --user') -> (exit code, output)``.
Systemctl = Callable[[Sequence[str]], tuple[int, str]]


class RegistrationError(RuntimeError):
    """A registration could not be listed or changed."""


@dataclass(frozen=True)
class Registration:
    """One autostart: its kind, its name, the text it runs, and whether it is enabled.

    ``running`` is None when the backend cannot tell. ``hold_active`` is True when
    holding autostart must also stop a live trigger or pending-restart unit (never an
    already-active ``.service`` whose live processes belong to the lifecycle policy).
    """

    kind: str
    name: str
    command: str
    enabled: bool
    running: bool | None = None
    hold_active: bool = False
    modifiable: bool | None = None
    unmodifiable_reason: str | None = None

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.name}"


def run_powershell(script: str, environment: Mapping[str, str]) -> tuple[int, str, str]:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-EncodedCommand", encoded],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env={**os.environ, **environment}, stdin=subprocess.DEVNULL, timeout=_TIMEOUT_S,
        check=False, **no_window_kwargs(),
    )
    return completed.returncode, completed.stdout, completed.stderr


def run_systemctl(arguments: Sequence[str]) -> tuple[int, str]:
    completed = subprocess.run(
        ["systemctl", "--user", *arguments], capture_output=True, text=True,
        stdin=subprocess.DEVNULL, timeout=_TIMEOUT_S, check=False,
    )
    return completed.returncode, completed.stdout + completed.stderr


_UTF8 = "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
_LIST_TASKS = _UTF8 + r"""$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$svc = $null
try {
    $svc = New-Object -ComObject Schedule.Service
    $svc.Connect()
} catch {
    $svc = $null
}
$tasks = @(Get-ScheduledTask | Where-Object { $_.TaskPath -notlike '\Microsoft\*' } | ForEach-Object {
    $task = $_
    $high = ([string]$task.Principal.RunLevel) -eq 'Highest'
    $modifiable = $null
    $reason = $null
    if ($high -and -not $isAdmin) {
        $modifiable = $false
        $reason = 'requires-elevation'
    } elseif ($null -ne $svc) {
        $folderPath = if ($task.TaskPath -eq '\') { '\' } else { $task.TaskPath.TrimEnd('\') }
        try {
            $sddl = [string]$svc.GetFolder($folderPath).GetTask($task.TaskName).GetSecurityDescriptor(0xF)
            $sd = [Security.AccessControl.CommonSecurityDescriptor]::new($false, $false, $sddl)
            $remaining = [int64]0x2
            $deniedWrite = $false
            if ($null -eq $sd.DiscretionaryAcl) {
                $remaining = [int64]0
            } else {
                foreach ($ace in $sd.DiscretionaryAcl) {
                    if ($ace -isnot [Security.AccessControl.CommonAce]) { continue }
                    if (([int]$ace.AceFlags -band 0x8) -ne 0) { continue }
                    $mask = ([int64]$ace.AccessMask) -band [int64]0xFFFFFFFF
                    if (($mask -band 0x10000000) -ne 0) { $mask = $mask -bor 0x001F01FF }
                    if (($mask -band 0x40000000) -ne 0) { $mask = $mask -bor 0x00120116 }
                    if (($mask -band $remaining) -eq 0) { continue }
                    $sid = $ace.SecurityIdentifier
                    if ($ace.AceType -eq [Security.AccessControl.AceType]::AccessDenied) {
                        if ($sid -eq $identity.User -or $principal.IsInRole($sid) -or ($identity.Groups -contains $sid)) {
                            $deniedWrite = $true
                            break
                        }
                    } elseif ($ace.AceType -eq [Security.AccessControl.AceType]::AccessAllowed) {
                        if ($sid -eq $identity.User -or $principal.IsInRole($sid)) {
                            $remaining = $remaining -band (-bnot $mask)
                            if ($remaining -eq 0) { break }
                        }
                    }
                }
            }
            $modifiable = (-not $deniedWrite) -and ($remaining -eq 0)
            if (-not $modifiable) {
                $reason = if ($isAdmin) { 'access-denied' } else { 'requires-elevation' }
            }
        } catch {
            $msg = [string]$_.Exception.Message
            if ($msg -match '(?i)denied|0x80070005|unauthorized') {
                $modifiable = $false
                $reason = if ($isAdmin) { 'access-denied' } else { 'requires-elevation' }
            }
        }
    }
    [pscustomobject]@{
        path = [string]$task.TaskPath; name = [string]$task.TaskName; state = [string]$task.State
        enabled = [bool]$task.Settings.Enabled
        modifiable = $modifiable
        unmodifiableReason = $reason
        actions = @($task.Actions | ForEach-Object {
            [pscustomobject]@{
                execute = [string]$_.Execute; arguments = [string]$_.Arguments
                directory = [string]$_.WorkingDirectory
            }
        })
    }
})
ConvertTo-Json -InputObject $tasks -Depth 4 -Compress
"""
_TOGGLE_TASK = _UTF8 + """$ErrorActionPreference = 'Stop'
{verb}-ScheduledTask -TaskPath $env:FM_TASK_PATH -TaskName $env:FM_TASK_NAME | Out-Null
"""


def _task_command(actions: Sequence[Mapping[str, Any]]) -> str:
    lines = []
    for action in actions:
        line = f"{action.get('execute') or ''} {action.get('arguments') or ''}".strip()
        if action.get("directory"):
            line += f" [in {action['directory']}]"
        lines.append(line)
    return "\n".join(lines)


def _approved(data: object) -> bool:
    """A Run value is enabled unless its StartupApproved entry's first byte is odd."""
    return not (isinstance(data, (bytes, bytearray)) and data and data[0] & 1)


def _disabled_approval() -> bytes:
    filetime = int((time.time() + _FILETIME_EPOCH_S) * 10_000_000)
    return b"\x03\x00\x00\x00" + filetime.to_bytes(8, "little")


class WindowsBackend:
    """The current user's scheduled tasks and Run values."""

    def __init__(self, *, powershell: PowerShell = run_powershell, registry: Any = None) -> None:
        self.powershell = powershell
        self.registry = registry if registry is not None else importlib.import_module("winreg")

    def scan(self) -> list[Registration]:
        return [*self._tasks(), *self._run_values()]

    def _tasks(self) -> list[Registration]:
        try:
            code, out, err = self.powershell(_LIST_TASKS, {})
        except (OSError, subprocess.SubprocessError) as error:
            raise RegistrationError(f"listing scheduled tasks failed: {error}") from error
        if code != 0:
            raise RegistrationError(f"listing scheduled tasks exited {code}: {err.strip()}")
        try:
            tasks = json.loads(out or "[]")
        except ValueError as error:
            raise RegistrationError(f"unreadable scheduled task list: {error}") from error
        return [
            Registration(
                TASK, f"{task['path']}{task['name']}", _task_command(task.get("actions") or []),
                enabled=(
                    bool(task["enabled"]) if "enabled" in task else task.get("state") != "Disabled"
                ),
                running=task.get("state") == "Running",
                modifiable=(
                    task["modifiable"] if isinstance(task.get("modifiable"), bool) else None
                ),
                unmodifiable_reason=(
                    task["unmodifiableReason"]
                    if isinstance(task.get("unmodifiableReason"), str)
                    and task["unmodifiableReason"]
                    else None
                ),
            )
            for task in tasks if isinstance(task, dict)
        ]

    def _values(self, path: str) -> dict[str, object]:
        registry = self.registry
        try:
            key = registry.OpenKey(registry.HKEY_CURRENT_USER, path, 0, registry.KEY_READ)
        except FileNotFoundError:
            return {}
        values: dict[str, object] = {}
        with key:
            index = 0
            while True:
                try:
                    name, data, _kind = registry.EnumValue(key, index)
                except OSError:
                    break
                values[name] = data
                index += 1
        return values

    def _run_values(self) -> list[Registration]:
        approvals = self._values(APPROVED_KEY)
        return [
            Registration(RUN_VALUE, name, data, enabled=_approved(approvals.get(name)))
            for name, data in self._values(RUN_KEY).items() if isinstance(data, str)
        ]

    def capture(self, registration: Registration) -> dict[str, Any]:
        if registration.kind == RUN_VALUE:
            data = self._values(APPROVED_KEY).get(registration.name)
            return {"approval": bytes(data).hex() if isinstance(data, (bytes, bytearray)) else None}
        return {}

    def _toggle_task(self, registration: Registration, verb: str) -> None:
        path, _, name = registration.name.rpartition("\\")
        try:
            code, _out, err = self.powershell(
                _TOGGLE_TASK.format(verb=verb),
                {"FM_TASK_PATH": f"{path}\\", "FM_TASK_NAME": name},
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RegistrationError(
                f"{verb.lower()} scheduled task {registration.name} failed: {error}",
            ) from error
        if code != 0:
            hint = ""
            if verb == "Disable" and "denied" in err.casefold():
                hint = (f"; from an elevated prompt run: schtasks /Change /TN \"{registration.name}\" "
                        "/DISABLE, then retry (a task disabled by hand is not re-enabled by a "
                        "rollback)")
            raise RegistrationError(
                f"{verb.lower()} scheduled task {registration.name} exited {code}: "
                f"{err.strip()}{hint}",
            )

    def disable(self, registration: Registration, restore: Mapping[str, Any]) -> None:
        if registration.kind == TASK:
            self._toggle_task(registration, "Disable")
            return
        registry = self.registry
        with registry.CreateKeyEx(
            registry.HKEY_CURRENT_USER, APPROVED_KEY, 0, registry.KEY_SET_VALUE,
        ) as key:
            registry.SetValueEx(
                key, registration.name, 0, registry.REG_BINARY, _disabled_approval(),
            )

    def enable(self, registration: Registration, restore: Mapping[str, Any]) -> None:
        if registration.kind == TASK:
            self._toggle_task(registration, "Enable")
            return
        registry = self.registry
        with registry.CreateKeyEx(
            registry.HKEY_CURRENT_USER, APPROVED_KEY, 0, registry.KEY_SET_VALUE,
        ) as key:
            approval = restore.get("approval")
            if approval is None:
                try:
                    registry.DeleteValue(key, registration.name)
                except FileNotFoundError:
                    pass
            else:
                registry.SetValueEx(
                    key, registration.name, 0, registry.REG_BINARY, bytes.fromhex(approval),
                )


def _unit_lines(path: Path) -> list[tuple[str, str]]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise RegistrationError(f"unreadable unit {path}: {error}") from error
    entries = []
    for raw in text.splitlines():
        key, sep, value = raw.strip().partition("=")
        if sep and not raw.lstrip().startswith(("#", ";")):
            entries.append((key.strip(), value.strip()))
    return entries


_LIVE_STATES = frozenset({"active", "activating", "reloading"})


class SystemdBackend:
    """systemd user units in one unit directory."""

    def __init__(self, unit_dir: Path, *, systemctl: Systemctl = run_systemctl) -> None:
        self.unit_dir = unit_dir
        self.systemctl = systemctl

    def _units(self) -> dict[str, Path]:
        if not self.unit_dir.is_dir():
            return {}
        return {
            path.name: path for path in sorted(self.unit_dir.iterdir())
            if path.suffix in _UNIT_TYPES and path.is_file()
        }

    def _links(self) -> dict[str, list[Path]]:
        links: dict[str, list[Path]] = {}
        if not self.unit_dir.is_dir():
            return links
        for folder in sorted(self.unit_dir.iterdir()):
            if folder.is_dir() and folder.name.endswith((".wants", ".requires")):
                for link in sorted(folder.iterdir()):
                    if link.is_symlink():
                        links.setdefault(link.name, []).append(link)
        return links

    def _command(self, name: str, units: Mapping[str, Path]) -> str:
        path = units[name]
        lines = [f"{key}={value}" for key, value in _unit_lines(path) if key in _COMMAND_KEYS]
        if path.is_symlink():
            lines.insert(0, f"# file {os.readlink(path)}")
        if path.suffix in _ACTIVATORS:
            target_key = "Service" if path.suffix == ".socket" else "Unit"
            target = next((value for key, value in _unit_lines(path) if key == target_key),
                          f"{path.stem}.service")
            lines.insert(0, f"{target_key}={target}")
            if target in units and target != name:
                lines.append(self._command(target, units))
        return "\n".join(lines)

    def _states(self, names: Sequence[str]) -> dict[str, str]:
        if not names:
            return {}
        try:
            code, out = self.systemctl(["is-active", *names])
        except (OSError, subprocess.SubprocessError) as error:
            raise RegistrationError(f"systemctl --user is-active failed: {error}") from error
        states = out.split()
        if len(states) != len(names):
            raise RegistrationError(
                f"systemctl --user is-active returned {len(states)} states for {len(names)} "
                f"units (exit {code}): {out.strip()}",
            )
        return dict(zip(names, states))

    def _substates(self, names: Sequence[str]) -> dict[str, str]:
        if not names:
            return {}
        try:
            code, out = self.systemctl(["show", "--property=SubState", "--value", *names])
        except (OSError, subprocess.SubprocessError) as error:
            raise RegistrationError(f"systemctl --user show SubState failed: {error}") from error
        substates = out.split()
        if code != 0 or len(substates) != len(names):
            raise RegistrationError(
                f"systemctl --user show SubState returned {len(substates)} values for {len(names)} "
                f"units (exit {code}): {out.strip()}",
            )
        return dict(zip(names, substates))

    @staticmethod
    def _stop_on_hold(name: str, state: str, substate: str = "") -> bool:
        """Stop triggers (.timer/.socket/.path) when live, and .service only in restart backoff.

        An active .service (e.g. agent-bridge) or an executing startup/oneshot .service
        (e.g. agent-logger sync) belongs to its lifecycle owner or drain, not autostart hold.
        Only a .service sitting in activating/auto-restart is a pending autostart trigger.
        """
        if name.endswith(".service"):
            return state == "activating" and substate == "auto-restart"
        return state in _LIVE_STATES

    def scan(self) -> list[Registration]:
        units = self._units()
        links = self._links()
        states = self._states(list(units))
        activating_services = [
            name for name, state in states.items()
            if name.endswith(".service") and state == "activating"
        ]
        substates = self._substates(activating_services)
        return [
            Registration(
                SYSTEMD_UNIT, name, self._command(name, units), enabled=bool(links.get(name)),
                running=states.get(name, "") in _LIVE_STATES,
                hold_active=self._stop_on_hold(
                    name, states.get(name, ""), substates.get(name, ""),
                ),
            )
            for name in units
        ]

    def capture(self, registration: Registration) -> dict[str, Any]:
        links = self._links().get(registration.name, [])
        return {
            "links": [{"path": str(link), "target": os.readlink(link)} for link in links],
            "active": bool(registration.hold_active),
        }

    def _call(self, *arguments: str) -> None:
        try:
            code, out = self.systemctl(list(arguments))
        except (OSError, subprocess.SubprocessError) as error:
            raise RegistrationError(f"systemctl --user {' '.join(arguments)}: {error}") from error
        if code != 0:
            raise RegistrationError(
                f"systemctl --user {' '.join(arguments)} exited {code}: {out.strip()}",
            )

    def _reload(self) -> None:
        try:
            self.systemctl(["daemon-reload"])
        except (OSError, subprocess.SubprocessError):
            pass

    def disable(self, registration: Registration, restore: Mapping[str, Any]) -> None:
        for link in restore.get("links", []):
            path = Path(link["path"])
            if path.is_symlink():
                path.unlink()
            elif path.exists():
                raise RegistrationError(f"{path} is not a link; left in place")
        self._reload()
        if restore.get("active"):
            self._call("stop", registration.name)

    def enable(self, registration: Registration, restore: Mapping[str, Any]) -> None:
        for link in restore.get("links", []):
            path = Path(link["path"])
            if not path.is_symlink():
                path.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(link["target"], path)
        self._reload()
        if restore.get("active"):
            self._call("start", registration.name)


class NoBackend:
    """A host with no registrations this migration holds."""

    def scan(self) -> list[Registration]:
        return []

    def capture(self, registration: Registration) -> dict[str, Any]:
        return {}

    def disable(self, registration: Registration, restore: Mapping[str, Any]) -> None:
        raise RegistrationError(f"no registration backend for {registration.key}")

    def enable(self, registration: Registration, restore: Mapping[str, Any]) -> None:
        raise RegistrationError(f"no registration backend for {registration.key}")
