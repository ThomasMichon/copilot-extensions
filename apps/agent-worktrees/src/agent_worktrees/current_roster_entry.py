"""Effect-free selection of bounded early CLI entries."""

from __future__ import annotations

from collections.abc import Callable
from typing import TypedDict, cast

from .configuration_entry import select_configuration_read
from .identity_read_entry import select_identity_read
from .inventory_read_entry import select_inventory_read as select_inventory_read
from .list_arguments import ARGUMENTS, INVENTORY_FLAGS
from .repos_account_entry import select_repos_account_read
from .repos_gh_entry import select_repos_gh


def select_read(argv: list[str]) -> Callable[[], int] | None:
    from .pr_read_entry import select_read as select

    return select(argv)


class _ListArgumentOptions(TypedDict, total=False):
    action: str
    choices: list[str]


def select_current_feed(argv: list[str]) -> Callable[[], int] | None:
    if (
        len(argv) < 4 or argv[0] != "--project" or not argv[1].strip()
        or argv[1].startswith("-") or argv[2] != "list"
    ):
        return None
    definitions = dict(cast(tuple[tuple[str, _ListArgumentOptions], ...], ARGUMENTS))
    seen: set[str] = set()
    index = 3
    while index < len(argv):
        flag = argv[index]
        if flag not in definitions or flag in seen:
            return None
        seen.add(flag)
        options = definitions[flag]
        index += 1
        if options.get("action") != "store_true":
            if index == len(argv) or argv[index].startswith("-"):
                return None
            if "choices" in options and argv[index] not in options["choices"]:
                return None
            index += 1
    if "--follow" not in seen or (seen & INVENTORY_FLAGS):
        return None
    captured = tuple(argv)
    return lambda: _run_current_feed(captured)


def _run_current_feed(argv: tuple[str, ...]) -> int:
    import argparse
    import os
    import sys
    from pathlib import Path

    from . import config as cfg
    from . import invocation_project as context
    from . import output
    from .list_arguments import add_parsers

    try:
        invocation_cwd = Path.cwd()
    except OSError:
        invocation_cwd = None
    core = sys.modules.get("agent_worktrees.__main__")
    if core is not None:
        vars(core)["_INVOCATION_CWD"] = invocation_cwd
    output.ensure_utf8_stdio()
    extract_project = cast(
        Callable[[list[str]], tuple[list[str], str | None]], context._extract_project_flag,
    )
    args_list, explicit = extract_project(list(argv))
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
        args_list, explicit, context._resolve_active_project,
        context._cwd_is_inside_project, lambda _: False,
    )
    if not has_project:
        from .front_door_cli import cmd_help_unrouted

        return cmd_help_unrouted(requested="list")
    parser = argparse.ArgumentParser(prog="agent-worktrees")
    add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(args_list)
    from .worktrees_client import emit_current

    try:
        cfg.project_name()
        return emit_current(args)
    except (FileNotFoundError, ValueError) as exc:
        output.err(str(exc))
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130


def _prepare_optional_project_context(
    argv: tuple[str, ...],
) -> tuple[list[str], object]:
    import os
    import sys
    from pathlib import Path

    from . import invocation_project as context
    from . import output, project_routing

    try:
        invocation_cwd = Path.cwd()
    except OSError:
        invocation_cwd = None
    core = sys.modules.get("agent_worktrees.__main__")
    if core is not None:
        vars(core)["_INVOCATION_CWD"] = invocation_cwd
    output.ensure_utf8_stdio()

    # Extract any leading `--project` / `-p` flag before the command token while
    # keeping subcommand-level `--project <name>` flags intact for subparsers.
    raw = list(argv)
    explicit: str | None = None
    idx = 0
    peeled: list[str] = []
    while idx < len(raw):
        tok = raw[idx]
        if tok in ("job", "space"):
            peeled.extend(raw[idx:])
            break
        if explicit is None and tok in ("--project", "-p") and idx + 1 < len(raw):
            explicit = raw[idx + 1].strip() or None
            idx += 2
            continue
        if explicit is None and tok.startswith("--project="):
            explicit = tok.split("=", 1)[1].strip() or None
            idx += 1
            continue
        return raw, invocation_cwd
    if not peeled:
        return raw, invocation_cwd

    os.environ.pop("AGENT_WORKTREES_PROJECT_ROUTED", None)
    try:
        context.resolve_invocation_project(
            peeled,
            explicit,
            context._resolve_active_project,
            context._cwd_is_inside_project,
            project_routing._is_no_project_invocation,
        )
    except Exception:
        pass
    return peeled, invocation_cwd


