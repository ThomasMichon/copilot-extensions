"""``agent-vault diagnostics``: secret-free memory and request reports from the running service."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

from .service_diagnostics import OPERATIONS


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


def command(args: Any) -> int:
    """Query the already-running service; never start one or fall back locally."""
    from . import cli

    request: dict[str, Any] = {"action": "diagnostics", "op": args.op}
    if args.frames is not None:
        request["frames"] = args.frames
    if args.top is not None:
        request["top"] = args.top
    if args.collect:
        request["collect"] = True
    try:
        response = cli.send_command(request, timeout=30.0, strict_endpoint=True, require_endpoint=True)
    except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        print(f"Error: running service unavailable: {exc}", file=sys.stderr)
        return 1
    if not isinstance(response, dict):
        print("Error: running service unavailable; no service was started", file=sys.stderr)
        return 1
    if response.get("ok") is not True:
        error = str(response.get("error") or "diagnostics failed")
        if error.startswith("Unknown action"):
            error = "the running service predates diagnostics support; update and restart it"
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(response, indent=2, sort_keys=True))
    return 0
