"""OS autostart registrations that name migrated application roots.

Legacy installers register logon and boot autostarts (Windows scheduled tasks
and Run values, systemd user units) whose commands name the legacy root
directly. Left enabled after a switch, they would start the legacy runtime
against legacy state at the next logon or boot, beside the app footprint's
services. ``footprint migrate`` holds them: quiesce disables, never deletes,
every enabled registration naming a migrated root on either side, recording
each in a ledger first, and the switch (or the undo that follows a failure)
re-enables only those belonging to the footprint that ends up selected. A
registration naming an SSH carrier's root is never touched.

The ledger holds exactly the registrations a migration disabled, so a rollback
or a later migration restores them. One whose command changed since it was
held is not re-enabled; it is reported and kept in the ledger instead.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from . import footprint_migration_registration_backends as backends
from . import footprint_migration_state as states
from .footprint_migration_copy import write_json_private
from .footprint_migration_registration_backends import (
    SYSTEMD_UNIT,
    Registration,
    RegistrationError,
)

LEDGER_SCHEMA = "copilot-extensions.footprint-migration-registrations"
LEGACY, NEW, MIXED = "legacy", "new", "mixed"
_WORD = re.compile(r"[A-Za-z0-9._-]")
_WINDOWS_HOME = re.compile(r"(?i)\$\{env:userprofile\}|\$env:userprofile\b|%userprofile%")
_POSIX_HOME = re.compile(r"%h|\$\{HOME\}|\$HOME\b")
_TILDE = re.compile(r"(^|[\s\"'=:;,(])~(?=[/\\])")


class Backend(Protocol):
    """Lists and toggles one host's registrations."""

    def scan(self) -> list[Registration]:
        """Every registration this host has; raises when it cannot list them."""

    def capture(self, registration: Registration) -> dict[str, Any]:
        """Read-only: what enabling ``registration`` again must put back."""

    def disable(self, registration: Registration, restore: Mapping[str, Any]) -> None:
        """Disable without deleting."""

    def enable(self, registration: Registration, restore: Mapping[str, Any]) -> None:
        """Enable again from ``restore``; enabling an enabled one changes nothing."""


def host_backend(home: Path) -> Backend:
    if sys.platform == "win32":
        return backends.WindowsBackend()
    if sys.platform.startswith("linux"):
        return backends.SystemdBackend(home / ".config" / "systemd" / "user")
    return backends.NoBackend()


@dataclass(frozen=True)
class Match:
    """Which side's roots a registration names, and for which applications."""

    side: str
    apps: tuple[str, ...]


class Matcher:
    """Finds the migrated application roots a command names, legacy or new."""

    def __init__(self, home: Path, *, windows: bool | None = None) -> None:
        self.windows = os.name == "nt" if windows is None else windows
        self.home = str(home)
        apps_root = states.suite_root(home) / "apps"
        self.roots: list[tuple[str, str, str]] = []
        for app in states.APPLICATIONS:
            if app in states.SHARED_ROOTS:
                continue
            for side, path in ((LEGACY, home / f".{app}"), (NEW, apps_root / app)):
                self.roots.append((self._fold(str(path)), app, side))

    def _fold(self, text: str) -> str:
        return text.replace("/", "\\").casefold() if self.windows else text

    def normalize(self, command: str) -> str:
        pattern = _WINDOWS_HOME if self.windows else _POSIX_HOME
        text = pattern.sub(lambda _found: self.home, command)
        text = _TILDE.sub(lambda found: found.group(1) + self.home, text)
        return self._fold(text)

    @staticmethod
    def _names(text: str, root: str) -> bool:
        start = 0
        while (index := text.find(root, start)) >= 0:
            end = index + len(root)
            before = text[index - 1] if index else " "
            after = text[end] if end < len(text) else " "
            if not _WORD.match(before) and not _WORD.match(after):
                return True
            start = index + 1
        return False

    def match(self, command: str, *, systemd: bool = False) -> Match | None:
        """The side and apps ``command`` names; None for none, or an SSH carrier's root."""
        text = self.normalize(command)
        # Match only the exact escaped working directory of the scoped boot
        # unit; keep the raw command for ledger identity and restore.
        directories = {
            line.removeprefix("WorkingDirectory=")
            for line in command.splitlines() if line.startswith("WorkingDirectory=")
        } if systemd and not self.windows else set()
        hits = [
            (app, side) for root, app, side in self.roots
            if self._names(text, root) or ("%" in root and root.replace("%", "%%") + "/." in directories)
        ]
        if not hits or any(app in states.SSH_CARRIERS for app, _side in hits):
            return None
        sides = {side for _app, side in hits}
        side = sides.pop() if len(sides) == 1 else MIXED
        return Match(side, tuple(sorted({app for app, _side in hits})))


def ledger_path(home: Path) -> Path:
    return states.journal_root(home) / "registrations.json"


