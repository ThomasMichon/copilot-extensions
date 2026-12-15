"""Initialize an admitted Windows SSH command without changing host settings.

Repairs two Win32-OpenSSH server-side environment defects for accepted remote
commands without touching machine/user registry settings or shell configuration:

1. Strips the inherited ``c28fc6f98a2c44abbbd89d6a3037d0d9_POSIX_FD_STATE``
   descriptor carrier so nested piped Windows ``ssh`` invocations do not hang.
2. Appends any missing entries from ``HKCU\\Environment\\Path`` onto ``PATH``
   without reordering existing login entries.

This module intentionally uses only the Python standard library so it can be
launched directly with ``python -I <path> --shell <cmd.exe>`` from OpenSSH's
``ForceCommand`` option without depending on ``sys.path`` or site packages.
"""

from __future__ import annotations

import argparse
import ntpath
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path, PureWindowsPath

_DESCRIPTOR_STATE = "c28fc6f98a2c44abbbd89d6a3037d0d9_posix_fd_state"


def validate_shell(shell: str | Path) -> str:
    """Require a literal absolute Windows ``cmd.exe`` path with safe characters."""
    text = str(shell)
    if not text or any(ord(char) < 32 or char in '"%' for char in text):
        raise ValueError("Windows command initializer requires a literal cmd.exe path")
    pure = PureWindowsPath(text)
    if not ntpath.isabs(text) or not pure.drive or pure.name.casefold() != "cmd.exe":
        raise ValueError("Windows command initializer requires an absolute native cmd.exe path")
    return text


def command_environment(parent: Mapping[str, str], user_path: str) -> dict[str, str]:
    """Keep the login environment, repairing only child descriptors and user PATH."""
    result = {
        key: value for key, value in parent.items()
        if key.casefold() != _DESCRIPTOR_STATE
    }
    path_key = next((key for key in result if key.casefold() == "path"), "PATH")
    current = result.get(path_key, "")
    present = {
        ntpath.normcase(ntpath.normpath(entry.strip().strip('"')))
        for entry in current.split(";") if entry.strip()
    }
    missing = []
    for entry in user_path.split(";"):
        if not entry.strip():
            continue
        normalized = ntpath.normcase(ntpath.normpath(entry.strip().strip('"')))
        if normalized not in present:
            missing.append(entry)
            present.add(normalized)
    if missing:
        separator = ";" if current and not current.endswith(";") else ""
        result[path_key] = current + separator + ";".join(missing)
    return result


def _user_path() -> str:
    if sys.platform != "win32":
        return ""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, kind = winreg.QueryValueEx(key, "Path")
    except FileNotFoundError:
        return ""
    if not isinstance(value, str) or kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
        raise ValueError("Invalid user PATH")
    return os.path.expandvars(value) if kind == winreg.REG_EXPAND_SZ else value


def command_line(shell: str | Path, original: str | None) -> str:
    """Preserve Win32-OpenSSH's raw cmd command-string quoting, not argv escaping."""
    validated = validate_shell(shell)
    if original is not None and "\0" in original:
        raise ValueError("Invalid native command")
    prefix = f'"{validated}" /d'
    return prefix if original is None else prefix + f' /s /c "{original}"'


def force_command(
    shell: str | Path,
    *,
    executable: Path | None = None,
    helper: Path | None = None,
) -> str:
    """Build the OpenSSH ``ForceCommand`` string for this runtime slot."""
    validated = validate_shell(shell)
    python = Path(sys.executable) if executable is None else Path(executable)
    if python.name.casefold() == "pythonw.exe":
        python = python.with_name("python.exe")
    script = Path(__file__).absolute() if helper is None else Path(helper).absolute()
    if not python.is_file() or not script.is_file():
        raise OSError("Native Windows command initializer runtime is unavailable")
    return subprocess.list2cmdline([
        str(python), "-I", str(script), "--shell", validated,
    ])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shell", required=True)
    args = parser.parse_args(argv)
    try:
        if os.name != "nt":
            raise ValueError("Windows command initializer requires Windows")
        validated = validate_shell(args.shell)
        if not Path(validated).is_file():
            raise OSError("Selected native cmd.exe is unavailable")
        environment = command_environment(os.environ, _user_path())
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        # Inherit the actual handles; no decoding, relay buffering or new pipes.
        with subprocess.Popen(  # noqa: S603
            command_line(validated, os.environ.get("SSH_ORIGINAL_COMMAND")),
            env=environment,
            stdin=sys.stdin,
            stdout=sys.stdout,
            stderr=sys.stderr,
            close_fds=True,
            creationflags=creationflags,
        ) as child:
            return child.wait()
    except (OSError, ValueError):
        print(
            "windows-command-init: cannot initialize native command environment",
            file=sys.stderr,
        )
        return 126


if __name__ == "__main__":
    raise SystemExit(main())
