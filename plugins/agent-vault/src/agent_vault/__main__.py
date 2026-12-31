"""CLI entry point for agent-vault."""

from __future__ import annotations

import sys
from types import SimpleNamespace


def _try_cache_only_get(arguments: list[str]) -> int | None:
    """Fast-path ``agent-vault get <entry> [field] --cache-only`` without importing ``cli``."""
    if len(arguments) not in (3, 4) or arguments[0] != "get":
        return None
    rest = arguments[1:]
    if rest.count("--cache-only") != 1:
        return None
    positionals = [arg for arg in rest if arg != "--cache-only"]
    if not positionals or len(positionals) > 2 or any(arg.startswith("-") for arg in positionals):
        return None
    entry = positionals[0]
    field = positionals[1] if len(positionals) == 2 else "password"
    from configuration_context import RepositoryContextRequired

    from .credential_reads import cmd_get

    try:
        return cmd_get(
            SimpleNamespace(
                entry=entry,
                field=field,
                cache_only=True,
                refresh=False,
                max_cache_age=None,
                strict_cache=False,
                require_running=False,
            )
        )
    except RepositoryContextRequired:
        from .multi_repo import missing_context_message

        print(missing_context_message(), file=sys.stderr)
        return 3


def cli_main(argv: list[str] | None = None) -> int | None:
    from .cli import main as command_main

    return command_main(argv)


def main() -> int:
    """Run the agent-vault command-line interface."""
    arguments = sys.argv[1:]
    fast_result = _try_cache_only_get(arguments)
    if fast_result is not None:
        return fast_result

    from .invocation import invoke_cli, parse_invocation

    if parse_invocation(arguments)[1] == ["invocation-contract", "--json"]:
        return invoke_cli(cli_main, arguments) or 0
    return cli_main() or 0


if __name__ == "__main__":
    sys.exit(main())
