"""Resolve an installed supplementary command and suggest the explicit install action for it."""
from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import re
import shlex
from typing import TYPE_CHECKING, cast

from . import supplementary_roster as roster

if TYPE_CHECKING:
    from .supplementary_install import Context


def install_command(
    key: str, harness: Path | None, repositories: Sequence[Path] = (), *, windows: bool | None = None,
) -> str:
    """The complete explicit install action for ``key``: install requires its source context.

    Windows renders PowerShell literal strings (no ``$`` or backtick expansion); elsewhere POSIX sh.
    """
    powershell = os.name == "nt" if windows is None else windows

    def quoted(path: Path | str) -> str:
        text = str(path)
        if powershell:
            # Barewords stay readable; a leading ``-`` or ``@`` would be a parameter or a splat.
            safe = re.fullmatch(r"[A-Za-z0-9_.:/\\@-]+", text) and text[0] not in "-@"
            return text if safe else "'" + text.replace("'", "''") + "'"
        return shlex.quote(text)

    return " ".join([
        "worktree-manager", "supplementary", "install", quoted(key),
        "--harness", quoted(harness) if harness is not None else "<harness-checkout>",
        *(part for path in repositories for part in ("--repository", quoted(path))),
    ])


def _unavailable(row: dict[str, object]) -> str:
    """Why a registered row cannot be installed now: its state plus any recorded detail."""
    details = [str(row["state"])]
    if row.get("error"):
        details.append(str(row["error"]))
    details.extend(f"unresolved source {key}" for key in cast("list[str]", row.get("unresolved_sources", [])))
    return "; ".join(details)


def which(
    ctx: Context, command: str, harness: Path | None = None, repositories: Sequence[Path] = (),
) -> tuple[int, str]:
    """The installed launcher for ``command``; never installs and never falls back to source."""
    from .supplementary_install import EXIT_FAILED, EXIT_OK, launcher_for, load_receipts

    for key, receipt in sorted(load_receipts(ctx).items()):
        if command in receipt.get("commands", []):
            path = launcher_for(ctx, command)
            if path is not None:
                return EXIT_OK, str(path)
            return EXIT_FAILED, (
                f"{command} is owned by {key} but its launcher is not installed; run "
                f"`{install_command(key, harness, repositories)}`"
            )
    if harness is not None:
        result = roster.plan(harness, repositories, platform=ctx.platform)
        rows = [
            row for row in cast("list[dict[str, object]]", result["installables"])
            if command in cast("list[str]", row.get("commands", []))
        ]
        for row in rows:
            if row["state"] == "required":
                return EXIT_FAILED, (
                    f"{command} is not installed; run `{install_command(str(row['id']), harness, repositories)}`"
                )
        if rows:
            return EXIT_FAILED, (
                f"{command} is registered by {rows[0]['id']} but cannot be installed ({_unavailable(rows[0])})"
            )
        unresolved = cast("list[str]", result["unresolved"])
        if unresolved:
            return EXIT_FAILED, (
                f"{command} is not provided by any installed or readable supplementary installable; "
                f"unresolved sources may provide it: {', '.join(unresolved)}"
            )
    return EXIT_FAILED, f"{command} is not provided by any installed supplementary installable"