def select_job_or_space(argv: list[str]) -> Callable[[], int] | None:
    if not argv:
        return None
    probe_idx = 0
    while probe_idx < len(argv):
        tok = argv[probe_idx]
        if tok in ("--project", "-p") and probe_idx + 1 < len(argv):
            probe_idx += 2
            continue
        if tok.startswith("--project="):
            probe_idx += 1
            continue
        break
    if probe_idx >= len(argv):
        return None
    head = argv[probe_idx]
    if head not in ("job", "jobs", "space", "spaces"):
        return None
    normalized_tail = list(argv[probe_idx:])
    if head in ("jobs", "spaces"):
        from .cli_relearn import apply_migration_map

        normalized_tail = apply_migration_map(normalized_tail)
        head = normalized_tail[0] if normalized_tail else ""
    if head not in ("job", "space"):
        return None
    captured = (*argv[:probe_idx], *normalized_tail)
    if head == "job":
        def _run_job() -> int:
            from pathlib import Path

            from .job_orchestration_cli import cmd_job_dispatch

            peeled, inv_cwd = _prepare_optional_project_context(captured)
            cwd_path = inv_cwd if isinstance(inv_cwd, Path) else None
            return cmd_job_dispatch(tuple(peeled[1:]), cwd=cwd_path)

        return _run_job
    if head == "space":
        def _run_space() -> int:
            from pathlib import Path

            from .space_pipeline_cli import cmd_space_dispatch

            peeled, inv_cwd = _prepare_optional_project_context(captured)
            cwd_path = inv_cwd if isinstance(inv_cwd, Path) else None
            return cmd_space_dispatch(tuple(peeled[1:]), cwd=cwd_path)

        return _run_space
    return None


def run_module_if_selected() -> None:
    import sys

    selected = (
        select_job_or_space(sys.argv[1:])
        or select_repos_gh(sys.argv[1:])
        or select_repos_account_read(sys.argv[1:])
        or select_identity_read(sys.argv[1:])
        or select_configuration_read(sys.argv[1:])
        or select_current_feed(sys.argv[1:])
        or select_inventory_read(sys.argv[1:])
        or select_read(sys.argv[1:])
    )
    if selected is not None:
        from ._shutdown_exit import run_and_exit

        run_and_exit(selected)


def run_legacy_console(main: Callable[[], int]) -> None:
    """Keep the existing shutdown policy around the caller's current handler.

    The root compatibility entry supplies its late-bound main callable, rather
    than importing the root here. This keeps legacy callers and the installed
    entry's fallback on the same interrupt, atexit and stream-flush policy.
    The exact private Source setup operation retains that same shutdown owner.
    """
    import sys

    from ._shutdown_exit import run_and_exit

    if sys.argv[1:] == ["__source-setup"]:
        from .application_setup import setup_application

        main = setup_application
    run_and_exit(main)


def console_entry() -> None:
    import sys

    selected = (
        select_job_or_space(sys.argv[1:])
        or select_repos_gh(sys.argv[1:])
        or select_repos_account_read(sys.argv[1:])
        or select_identity_read(sys.argv[1:])
        or select_configuration_read(sys.argv[1:])
        or select_current_feed(sys.argv[1:])
        or select_inventory_read(sys.argv[1:])
        or select_read(sys.argv[1:])
    )
    if selected is None:
        from .__main__ import console_entry as legacy_entry

        return legacy_entry()
    from ._shutdown_exit import run_and_exit

    return run_and_exit(selected)
