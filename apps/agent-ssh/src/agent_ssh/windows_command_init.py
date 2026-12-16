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
_UNSAFE_CMD_CHARS = '"%!'


def _validate_runtime_path(path: str | Path, label: str) -> str:
    text = str(path)
    if not text or any(ord(char) < 32 or char in _UNSAFE_CMD_CHARS for char in text):
        raise ValueError(f"Windows command initializer requires a safe literal {label} path")
    pure = PureWindowsPath(text)
    if not ntpath.isabs(text) or not pure.drive:
        raise ValueError(f"Windows command initializer requires an absolute {label} path")
    return text


def validate_shell(shell: str | Path) -> str:
    """Require a literal absolute Windows ``cmd.exe`` path with safe characters."""
    text = _validate_runtime_path(shell, "cmd.exe")
    if PureWindowsPath(text).name.casefold() != "cmd.exe":
        raise ValueError("Windows command initializer requires an absolute native cmd.exe path")
    return text


def validate_sftp_server(sftp_server: str | Path) -> str:
    """Require a literal absolute Windows ``sftp-server.exe`` path."""
    text = _validate_runtime_path(sftp_server, "sftp-server.exe")
    if PureWindowsPath(text).name.casefold() != "sftp-server.exe":
        raise ValueError("Windows command initializer requires an absolute native sftp-server.exe")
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


def openssh_default_shell() -> str | None:
    """Return Windows OpenSSH's configured ``DefaultShell`` registry value, or ``None``."""
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\OpenSSH") as key:
            value, kind = winreg.QueryValueEx(key, "DefaultShell")
    except FileNotFoundError:
        return None
    if not isinstance(value, str) or kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
        raise ValueError("Invalid OpenSSH DefaultShell registry value")
    expanded = os.path.expandvars(value) if kind == winreg.REG_EXPAND_SZ else value
    return expanded.strip() or None


def _outer_shell_kind(outer_shell: str | Path | None) -> str:
    if outer_shell is None:
        return "cmd"
    name = PureWindowsPath(str(outer_shell)).name.casefold()
    if name in ("", "cmd.exe"):
        return "cmd"
    if name in ("powershell.exe", "pwsh.exe"):
        return "powershell"
    raise ValueError(
        f"Unsupported OpenSSH DefaultShell for Windows command initializer: {outer_shell}"
    )


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def force_command(
    shell: str | Path,
    *,
    executable: Path | None = None,
    helper: Path | None = None,
    sftp_server: Path | str | None = None,
    outer_shell: str | Path | None = None,
) -> str:
    """Build a shell-safe OpenSSH ``ForceCommand`` string for this runtime slot.

    Detects Win32-OpenSSH's configured ``DefaultShell`` (when ``outer_shell`` is
    omitted on Windows): renders unconditionally double-quoted tokens for
    ``cmd.exe``, ``& '...'`` call-operator invocations for ``powershell.exe`` /
    ``pwsh.exe``, and refuses unsupported login shells before launch.
    """
    validated_shell = validate_shell(shell)
    python = Path(sys.executable) if executable is None else Path(executable)
    pure_python = PureWindowsPath(str(python))
    if pure_python.name.casefold() == "pythonw.exe":
        python = Path(str(pure_python.with_name("python.exe")))
    script = Path(__file__).absolute() if helper is None else Path(helper).absolute()
    validated_python = _validate_runtime_path(python, "python")
    validated_script = _validate_runtime_path(script, "initializer")
    if not python.is_file() or not script.is_file():
        raise OSError("Native Windows command initializer runtime is unavailable")
    validated_sftp: str | None = None
    if sftp_server is not None:
        validated_sftp = validate_sftp_server(sftp_server)
        if not Path(validated_sftp).is_file():
            raise OSError("Selected native sftp-server.exe is unavailable")
    effective_outer = openssh_default_shell() if outer_shell is None else outer_shell
    kind = _outer_shell_kind(effective_outer)
    if kind == "powershell":
        parts = [
            "&", _ps_single_quote(validated_python), "-I",
            _ps_single_quote(validated_script), "--shell", _ps_single_quote(validated_shell),
        ]
        if validated_sftp is not None:
            parts.extend(["--sftp-server", _ps_single_quote(validated_sftp)])
        return " ".join(parts) + "; exit $LASTEXITCODE"
    parts = [
        f'"{validated_python}"', "-I", f'"{validated_script}"',
        "--shell", f'"{validated_shell}"',
    ]
    if validated_sftp is not None:
        parts.extend(["--sftp-server", f'"{validated_sftp}"'])
    return " ".join(parts)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shell", required=True)
    parser.add_argument("--sftp-server", default=None)
    args = parser.parse_args(argv)
    try:
        if os.name != "nt":
            raise ValueError("Windows command initializer requires Windows")
        validated_shell = validate_shell(args.shell)
        if not Path(validated_shell).is_file():
            raise OSError("Selected native cmd.exe is unavailable")
        original = os.environ.get("SSH_ORIGINAL_COMMAND")
        target: str | list[str]
        if original == "internal-sftp":
            if args.sftp_server is None:
                raise OSError("SFTP subsystem requested without an admitted sftp-server.exe")
            validated_sftp = validate_sftp_server(args.sftp_server)
            if not Path(validated_sftp).is_file():
                raise OSError("Selected native sftp-server.exe is unavailable")
            target = [validated_sftp]
        else:
            target = command_line(validated_shell, original)
        environment = command_environment(os.environ, _user_path())
        # Stdlib-only ForceCommand shim runs via python -I without site-packages.
        creationflags = getattr(
            subprocess,
            "CREATE_NO_WINDOW",  # headless-guard: allow stdlib -I shim without agent-procutil
            0,
        )
        # Inherit the actual handles; no decoding, relay buffering or new pipes.
        with subprocess.Popen(  # noqa: S603
            target,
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
