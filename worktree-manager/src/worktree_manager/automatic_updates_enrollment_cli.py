"""Explicit public ownership controls over the existing admission owner."""

from __future__ import annotations

import argparse
import json
import sys

SCHEMA = "copilot-extensions.automatic-update-enrollment"


def execute(argv: list[str], args: argparse.Namespace) -> int:
    external = args.action == "external"
    if sys.platform != ("linux" if external else "win32"):
        print(json.dumps({
            "schema": SCHEMA, "version": 1, "state": "blocked",
            "reason": (
                "public external ownership declaration is currently supported only on Linux"
                if external else
                "public automatic enrollment controls are currently supported only on Windows"
            ),
        }, sort_keys=True, indent=None if args.json else 2))
        return 1
    from .automatic_updates_cli import main

    return main(argv, schema=SCHEMA, declare_external=external)
