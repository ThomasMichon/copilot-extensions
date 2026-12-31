"""Folder trust at admitted, receiving-side worktree entry boundaries."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

from . import config as cfg, config_authority, permissions, tracking, tracking_claims
from .config import Config
from .execution_spaces import ExecutionSpaceError, require_owner_identity, require_record_mutation


def _launch_home(environment: Mapping[str, str], work_dir: str) -> Path:
    if "COPILOT_HOME" in environment:
        home = environment["COPILOT_HOME"].strip()
        cleared = not home and bool(os.environ.get("COPILOT_HOME", "").strip())
    else:
        home = os.environ.get("COPILOT_HOME", "").strip()
        cleared = False
    account_home = environment.get("USERPROFILE" if os.name == "nt" else "HOME")
    if home:
        root = Path(home)
    elif account_home:
        root = Path(account_home) / ".copilot"
    elif cleared:
        root = Path.home() / ".copilot"
    else:
        root = permissions._copilot_dir()
    return root if root.is_absolute() else Path(work_dir) / root


def launch_environment(environment: Mapping[str, str], work_dir: str) -> dict[str, str]:
    """Forward one explicit home so a retained mux cannot supply a different one."""
    return {**environment, "COPILOT_HOME": str(_launch_home(environment, work_dir))}


def ensure_record_trusted(
    record: tracking.WorktreeRecord, config: Config | None = None,
    *, environment: Mapping[str, str] | None = None,
) -> bool:
    """Trust only an admitted native checkout, never a path being inspected."""
    if config is None:
        config = config_authority.registration_record_config(record)
    else:
        require_record_mutation(record, config)
    if record.kind in tracking.MANAGED_KINDS and record.status in {
        "finalizing", "complete", "completed", "finalized", "archived",
    }:
        raise permissions.FolderTrustError("Refusing folder trust for a terminal managed worktree")
    from . import retained_checkout

    if environment is not None:
        home = _launch_home(environment, record.worktree_path)
        if home.resolve() != permissions._copilot_dir().resolve():
            raise permissions.FolderTrustError(
                "Cold embodiment folder trust currently requires the active Copilot home; "
                "alternate launch-overlay COPILOT_HOME support requires matching finalization cleanup"
            )

    if retained_checkout.is_local(record, config):
        return permissions.ensure_trusted_folder(record.worktree_path)
    actual = cast(Callable[[], str], getattr(cfg, "detect_platform"))()
    if record.platform != actual or config.platform != actual:
        raise ExecutionSpaceError("Folder trust requires the current native execution platform")
    try:
        local = require_owner_identity(record.execution_machine, config)
    except ExecutionSpaceError:
        if record.machine_identity is not None and record._reporting_context is None:
            raise
        local = False
    if not local:
        from .legacy_wsl_record_locality import resolve_legacy_wsl_owner_ref

        parse_ref = cast(Callable[[str], tracking_claims.ClaimRef | None], getattr(tracking, "parse_claim_ref"))
        format_ref = cast(Callable[[str, str, str], str], getattr(tracking, "format_claim_ref"))
        ref = parse_ref(format_ref(record.execution_machine, record.repo, record.worktree_id))
        if ref is None:
            raise ExecutionSpaceError("Folder trust requires a valid local claim identity")
        if resolve_legacy_wsl_owner_ref(ref, config) is None:
            raise ExecutionSpaceError("Folder trust requires a local execution-space record")
    return permissions.ensure_trusted_folder(record.worktree_path)


def prepare_for_launch(
    record: tracking.WorktreeRecord, config: Config, *, defer_projections: bool,
) -> None:
    """Admit the existing setup, dynamically repair its overlays, and check tools."""
    ensure_record_trusted(record, config)
    from . import knowledge_overlay_refresh, local_cache_refresh, promoted_footprint_overlay

    local_cache_refresh.prepare_tool_roster(record.worktree_path, config=config)
    results = promoted_footprint_overlay.sync_record_and_pair_overlays(
        record, config=config, ensure_trust=False,
    )
    for result in results:
        local_cache_refresh.require_redirect_admission(result)
    local_cache_refresh.require_redirect_admission(
        knowledge_overlay_refresh.compose_for_record_best_effort(record, config),
    )
