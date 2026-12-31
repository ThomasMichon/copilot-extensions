"""``agent-vault diagnostics``: secret-free memory and request reports from the running service."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

from .command_transport import CommandRoute
from .service_diagnostics import DIAGNOSTICS_VERSION, OPERATIONS


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "diagnostics", help="Report the running service's memory, allocation and request counters",
    )
    parser.add_argument("--op", choices=OPERATIONS, default="status",
                        help="status (default), trace-start, trace-snapshot, trace-stop or trim")
    parser.add_argument("--frames", type=int, help="trace-start: traceback depth (default 1)")
    parser.add_argument("--top", type=int, help="trace-snapshot: allocation sites to report (default 20)")
    parser.add_argument("--collect", action="store_true", help="trim: run a full gc pass first")
    parser.set_defaults(func=command)


def _supported(health: dict[str, Any]) -> bool:
    versions = health.get("diagnostics_versions")
    return isinstance(versions, list) and any(
        type(version) is int and version == DIAGNOSTICS_VERSION for version in versions
    )


def command(args: Any) -> int:
    """Query the already-running service; never start one or fall back locally."""
    from .multi_repo import run_scoped_aggregate, should_use_multi_repo_dispatch

    if should_use_multi_repo_dispatch():
        return run_scoped_aggregate(args, command, include_entries=False, always_json=True)
    from . import cli, config

    request: dict[str, Any] = {"action": "diagnostics", "op": args.op}
    if args.frames is not None:
        request["frames"] = args.frames
    if args.top is not None:
        request["top"] = args.top
    if args.collect:
        request["collect"] = True
    try:
        context = config.resolve_context()
        route = CommandRoute()
        health = cli.send_command(
            {"action": "ping", "health_only": True}, timeout=5.0,
            strict_endpoint=True, require_endpoint=True, _context=context, _route=route,
        )
        if not isinstance(health, dict) or health.get("ok") is not True or route.sender is None:
            error = health.get("error") if isinstance(health, dict) else None
            detail = f": {error}" if isinstance(error, str) and error else ""
            print(f"Error: running service unavailable{detail}; no service was started",
                  file=sys.stderr)
            return 1
        if not _supported(health):
            print("Error: the running service does not advertise diagnostics support; "
                  "update and restart it", file=sys.stderr)
            return 1
        response = cli.send_command(
            request, timeout=30.0, strict_endpoint=True, require_endpoint=True,
            _context=context, _route=route,
        )
    except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        print(f"Error: running service unavailable: {exc}", file=sys.stderr)
        return 1
    if not isinstance(response, dict):
        print("Error: running service unavailable; no service was started", file=sys.stderr)
        return 1
    if response.get("ok") is not True:
        print(f"Error: {response.get('error') or 'diagnostics failed'}", file=sys.stderr)
        return 1
    print(json.dumps(response, indent=2, sort_keys=True))
    return 0
