"""Local maintenance admission for ordinary resident wake, without repair."""

from __future__ import annotations

import json
import os
import stat
import argparse
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import config as cfg


class ResidentRecoveryHeld(RuntimeError):
    """Maintenance or unreadable maintenance evidence prevents automatic wake."""


def refuse_recovery(error: ResidentRecoveryHeld, *, json_output: bool) -> int:
    """Use the ordinary CLI refusal envelope without reporting an ambiguous write."""
    from . import output

    if json_output:
        return output._json_error(str(error))
    output.err(str(error))
    return 1


def dispatch_lazy(
    command: str, args_list: list[str], *,
    dispatch_table: Mapping[str, tuple[str, str]], package: str, prog: str,
    ensure_cluster_loaded: Callable[[], None],
    cluster_free_modules: frozenset[str] = frozenset(),
    command_map: Mapping[str, Callable[[argparse.Namespace], int]] | None = None,
    register_cli_modules: frozenset[str] = frozenset(),
) -> int:
    """Keep maintenance refusals at the normal parsed-command CLI boundary."""
    from lazy_cli_dispatch import dispatch_lazy as dispatch

    try:
        return dispatch(
            command, args_list, dispatch_table=dispatch_table, package=package, prog=prog,
            ensure_cluster_loaded=ensure_cluster_loaded, cluster_free_modules=cluster_free_modules,
            command_map=command_map, register_cli_modules=register_cli_modules,
        )
    except ResidentRecoveryHeld as error:
        return refuse_recovery(error, json_output=(
            "--json" in args_list
            or command in {
                "conclude-session", "link-succession", "resolve-handoff-successor",
                "embody", "handoff-cutover", "bridge-seed-settle",
            }
        ))


def dispatch_claim(verb: str, verb_args: dict[str, Any]) -> dict[str, Any]:
    """Use the existing versioned normal claim writer and resident ensure policy."""
    from . import locks, status_monitor_runtime as monitor, tracking_write

    conditional = verb_args.get("release_if_held", False)
    if (
        type(conditional) is not bool
        or ("release_if_held" in verb_args and verb != "claim_settle")
    ):
        return {"error": "rejected", "message": "invalid conditional settlement selector"}
    return tracking_write.dispatch(
        verb, verb_args,
        read_lock_data=lambda: locks.read_lock(monitor._monitor_lock_path()),
        ensure_monitor=(
            monitor._ensure_status_monitor
            if not conditional and monitor._status_monitor_enabled() else None
        ),
        min_version={
            "claim_add": 6, "claim_release": 6, "claim_settle": 7 if conditional else 6,
            "claim_bind": 1,
        }.get(verb, 4),
    )


def require_fenced_claim_writer() -> None:
    """Do not settle while an advertised resident can write outside the inventory fence."""
    from . import locks, status_monitor_runtime as monitor, tracking_write

    try:
        data = locks.read_lock(monitor._monitor_lock_path())
    except OSError as error:
        raise ValueError("the resident claim writer is not qualified") from error
    if (
        tracking_write.endpoint_from_rendezvous(data) is not None
        and tracking_write.endpoint_from_rendezvous(data, verb="claim_settle", min_version=7) is None
    ):
        raise ValueError("the resident claim writer does not support fenced settlement")


def _user_profile() -> Path:
    try:
        if sys.platform == "win32":
            value = os.environ.get("USERPROFILE", "")
        else:
            import pwd

            value = pwd.getpwuid(os.getuid()).pw_dir
        profile = Path(value)
        if not value or not profile.is_absolute():
            raise ValueError("Operating-system profile is not absolute")
        return profile.resolve(strict=True)
    except (ImportError, KeyError, ValueError, OSError) as error:
        raise ResidentRecoveryHeld("Canonical maintenance profile is unavailable") from error


def require_wake_allowed() -> None:
    """Read existing maintenance signals without starting any runtime or service."""
    roots = (_user_profile() / ".copilot-extensions", cfg.install_dir())
    for root in dict.fromkeys(roots):
        marker = root / "maintenance"
        notice = root / "maintenance.json"
        try:
            marker.lstat()
        except FileNotFoundError:
            pass
        except OSError as error:
            raise ResidentRecoveryHeld("Resident maintenance flag is unreadable") from error
        else:
            raise ResidentRecoveryHeld("Resident wake is held by an installation maintenance flag")
        try:
            if not stat.S_ISREG(notice.lstat().st_mode):
                raise ResidentRecoveryHeld("Resident maintenance notice is not a regular file; wake is unqualified")
            with notice.open("rb") as stream:
                raw = stream.read(16385)
        except FileNotFoundError:
            continue
        except OSError as error:
            raise ResidentRecoveryHeld("Resident maintenance notice is unreadable") from error
        try:
            if len(raw) > 16384:
                raise ValueError("oversized maintenance notice")
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError("maintenance notice must be an object")
            # Installation sidecars without their marker are not standby notices.
            if value.get("schema") == "copilot-extensions.installation-maintenance":
                continue
            if (
                type(value.get("version")) is not int or value["version"] != 1
                or not isinstance(value.get("status"), str)
                or value.get("status") not in {"active", "complete"}
                or any(not isinstance(value.get(key), str) or not value[key].strip()
                       for key in ("ownerSessionId", "summary", "startedAt"))
            ):
                raise ValueError("invalid maintenance notice")
        except (ValueError, UnicodeError) as error:
            raise ResidentRecoveryHeld("Resident maintenance notice is invalid; wake is unqualified") from error
        if value["status"] == "active":
            raise ResidentRecoveryHeld("Resident wake is held by an active maintenance notice")


def wake_allowed() -> bool:
    """Allow the normal ensure boundary to refuse without attempting repair."""
    try:
        require_wake_allowed()
    except (ResidentRecoveryHeld, OSError):
        return False
    return True
