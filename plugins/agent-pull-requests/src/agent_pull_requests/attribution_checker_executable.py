"""Resolve the recovery launcher tools without trusting checkout-local commands."""

from __future__ import annotations

import os
from pathlib import Path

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
