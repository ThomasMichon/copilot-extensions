"""Discover and bind root-local launcher journals without a complete slot."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any


def local_pending_targets(root: Path, check_parents: Callable[[Path], None]) -> list[Path]:
    directory = root / "bin"
    check_parents(directory / "launcher")
    pending = []
    try:
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= 512:
                    raise ValueError("Manager root-local launcher inventory exceeded its proof bound")
                match = re.fullmatch(r"\.([A-Za-z0-9][A-Za-z0-9._-]*)\.manager-rollback\.json", entry.name)
                if match is not None:
                    pending.append(directory / match[1])
    except FileNotFoundError:
        return []
    return sorted(pending)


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
