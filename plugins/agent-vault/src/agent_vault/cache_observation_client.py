"""Nonactivating CLI inspection through one retained selected-service route."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

from .cache_observation_contract import (
    CONTRACT, MAX_TARGETS, VERSION, supported, valid_snapshot,
)
from .command_transport import CommandRoute


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "cache-inspect", help="Observe an existing selected service's cache without maintenance",
    )
    parser.add_argument("--entry", action="append", metavar="PATH[:FIELD]",
                        help="Target to inspect (repeatable; FIELD defaults to password)")
    parser.add_argument("--manifest", help="File of 'entry | field' targets")
    parser.add_argument("--machine", help="Machine hint passed to declared cache sources")
    parser.add_argument("--max-age-seconds", type=int, help="Record retention threshold (not provider expiry)")
    parser.add_argument(
        "--require-primary-coverage", action="store_true",
        help="Require a verified local native holder and valid primary records for all selected targets",
    )
    parser.add_argument("--json", action="store_true", help="Print secret-free observation JSON")
    parser.set_defaults(func=command)


def _failure(message: str) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return 1


def _primary_coverage(snapshot: dict[str, Any], receiver: str, as_json: bool) -> int:
    targets = snapshot["targets"]
    covered = 0
    if snapshot["complete"] is True and snapshot["primary"]["state"] == "readable":
        covered = sum(
            target["state"] == "valid"
            and all(target[predicate] is True for predicate in ("binding_matches", "revocation_matches", "fresh"))
            and target["pending_rotation"] is False
            and target["blocked"] is False
            and target["generation"] is not None
            and target["relevant_fences"] is not None
            for target in targets
        )
    confirmed = covered == len(targets)
    state = "confirmed" if confirmed else "unconfirmed"
    if as_json:
        print(json.dumps({
            "state": state, "receiver": receiver, "covered": covered, "total": len(targets),
        }, sort_keys=True))
    else:
        print(f"primary coverage: {state} ({covered}/{len(targets)})")
    return 0 if confirmed else 2


def command(args: Any) -> int:
    """Inspect explicit/configured targets without starting a service or fallback."""
    from .multi_repo import run_scoped_aggregate, should_use_multi_repo_dispatch

    require_coverage = getattr(args, "require_primary_coverage", False)
    if should_use_multi_repo_dispatch():
        if require_coverage:
            return _failure("primary coverage requires one selected Vault, not a repository aggregate")
        return run_scoped_aggregate(args, command, include_entries=True)
    from . import cli, config
    from .cache_targets import command_plan

    plan = command_plan(args)
    if plan is None:
        return 1
    if len(plan.entries) > MAX_TARGETS:
        return _failure(f"cache inspection supports at most {MAX_TARGETS} targets; narrow the selection")
    if require_coverage and not plan.entries:
        return _failure("primary coverage requires at least one selected cache target")
    try:
        context = config.resolve_context()
        route = CommandRoute(native_local_only=require_coverage)
        health = cli.send_command(
            {"action": "ping", "health_only": True}, timeout=5.0,
            strict_endpoint=True, require_endpoint=True, _context=context, _route=route,
        )
        receiver = supported(health)
        if receiver is None or route.sender is None:
            if require_coverage:
                return _failure("no compatible cache observation from the selected local native endpoint")
            return _failure("selected running service does not advertise compatible cache observation")
        if require_coverage:
            from .serving_context import verified_local_owner

            if health is None or not verified_local_owner(health, is_windows=cli.IS_WINDOWS):
                return _failure("selected local service has not verified its native serving context")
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
    if require_coverage:
        return _primary_coverage(snapshot, receiver, getattr(args, "json", False))
    if getattr(args, "json", False):
        print(json.dumps(response, indent=2, sort_keys=True))
    else:
        print("owner: selected-service")
        print(f"observation: {snapshot['state']}")
        print(f"complete: {str(snapshot['complete']).lower()}")
        for target in snapshot["targets"]:
            print(f"target {target['index']}: {target['state']}")
    return 0 if snapshot["complete"] else 2
