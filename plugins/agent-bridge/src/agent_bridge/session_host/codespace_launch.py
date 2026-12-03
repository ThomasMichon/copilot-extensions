"""Session-owned settings applied after CodeSpace provider preparation."""

from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence


def apply_child_settings(
    prepared: list[str], copilot_args: Sequence[str], environment: Mapping[str, str],
) -> list[str]:
    """Keep session settings on the final child, outside shared provider metadata."""
    if len(prepared) != 3 or prepared[:2] != ["bash", "-lc"]:
        raise ValueError("CodeSpace preparation did not return its child login shell")
    command = prepared[2]
    if copilot_args:
        command += " " + shlex.join(copilot_args)
    child = ["bash", "-lc", command]
    if not environment:
        return child
    for key, value in environment.items():
        if not key or "=" in key or "\0" in key or "\0" in value:
            raise ValueError("Invalid CodeSpace child environment")
    return ["env", "--", *(f"{key}={value}" for key, value in environment.items()), *child]
