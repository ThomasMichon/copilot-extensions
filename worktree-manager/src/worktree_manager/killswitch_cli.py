"""CLI and runtime helpers for Worktree Manager's KillSwitch surface."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import sys

from agent_killswitch import run_cli, tripped

AGENT_TTY_GUARD_GUID = "fd8e4b10-5c2a-4e91-8b3d-1a7c9e20f411"


def default_registry_path() -> Path | None:
    bundled = Path(__file__).resolve().parent / "data" / "killswitches.json"
    if bundled.is_file():
        return bundled
    repo_candidate = Path(__file__).resolve().parents[3] / "schemas" / "killswitch-registry.json"
    return repo_candidate if repo_candidate.is_file() else None


def consume_force_tty(argv: Sequence[str]) -> tuple[list[str], bool]:
    """Strip ``--force-tty`` from ``argv`` and return ``(remaining, present)``."""
    remaining = [tok for tok in argv if tok != "--force-tty"]
    return remaining, len(remaining) != len(argv)


def agent_session_blocks_interactive_tui(
    argv: Sequence[str] = (),
    *,
    force_tty: bool = False,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True when an active agent session should not block on a full-screen TUI."""
    if force_tty or "--force-tty" in argv:
        return False
    if tripped(AGENT_TTY_GUARD_GUID, environ=environ):
        return False
    env = os.environ if environ is None else environ
    return bool(env.get("COPILOT_AGENT_SESSION_ID", "").strip())


def refuse_agent_picker_launch(project: str) -> int:
    print(
        f"[worktree-manager] Refusing interactive Picker for '{project}' inside an "
        "active Copilot agent session (COPILOT_AGENT_SESSION_ID is set).\n"
        f"  Use non-interactive CLI subcommands instead (e.g. 'worktree-manager worktrees {project} --json' "
        f"or '{project} list --json'), or pass --force-tty if an interactive TUI was explicitly requested.",
        file=sys.stderr,
    )
    return 2


def cmd_killswitch(argv: Sequence[str]) -> int:
    return run_cli(
        argv,
        prog="worktree-manager killswitch",
        registry_path=default_registry_path(),
    )
