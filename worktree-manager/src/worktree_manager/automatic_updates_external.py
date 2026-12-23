"""Admission for recording an existing external suite owner."""

from pathlib import Path

from update_driver.automatic_updates import read_policy

from .automatic_updates_legacy import require_legacy_retired
from .automatic_updates_policy import PolicyError, load_policy
from .automatic_updates_process import worker_status


def require_external_declaration(root: Path, legacy_root: Path) -> None:
    """Keep local holds and other Manager roots out of the declaration."""
    current = load_policy(root)
    if current.user_disabled:
        raise PolicyError("explicit local disable takes precedence over external declaration")
    if legacy_root.resolve() != root.resolve() and (
        read_policy(legacy_root) is not None or worker_status(legacy_root)["running"]
    ):
        raise PolicyError("legacy Manager root still has ownership policy or a running worker")
    require_legacy_retired(external_root=root)
