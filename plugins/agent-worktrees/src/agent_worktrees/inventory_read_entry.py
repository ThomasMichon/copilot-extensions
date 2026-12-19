"""Early lazy-import entry for read-only ``repos list``, ``related``, and ``list`` queries.

Keeps high-frequency read commands out of ``__main__.py`` so they load only
the modules required by their subcommand rather than the full lifecycle
command dispatcher (ThomasMichon/copilot-extensions#16479).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TypedDict, cast

from .list_arguments import ARGUMENTS, INVENTORY_FLAGS

_REPOS_LIST_BOOL_FLAGS = frozenset({"--strict", "--json"})
_REPOS_LIST_VALUE_FLAGS = frozenset({"--class", "--type"})
_CURRENT_LIST_MODES = frozenset({"--passive", "--current", "--follow"})
_EXCLUDED_CURRENT_LIST_FLAGS = frozenset({"--glance", "--profile-assignment-history"})


class _ListArgumentOptions(TypedDict, total=False):
    action: str
    choices: list[str]


def _peel_leading_project(argv: list[str]) -> tuple[str | None, list[str]] | None:
    """Extract an optional leading ``--project`` / ``-p`` flag without side effects."""
    project: str | None = None
    index = 0
    while index < len(argv):
        token = argv[index]
        if token in ("--project", "-p"):
            if project is not None or index + 1 >= len(argv):
                return None
            value = argv[index + 1].strip()
            if not value or value.startswith("-"):
                return None
            project = value
            index += 2
            continue
        if token.startswith("--project="):
            if project is not None:
                return None
            value = token.split("=", 1)[1].strip()
            if not value or value.startswith("-"):
                return None
            project = value
            index += 1
            continue
        break
    if index >= len(argv):
        return None
    return project, argv[index:]


def _validate_repos_list_args(rest: list[str]) -> bool:
    index = 0
    while index < len(rest):
        token = rest[index]
        if token in _REPOS_LIST_BOOL_FLAGS:
            index += 1
            continue
        if token in _REPOS_LIST_VALUE_FLAGS:
            if index + 1 >= len(rest) or rest[index + 1].startswith("-"):
                return False
            index += 2
            continue
        return False
    return True


def _validate_current_list_args(rest: list[str]) -> bool:
    definitions = dict(cast(tuple[tuple[str, _ListArgumentOptions], ...], ARGUMENTS))
    seen: set[str] = set()
    index = 0
    while index < len(rest):
        flag = rest[index]
        if flag not in definitions or flag in seen:
            return False
        seen.add(flag)
        options = definitions[flag]
        index += 1
        if options.get("action") != "store_true":
            if index == len(rest) or rest[index].startswith("-"):
                return False
            if "choices" in options and rest[index] not in options["choices"]:
                return False
            index += 1
    if not (seen & _CURRENT_LIST_MODES):
        return False
    if seen & (INVENTORY_FLAGS | _EXCLUDED_CURRENT_LIST_FLAGS):
        return False
    return True


def select_inventory_read(argv: list[str]) -> Callable[[], int] | None:
    """Select ``repos list``, ``related``, or resident ``list`` reads without side effects."""
    if not argv:
        return None
    peeled = _peel_leading_project(argv)
    if peeled is None:
        return None
    explicit_project, tail = peeled
    head = tail[0]
    rest = tail[1:]

    if head == "repos" and rest[:1] == ["list"] and _validate_repos_list_args(rest[1:]):
        captured_rest = tuple(rest[1:])
        return lambda: _run_repos_list(captured_rest)

    if head == "related":
        # Legacy _extract_project_flag consumes --project/-p anywhere before --;
        # decline non-leading project flags so the legacy dispatcher handles them.
        for token in rest:
            if token == "--":
                break
            if token in ("--project", "-p") or token.startswith("--project="):
                return None
        captured_rest = tuple(rest)
        return lambda: _run_related(explicit_project, captured_rest)

    if head == "list" and _validate_current_list_args(rest):
        captured_tail = tuple(tail)
        return lambda: _run_current_list(explicit_project, captured_tail)

    return None


def _record_invocation_cwd() -> None:
    import sys
    from pathlib import Path

    try:
        invocation_cwd: Path | None = Path.cwd()
    except OSError:
        invocation_cwd = None
    core = sys.modules.get("agent_worktrees.__main__")
    if core is not None:
        vars(core)["_INVOCATION_CWD"] = invocation_cwd


def _run_repos_list(rest: tuple[str, ...]) -> int:
    import os

    from . import output, repos_list_cli

    _record_invocation_cwd()
    output.ensure_utf8_stdio()
    os.environ.pop("AGENT_WORKTREES_PROJECT_ROUTED", None)
    try:
        return repos_list_cli.command(list(rest))
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130


def _run_related(explicit_project: str | None, rest: tuple[str, ...]) -> int:
    import os
    from pathlib import Path

    from . import invocation_project as context
    from . import output, project_routing, related_cli

    _record_invocation_cwd()
    output.ensure_utf8_stdio()
    os.environ.pop("AGENT_WORKTREES_PROJECT_ROUTED", None)
    if explicit_project is not None:
        resolve_project = cast(
            Callable[
                [
                    list[str], str | None,
                    Callable[[str | None], tuple[str | None, Path | None]],
                    Callable[[Path], bool], Callable[[list[str]], bool],
                ],
                bool,
            ],
            context.resolve_invocation_project,
        )
        resolve_project(
            ["related", *rest],
            explicit_project,
            context._resolve_active_project,
            context._cwd_is_inside_project,
            project_routing._is_no_project_invocation,
        )
    try:
        return related_cli.cmd_related_dispatch(list(rest))
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130


def _run_current_list(explicit_project: str | None, args_list: tuple[str, ...]) -> int:
    import argparse
    import os
    from pathlib import Path

    from . import config as cfg
    from . import invocation_project as context
    from . import output
    from .list_arguments import add_parsers

    _record_invocation_cwd()
    output.ensure_utf8_stdio()
    os.environ.pop("AGENT_WORKTREES_PROJECT_ROUTED", None)
    resolve_project = cast(
        Callable[
            [
                list[str], str | None,
                Callable[[str | None], tuple[str | None, Path | None]],
                Callable[[Path], bool], Callable[[list[str]], bool],
            ],
            bool,
        ],
        context.resolve_invocation_project,
    )
    has_project = resolve_project(
        list(args_list),
        explicit_project,
        context._resolve_active_project,
        context._cwd_is_inside_project,
        lambda _: False,
    )
    if not has_project:
        from .front_door_cli import cmd_help_unrouted

        return cmd_help_unrouted(requested="list")
    parser = argparse.ArgumentParser(prog="agent-worktrees")
    add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(list(args_list))
    from contextlib import nullcontext

    from . import list_watchdog
    from .worktrees_client import emit_current

    try:
        cfg.project_name()
        guard_active = bool(getattr(args, "json", False)) and not bool(getattr(args, "follow", False))
        with list_watchdog.list_guard() if guard_active else nullcontext(None) as list_deadline:
            if list_deadline is not None:
                try:
                    return emit_current(args, deadline_at=list_deadline.deadline)
                except TypeError:
                    return emit_current(args)
            return emit_current(args)
    except (FileNotFoundError, ValueError) as exc:
        output.err(str(exc))
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130
