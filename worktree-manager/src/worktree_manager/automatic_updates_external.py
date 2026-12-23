"""Admission for recording an existing external suite owner."""

from pathlib import Path

from update_driver.automatic_updates import read_policy

from .automatic_updates_policy import Policy, PolicyError

REVOCATION_PROVENANCE = "user:external-revoked"


def validate_external_transition(
    current: Policy, *, declaring: bool, after_disable: bool,
) -> None:
    revoked = current.user_disabled and current.provenance == REVOCATION_PROVENANCE
    if not declaring:
        if current.owner != "external" and not revoked:
            raise PolicyError("Linux disable only revokes a declared external owner")
    elif after_disable and not revoked:
        raise PolicyError("--after-disable requires a previous external owner revocation")
    elif revoked and not after_disable:
        raise PolicyError("external ownership was revoked; use --after-disable to declare another owner")
    elif current.user_disabled and not after_disable:
        raise PolicyError("explicit local disable takes precedence over external declaration")


def require_external_root_clear(root: Path, legacy_root: Path) -> None:
    """Prevent competing owners across the two supported footprints."""
    from .automatic_updates_process import worker_status

    if legacy_root.resolve() != root.resolve() and (
        read_policy(legacy_root) is not None or worker_status(legacy_root)["running"]
    ):
        raise PolicyError("legacy Manager root still has ownership policy or a running worker")
