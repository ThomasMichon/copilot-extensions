"""Real-time CLI re-learning (`MIGRATION_MAP`), KillSwitch subcommand, and agent TUI guard."""

from __future__ import annotations

import difflib
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from agent_killswitch import run_cli, tripped

AGENT_TTY_GUARD_GUID = "fd8e4b10-5c2a-4e91-8b3d-1a7c9e20f411"
CLI_RELEARN_GUID = "7b3d91e4-6a12-4c88-9f05-2e4a8c1d7b63"

# Known legacy or guessed subcommands mapped to their canonical argv prefix.
MIGRATION_MAP: dict[str, tuple[str, ...]] = {
    "pr-create": ("create-pr",),
    "pr-open": ("create-pr",),
    "open-pr": ("create-pr",),
    "ls": ("list",),
    "worktrees-list": ("list",),
    "rm": ("finalize",),
    "remove": ("finalize",),
    "close-worktree": ("finalize",),
    "pr-checks": ("pr-status",),
    "claims-show": ("claims", "show"),
    "claims-sweep": ("claims", "sweep"),
    "killswitches": ("killswitch",),
}

# Silent permanent aliases that predate MIGRATION_MAP and do not emit a notice.
_SILENT_ALIASES = frozenset({"pr-create"})

_PR_WATCH_SUBVERBS = frozenset(
    {
        "wait",
        "cursor",
        "snapshot",
        "status",
        "threads",
        "diff",
        "population",
        "inventory",
        "snapshot-batch",
        "reply",
        "requeue",
        "checks",
        "subscribe",
        "stop",
        "ownerstatus",
        "-h",
        "--help",
    }
)

_QUICK_PALETTE: dict[str, tuple[str, ...]] = {
    "DATA": (
        "list --json",
        "status --json",
        "pr-status --json",
        "pr-watch wait <owner/repo> <pr> --json",
        "claims show --json",
        "repos list --json",
    ),
    "PROC": (
        "create --json",
        "push-changes --json",
        "create-pr --title <t> --body-file <f> --json",
        "pr-nudge --json",
        "pr-merge <pr> --now --json",
        "finalize [--worktree-id <id>] --json",
        "killswitch <status|check|guids|trip|reset>",
    ),
}


def default_registry_path() -> Path | None:
    bundled = Path(__file__).resolve().parent / "metadata" / "killswitches.json"
    if bundled.is_file():
        return bundled
    repo_candidate = Path(__file__).resolve().parents[4] / "schemas" / "killswitch-registry.json"
    return repo_candidate if repo_candidate.is_file() else None


def consume_force_tty(args: Sequence[str]) -> tuple[list[str], bool]:
    """Strip ``--force-tty`` from ``args`` and return ``(remaining, present)``."""
    remaining = [tok for tok in args if tok != "--force-tty"]
    return remaining, len(remaining) != len(args)


