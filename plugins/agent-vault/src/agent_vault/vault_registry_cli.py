"""Native named-vault registry commands (`vault add|set-default|remove`)."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from typing import Any

from . import config, vault_merge_cli


def _update_registry(update: Callable[[], object], message: str) -> int:
    # Lock contention or lock-file setup failure is a refusal, not a traceback.
    try:
        update()
    except (KeyError, OSError, config.NativeConfigLockBusy) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(message)
    return 0


def cmd_vault_add(args: Any) -> int:
    # A relative database path names the caller's directory, but the global
    # settings resolve relative paths against their own directory: anchor it.
    kpdb = args.kpdb
    if kpdb and not os.path.isabs(os.path.expandvars(os.path.expanduser(kpdb))):
        kpdb = os.path.abspath(kpdb)
    return _update_registry(
        lambda: config.add_vault(args.name, kpdb, group=args.group, port=args.port),
        f"Vault added: {args.name}",
    )


def cmd_vault_set_default(args: Any) -> int:
    return _update_registry(
        lambda: config.set_default_vault(args.name), f"Default vault: {args.name}",
    )


def cmd_vault_remove(args: Any) -> int:
    return _update_registry(
        lambda: config.remove_vault(args.name), f"Vault removed: {args.name}",
    )


def register(vault_sub: Any) -> None:
    vp = vault_sub.add_parser("add", help="Add or update a named vault")
    vp.add_argument("name", help="Vault name")
    vp.add_argument("--kpdb", required=True, help="KeePass database path")
    vp.add_argument("--group", help="Default group")
    vp.add_argument("--port", type=int, help="Service TCP port")
    vp.set_defaults(func=cmd_vault_add)

    vp = vault_sub.add_parser("set-default", help="Set the default vault")
    vp.add_argument("name", help="Vault name")
    vp.set_defaults(func=cmd_vault_set_default)

    vp = vault_sub.add_parser("remove", help="Remove a named vault")
    vp.add_argument("name", help="Vault name")
    vp.set_defaults(func=cmd_vault_remove)

    vault_merge_cli.register(vault_sub)
