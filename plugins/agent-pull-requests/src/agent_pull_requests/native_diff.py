"""On-demand unified diffs through the existing target-qualified native owner."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import json
import subprocess
import sys
from typing import Any

from .native_command import run_command
from .watch_provider import NATIVE_SNAPSHOT_TIMEOUT, command_path

MAX_REPORT_BYTES = 1_048_576


def add_parser(subparsers: Any, *, repo_type: Callable[[str], str], handler: Any) -> None:
    """Register a native-only read without a claimant or target checkout."""
    from .native_cli import validate_selector
    from .native_threads import _positive_number

    def repository(value: str) -> str:
        if value.startswith("-"):
            raise argparse.ArgumentTypeError("repo must not begin with an option prefix")
        return repo_type(value)

    parser = subparsers.add_parser(
        "diff", help="read a unified diff on demand", allow_abbrev=False,
    )
    parser.add_argument("--repo", default=None, type=repository)
    parser.add_argument("--number", default=None, type=_positive_number)
    parser.add_argument(
        "--path",
        action="append",
        default=None,
        help="restrict diff output to one or more repository file paths (repeatable)",
    )
    parser.add_argument("--worktrees-command", default=None, type=validate_selector)
    parser.add_argument("--claimant-dir", default=None)
    from .worktree_author_parsers import add_binding_arguments

    add_binding_arguments(parser)
    parser.add_argument(
        "--format",
        choices=("table", "json", "jsonl"),
        default=None,
        dest="out_format",
        help="output format for standalone diff (table, json, or jsonl)",
    )
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(handler=handler)


def _report(
    text: str, repo: str, number: int, *, max_bytes: int = MAX_REPORT_BYTES,
) -> dict[str, Any]:
    if (
        not isinstance(text, str) or len(text) > max_bytes
        or len(text.encode("utf-8")) > max_bytes
    ):
        raise ValueError("native diff report is unavailable or exceeds its size budget")
    try:
        body = json.loads(text)
        json.dumps(body, allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        raise ValueError("native diff report is not valid JSON") from None
    if (
        not isinstance(body, dict)
        or body.get("schema") != "agent-worktrees.pr-diff-read"
        or type(body.get("version")) is not int or body["version"] != 1
        or body.get("repo") != repo
        or type(body.get("pr")) is not int or body["pr"] != number
        or not isinstance(body.get("provider"), str) or not body["provider"].strip()
        or type(body.get("supported")) is not bool
        or "complete" not in body
        or body["complete"] is not None and type(body["complete"]) is not bool
        or not isinstance(body.get("error"), str)
        or not isinstance(body.get("diff"), str)
    ):
        raise ValueError("native diff report is incompatible or differs from the requested target")
    return body


def run(
    args: argparse.Namespace,
    prefix_factory: Callable[[], list[str]] | None = None,
) -> int:
    """Keep acquisition outcome separate from complete/current review evidence."""
    import os
    from .worktree_author import WORKTREES_COMMAND_ENV, resolve_project, resolve_worktrees_prefix

    if getattr(args, "path", None) or getattr(args, "out_format", None) is not None:
        bad = [
            flag for flag, present in (
                ("--path", bool(getattr(args, "path", None))),
                ("--format", getattr(args, "out_format", None) is not None),
            )
            if present
        ]
        msg = f"{', '.join(bad)} is a standalone diff option and is not supported with --worktrees-command"
        if getattr(args, "json", False) or getattr(args, "out_format", None) in {"json", "jsonl"}:
            print(json.dumps({"repo": args.repo, "number": args.number, "error": msg}))
        else:
            print(f"agent-pull-requests diff: {msg}", file=sys.stderr)
        return 2
    if (
        args.worktrees_command is None
        and prefix_factory is None
        and not os.environ.get(WORKTREES_COMMAND_ENV, "").strip()
        and resolve_project(args) is None
    ):
        print(
            "agent-pull-requests diff: --worktrees-command is required with explicit --repo/--number",
            file=sys.stderr,
        )
        raise SystemExit(2)
    try:
        launch = resolve_worktrees_prefix(
            args, prefix_factory=prefix_factory, command_path_fn=command_path,
        )
        if not launch or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in launch):
            raise ValueError("invalid attributed native peer prefix")
        command_path(launch[0])
        result = run_command(
            [*launch, "pr-watch", "diff", args.repo, str(args.number), "--json"],
            timeout=NATIVE_SNAPSHOT_TIMEOUT,
        )
        try:
            body = _report(result.stdout, args.repo, args.number)
        except ValueError as exc:
            detail = result.stderr.strip() if isinstance(result.stderr, str) else ""
            raise ValueError(f"{exc}; {detail}" if detail else str(exc)) from None
        code = 1 if result.returncode or body["error"] or not body["supported"] else 0
        if code:
            detail = (
                result.stderr.strip() if isinstance(result.stderr, str) else ""
            ) or body["error"] or "native diff read failed or is unsupported"
            print(f"agent-pull-requests: {detail}", file=sys.stderr)
        print(json.dumps(body, indent=2, sort_keys=True))
        return code
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, UnicodeError) as exc:
        diagnostic = f"Native diff evidence unavailable: {exc}; no retry or forge fallback was attempted"
        if args.json:
            print(json.dumps({"repo": args.repo, "number": args.number, "error": diagnostic}))
        else:
            print(f"agent-pull-requests: {diagnostic}", file=sys.stderr)
        return 1
