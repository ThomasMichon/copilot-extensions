"""Finite installer adapter over the shared native daemon-instance owner."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys


def _windows_shell_path(value: Path | str) -> str:
    """Strip Windows extended-length prefixes that PowerShell 5.1 refuses to dot-source."""
    text = str(value)
    if text[:8].upper() in ("\\\\?\\UNC\\", "\\\\?\\UNC/"):
        return "\\\\" + text[8:]
    if (
        len(text) >= 7
        and text.startswith("\\\\?\\")
        and text[4].isalpha()
        and text[5] == ":"
        and text[6] in ("\\", "/")
    ):
        return text[4:]
    return text


def reconcile_installer_instances(
    helper_root: Path, *, registry_root: Path | None = None, runtime_root: Path | None = None,
) -> bool:
    """Use this adapter's wrapper and the caller's explicit native binding root."""
    if registry_root is None and (
        os.environ.get("COPILOT_EXTENSIONS_TEST_CONTAINED") == "1"
        or os.environ.get("PYTEST_CURRENT_TEST")
    ):
        return True
    if runtime_root is None:
        print("[installer-instance-gc] deferred: runtime-scope-unavailable", file=sys.stderr)
        return True
    try:
        adapter_root = Path(__file__).resolve().parent
        if os.name == "nt":
            powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            helper = adapter_root / "installer-instance-reconcile.ps1"
            def quote(value: Path | str) -> str:
                return "'" + _windows_shell_path(value).replace("'", "''") + "'"
            command = (
                f". {quote(helper)}; Invoke-InstallerInstanceReconcile "
                f"-HelperRoot {quote(helper_root)} -RuntimeRoot {quote(runtime_root)}"
            )
            if registry_root is not None:
                command += f" -RegistryRoot {quote(registry_root)}"
            argv = [
                str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-Command", command,
            ]
        else:
            bash = shutil.which("bash")
            if bash is None:
                raise RuntimeError("Native installer reconciliation requires Bash")
            helper = adapter_root / "installer-instance-reconcile.sh"
            argv = [
                bash, "-c", '. "$1"; reconcile_installer_instances "$2" "$3" "$4"',
                "installer-instance-reconcile", str(helper), str(helper_root),
                str(registry_root) if registry_root is not None else "",
                str(runtime_root),
            ]
        if helper.is_symlink() or not helper.is_file():
            raise FileNotFoundError("The installer adapter's own native wrapper is unavailable")
        result = subprocess.run(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            timeout=15, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        if result.returncode:
            raise RuntimeError("Native installer reconciliation failed")
        return True
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(
            f"[installer-instance-gc] deferred: native-reconcile-failed ({type(error).__name__})",
            file=sys.stderr,
        )
        return False
