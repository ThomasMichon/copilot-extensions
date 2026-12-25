"""Public discovery and explicitly selected automatic-update receivers."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from update_driver import QUEUED_AUTOMATIC_OWNERSHIP_CAPABILITY

from .automatic_updates_policy import PolicyError, load_policy
from .self_install import default_root

SCHEMA = "copilot-extensions.automatic-update-observation"
WORKER_CAPABILITY = "windows-automatic-worker-receiver-v1"
ENROLLMENT_CAPABILITY = "windows-automatic-enrollment-receiver-v1"
EXTERNAL_CAPABILITY = "linux-external-automatic-owner-v1"
STATUS_CAPABILITY = "windows-automatic-status-receiver-v1"


def capabilities() -> dict[str, object]:
    return {
        "schema": SCHEMA,
        "version": 1,
        "capabilities": [
            "ownership-v1", "automatic-trigger-receiver-v1", "unattended-receiver-v1",
            QUEUED_AUTOMATIC_OWNERSHIP_CAPABILITY,
            *([WORKER_CAPABILITY, ENROLLMENT_CAPABILITY, STATUS_CAPABILITY]
              if sys.platform == "win32" else []),
            *([EXTERNAL_CAPABILITY] if sys.platform == "linux" else []),
        ],
        "automatic_triggers": ["manager", "external", "legacy-agent-machines"],
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="worktree-manager automatic-updates", allow_abbrev=False,
    )
    commands = parser.add_subparsers(dest="action", required=True)
    discovery = commands.add_parser("capabilities", allow_abbrev=False)
    discovery.add_argument("--json", action="store_true")
    ownership = commands.add_parser("ownership", allow_abbrev=False)
    ownership.add_argument("--root", type=Path)
    ownership.add_argument("--json", action="store_true")
    status = commands.add_parser("status", allow_abbrev=False)
    status.add_argument("--root", type=Path)
    status.add_argument("--json", action="store_true")
    for action in ("enable", "enroll", "disable", "external"):
        control = commands.add_parser(action, allow_abbrev=False)
        control.add_argument("--root", type=Path)
        control.add_argument("--json", action="store_true")
        control.add_argument("--apply", action="store_true")
        if action in ("enable", "enroll"):
            control.add_argument("--project", required=True)
            control.add_argument("--interval-seconds", type=int, default=3600)
        if action == "enroll":
            control.add_argument("--harness", required=True)
        if action == "external":
            control.add_argument("--controller", required=True)
            control.add_argument("--provenance", required=True)
            control.add_argument("--after-disable", action="store_true",
                                 help="declare a new owner after explicitly revoking an external owner")
    for action in ("ensure", "run"):
        worker = commands.add_parser(action, allow_abbrev=False)
        worker.add_argument("--root", type=Path)
        worker.add_argument("--json", action="store_true")
        if action == "run":
            worker.add_argument("--standby", type=_standby, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.action in ("enable", "enroll", "disable", "external"):
        from .automatic_updates_enrollment_cli import execute as enroll

        return enroll(argv, args)
    if args.action in ("status", "ensure", "run"):
        from .automatic_updates_worker_cli import execute

        return execute(args)
    result = capabilities()
    if args.action == "ownership":
        root = (args.root or default_root()).expanduser().absolute()
        try:
            result.update(policy=asdict(load_policy(root)), root=str(root))
        except (OSError, PolicyError) as exc:
            blocked = {"state": "blocked", "reason": str(exc), "root": str(root)}
            if args.json:
                print(json.dumps(blocked, sort_keys=True))
            else:
                print(f"automatic updates: blocked: {exc}", file=sys.stderr)
            return 1
    print(json.dumps(result, sort_keys=True, indent=None if args.json else 2))
    return 0


def _standby(value: str) -> str:
    if len(value) != 32 or any(c not in "0123456789abcdef" for c in value):
        raise argparse.ArgumentTypeError("standby identity must be 32 lowercase hexadecimal characters")
    return value
