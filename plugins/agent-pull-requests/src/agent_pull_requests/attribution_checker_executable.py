"""Resolve the recovery launcher tools without trusting checkout-local commands."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from agent_procutil import no_window_kwargs

from .attribution_recovery_proof import RecoveryRefusal


def trusted_command(command: str, source_root: Path) -> str:
    name = f"{command}.exe" if os.name == "nt" else command
    for entry in os.get_exec_path():
        parent = Path(entry.strip('"'))
        if not parent.is_absolute() or parent.is_relative_to(source_root):
            continue
        try:
            if parent.resolve(strict=True).is_relative_to(source_root):
                continue
            candidate = (parent / name).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not candidate.is_relative_to(source_root) and candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise RecoveryRefusal(f"Recovery requires an absolute {command} executable outside the source checkout")


def qualified_git(source_root: Path) -> Path:
    selected = Path(trusted_command("git", source_root))
    try:
        version = subprocess.run(
            [str(selected), "--version"], cwd=selected.parent, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=5, check=False, **no_window_kwargs(),
        )
        match = re.fullmatch(rb"git version (\d+)\.(\d+)(?:\.[0-9A-Za-z.-]+)?\s*", version.stdout)
        if version.returncode == 0 and match and tuple(map(int, match.groups())) >= (2, 45):
            return selected
    except (OSError, subprocess.SubprocessError):
        pass
    raise RecoveryRefusal("Recovery requires Git 2.45 or newer to disable implicit object fetching")
