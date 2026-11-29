"""Nonactivating CLI inspection through one retained selected-service route."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

from .cache_observation_contract import (
    CONTRACT, MAX_TARGETS, VERSION, supported, valid_snapshot,
)
from .command_transport import CommandRoute


def _failure(message: str) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return 1


def command(args: Any) -> int:
    """Inspect explicit/configured targets without starting a service or fallback."""
    from . import cli, config
    from .cache_targets import command_plan

    plan = command_plan(args)
    if plan is None:
        return 1
    if len(plan.entries) > MAX_TARGETS:
        return _failure(f"cache inspection supports at most {MAX_TARGETS} targets; narrow the selection")
    try:
        context = config.resolve_context()
        route = CommandRoute()
        health = cli.send_command(
            {"action": "ping", "health_only": True}, timeout=5.0,
            strict_endpoint=True, require_endpoint=True, _context=context, _route=route,
        )
        receiver = supported(health)
        if receiver is None or route.sender is None:
            return _failure("selected running service does not advertise compatible cache observation")
        response = cli.send_command({
            "action": "cache-observation", "expected_receiver": receiver,
            "targets": [list(pair) for pair in plan.entries],
            "max_age_seconds": getattr(args, "max_age_seconds", None),
        }, timeout=15.0, strict_endpoint=True, require_endpoint=True, _context=context, _route=route)
        if isinstance(response, dict):
            response = {key: value for key, value in response.items() if key != "_transport"}
        if (
            not isinstance(response, dict) or set(response) != {
                "ok", "contract", "version", "owner", "receiver", "snapshot",
            } or response["ok"] is not True or response["contract"] != CONTRACT
            or type(response["version"]) is not int or response["version"] != VERSION
            or response["owner"] != "selected-service" or response["receiver"] != receiver
            or not valid_snapshot(response["snapshot"], len(plan.entries))
        ):
            return _failure("selected service observation was not confirmed; no fallback or replay attempted")
    except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
        return _failure("selected service observation unavailable; no local cache fallback attempted")
    snapshot = response["snapshot"]
    if getattr(args, "json", False):
        print(json.dumps(response, indent=2, sort_keys=True))
    else:
        print("owner: selected-service")
        print(f"observation: {snapshot['state']}")
        print(f"complete: {str(snapshot['complete']).lower()}")
        for target in snapshot["targets"]:
            print(f"target {target['index']}: {target['state']}")
    return 0 if snapshot["complete"] else 2
