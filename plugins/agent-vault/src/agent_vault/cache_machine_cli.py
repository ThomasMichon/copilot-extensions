"""Explicit preparation and credential-free verification of protected caches."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from . import config
from .cache_dpapi import CacheProtectionError
from .cache_targets import command_plan, configured
from .credential_fields import attribute_name
from .credential_reads import legacy_cache_entry
from .invocation import cache_maintenance_owner


def cmd_cache_machine_prepare(args: Any) -> int:
    """Create only the additive machine copy after explicit risk acceptance."""
    from .cache import get_cache
    from .cache_machine import prepare

    if not getattr(args, "accept_machine_scope", False):
        print("Error: --accept-machine-scope is required; administrators can decrypt this copy",
              file=sys.stderr)
        return 2
    try:
        if cache_maintenance_owner(configured()) != "local":
            print("Error: machine cache preparation requires local cache ownership", file=sys.stderr)
            return 1
        result = prepare(get_cache())
    except (OSError, RuntimeError, ValueError, ImportError):
        print("Error: machine cache preparation failed; primary retained", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


def register_prepare(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "cache-machine-prepare",
        help="Opt in to a redundant Windows machine-DPAPI copy without changing the user cache",
    )
    parser.add_argument("--accept-machine-scope", action="store_true",
                        help="Accept administrator/SYSTEM decryptability")
    parser.set_defaults(func=cmd_cache_machine_prepare)


def register_verify(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "cache-verify",
        help="Check the persistent cache holds a set of entries (no unlock); exit 2 if any missing",
    )
    parser.add_argument("--entry", action="append", metavar="PATH[:FIELD]",
                        help="An entry to check (repeatable; FIELD defaults to password)")
    parser.add_argument("--manifest", help="File of 'entry | field' lines to check")
    parser.add_argument("--machine", help="Machine hint passed to cache-source extensions")
    parser.add_argument("--json", action="store_true", help="Print JSON")
    parser.add_argument("--machine-fallback", action="store_true",
                        help="Verify through the redundant machine copy, without user decryption")
    parser.set_defaults(func=cmd_cache_verify)


def cmd_cache_verify(args: Any) -> int:
    """Verify selected cache entries without exposing values or starting a service."""
    from .multi_repo import run_scoped_aggregate, should_use_multi_repo_dispatch

    if should_use_multi_repo_dispatch():
        return run_scoped_aggregate(args, cmd_cache_verify, include_entries=True)
    from .cache import get_cache
    plan = command_plan(args)
    if plan is None:
        return 1
    pairs = plan.entries
    if not pairs:
        print("No entries to verify (no declared targets, --entry, --manifest, or extension).",
              file=sys.stderr)
        return 1
    if plan.service_owned:
        if getattr(args, "machine_fallback", False):
            print("Error: machine fallback verification requires local cache ownership", file=sys.stderr)
            return 1
        from .cache_maintenance_client import command

        return command(args, pairs, "verify")
    cache = get_cache()
    present = 0
    missing: list[str] = []
    try:
        for entry, field in pairs:
            cache_entry = config.normalize_entry(entry, config.resolve_context().group)
            if cache.get(
                cache_entry, field, readonly=True, legacy_field=attribute_name(field),
                legacy_entry=legacy_cache_entry(entry, cache_entry),
                **({"machine_only": True} if getattr(args, "machine_fallback", False) else {}),
            ) is not None:
                present += 1
            else:
                missing.append(f"{entry} [{field}]")
    except (OSError, CacheProtectionError, ValueError, ImportError):
        print("Error: protected cache verification unavailable", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"present": present, "total": len(pairs), "missing": missing}, indent=2))
    else:
        print(f"Cached: {present}/{len(pairs)}")
        for item in missing:
            print(f"  missing: {item}", file=sys.stderr)
    return 2 if missing else 0
