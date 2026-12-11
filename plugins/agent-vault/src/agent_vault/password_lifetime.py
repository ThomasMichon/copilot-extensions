"""Non-secret password lifetime status, independent of daemon inactivity."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .service import VaultService

CONTRACT = "agent-vault.password-lifetime"
VERSION = 1
log = logging.getLogger(__name__)


def configured_password_ttl(default: int) -> int:
    """Read installation-local startup policy without repository composition."""
    from .config import load_global_config

    data = load_global_config(strict=True)
    value = default
    if "password_ttl_seconds" in data:
        value = data["password_ttl_seconds"]
        if type(value) is not int or value < 0:
            raise ValueError("password_ttl_seconds must be a nonnegative integer")
    override = os.environ.get("VAULT_PASSWORD_TTL")
    if override is not None:
        try:
            return int(override)
        except ValueError:
            raise ValueError("VAULT_PASSWORD_TTL must be an integer") from None
    return value


def ensure_password_ttl_default(seconds: int) -> dict[str, object]:
    """Publish a machine default without overriding an explicit native value."""
    from .config import ensure_global_config_default

    if type(seconds) is not int or seconds < 0:
        raise ValueError("password_ttl_seconds must be a nonnegative integer")
    result = ensure_global_config_default("password_ttl_seconds", seconds)
    existing = result["value"]
    if result["status"] == "preserved" and (type(existing) is not int or existing < 0):
        raise ValueError("password_ttl_seconds must be a nonnegative integer")
    return result


def cmd_ensure_default(args: Any) -> int:
    try:
        result = ensure_password_ttl_default(args.seconds)
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"password_ttl_seconds {result['status']}: {result['value']} ({result['path']})")
    return 0


def register(sub: Any) -> None:
    parser = sub.add_parser(
        "password-policy", help="Manage native master-password lifetime policy",
    )

    def show_help(_args: Any) -> int:
        parser.print_help()
        return 1

    parser.set_defaults(func=show_help)
    policy_sub = parser.add_subparsers(dest="policy_command")
    ensure = policy_sub.add_parser(
        "ensure-default",
        help="Set password_ttl_seconds in the selected native config only if absent",
    )
    ensure.add_argument(
        "--seconds", type=int, required=True, help="Nonnegative lifetime; 0 is unbounded",
    )
    ensure.add_argument("--json", action="store_true", help="Print JSON")
    ensure.set_defaults(func=cmd_ensure_default)


def expire_passwords(service: VaultService) -> None:
    from .keepassxc import pop_kpdb_aliases

    if not service._credential_lock.acquire(blocking=False):
        return
    try:
        for kpdb, stamp in list(service._password_set_at.items()):
            deadline = service._password_expiration(kpdb, stamp)
            still_held = (
                service.cli.has_password(kpdb)
                or kpdb in tuple(getattr(service.cli, "_master_pass", ()))
            )
            if deadline is None or time.time() < deadline or not still_held:
                continue
            log.info("Password TTL expired - clearing %s", kpdb)
            ids = service.cli.known_identities(kpdb) if hasattr(service.cli, "known_identities") else None
            service.invalidate_cache(kpdb)
            service.cli.clear_password(kpdb)
            pop_kpdb_aliases(service._password_set_at, kpdb, identities=ids)
            pop_kpdb_aliases(service._password_handoff_deadlines, kpdb, identities=ids)
    finally:
        service._credential_lock.release()


def describe_password_lifetime(
    service: VaultService, kpdb: str | None,
) -> dict[str, object]:
    from .keepassxc import canonical_kpdb

    result: dict[str, object] = {
        "contract": CONTRACT,
        "version": VERSION,
        "state": "unknown",
        "remaining_seconds": None,
    }
    if not service._credential_lock.acquire(blocking=False):
        return result
    try:
        if not kpdb:
            return result
        if not service.cli.has_password(kpdb):
            result["state"] = "locked"
            return result
        stamp = service._password_set_at.get(kpdb)
        if stamp is None:
            target = canonical_kpdb(kpdb)
            stamp = next(
                (v for k, v in tuple(service._password_set_at.items()) if canonical_kpdb(k) == target),
                None,
            )
        if stamp is None:
            return result
        deadline = service._password_expiration(kpdb, stamp)
        if deadline is None:
            result["state"] = "unbounded"
        else:
            result["state"] = "bounded"
            result["remaining_seconds"] = max(0, int(deadline - time.time()))
        return result
    finally:
        service._credential_lock.release()


def format_password_lifetime(value: object) -> str:
    if not isinstance(value, dict):
        return "unknown (service did not report it)"
    if (
        value.get("contract") != CONTRACT
        or type(value.get("version")) is not int
        or value["version"] != VERSION
    ):
        return "unknown (unsupported status contract)"
    state = value.get("state")
    if state == "locked":
        return "locked"
    if state == "unbounded":
        return "unbounded"
    remaining = value.get("remaining_seconds")
    if state == "bounded" and type(remaining) is int and remaining >= 0:
        return f"{remaining}s"
    return "unknown"
