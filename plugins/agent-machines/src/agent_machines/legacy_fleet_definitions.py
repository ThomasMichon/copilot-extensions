"""Historical fleet action recognition, not scheduler ownership or inactivity proof."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path, PureWindowsPath
from typing import Any

from .automatic_update_ownership import LEGACY_FLEET_TRIGGER

FLEET_DESCRIPTION = "agent-machines unattended fleet-update sweep (daily worktree-manager update)"


def historical_manager_parts(
    tasks: Any,
    *,
    home: Path | None,
    marked: bool,
) -> list[str]:
    """Describe the direct Manager invocation with or without its trigger marker."""
    base: Path | PureWindowsPath = home or Path.home()
    command = "worktree-manager"
    if tasks.sys.platform == "win32":
        base = PureWindowsPath(str(base))
        command += ".cmd"
    parts = [str(base / ".local" / "bin" / command), "update"]
    if marked:
        parts.extend(["--automatic-trigger", LEGACY_FLEET_TRIGGER])
    return parts


def historical_manager_commands(
    tasks: Any, *, home: Path | None,
) -> tuple[tuple[str, list[str]], ...]:
    """Render each supported historical action and its classification."""
    preflag = historical_manager_parts(tasks, home=home, marked=False)
    return (
        ("direct-manager-preflag", preflag),
        ("direct-manager-marked", historical_manager_parts(tasks, home=home, marked=True)),
        ("direct-manager-auto", [*preflag, "--auto"]),
    )


def historical_windows_arguments(tasks: Any, *, home: Path | None) -> tuple[str, ...]:
    """Render supported direct-Manager Windows action argument forms."""
    return tuple(
        "--headless cmd.exe /c "
        + subprocess.list2cmdline(command)
        for _, command in historical_manager_commands(tasks, home=home)
    )


def historical_linux_bodies(tasks: Any, *, home: Path | None) -> set[str]:
    """Render supported direct-Manager service bodies, with and without PATH."""
    base = home or Path.home()
    path = (
        f"PATH={base / '.local' / 'bin'}:/usr/local/sbin:/usr/local/bin:"
        "/usr/sbin:/usr/bin:/sbin:/bin"
    )
    bodies: set[str] = set()
    for _, parts in historical_manager_commands(tasks, home=home):
        command = " ".join(
            tasks._systemd_quote(part) for part in parts
        )
        for with_path in (False, True):
            environment = f"Environment={tasks._systemd_quote(path)}\n" if with_path else ""
            bodies.add(
                f"[Unit]\nDescription={FLEET_DESCRIPTION}\n\n[Service]\nType=oneshot\n"
                f"WorkingDirectory={base / '.agent-machines'}\n"
                f"{environment}ExecStart={command}\n"
            )
    return bodies


def windows_action_key(action: str) -> tuple[str, ...]:
    """Fold only the executable path, preserving command and selector spelling."""
    match = re.fullmatch(
        r'--headless (?i:cmd\.exe) /c ("[^"]+"|[^" \t]+)( .*)?',
        action,
    )
    if match is None:
        return (action,)
    return (match[1].casefold(), match[2] or "")


def classify_fleet_trigger(
    tasks: Any,
    content: str,
    *,
    home: Path | None,
    windows: bool,
) -> str | None:
    """Classify an action only; callers must separately prove full ownership."""
    if windows:
        actual = windows_action_key(content)
        if actual == windows_action_key(tasks.task_action_arguments("sweep", home=home)):
            return "am-wrapper"
        for (kind, _), arguments in zip(
            historical_manager_commands(tasks, home=home),
            historical_windows_arguments(tasks, home=home),
            strict=True,
        ):
            if actual == windows_action_key(arguments):
                return kind
        return None
    starts = [
        line.removeprefix("ExecStart=")
        for line in content.splitlines()
        if line.startswith("ExecStart=")
    ]
    if len(starts) != 1:
        return None
    if starts[0] == tasks._linux_exec_start("sweep", home=home):
        return "am-wrapper"
    for kind, parts in historical_manager_commands(tasks, home=home):
        command = " ".join(
            tasks._systemd_quote(part) for part in parts
        )
        if starts[0] == command:
            return kind
    return None
