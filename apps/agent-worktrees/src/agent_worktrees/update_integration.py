"""One final local-integration pass against the update's selected payload."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

from . import installer, output, picker_profiles_cli, update_events

PROJECT_INTEGRATION_CAPABILITY = "project-controller-integration/v1"


def prune_stale_pivots() -> None:
    """Best-effort auto-removal of stale Picker pivot manifests after an update."""
    try:
        from .picker_support import pivots as pivot_registry
    except Exception as exc:
        output.warn(f"Pivot prune skipped (import failed): {exc}")
        update_events.record("prune", "pivots", f"pivot prune failed: {exc}", required=False)
        return
    try:
        report = cast(Any, pivot_registry.scan_pivot_registry)(materialize=False)
        pruned = cast(Any, pivot_registry.prune_stale_entries)(report, apply=True)
    except Exception as exc:
        output.warn(f"Pivot prune skipped: {exc}")
        update_events.record("prune", "pivots", f"pivot prune failed: {exc}", required=False)
        return
    removed = [item for item in pruned if item.get("removed")]
    if removed:
        output.ok(
            f"Pruned {len(removed)} stale Picker pivot manifest(s) "
            "(reopen the Picker to re-materialize from the current plugin manifest): "
            + ", ".join(str(item.get("entry")) for item in removed)
        )


def _binstub_payload(payload: Path, environment: Mapping[str, str]) -> Path:
    """Keep incumbent legacy project-command ownership across promoted overrides."""
    if environment.get("COPILOT_EXTENSIONS_CONTEXT") is not None:
        return payload
    try:
        from ._promoted_payload import incumbent_legacy_owner
    except ImportError:
        return payload
    with _selected_payload(payload, environment):
        runtime_root = installer.install_dir()
    incumbent = incumbent_legacy_owner("agent-worktrees", payload, runtime_root)
    return incumbent if incumbent is not None else payload


@contextmanager
def _selected_payload(payload: Path, environment: Mapping[str, str]) -> Iterator[None]:
    values = {
        "AGENT_WORKTREES_PAYLOAD_ROOT": str(payload),
        "COPILOT_EXTENSIONS_CONTEXT": environment.get("COPILOT_EXTENSIONS_CONTEXT"),
    }
    previous = {key: os.environ.get(key) for key in values}
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def run_selected(payload: Path, platform_name: str, *, controller_args: Any = None) -> bool:
    from . import reconcile
    from .project_update_controller import _CONTROLLER_OWNS_MANAGER

    try:
        environment, _root = reconcile.runtime_installer_environment("agent-worktrees", payload)
    except ValueError as error:
        output.err(f"Integration scope: {error}")
        update_events.record(
            "runtime_preflight", "agent-worktrees@copilot-extensions",
            f"installation context invalid: {error}",
        )
        return False
    if getattr(controller_args, "_controller_owns_manager", None) is _CONTROLLER_OWNS_MANAGER:
        return finish(payload, platform_name, environment, manager_owned_by_controller=True)
    return finish(payload, platform_name, environment)


def finish(
    payload: Path, platform_name: str, environment: Mapping[str, str],
    *, manager_owned_by_controller: bool = False,
) -> bool:
    """Required local outputs cannot be downgraded to advisory skipped work."""
    from . import _update_parallel

    if type(manager_owned_by_controller) is not bool:
        raise ValueError("Manager ownership must be explicit")
    update_events.enter("binstubs")
    with _update_parallel.phase_heartbeat("binstubs"):
        return _finish_binstubs(
            payload, platform_name, environment,
            manager_owned_by_controller=manager_owned_by_controller,
        )


def _finish_binstubs(
    payload: Path, platform_name: str, environment: Mapping[str, str],
    *, manager_owned_by_controller: bool = False,
) -> bool:
    from . import manager_launch_cli, manager_recovery

    def verify_selection(selection: Any) -> None:
        selection.verify()
        selected = manager_launch_cli._worktree_manager_root().expanduser()
        if (
            not selected.is_absolute() or selected.resolve() != controller_root
            or (selection.adoption is not None and selection.adoption.root.resolve() != controller_root)
        ):
            raise manager_recovery.RecoveryRefused(
                "Manager selection differs from the captured controller root"
            )

    recovery_started = time.monotonic()
    selection = None
    controller_root = None
    recovery: dict[str, str]
    try:
        # The installer also covers an old running updater during self-upgrade.
        with _selected_payload(payload, environment):
            if manager_owned_by_controller:
                root = manager_launch_cli._worktree_manager_root().expanduser()
                if not root.is_absolute():
                    raise manager_recovery.RecoveryRefused("Controller Manager root is not absolute")
                controller_root = root.resolve()
                selection = manager_recovery.controller_selection()
                verify_selection(selection)
                if selection.adoption is None:
                    recovery = {"status": "not-adopted"}
                else:
                    recovery = {"status": "controller-owned"}
            else:
                recovery = manager_recovery.recover()
        status = {
            "current": "SKIPPED (current)",
            "not-adopted": "SKIPPED (Manager not adopted)",
            "recovered": "OK (Manager recovered)",
            "controller-owned": "SKIPPED (Manager owned by project controller)",
        }.get(recovery["status"])
        if status is None:
            raise ValueError("Manager recovery returned an invalid status")
    except (OSError, ValueError, RuntimeError) as error:
        output.err(f"Adopted Manager recovery failed: {error}")
        update_events.record("binstubs", "manager-recovery", f"failed: {error}", started=recovery_started)
        return False
    update_events.record(
        "binstubs", "manager-recovery", status, started=recovery_started,
    )
    started = time.monotonic()
    current = True
    try:
        with _selected_payload(_binstub_payload(payload, environment), environment):
            result = installer.reconcile_binstubs()
        if not isinstance(result, dict):
            raise ValueError("Project command reconciliation returned an invalid result")
        blocked = result.get("blocked")
        if blocked is None:
            blocked = sorted(set(result.get("preserved", ())) & set(result.get("registered", ())))
        if blocked:
            raise RuntimeError("Unresolved project command ownership: " + ", ".join(blocked))
    except (OSError, ValueError, RuntimeError) as error:
        current = False
        status = f"project command reconciliation failed: {error}"
        output.err(status)
    else:
        status = "OK"
    update_events.record("binstubs", "project-commands", status, started=started)
    def _check_manager() -> bool:
        if not manager_owned_by_controller:
            return True
        try:
            with _selected_payload(payload, environment):
                verify_selection(selection)
            return True
        except (OSError, ValueError, RuntimeError) as error:
            output.err(f"Adopted Manager changed during integration: {error}")
            update_events.record("binstubs", "manager-adoption", f"failed: {error}")
            return False

    if not _check_manager():
        return False
    if platform_name == "windows" and recovery["status"] != "not-adopted":
        started = time.monotonic()
        with _selected_payload(payload, environment):
            if manager_owned_by_controller:
                assert selection is not None
                profiles_current = picker_profiles_cli._refresh_terminal_profiles(
                    manager=selection.selected, verify=lambda: verify_selection(selection),
                )
            elif isinstance(recovery, manager_recovery.RecoveryResult) and recovery.adoption is not None:
                profiles_current = picker_profiles_cli._refresh_terminal_profiles(adoption=recovery.adoption)
            else:
                profiles_current = picker_profiles_cli._refresh_terminal_profiles()
        update_events.record(
            "binstubs", "terminal-profiles", "OK" if profiles_current else "profile refresh failed",
            started=started,
        )
        current = current and profiles_current
    if not _check_manager():
        return False
    import inspect
    from . import _promoted_overlay_discovery, knowledge_overlay_refresh, promoted_footprint_overlay

    def _run_overlay(key: str, label: str, fn: Any, active_key: str, *, extra_kwargs: dict[str, Any] | None = None) -> None:
        t0 = time.monotonic()
        try:
            params = inspect.signature(fn).parameters
            call_kw: dict[str, Any] = {}
            if "active_only" in params:
                call_kw["active_only"] = True
            if extra_kwargs:
                for k, v in extra_kwargs.items():
                    if k in params:
                        call_kw[k] = v
            with _selected_payload(payload, environment):
                rep = fn(**call_kw)
            user_mp = rep.get("user_global_marketplace") if isinstance(rep, dict) else None
            if rep["errors"]:
                detail = "; ".join(f"{i['checkout']}: {i['error']}" for i in rep["errors"][:3])
                output.warn(f"{label} had errors: {detail}")
                update_events.record("binstubs", key, f"partial: {detail}", started=t0, required=False)
            elif isinstance(user_mp, dict) and user_mp.get("action") == "skipped_incompatible_installed_plugins":
                names = ", ".join(str(p) for p in user_mp.get("incompatible_plugins", []))
                src_label = (
                    "mirror plugins"
                    if user_mp.get("incompatible_source") == "mirror"
                    else "cached plugins"
                )
                remediation = str(user_mp.get("remediation", ""))
                output.warn(f"User-global marketplace reconciliation deferred ({src_label}: {names}): {remediation}")
                update_events.record(
                    "binstubs", key, f"deferred (incompatible {src_label}: {names})",
                    started=t0, required=False,
                )
            elif isinstance(user_mp, dict) and user_mp.get("action") == "skipped_mismatched_mirror_repo":
                remediation = str(
                    user_mp.get("remediation")
                    or "Sync main-marketplace from this profile's upstream and retry with --include-user-settings."
                )
                output.warn(f"User-global marketplace reconciliation deferred (mirror repository mismatch): {remediation}")
                update_events.record(
                    "binstubs", key, "deferred (mirror repository mismatch)",
                    started=t0, required=False,
                )
            elif rep[active_key] or rep["changed"] or (isinstance(user_mp, dict) and user_mp.get("changed")):
                update_events.record(
                    "binstubs", key, f"OK ({rep['processed']} checked, {rep['changed']} updated)",
                    started=t0, required=False,
                )
        except Exception as error:
            output.warn(f"{label} skipped: {error}")
            update_events.record("binstubs", key, f"failed: {error}", started=t0, required=False)

    from ._promoted_overlay_cli import STANDING_MAIN_HANDOFF_ENV, manager_supports_user_marketplace_rollback

    selected_manager_root: Path | None = None
    if manager_owned_by_controller and selection is not None and selection.adoption is not None:
        selected_manager_root = selection.adoption.root
    elif isinstance(recovery, manager_recovery.RecoveryResult) and recovery.adoption is not None:
        selected_manager_root = recovery.adoption.root
    elif recovery["status"] != "not-adopted":
        selected_manager_root = manager_launch_cli._worktree_manager_root().expanduser()
    explicit_opt_in = (
        os.environ.get(STANDING_MAIN_HANDOFF_ENV) == "1"
        or environment.get(STANDING_MAIN_HANDOFF_ENV) == "1"
    )
    include_user = explicit_opt_in and manager_supports_user_marketplace_rollback(selected_manager_root)
    with _promoted_overlay_discovery.snapshot_reuse():
        _run_overlay(
            "promoted-overlays",
            "Promoted-footprint overlay refresh",
            promoted_footprint_overlay.refresh_managed_overlays,
            "override_active",
            extra_kwargs={"include_user_settings": True} if include_user else None,
        )
        _run_overlay("knowledge-overlays", "Knowledge plugin overlay refresh", knowledge_overlay_refresh.refresh_paired_overlays, "processed")
    return current
