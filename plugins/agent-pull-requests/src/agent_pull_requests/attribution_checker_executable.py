"""Resolve the recovery launcher tools without trusting checkout-local commands."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from collections.abc import Iterator

from agent_procutil import no_window_kwargs

from .attribution_recovery_proof import RecoveryRefusal


def _trusted_directories(source_root: Path) -> Iterator[Path]:
    for entry in os.get_exec_path():
        parent = Path(entry.strip('"'))
        if not parent.is_absolute() or parent.is_relative_to(source_root):
            continue
        try:
            resolved = parent.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if resolved.is_dir() and not resolved.is_relative_to(source_root):
            yield resolved


def trusted_command(command: str, source_root: Path) -> str:
    name = f"{command}.exe" if os.name == "nt" else command
    for parent in _trusted_directories(source_root):
        try:
            candidate = (parent / name).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not candidate.is_relative_to(source_root) and candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise RecoveryRefusal(f"Recovery requires an absolute {command} executable outside the source checkout")


def worktrees_read_env(source_root: Path, git: Path) -> dict[str, str]:
    from .policy_extensions import _sanitized_extension_env

    blocked = ("GIT_", "PYTHON", "LD_", "DYLD_", "AGENT_GIT_", "BASH_FUNC_")
    env = {
        key: value for key, value in _sanitized_extension_env().items()
        if not key.upper().startswith(blocked) and key.upper() not in ("PATH", "ENV", "BASH_ENV", "PSMODULEPATH")
    }
    return {
        **env, "PATH": os.pathsep.join(map(str, _trusted_directories(source_root))),
        "AGENT_GIT_EXECUTABLE": str(git), "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0", "NoDefaultCurrentDirectoryInExePath": "1",
    }


def qualified_git(source_root: Path) -> Path:
    selected = Path(trusted_command("git", source_root))
    try:
        version = subprocess.run(
            [str(selected), "--version"], cwd=selected.parent, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=5, check=False, env=worktrees_read_env(source_root, selected),
            **no_window_kwargs(),
        )
        match = re.fullmatch(rb"git version (\d+)\.(\d+)(?:\.[0-9A-Za-z.-]+)?\s*", version.stdout)
        if version.returncode == 0 and match and tuple(map(int, match.groups())) >= (2, 45):
            return selected
    except (OSError, subprocess.SubprocessError):
        pass
    raise RecoveryRefusal("Recovery requires Git 2.45 or newer to disable implicit object fetching")
