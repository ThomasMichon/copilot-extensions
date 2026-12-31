"""Container namespace resolution at the Bridge process boundary."""

import argparse
import asyncio
import json
import sys

from .resolver import ContainerResolver, add_related_plugins


def resolve(args: argparse.Namespace) -> int:
    try:
        resolver = ContainerResolver()
        request = (
            resolver.resolve_spec(args.name, driver_exec_only=True)
            if getattr(args, "driver_exec_only", False) else resolver.resolve_spec(args.name)
        )
        spec = asyncio.run(request)
    except KeyError as exc:
        print(str(exc).strip("'"), file=sys.stderr)
        return 3  # Bridge translates not-found back to KeyError.
    print(json.dumps(add_related_plugins(spec, getattr(args, "stage_plugins", []))))
    return 0
