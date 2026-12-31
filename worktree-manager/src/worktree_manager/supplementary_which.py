"""Resolve an installed supplementary command and suggest the explicit install action for it."""
from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import re
import shlex
from typing import TYPE_CHECKING

from . import supplementary_roster as roster

if TYPE_CHECKING:
    from .supplementary_install import Context, Derive, Qualify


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


def which(
    ctx: Context, command: str, harness: Path | None = None, repositories: Sequence[Path] = (),
    *, qualify: Qualify | None = None, derive: Derive | None = None,
) -> tuple[int, str]:
    """The installed launcher for ``command``; never installs and never falls back to source.

    Suggestions come from the same installation-aware plan as ``install``: installed first-party
    providers satisfy dependencies, and namespace reservations and every blocking reason apply.
    """
    from .supplementary_install import EXIT_FAILED, EXIT_OK, build_plan, launcher_for, load_receipts, qualify_installed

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
        plan = build_plan(
            ctx, harness, repositories, qualify=qualify or qualify_installed, derive=derive or roster.plan,
        )
        items = [item for item in plan.items.values() if command in item.commands]
        for item in items:
            if item.action in {"install", "recover", "reused"}:
                return EXIT_FAILED, (
                    f"{command} is not installed; run `{install_command(item.id, harness, repositories)}`"
                )
        if items:
            # An identity applicable to this host explains more than one excluded here.
            item = sorted(items, key=lambda other: (other.state == "not-applicable", other.id))[0]
            reasons = item.reasons or [item.state, *([item.error] if item.error else [])]
            return EXIT_FAILED, f"{command} is registered by {item.id} but cannot be installed ({'; '.join(reasons)})"
        if plan.unresolved:
            return EXIT_FAILED, (
                f"{command} is not provided by any installed or readable supplementary installable; "
                f"unresolved sources may provide it: {', '.join(plan.unresolved)}"
            )
    return EXIT_FAILED, f"{command} is not provided by any installed supplementary installable"