def apply_migration_map(
    args: list[str],
    *,
    prog: str = "agent-worktrees",
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Rewrite known legacy/guessed verbs to canonical syntax with a 1-line stderr notice."""
    if not args:
        return args
    head = args[0]
    if head in _SILENT_ALIASES:
        return [*MIGRATION_MAP[head], *args[1:]]
    if head not in MIGRATION_MAP or tripped(CLI_RELEARN_GUID, environ=environ):
        return args
    target = MIGRATION_MAP[head]
    canonical_str = " ".join(target)
    print(
        f"[CLI-UPDATED] '{prog} {head}' moved to '{prog} {canonical_str}'; "
        "update future calls in this session.",
        file=sys.stderr,
    )
    return [*target, *args[1:]]


_HEADLESS_PASSTHROUGH_FLAGS = frozenset({"--acp", "--stdio"})


def manager_supports_force_tty(prefix: Sequence[str]) -> bool:
    """Return False only if an on-disk legacy Worktree Manager lacks ``killswitch_cli``."""
    if not prefix:
        return True
    try:
        cand = Path(prefix[0]).expanduser().resolve()
        if not cand.is_file():
            return True
        for root in (cand.parent, *cand.parents[:3]):
            for pkg_dir in (
                root / "src" / "worktree_manager",
                *root.glob("Lib/site-packages/worktree_manager"),
                *root.glob("lib/python*/site-packages/worktree_manager"),
            ):
                if (pkg_dir / "__main__.py").is_file():
                    return (pkg_dir / "killswitch_cli.py").is_file()
    except OSError:
        return True
    return True


def guard_agent_interactive_launch(
    *,
    force_tty: bool,
    passthrough_args: Sequence[str] = (),
    prog: str = "agent-worktrees",
    environ: Mapping[str, str] | None = None,
) -> int | None:
    """Refuse accidental interactive Picker/session launch inside an active agent session."""
    if force_tty or tripped(AGENT_TTY_GUARD_GUID, environ=environ):
        return None
    if any(
        tok in _HEADLESS_PASSTHROUGH_FLAGS or tok.startswith("--acp=") for tok in passthrough_args
    ):
        return None
    env = os.environ if environ is None else environ
    if not env.get("COPILOT_AGENT_SESSION_ID", "").strip():
        return None
    if "--json" in passthrough_args:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "interactive-launch-refused-in-agent-session",
                    "prog": prog,
                    "palette": {k: list(v) for k, v in _QUICK_PALETTE.items()},
                }
            )
        )
        return 2
    data_cmds = ", ".join(_QUICK_PALETTE["DATA"][:4])
    proc_cmds = ", ".join(_QUICK_PALETTE["PROC"][:5])
    print(
        f"[CLI-RELEARN] Refusing interactive session/Picker launch ('{prog}') inside an "
        "active Copilot agent session (COPILOT_AGENT_SESSION_ID is set).\n"
        f"  [DATA] {data_cmds}\n"
        f"  [PROC] {proc_cmds}\n"
        "  (Pass --force-tty only when a human explicitly requested an interactive TUI.)",
        file=sys.stderr,
    )
    return 2


def check_pr_watch_relearn(
    rest: Sequence[str],
    *,
    prog: str = "agent-worktrees",
    environ: Mapping[str, str] | None = None,
) -> int | None:
    """Emit a syntax hint when ``pr-watch`` is called without a subverb (e.g. ``pr-watch 123``)."""
    if not rest or rest[0] in _PR_WATCH_SUBVERBS or tripped(CLI_RELEARN_GUID, environ=environ):
        return None
    first = rest[0]
    if first.isdigit() or ("/" in first and not first.startswith("-")):
        pr_hint = (
            first
            if first.isdigit()
            else (rest[1] if len(rest) > 1 and rest[1].isdigit() else "<pr>")
        )
        repo_hint = first if "/" in first else "<owner/repo>"
        if "--json" in rest:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "missing-pr-watch-subverb",
                        "expected": f"{prog} pr-watch wait {repo_hint} {pr_hint} --json",
                        "one_shot_alternative": f"{prog} pr-status --json",
                    }
                )
            )
            return 2
        print(
            f"[CLI-RELEARN] '{prog} pr-watch {first}' requires an explicit subcommand.\n"
            f"  Blocking wait: {prog} pr-watch wait {repo_hint} {pr_hint} [--json]\n"
            f"  One-shot read: {prog} pr-status --json",
            file=sys.stderr,
        )
        return 2
    return None


def render_unknown_subcommand(
    unknown: str,
    rest: Sequence[str],
    known_verbs: Sequence[str],
    *,
    prog: str = "agent-worktrees",
    environ: Mapping[str, str] | None = None,
) -> int:
    """Render a structured Re-Learn Card for an unrecognized subcommand."""
    if tripped(CLI_RELEARN_GUID, environ=environ):
        print(f"  \u2717 Unknown subcommand: {unknown}", file=sys.stderr)
        print(f"  \u2717 Run '{prog} --help' for available commands.", file=sys.stderr)
        return 1

    candidates = sorted(
        {v for v in (*known_verbs, *MIGRATION_MAP.keys()) if re.match(r"^[a-z0-9][a-z0-9-]*$", v)}
    )
    suggestions = difflib.get_close_matches(unknown.lower(), candidates, n=4, cutoff=0.5)
    if "--json" in rest:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "unknown-subcommand",
                    "unknown": unknown,
                    "suggestions": suggestions,
                    "palette": {k: list(v) for k, v in _QUICK_PALETTE.items()},
                }
            )
        )
        return 2

    did_you_mean = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
    print(
        f"[CLI-RELEARN] Unknown subcommand '{unknown}'.{did_you_mean}\n"
        f"  [DATA] {', '.join(_QUICK_PALETTE['DATA'])}\n"
        f"  [PROC] {', '.join(_QUICK_PALETTE['PROC'])}",
        file=sys.stderr,
    )
    return 2


def cmd_killswitch_dispatch(rest: Sequence[str]) -> int:
    return run_cli(
        rest,
        prog="agent-worktrees killswitch",
        registry_path=default_registry_path(),
    )


def run_bare_front_door(
    has_project: bool,
    dispatcher: Callable[[bool], int],
    *,
    force_tty: bool = False,
) -> int:
    guarded = guard_agent_interactive_launch(force_tty=force_tty)
    if guarded is not None:
        return guarded
    if force_tty:
        from . import manager_launch_cli as _mlc

        if dispatcher is _mlc.dispatch_bare_invocation:
            return _mlc.dispatch_bare_invocation(has_project, force_tty=True)
    return dispatcher(has_project)
