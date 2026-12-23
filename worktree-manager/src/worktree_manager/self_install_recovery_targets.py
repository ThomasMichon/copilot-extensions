"""Discover and bind root-local launcher journals without a complete slot."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

MANAGER_COMMANDS = ("worktree-manager", "worktree-manager-install")
_LAUNCHER_SUFFIXES = ("", ".cmd", ".ps1", ".sh")


def launcher_names(*, root_local: bool = False) -> tuple[str, ...]:
    commands = (*MANAGER_COMMANDS, "setup") if root_local else MANAGER_COMMANDS
    return tuple(command + suffix for command in commands for suffix in _LAUNCHER_SUFFIXES)


def local_pending_targets(root: Path, check_parents: Callable[[Path], None]) -> list[Path]:
    directory = root / "bin"
    check_parents(directory / "launcher")
    return [directory / name for name in launcher_names(root_local=True)
            if os.path.lexists(directory / f".{name}.manager-rollback.json")]


def check_local_journal_bindings(
    root: Path, seed: dict[Path, dict[str, Any]], all_records: dict[Path, dict[str, Any]], local: list[Path],
    binding: Callable[[dict[str, Any]], str | None],
) -> None:
    if local and len({record.get("generation") for record in all_records.values()
                      if isinstance(record.get("generation"), str)}) != 1:
        raise ValueError("Manager root-local and shared journals name different transactions")
    for path in local:
        record = all_records.get(path)
        if record is None or record.get("root") != str(root) or not isinstance(record.get("generation"), str):
            raise ValueError(f"Manager root-local journal has no attributable owner: {path}")
        peers = [other for other in seed.values() if other.get("root") == str(root)
                 and other.get("generation") == record["generation"]]
        if not peers or "selectors" in record and any(
            "selectors" in other and (
                binding(other) != binding(record)
                or "cutover_route" in other and "cutover_route" in record
                and other["cutover_route"] != record["cutover_route"]
            )
            for other in peers
        ):
            raise ValueError(f"Manager root-local journal belongs to another transaction: {path}")
