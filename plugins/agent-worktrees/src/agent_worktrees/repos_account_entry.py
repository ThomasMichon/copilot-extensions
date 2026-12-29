"""Early lazy-import entry for read-only ``repos account`` and ``account-for`` queries.

Keeps high-frequency registry account reads (``repos account [list [--json]
[--with-resolutions] | default]``, explicit-target ``repos account-for``, and
explicit-target ``repos copilot-account-for``) out of ``__main__.py`` so callers
such as ``agent-codespaces`` skip the full lifecycle dispatcher while retaining
strict registry resolution, ``--project`` diagnostics, and exit-code parity.
"""

from __future__ import annotations

from collections.abc import Callable

_ACCOUNT_LIST_FLAGS = frozenset({"--json", "--with-resolutions"})


def select_repos_account_read(argv: list[str]) -> Callable[[], int] | None:
    """Select read-only ``repos account*`` invocations without imports or filesystem I/O."""
    if not argv:
        return None
    args = argv[1:] if argv[0] == "agent-worktrees" else argv
    explicit_project: str | None = None
    index = 0
    while index < len(args):
        tok = args[index]
        if tok in ("--project", "-p"):
            if explicit_project is not None or index + 1 >= len(args):
                return None
            value = args[index + 1].strip()
            if not value or value.startswith("-"):
                return None
            explicit_project = value
            index += 2
            continue
        if tok.startswith("--project="):
            if explicit_project is not None:
                return None
            value = tok.split("=", 1)[1].strip()
            if not value or value.startswith("-"):
                return None
            explicit_project = value
            index += 1
            continue
        break
    if index + 2 > len(args) or args[index] != "repos":
        return None
    sub = args[index + 1]
    rest = tuple(args[index + 2 :])

    # Preserve legacy help and trailing `--project`/`-p` flag handling.
    for tok in rest:
        if tok in ("--help", "-h", "--project", "-p") or tok.startswith("--project="):
            return None

    if sub == "account":
        if not rest:
            return lambda: _run_account(rest, explicit_project)
        action = rest[0]
        if action == "list" and all(tok in _ACCOUNT_LIST_FLAGS for tok in rest[1:]):
            return lambda: _run_account(rest, explicit_project)
        if action == "default" and len(rest) == 1:
            return lambda: _run_account(rest, explicit_project)
        return None

    if sub in ("account-for", "copilot-account-for"):
        if not rest or not rest[0] or rest[0].startswith("-"):
            return None
        if not all(tok == "--json" for tok in rest[1:]):
            return None
        target = rest[0]
        json_out = "--json" in rest[1:]
        return lambda: _run_account_for(sub, target, json_out, explicit_project)

    return None


def _prepare(explicit_project: str | None) -> None:
    import os

    from . import output

    output.ensure_utf8_stdio()
    if explicit_project is not None:
        from .front_door_cli import _guard_project_scope

        _guard_project_scope(explicit_project, "repos")
    else:
        os.environ.pop("AGENT_WORKTREES_PROJECT_ROUTED", None)


def _run_account(rest: tuple[str, ...], explicit_project: str | None) -> int:
    _prepare(explicit_project)
    from .repo_accounts import command_account

    try:
        return command_account(list(rest))
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130


def _run_account_for(
    sub: str,
    target: str,
    json_out: bool,
    explicit_project: str | None,
) -> int:
    _prepare(explicit_project)
    from . import output, repos

    try:
        if sub == "account-for":
            login = repos.account_for_github_slug(target)
            key = "account"
        else:
            login = repos.copilot_account_for(target)
            key = "copilot_account"
        if json_out:
            output._json_output({"target": target, key: login})
            return 0 if login else 1
        if login:
            print(login)
            return 0
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130
