"""Cheap legacy-cache observations shared by status, update and doctor."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import sys
from typing import Any, TextIO

from agent_procutil import python_cache_status

from . import config as cfg

_REPARSE_POINT = 0x400


def _describe_root(root: Path) -> dict[str, Any]:
    return python_cache_status.describe(root, argv=[
        "agent-worktrees", "python-cache", "collect", "--root", str(root), "--drain", "--json",
    ])


def _legacy_cache_state(root: Path) -> str:
    """Non-traversing O(1) presence check for ``<root>/cache/python`` without following links."""
    current = root
    for part in (None, "cache", "python"):
        if part is not None:
            current = current / part
        try:
            info = os.lstat(current)
        except (FileNotFoundError, NotADirectoryError):
            return "absent"
        except OSError:
            return "inaccessible"
        if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT):
            return "linked"
        if not stat.S_ISDIR(info.st_mode):
            return "absent"
    return "present"


def report() -> dict[str, Any]:
    root = Path(cfg.install_dir()).absolute()
    value = _describe_root(root)
    legacy = Path(cfg.legacy_install_dir()).absolute()
    if os.path.normcase(os.path.abspath(str(legacy))) != os.path.normcase(os.path.abspath(str(root))):
        legacy_value = _describe_root(legacy)
        cache_state = _legacy_cache_state(legacy)
        if legacy_value.get("observation") != "not-measured" or cache_state != "absent":
            value["legacy_root"] = {
                **legacy_value,
                "root": str(legacy),
                "cache_dir_state": cache_state,
            }
    return value


def _render_entry(value: dict[str, Any], *, label: str, stream: TextIO) -> None:
    summary = value.get("summary")
    state = value.get("cache_dir_state")
    if not summary:
        detail = f" (cache/python {state})" if state and state != "absent" else ""
        print(f"{label}: {value['observation']}{detail}; size unknown.", file=stream)
    else:
        unmeasured = summary.get("unmeasured_prefixes")
        state_note = f" [cache/python: {state}]" if state else ""
        print(
            f"{label} (cached){state_note}: "
            f"{summary.get('measured_bytes', 'unknown')} measured bytes; "
            f"{summary.get('eligible_bytes', 'unknown')} snapshot-eligible; "
            f"{summary.get('held_bytes', 'unknown')} held; "
            f"{unmeasured if unmeasured is not None else 'unknown'} unmeasured prefixes; "
            f"observation age {value['observation_age_seconds']:.0f}s.",
            file=stream,
        )
        for reason, count in sorted(value.get("reasons", {}).items()):
            print(f"  {reason}: {count}", file=stream)
    print(f"  Inspect (dry run): {value['inspect_command']}", file=stream)


def render(value: dict[str, Any] | None = None, *, stream: TextIO | None = None) -> None:
    value = report() if value is None else value
    stream = sys.stdout if stream is None else stream
    _render_entry(value, label="Legacy bytecode", stream=stream)
    legacy = value.get("legacy_root")
    if isinstance(legacy, dict):
        _render_entry(
            legacy,
            label=f"Legacy runtime root ({legacy.get('root', 'unknown')}) bytecode",
            stream=stream,
        )
    print("  Observations do not authorize apply; collection rechecks current proof.", file=stream)
