"""Which conversation ``embody`` resumes when it brings a worktree back."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from . import output, sessions
from .native_arguments import append_native_arguments
from .session_liveness import session_liveness

if TYPE_CHECKING:
    from . import tracking

# The stable ``code`` of every refusal whose head is not, or is no longer, the
# conversation a caller expected: whatever the message says, nothing was started.
HEAD_CHANGED = "head-changed"


def checked_launch_record(
    path: Path, previous: object, worktree_id: str, work_dir: str,
) -> tracking.WorktreeRecord:
    from . import tracking

    try:
        current = tracking.load_record(path)
    except FileNotFoundError as exc:
        raise ValueError(f"Worktree record disappeared before launch: {worktree_id}") from exc
    if getattr(current, "kind", None) in tracking.MANAGED_KINDS and getattr(
        current, "status", None,
    ) in {"complete", "completed", "finalized"}:
        raise ValueError(f"Worktree {worktree_id} is terminal and managed; refusing embodiment")
    if (
        getattr(current, "worktree_id", worktree_id) != worktree_id
        or getattr(current, "worktree_path", work_dir) != work_dir
        or any(
            getattr(previous, field, None) is not None
            and getattr(current, field, None) != getattr(previous, field, None)
            for field in ("branch", "repo")
        )
    ):
        raise ValueError(f"Worktree record changed before launch: {worktree_id}")
    return current


def add_arguments(group: argparse._ActionsContainer) -> None:
    group.add_argument(
        "--fresh", action="store_true",
        help="Explicitly start a fresh conversation on a cold launch; an already-live mux is reused",
    )
    group.add_argument(
        "--resume-head", dest="resume_head", action="store_true",
        help="Explicitly resume the existing head, including with --seed (the default); "
        "retained for callers interoperating with older providers",
    )


def add_expect_head(parser: argparse._ActionsContainer) -> None:
    parser.add_argument(
        "--expect-head", dest="expect_head", default=None, metavar="SESSION_ID",
        help="Launch only if the conversation embody resumes is exactly this session, "
        "checked again under launch admission; an already-live mux is still reused",
    )


def expect_head_conflict(args: argparse.Namespace) -> str | None:
    """Why ``--expect-head`` cannot apply: this launch resumes no existing head."""
    if not getattr(args, "expect_head", None):
        return None
    flags = [f"--{flag}" for flag in ("anchor", "new", "fresh") if getattr(args, flag, False)]
    flags += [f"--copilot-arg={arg}" for arg in getattr(args, "copilot_args", None) or []
              if str(arg).split("=", 1)[0] in ("--resume", "--continue")]
    if not flags:
        return None
    return (f"--expect-head resumes an existing worktree's head and cannot be used with "
            f"{flags[0]}; nothing was started")


def head_changed(message: str) -> int:
    """Refuse a launch whose head changed: ``message`` with the stable ``HEAD_CHANGED`` code."""
    output._json_output({"error": message, "code": HEAD_CHANGED})
    return 3


def expected_head_refusal(args: argparse.Namespace, target: str | None) -> str | None:
    """Why a launch must not resume ``target``: ``--expect-head`` names another."""
    expected = getattr(args, "expect_head", None)
    if not expected or target == expected:
        return None
    found = f"head session {target}" if target else "a fresh conversation"
    return (f"embody would resume {found}, not the expected head {expected}; nothing was "
            f"started (resume it by id with --copilot-arg=--resume={expected})")


def resume_target(
    args: argparse.Namespace, record: tracking.WorktreeRecord | None, seed: str | None, *,
    make_new: bool,
) -> str | None:
    """The conversation embody resumes, or None for a fresh start.

    Bringing an existing worktree back (no new task) resumes its head
    (``sessions.resolve_resume_target``) so its history isn't lost; a seed is
    its next turn, not an implicit new conversation. ``--fresh``, a new
    worktree, or an explicit ``--copilot-arg=--resume=...`` never adds one.
    """
    acquisition = getattr(args, "bridge_acquisition", None)
    if acquisition:
        return None if acquisition == "fresh" else acquisition
    if make_new or record is None or getattr(args, "fresh", False):
        return None
    for arg in getattr(args, "copilot_args", None) or []:
        if str(arg).split("=", 1)[0] in ("--resume", "--continue"):
            return None
    return sessions.resolve_resume_target(record)


def with_resume(launch_cmd: Sequence[str], target: str | None) -> list[str]:
    """``launch_cmd`` resuming ``target`` (unchanged when there is none)."""
    return append_native_arguments(launch_cmd, [f"--resume={target}"]) if target else list(launch_cmd)


def with_seed(launch_cmd: Sequence[str], seed: str | None) -> list[str]:
    """``launch_cmd`` with ``seed`` delivered as its next interactive turn
    (unchanged when there is none).

    Appends the **full** ``--interactive`` flag -- never the short ``-i``,
    which PowerShell's own argument parser can intercept before it ever
    reaches the exec'd ``copilot`` process on Windows. This makes the seed a
    durable, explicit argument on the launched Copilot command line itself,
    never an ambient side-channel (a worktree-record field typed in later
    via mux send-keys): it works identically whether the launch is muxed or
    ``--no-mux`` (there is no pane to target either way), and composes with
    a separately-appended ``--resume={target}`` to resume history AND
    execute the new prompt in the SAME process (verified live: `copilot
    --resume=<id> --interactive "<prompt>"` resumes full history and
    auto-executes the prompt as the next turn).
    Option-leading text is bound with ``=`` so it cannot become a CLI option.
    """
    if not seed:
        return list(launch_cmd)
    arguments = [f"--interactive={seed}"] if seed.startswith("-") else ["--interactive", seed]
    return append_native_arguments(launch_cmd, arguments)


def live_head_refusal(target: str | None, worktree_id: str) -> str | None:
    """Why ``target`` must not be resumed in a new process: its Copilot is
    still running (outside this worktree's mux), or that can't be ruled out
    here -- a second process on one conversation would fork it."""
    if not target:
        return None
    state = session_liveness(target)
    if state == "dead":
        return None
    if state == "live":
        return (f"head session {target} is already running outside wt-{worktree_id}; "
                "attach to it there, or pass --fresh")
    return (f"can't confirm head session {target} has stopped (no process probe on this platform, "
            f"or its lock directory is unreadable); once it has, pass --copilot-arg=--resume={target}, "
            "or --fresh")
