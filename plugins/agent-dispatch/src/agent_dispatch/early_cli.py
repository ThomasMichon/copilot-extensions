"""Bounded local namespaces that do not need the full coordinator CLI."""

from __future__ import annotations

import argparse
import os
from typing import cast

from .delegated_waiter_contract import CALLBACK_COMMAND


def dispatch(argv: list[str]) -> int | None:
    if argv[:1] == ["__source-systemd-supervisor"] and not any(
        name.startswith("AGENT_DISPATCH_TASK_") for name in os.environ
    ):
        from .source_systemd_supervisor import command as systemd_supervisor

        return systemd_supervisor(argv[1:])
    if argv[:2] == ["supervise", "serve"] and "--source-candidate" in argv and not any(
        name.startswith("AGENT_DISPATCH_TASK_") for name in os.environ
    ):
        from .supervise_registration_cli import build_profile_parser

        args = build_profile_parser().parse_args(argv)
        return cast(int, args.func(args))
    if argv[:1] == ["__source-start"] and not any(
        name.startswith("AGENT_DISPATCH_TASK_") for name in os.environ
    ):
        from .source_start import command

        parser = argparse.ArgumentParser(prog="agent-dispatch __source-start", allow_abbrev=False)
        parser.add_argument("--json", action="store_true")
        return command(parser.parse_args(argv[1:]))
    if argv[:1] == ["telemetry"] and not any(
        name.startswith("AGENT_DISPATCH_TASK_") for name in os.environ
    ):
        from .telemetry_cli import register

        parser = argparse.ArgumentParser(prog="agent-dispatch", allow_abbrev=False)
        register(parser.add_subparsers(dest="command", required=True))
        args = parser.parse_args(argv)
        return cast(int, args.func(args))
    if argv[:1] == [CALLBACK_COMMAND]:
        from .delegated_waiter_callback import main

        return main(argv[1:])
    if argv[:1] == ["actions"] and not any(
        name.startswith("AGENT_DISPATCH_TASK_") for name in os.environ
    ):
        from .action_controls_cli import register_commands as register_actions

        parser = argparse.ArgumentParser(prog="agent-dispatch", allow_abbrev=False)
        register_actions(parser.add_subparsers(dest="command", required=True))
        args = parser.parse_args(argv)
        return cast(int, args.func(args))
    if (
        argv[:2] not in (["workers", "catalog"], ["workers", "save"])
        or any(name.startswith("AGENT_DISPATCH_TASK_") for name in os.environ)
    ):
        return None
    from .workers_catalog import register_commands

    parser = argparse.ArgumentParser(prog="agent-dispatch")
    sub = parser.add_subparsers(dest="command", required=True)
    workers = sub.add_parser("workers")
    register_commands(workers.add_subparsers(dest="workers_command", required=True))
    args = parser.parse_args(argv)
    return cast(int, args.func(args))
