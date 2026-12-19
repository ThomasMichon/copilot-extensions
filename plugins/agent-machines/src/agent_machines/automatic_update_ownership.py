"""Read the optional, inert Manager automatic-update ownership contract."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from zdd.cutover_lock import CutoverLock

LEGACY_FLEET_TRIGGER = "legacy-agent-machines"
OwnershipOwner = Literal["manager", "external", "disabled"]
OwnershipState = Literal[OwnershipOwner, "standalone", "refused"]
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_FIELDS = {
    "schema",
    "version",
    "owner",
    "provenance",
    "user_disabled",
    "interval_seconds",
    "project",
    "external_controller",
}


@dataclass(frozen=True)
class UpdateOwnership:
    """A policy observation, not an instruction to transfer ownership."""

    state: OwnershipState
    path: Path
    detail: str

    @property
    def blocks_legacy_schedule(self) -> bool:
        return self.state != "standalone"

    @property
    def hands_off_suite(self) -> bool:
        """Leave legacy suite dispatch to the declared policy, not manual admission.

        Use refusal(automatic=...) to decide whether an individual request is allowed.
        """
        return self.state in {"manager", "external", "disabled"}

    def refusal(self, *, automatic: bool = False) -> str | None:
        """Describe whether the observed policy would refuse a suite update."""
        if self.state == "refused":
            return self.detail
        if self.state in {"manager", "external"}:
            return f"suite updates belong to the {self.state} owner; use its canonical update path"
        if automatic and self.state == "disabled":
            return "automatic suite updates are explicitly disabled"
        return None


def ownership_policy_path(home: Path | None = None) -> Path:
    """Locate the Manager policy without creating or changing any state."""
    from agent_procutil.footprint import peer_state_path

    root = os.environ.get("WORKTREE_MANAGER_ROOT")
    if root:
        return Path(root).expanduser() / "automatic-updates.json"
    base = home or Path(os.environ.get("USERPROFILE") or Path.home())
    return peer_state_path(
        "worktree-manager", "automatic-updates.json",
        home=base.expanduser(), respect_env=False,
    )


def suite_update_transaction(home: Path | None = None) -> CutoverLock:
    """Return an unacquired guard shared by consumers of the policy root."""
    root = ownership_policy_path(home).parent
    return CutoverLock(root / "automatic-updates" / "update-transaction")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate policy field: {key}")
        result[key] = value
    return result


def _nonempty(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not any(ord(character) < 32 for character in value)
    )


def validate_ownership_payload(payload: Any) -> OwnershipOwner:
    """Validate the complete version-1 policy and return its declared owner."""
    if not isinstance(payload, dict) or set(payload) != _FIELDS:
        raise ValueError("policy must contain exactly the version-1 contract fields")
    if payload["schema"] != "copilot-extensions.automatic-updates":
        raise ValueError("unsupported automatic-update policy schema")
    if type(payload["version"]) is not int or payload["version"] != 1:
        raise ValueError("unsupported automatic-update policy version")
    owner = payload["owner"]
    if not isinstance(owner, str) or owner not in {"disabled", "manager", "external"}:
        raise ValueError("invalid automatic-update owner")
    if not _nonempty(payload["provenance"]):
        raise ValueError("policy provenance must be a nonempty string")
    if type(payload["user_disabled"]) is not bool:
        raise ValueError("policy user_disabled must be boolean")
    if payload["user_disabled"] and owner != "disabled":
        raise ValueError("explicit user disable conflicts with an enabled owner")
    interval = payload["interval_seconds"]
    if type(interval) is not int or not 300 <= interval <= 86400:
        raise ValueError("policy interval_seconds must be an integer from 300 through 86400")
    if payload["project"] is not None and not _nonempty(payload["project"]):
        raise ValueError("policy project must be null or a nonempty string")
    if owner == "manager" and payload["project"] is None:
        raise ValueError("manager ownership requires a nonempty project")
    controller = payload["external_controller"]
    if owner == "external":
        if not _nonempty(controller):
            raise ValueError("external ownership requires a nonempty external_controller")
    elif controller is not None:
        raise ValueError("external_controller must be null unless owner is external")
    return cast(OwnershipOwner, owner)


def _check_missing_policy_location(path: Path) -> None:
    for candidate in (path, *path.parents):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        ):
            candidate.stat()


def _read_ownership_file(path: Path) -> UpdateOwnership:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        try:
            _check_missing_policy_location(path)
        except OSError as exc:
            return UpdateOwnership(
                "refused",
                path,
                f"automatic-update policy location is unavailable at {path}: {exc}",
            )
        return UpdateOwnership(
            "standalone", path, "no automatic-update policy; standalone behavior"
        )
    except (OSError, UnicodeError) as exc:
        return UpdateOwnership(
            "refused", path, f"cannot read automatic-update policy {path}: {exc}"
        )
    try:
        payload = json.loads(text, object_pairs_hook=_unique_object)
        owner = validate_ownership_payload(payload)
        return UpdateOwnership(owner, path, f"automatic-update owner: {owner}")
    except (ValueError, TypeError) as exc:
        return UpdateOwnership(
            "refused", path, f"automatic-update policy refused at {path}: {exc}"
        )


def read_update_ownership(home: Path | None = None) -> UpdateOwnership:
    """Absent means standalone; unreadable or invalid never means absent."""
    from agent_procutil.footprint import FOOTPRINT_NEW, install_footprint, resolve_slot_python

    path = ownership_policy_path(home)
    observation = _read_ownership_file(path)
    if observation.state != "standalone" or os.environ.get("WORKTREE_MANAGER_ROOT"):
        return observation
    base = (home or Path(os.environ.get("USERPROFILE") or Path.home())).expanduser()
    # Bootstrap writes install-footprint=new before the application Manager slot
    # finishes staging. Preserve the legacy Manager policy veto until the new app
    # slot is complete so existing owners or opt-outs are never bypassed mid-migration.
    if install_footprint(home=base) == FOOTPRINT_NEW and resolve_slot_python(path.parent) is None:
        legacy_path = base / ".worktree-manager" / "automatic-updates.json"  # footprint-path: allow staging-legacy-policy-veto
        if legacy_path != path:
            legacy_observation = _read_ownership_file(legacy_path)
            if legacy_observation.state != "standalone":
                return legacy_observation
    return observation
