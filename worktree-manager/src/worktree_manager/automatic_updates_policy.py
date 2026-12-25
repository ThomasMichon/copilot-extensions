"""Explicit, installation-local automatic update consent; never repository discovery."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict
from pathlib import Path

from update_driver.automatic_updates import (
    POLICY_NAME as POLICY_NAME,
    SCHEMA as SCHEMA,
    Owner as Owner,
    Policy as Policy,
    PolicyError as PolicyError,
    enrollment_custody,
    load_policy as load_policy,
    validate as validate,
)
from zdd.cutover_lock import CutoverLock


def state_dir(root: Path) -> Path:
    return root / "automatic-updates"


def atomic_json(path: Path, value: dict[str, object]) -> None:
    """Publish a complete private snapshot, retaining the old one on failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise PolicyError(f"refusing symbolic-link state: {path}")
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def configure(
    root: Path, *, owner: Owner, provenance: str, interval_seconds: int = 3600,
    project: str | None = None, external_controller: str | None = None,
    harness: bool = False, held_update: CutoverLock | None = None,
) -> Policy:
    """Explicit setup may recommend enrollment, but cannot erase a user disable.

    Ownership transitions require disabling the old owner first. The CLI also
    checks native startup/in-flight state before changing an enabled owner.
    """
    requested = validate(asdict(Policy(
        owner=owner, provenance=provenance, interval_seconds=interval_seconds,
        project=project, external_controller=external_controller,
        user_disabled=owner == "disabled" and not harness,
    )))
    update_lock = CutoverLock(state_dir(root) / "update-transaction")
    if held_update is not None and held_update.path.absolute() != update_lock.path.absolute():
        raise PolicyError("enrollment requires this installation's update transaction")
    custody = held_update.borrow() if held_update is not None else update_lock
    with enrollment_custody(), custody, CutoverLock(state_dir(root) / "policy-transaction"):
        current = load_policy(root)
        if harness and current.user_disabled:
            return current
        if (
            current.owner != "disabled" and current.owner != requested.owner
            and requested.owner != "disabled"
        ):
            raise PolicyError(f"disable the {current.owner} owner before selecting {owner}")
        if (
            current.owner == requested.owner == "external"
            and current.external_controller != external_controller
        ):
            raise PolicyError("disable the existing external controller before replacing it")
        if harness and current.owner != "disabled":
            existing = asdict(current)
            desired = asdict(requested)
            existing.pop("provenance")
            desired.pop("provenance")
            if existing != desired:
                raise PolicyError("trusted setup cannot replace another enrollment")
            return current
        if current != requested:
            atomic_json(root / POLICY_NAME, asdict(requested))
        return requested


def admit_trigger(root: Path, trigger: str | None, controller: str | None = None) -> Policy | None:
    if trigger is None:
        return None  # Automatic consent cannot inhibit explicit foreground updates.
    policy = load_policy(root)
    if trigger == "manager" and policy.owner == "manager":
        return policy
    if (
        trigger == "external" and policy.owner == "external"
        and controller == policy.external_controller
    ):
        return policy
    if trigger == "legacy-agent-machines" and not (root / POLICY_NAME).exists():
        return policy
    raise PolicyError(
        f"automatic trigger {trigger!r} refused: effective owner is {policy.owner!r}"
    )
