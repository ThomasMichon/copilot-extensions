"""Strict, explicit read-only native repository inventory boundary."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from .providers.observation_inventory import PAGE_SIZE, inventory
from .providers.github_inventory_query import PROFILE


def dispatch(argv: list[str]) -> int:
    """Resolve only a trusted explicit config; inventory never enrolls a target."""
    parser = argparse.ArgumentParser(prog="pr-watch inventory", allow_abbrev=False)
    parser.add_argument("repo", nargs="?")
    parser.add_argument("--contract", action="store_true")
    parser.add_argument("--config")
    parser.add_argument("--credential-command")
    parser.add_argument("--expected-account")
    parser.add_argument("--max-pages", type=int, default=4)
    parser.add_argument("--max-pulls", type=int, default=200)
    parser.add_argument("--page-size", type=int, choices=range(1, PAGE_SIZE + 1))
    parser.add_argument("--query-profile", choices=(PROFILE,))
    parser.add_argument("--read-admission", action="store_true")
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--json", action="store_true")
    from .providers.observation_credentials import HTTP_PROFILES
    parser.add_argument("--http-profile", choices=HTTP_PROFILES, default="legacy")
    try:
        args = parser.parse_args(argv)
    except SystemExit as error:
        return int(error.code or 0)
    try:
        if args.contract:
            if (
                args.repo or args.config or args.credential_command
                or args.expected_account is not None or args.page_size is not None
                or args.query_profile is not None
                or args.read_admission
            ):
                raise ValueError("contract discovery cannot select repository or credentials")
            from .providers.observation_credentials import MAX_SNAPSHOT_REQUESTS
            from .providers.observation_http import contract
            from .providers.github_batch_query import contract as batch_contract
            from .providers.github_inventory_query import contract as inventory_query_contract
            from .pr_credential_command import READ_ADMISSION_PROTOCOL
            print(json.dumps({
                "protocol": "agent-worktrees.pr-inventory/v1",
                "providers": ["github", "gitea"], "credential": "observe/per-request",
                "effects": "none", "max_pages": 20, "max_pulls": 1000,
                "inventory_page_size": {
                    "version": 1, "option": "--page-size", "minimum": 1,
                    "maximum": PAGE_SIZE, "default": PAGE_SIZE,
                },
                "snapshot_request_budget": MAX_SNAPSHOT_REQUESTS,
                "snapshot_capture_bytes": 1_048_584,
                "snapshot_credential_budget": {
                    "version": 1, "option": "--max-credential-requests",
                    "maximum": MAX_SNAPSHOT_REQUESTS,
                },
                "snapshot_explicit_binding": {
                    "version": 1, "scope": "selected-file", "local_checkout": "not-required",
                    "providers": ["github", "gitea", "azure-devops"],
                },
                "snapshot_batch": batch_contract(),
                "inventory_query": inventory_query_contract(),
                "read_admission": READ_ADMISSION_PROTOCOL,
                "observation_http_profiles": contract(),
                "observation_account_guard": {
                    "version": 1, "option": "--expected-account", "providers": ["gitea"],
                    "http_profiles": ["direct-v1"], "inventory_extra_requests": 1,
                    "snapshot_within_credential_budget": True,
                },
            }))
            return 0
        if not args.repo or not args.config or not args.credential_command or not args.json:
            raise ValueError("inventory requires explicit repository, config, credential command and JSON")
        if type(args.seconds) is not int or not 1 <= args.seconds <= 60:
            raise ValueError("inventory requires 1..60 seconds")
        if args.read_admission and args.query_profile is None:
            raise ValueError("read admission result requires the compact inventory profile")
        from .pr_credential_command import command_source
        from .pr_inventory_config import load_binding
        from .providers import get_provider
        deadline = time.monotonic() + args.seconds
        selected = load_binding(Path(args.config), args.repo)
        if args.query_profile is not None:
            from .providers.github_batch_query import API_BASE
            from .providers.github_inventory import inventory as query_inventory, validate_budget
            from .providers.github_inventory_query import validate_selection
            if selected.provider != "github" or selected.api_base not in ("https://github.com", API_BASE):
                raise ValueError("compact inventory requires the selected GitHub.com API")
            validate_selection(args.repo, args.page_size or PAGE_SIZE)
            validate_budget(args.max_pages, args.max_pulls)
            if args.expected_account is not None:
                raise ValueError("compact inventory does not support a Gitea account guard")
        source = command_source(
            args.credential_command, remaining=lambda: deadline - time.monotonic(),
            http_profile=args.http_profile,
            expected_account=args.expected_account,
            read_admission=args.read_admission,
        )
        page_options: dict[str, int] = (
            {} if args.page_size is None else {"page_size": args.page_size}
        )
        if args.query_profile is not None:
            result = query_inventory(
                args.repo, credential_source=source, max_pages=args.max_pages,
                max_pulls=args.max_pulls, deadline=deadline,
                page_size=args.page_size or PAGE_SIZE,
            )
        else:
            result = inventory(
                get_provider(selected.provider), args.repo, api_base=selected.api_base,
                credential_source=source, max_pages=args.max_pages, max_pulls=args.max_pulls,
                deadline=deadline, **page_options,
            )
        print(json.dumps(result, allow_nan=False))
        return 0
    except (OSError, ValueError, RuntimeError):
        from . import output
        output.err("native repository inventory selection unavailable or unsupported")
        return 2