def read_ledger(home: Path) -> dict[str, dict[str, Any]]:
    path = ledger_path(home)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    held = value.get("held") if isinstance(value, dict) else None
    if value.get("schema") != LEDGER_SCHEMA or not isinstance(held, dict):
        raise ValueError(f"unrecognized registration ledger: {path}")
    return held


def _write_ledger(home: Path, held: Mapping[str, Any]) -> None:
    write_json_private(ledger_path(home), {"schema": LEDGER_SCHEMA, "version": 1, "held": held})


def _failure(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


def _needs_hold(registration: Registration) -> bool:
    """True when the registration can start a writer — enabled, or a holdable systemd trigger."""
    return registration.enabled or (
        registration.kind == SYSTEMD_UNIT and bool(registration.hold_active)
    )


def _already_restored(registration: Registration, restore: Mapping[str, Any]) -> bool:
    """True when every obligation recorded at hold time (links/enablement and active state) holds."""
    needs_enable = (
        bool(restore["links"]) if (registration.kind == SYSTEMD_UNIT and "links" in restore)
        else True
    )
    needs_start = bool(restore.get("active"))
    return (not needs_enable or registration.enabled) and (
        not needs_start or bool(registration.running)
    )


def _record(registration: Registration, match: Match) -> dict[str, Any]:
    item: dict[str, Any] = {
        "kind": registration.kind, "name": registration.name, "side": match.side,
        "apps": list(match.apps), "enabled": registration.enabled,
        "running": registration.running, "command": registration.command,
    }
    if registration.modifiable is not None:
        item["modifiable"] = registration.modifiable
    if registration.unmodifiable_reason is not None:
        item["unmodifiableReason"] = registration.unmodifiable_reason
    return item


def _manual_command(registration: Registration, *, action: str) -> str:
    if registration.kind == backends.TASK:
        safe_name = registration.name.replace('"', '""')
        flag = "/DISABLE" if action == "disable" else "/ENABLE"
        return f'schtasks /Change /TN "{safe_name}" {flag}'
    return f"{action} {registration.kind} {registration.name}"


class Registrations:
    """Holds and restores the registrations naming migrated roots on one host."""

    def __init__(self, home: Path, backend: Backend, *, windows: bool | None = None) -> None:
        self.home = home
        self.backend = backend
        self.matcher = Matcher(home, windows=windows)

    def _matched(self) -> list[tuple[Registration, Match]]:
        return [
            (registration, match) for registration in self.backend.scan()
            if (match := self.matcher.match(registration.command, systemd=registration.kind == SYSTEMD_UNIT)) is not None
        ]

    @staticmethod
    def _unmodifiable(
        matched: list[tuple[Registration, Match]],
        held: Mapping[str, Mapping[str, Any]],
        incoming: str,
    ) -> list[dict[str, Any]]:
        blocked: list[dict[str, Any]] = []
        for registration, match in matched:
            if registration.modifiable is not False:
                continue
            if _needs_hold(registration):
                action = "disable"
            elif (
                registration.key in held
                and held[registration.key].get("restoreOn") == incoming
                and held[registration.key].get("command") == registration.command
                and not _already_restored(
                    registration, held[registration.key].get("restore") or {},
                )
            ):
                action = "enable"
            else:
                continue
            item: dict[str, Any] = {
                "kind": registration.kind,
                "name": registration.name,
                "side": match.side,
                "apps": list(match.apps),
                "action": action,
                "reason": registration.unmodifiable_reason or "access-denied",
            }
            if action == "disable":
                item["command"] = _manual_command(registration, action="disable")
            blocked.append(item)
        blocked.sort(key=lambda item: (item["action"], item["name"]))
        return blocked

    def assess(self, incoming: str) -> tuple[str | None, list[dict[str, Any]]]:
        """Read-only preflight: single scan returning ``(scan_error, unmodifiable)``."""
        try:
            matched = self._matched()
            held = read_ledger(self.home)
        except (OSError, ValueError, RegistrationError) as error:
            return _failure(error), []
        return None, self._unmodifiable(matched, held, incoming)

    def preflight_refusals(self, incoming: str) -> list[dict[str, Any]]:
        """Read-only preflight refusal records for scan failures or unmodifiable tasks."""
        scan_error, blocked = self.assess(incoming)
        if scan_error is not None:
            return [{
                "step": "quiesce", "reason": "registration-scan-failed", "detail": scan_error,
            }]
        refusals: list[dict[str, Any]] = []
        disable_items = [item for item in blocked if item["action"] == "disable"]
        enable_items = [item for item in blocked if item["action"] == "enable"]
        if disable_items:
            cmds = [item["command"] for item in disable_items]
            refusals.append({
                "step": "quiesce",
                "reason": "registration-access-denied",
                "registrations": [item["name"] for item in disable_items],
                "commands": cmds,
                "detail": (
                    "enabled OS autostart registration(s) cannot be disabled by the current "
                    "session token; disable them from an elevated prompt before retrying: "
                    + "; ".join(cmds)
                ),
            })
        if enable_items:
            names = [item["name"] for item in enable_items]
            refusals.append({
                "step": "switch",
                "reason": "registration-access-denied",
                "registrations": names,
                "detail": (
                    "held OS autostart registration(s) cannot be re-enabled by the current "
                    "session token during switch; retry this migration from an elevated prompt "
                    "so restoration runs at switch time: " + ", ".join(names)
                ),
            })
        return refusals

    def describe(self) -> dict[str, Any]:
        """Read-only: the matching registrations and the held ones, or why they are unknown."""
        try:
            matched = self._matched()
            held = read_ledger(self.home)
        except (OSError, ValueError, RegistrationError) as error:
            return {"registrationScanError": _failure(error)}
        return {
            "registrations": [_record(registration, match) for registration, match in matched],
            "heldRegistrations": [
                {key: entry.get(key) for key in ("kind", "name", "side", "restoreOn", "heldBy")}
                for _key, entry in sorted(held.items())
            ],
        }

    def _hold_one(
        self, held: dict[str, dict[str, Any]], registration: Registration, match: Match,
        migration_id: str, restore_on: str,
    ) -> dict[str, Any]:
        """Record ``registration`` in the ledger, then disable it."""
        restore = self.backend.capture(registration)
        entry = {
            "kind": registration.kind, "name": registration.name, "command": registration.command,
            "apps": list(match.apps), "side": match.side, "restoreOn": restore_on,
            "restore": restore, "heldBy": migration_id,
            "heldAt": datetime.now(timezone.utc).isoformat(),
        }
        held[registration.key] = entry
        _write_ledger(self.home, held)
        self.backend.disable(registration, restore)
        return entry

    def hold(self, migration_id: str, selected: str) -> dict[str, Any]:
        """Disable every enabled registration naming a migrated root.

        ``selected`` is the footprint selected now; a registration naming both
        sides comes back when it is selected again. A failure re-enables what
        this call disabled before raising, so nothing is left half held.
        """
        self._finalize_named_publications()
        held = read_ledger(self.home)
        done: list[tuple[Registration, dict[str, Any] | None]] = []
        try:
            for registration, match in self._matched():
                if not _needs_hold(registration):
                    continue
                done.append((registration, held.get(registration.key)))
                restore_on = selected if match.side == MIXED else match.side
                self._hold_one(held, registration, match, migration_id, restore_on)
        except Exception as error:
            raise RegistrationError(
                f"{_failure(error)}{self._undo(held, done)}",
            ) from error
        return {"held": [registration.key for registration, _previous in done]}

    def _undo(
        self, held: dict[str, dict[str, Any]],
        done: list[tuple[Registration, dict[str, Any] | None]],
    ) -> str:
        stuck: list[str] = []
        for registration, previous in reversed(done):
            entry = held.get(registration.key)
            if entry is not None:
                try:
                    self.backend.enable(registration, entry.get("restore") or {})
                except Exception as error:  # noqa: BLE001 - its ledger entry stays for a retry
                    stuck.append(f"{registration.key}: {_failure(error)}")
                    continue
            if previous is None:
                held.pop(registration.key, None)
            else:
                held[registration.key] = previous
        try:
            _write_ledger(self.home, held)
        except OSError as error:
            stuck.append(f"ledger: {_failure(error)}")
        return f"; not re-enabled: {'; '.join(stuck)}" if stuck else ""

    def align(self, migration_id: str, selected: str) -> tuple[dict[str, Any], list[str]]:
        """Leave autostart to the ``selected`` footprint's registrations alone.

        Disables any enabled registration of the other side (raising on failure),
        then re-enables the held ones belonging to ``selected``. Returns the result
        and the registrations that could not be re-enabled, which stay held.
        """
        self._finalize_named_publications()
        held = read_ledger(self.home)
        matched = self._matched()
        result: dict[str, Any] = {"held": [], "enabled": [], "missing": [], "changed": []}
        for registration, match in matched:
            if _needs_hold(registration) and match.side not in (selected, MIXED):
                self._hold_one(held, registration, match, migration_id, match.side)
                result["held"].append(registration.key)
        current = {registration.key: registration for registration, _match in matched}
        errors: list[str] = []
        for key, entry in sorted(held.items()):
            if entry.get("restoreOn") != selected:
                continue
            found = current.get(key)
            restore = entry.get("restore") or {}
            if found is None:
                result["missing"].append(key)
                held.pop(key)
            elif found.command != entry.get("command"):
                result["changed"].append(key)
            elif _already_restored(found, restore):
                held.pop(key)
            else:
                try:
                    self.backend.enable(found, restore)
                except Exception as error:  # noqa: BLE001 - every other one is still restored
                    errors.append(f"{key} not re-enabled: {_failure(error)}")
                    continue
                result["enabled"].append(key)
                held.pop(key)
        _write_ledger(self.home, held)
        return result, errors

    def _finalize_named_publications(self) -> None:
        if isinstance(self.backend, backends.SystemdBackend):
            from .footprint_named_supervisor_autostart import (
                finalize_visible_before_registration_handoff,
            )

            finalize_visible_before_registration_handoff(self.home, self.backend)
