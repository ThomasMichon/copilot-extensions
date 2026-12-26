from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from agent_pull_requests import native_command


@pytest.mark.parametrize("route", ["path", "installed", "missing"])
@pytest.mark.parametrize("initial", ["alias", "package"])
def test_alias_is_not_admitted_as_a_native_powershell_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, initial: str,
) -> None:
    alias = tmp_path / "alias" / "pwsh.exe"
    path_exe = tmp_path / "tools" / "pwsh.exe"
    program_files = tmp_path / "Program Files"
    package = program_files / "WindowsApps" / "PowerShellPackage" / "pwsh.exe"
    package.parent.mkdir(parents=True)
    package.touch()
    installed = program_files / "PowerShell" / "7" / "pwsh.exe"
    expected = {"path": path_exe, "installed": installed}.get(route)
    if expected is not None:
        expected.parent.mkdir(parents=True)
        expected.touch()
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, (alias.parent, package.parent, path_exe.parent))))
    monkeypatch.setenv("ProgramFiles", str(program_files))
    monkeypatch.delenv("ProgramW6432", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: str(alias if initial == "alias" else package))
    original_lstat = Path.lstat

    def lstat(path: Path) -> Any:
        if path == alias:
            return SimpleNamespace(
                st_mode=stat.S_IFREG, st_reparse_tag=0x8000001B, st_file_attributes=0x400,
            )
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    assert native_command._windows_powershell() == (str(expected) if expected is not None else None)

    if os.name == "nt":
        seen: list[list[str]] = []

        def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(native_command, "run_caller_owned", run)
        command = [str(tmp_path / "worktrees.ps1"), "pr-status"]
        if expected is None:
            with pytest.raises(native_command.NativeCommandNotStarted, match="App Execution Aliases"):
                native_command.run_command(command, timeout=1)
            assert not seen
        else:
            assert native_command.run_command(command, timeout=1).returncode == 0
            assert len(seen) == 1 and seen[0][0] == str(expected)


@pytest.mark.parametrize("lookup", ["direct", "after-alias"])
def test_relative_path_entries_bind_to_the_callers_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lookup: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    executable = Path("tools") / "pwsh.exe"
    executable.parent.mkdir()
    executable.touch()
    monkeypatch.setenv("PATH", str(executable.parent))
    monkeypatch.setattr(
        shutil, "which", lambda name: str(executable if lookup == "direct" else Path("WindowsApps") / "pwsh.exe"),
    )
    assert native_command._windows_powershell() == str(tmp_path / executable)


@pytest.mark.parametrize("inside", ["script", "interpreter", "neither"])
def test_source_exclusion_applies_to_script_and_powershell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inside: str,
) -> None:
    source, installed = tmp_path / "source", tmp_path / "installed"
    source.mkdir()
    installed.mkdir()
    script = (source if inside == "script" else installed) / "worktrees.ps1"
    interpreter = (source if inside == "interpreter" else installed) / "pwsh.exe"
    script.touch()
    interpreter.touch()
    launched: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        launched.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(native_command, "os", SimpleNamespace(name="nt", environ=os.environ))
    monkeypatch.setattr(native_command, "_windows_powershell", lambda: str(interpreter))
    monkeypatch.setattr(native_command, "run_caller_owned", run)
    if inside != "neither":
        with pytest.raises(native_command.NativeCommandNotStarted, match="outside the source checkout"):
            native_command.run_command([str(script)], timeout=1, exclude_executables_under=source)
        assert not launched
    else:
        assert native_command.run_command([str(script)], timeout=1, exclude_executables_under=source).returncode == 0
        assert launched[0][0] == str(interpreter)
