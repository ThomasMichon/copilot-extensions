"""Read-only public projection of the executing Manager's update contract."""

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


def capabilities() -> dict[str, object]:
    return {
        "schema": SCHEMA,
        "version": 1,
        "capabilities": [
            "ownership-v1", "automatic-trigger-receiver-v1", "unattended-receiver-v1",
            QUEUED_AUTOMATIC_OWNERSHIP_CAPABILITY,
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
    args = parser.parse_args(argv)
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
