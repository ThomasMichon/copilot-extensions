"""Receiving execution-space fences for local ownership and lifecycle writes."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml
from machine_transport.registry import MachineEntry, find_machine_entry, machine_name, resolve_machine_selection
from machine_transport import LocalExecutionContext, resolve_local_execution_context, split_machine_environment


class ExecutionSpaceError(RuntimeError):
    """An ownership mutation has no unambiguous local execution-space identity."""


class OwnedChildParentUnprovenError(ExecutionSpaceError):
    """Local linked child record passed platform, relocation, and allocation checks,
    but its parent worktree could not be proven from the current working directory."""


# Serializes ``require_project_record_mutation``'s resolution of a NAMED
# project's config: ``cfg.load_project_config`` temporarily mutates the
# process-global active-project state (set, load, restore). Concurrent
# resident-daemon verb handlers calling this for DIFFERENT projects could
# otherwise interleave their set/restore and leave the daemon bound to the
# wrong project, contaminating later ambient config/ledger lookups.
_project_config_lock = threading.Lock()


def _platform_name() -> str:
    from . import config as cfg

    detector: Callable[[], str] = vars(cfg)["detect_platform"]
    return detector()


def _hostname() -> str:
    from . import config as cfg

    reader: Callable[[], str] = vars(cfg)["socket"].gethostname
    return reader()


def detect_legacy_machine(entries: dict[str, MachineEntry], hostname: str) -> str:
    if any(entry.execution_platform for entry in entries.values()):
        entry = find_machine_entry(
            entries, hostname, reject_ambiguous=True, execution_platform=_platform_name(),
        )
        if entry is not None and entry.legacy_key:
            return entry.key
        if not any(item.execution_platform and not item.legacy_key for item in entries.values()):
            return machine_name(entry) if entry is not None else hostname
        raise ExecutionSpaceError(
            "registered execution spaces require explicit machine configuration; "
            "hostname does not select a local registry"
        )
    for key, entry in entries.items():
        if hostname == key.lower():
            return machine_name(entry)
    for entry in entries.values():
        if entry.hostname and hostname == entry.hostname.lower():
            return machine_name(entry)
    for entry in entries.values():
        if entry.alias and hostname == entry.alias.lower():
            return machine_name(entry)
    return hostname


def canonicalize_legacy_config(config: Any, *, configured: bool = False) -> Any:
    from . import config as cfg

    repo = config.repos.get(config.repo_name)
    if repo is None or not repo.anchor:
        return config
    try:
        entries = cfg.load_machines_yaml(repo.anchor, config=config)
    except FileNotFoundError:
        return config
    selected = resolve_machine_selection(entries, config.machine, _platform_name())
    entry = selected.entry
    if (
        configured and entry is not None and not entry.execution_platform
        and _platform_name() != "wsl"
        and not split_machine_environment(config.machine).environment
    ):
        return config
    if entry is not None and (configured or entry.legacy_key):
        return replace(config, machine=entry.key)
    if configured and not entries and selected.target.environment:
        return replace(config, machine=selected.target.logical_machine)
    return config


def resolve_owner_record_path(owner_ref: str, config: Any) -> tuple[Path | None, str, str | None]:
    from . import config as cfg, legacy_wsl_record_locality, retained_checkout, tracking

    parsed = tracking.parse_claim_ref(owner_ref)
    if parsed is None or not parsed.is_qualified or parsed.machine is None:
        return (
            None, "",
            f"--owner-ref must be a qualified machine/project/worktree_id ref (got {owner_ref!r})",
        )
    local = retained_checkout.resolve_owner(parsed, config)
    if local is not None:
        return local, parsed.worktree_id, None
    legacy = legacy_wsl_record_locality.resolve_legacy_wsl_owner_ref(parsed, config)
    if legacy is not None:
        return legacy, parsed.worktree_id, None
    try:
        is_local = require_owner_identity(parsed.machine, config)
    except ExecutionSpaceError as exc:
        return None, parsed.worktree_id, str(exc)
    if not is_local:
        error = (
            "cross-space owner ledger mutation is unsupported"
            if _requires_scoped_identity(registry_for_config(config), config.machine, parsed.machine)
            else None
        )
        return None, parsed.worktree_id, error
    path = cfg.project_dir(parsed.project) / "worktrees" / f"{parsed.worktree_id}.yaml"
    if path.exists():
        try:
            record = tracking.load_record(path)
        except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
            return None, parsed.worktree_id, "owner record cannot be verified"
        if parsed.machine != getattr(record, "execution_machine", record.machine):
            return None, parsed.worktree_id, "owner reference conflicts with the record execution owner"
    return path, parsed.worktree_id, None


def settle_parent_obligation(record: Any, config: Any, worktree_id: str, *, output: Any) -> None:
    from . import config as cfg, legacy_wsl_record_locality, obligations, paired_claims, retained_checkout, tracking

    try:
        owner = record.owner_claim_ref
        if (
            owner is None and getattr(record, "pair_role", None) == "knowledge"
            and getattr(record, "pair_kind", None) == "worktree"
        ):
            owner = record.pair_claim_ref
        if owner is None or not owner.is_qualified:
            return
        require_record_mutation(record, config)
        local_child = retained_checkout.is_local(record, config)
        caller_key = record.execution_machine if local_child else current_execution_context(config).execution_machine
        local_parent = retained_checkout.resolve_owner(owner, config, child=record)
        parent_path: Path | None
        if local_parent is not None:
            parent_path, legacy_parent = local_parent, False
        elif owner.machine in (config.machine, caller_key):
            parent_path = cfg.project_dir(owner.project) / "worktrees" / f"{owner.worktree_id}.yaml"
            legacy_parent = False
        else:
            parent_path = legacy_wsl_record_locality.resolve_legacy_wsl_owner_ref(owner, config)
            legacy_parent = parent_path is not None
            if parent_path is None:
                return
        if parent_path is None or not parent_path.exists():
            return
        snapshot = tracking.load_record(parent_path)
        closed_candidates = [
            claim for claim in snapshot.resources
            if claim.kind == "worktree" and (parsed := tracking.parse_claim_ref(claim.ref)) is not None
            and (parsed.project, parsed.worktree_id) == (record.repo, worktree_id)
        ]
        if closed_candidates and all(not claim.is_live for claim in closed_candidates):
            # A no-op needs no parent write hold, including during orphan disposal.
            return
        with tracking._RecordLock(parent_path, require_sidecar=True):
            parent = tracking.load_record(parent_path)
            if legacy_parent and legacy_wsl_record_locality.resolve_legacy_wsl_owner_ref(
                owner, config,
            ) != parent_path:
                return
            receiving_config = project_record_config(parent)
            require_record_mutation(parent, receiving_config)
            from .tracking_lookup import local_pair_subjects, original_owned_claim

            paired_child = (
                getattr(record, "pair_role", None) == "knowledge"
                and getattr(record, "pair_kind", None) == "worktree"
                and record.worktree_id == worktree_id and record.repo == config.repo_name
                and owner == record.pair_claim_ref and local_pair_subjects(record, parent)
            )
            ordinary_claim = original_owned_claim(record, parent)
            ordinary_child = (
                ordinary_claim is not None and record.worktree_id == worktree_id
                and record.repo == config.repo_name and record.status == "finalized"
            )
            if owner.machine != getattr(parent, "execution_machine", parent.machine):
                alias = None
                if getattr(parent, "machine_identity", None) is None:
                    alias = legacy_wsl_record_locality.resolve_legacy_wsl_owner_ref(owner, config)
                if not (paired_child or ordinary_child) and (
                    alias is None or alias.resolve() != parent_path.resolve()
                ):
                    raise ValueError("parent reference conflicts with the record execution owner")
            if not local_child and not require_owner_identity(caller_key, receiving_config):
                raise ExecutionSpaceError("caller is not local to the parent receiving execution space")
            child_ref = (
                parent.pair_ref if paired_child else ordinary_claim.ref if ordinary_child and ordinary_claim is not None
                else tracking.format_claim_ref(
                    getattr(record, "execution_machine", record.machine), config.repo_name, worktree_id,
                )
            )
            if ordinary_child and ordinary_claim is not None and not ordinary_claim.is_live:
                return
            if child_ref is None:
                raise ExecutionSpaceError("paired child reference is unavailable")
            if child_ref == paired_claims.paired_ref(parent) and any(
                c.ref == child_ref and c.kind == "worktree" and c.state == obligations.RELEASED
                for c in parent.resources
            ):
                return
            settled = tracking.settle_resource_claim(
                parent, child_ref, obligations.AT_REST, save=False,
            )
            if settled is None:
                current_child = tracking.parse_claim_ref(child_ref)
                for claim in parent.resources:
                    if claim.kind != "worktree":
                        continue
                    parsed_claim = tracking.parse_claim_ref(claim.ref)
                    if current_child is not None and parsed_claim is not None and legacy_wsl_record_locality.claim_refs_equivalent(
                        parsed_claim, current_child, config=config,
                    ):
                        settled = tracking.settle_resource_claim(
                            parent, claim.ref, obligations.AT_REST, save=False,
                        )
                        break
            if settled is not None:
                tracking.save_record(parent, parent_path)
        if settled is not None:
            output.ok(
                f"Settled parent {owner.worktree_id}'s claim on this worktree (-> at-rest)"
            )
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as exc:
        output.warn(
            f"Cannot confirm parent-obligation settlement for {worktree_id}: "
            f"{type(exc).__name__}. Inspect the owning ledger before retrying."
        )


def registry_for_config(config: Any) -> dict[str, MachineEntry]:
    from . import config as cfg

    try:
        anchor = config.default_repo.anchor
    except (AttributeError, KeyError):
        return {}
    try:
        return cfg.load_machines_yaml(anchor, config=config)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        raise ExecutionSpaceError(f"execution-space registry is invalid: {exc}") from exc


def _requires_scoped_identity(entries: dict[str, MachineEntry], *names: str) -> bool:
    if any(entry.execution_platform and not entry.legacy_key for entry in entries.values()):
        return True
    try:
        for name in names:
            entry = find_machine_entry(entries, name, reject_ambiguous=True)
            if entry is not None and entry.execution_platform:
                return True
        return False
    except ValueError as exc:
        raise ExecutionSpaceError(str(exc)) from exc


def _require_registered_current_space(config: Any, current: MachineEntry | None) -> str:
    if current is None or not current.execution_platform or config.machine != current.key:
        raise ExecutionSpaceError(
            "owned mutation requires the current registered execution-space key "
            "in machine configuration"
        )
    platform = _platform_name()
    if current.execution_platform != platform or getattr(config, "platform", None) != platform:
        raise ExecutionSpaceError(
            "configured execution-space key and platform must match the current execution platform"
        )
    return platform


def _current_execution_context(
    config: Any, entries: dict[str, MachineEntry],
) -> LocalExecutionContext:
    platform = _platform_name()
    try:
        binding = getattr(config, "configured_machine", None)
        context = resolve_local_execution_context(
            entries, hostname=_hostname(), environment=platform,
            configured_machine=binding,
        )
        if binding is None and config.machine.casefold() not in {
            context.hostname.casefold(), context.execution_machine.casefold(),
        }:
            # Retain established Config bindings supplied by legacy callers.
            context = resolve_local_execution_context(
                entries, hostname=context.hostname, environment=platform,
                configured_machine=config.machine,
            )
    except ValueError as exc:
        raise ExecutionSpaceError(f"current execution identity is invalid: {exc}") from exc
    current = entries.get(context.customization_key) if context.customization_key else None
    if current is not None and current.execution_platform and not current.legacy_key:
        _require_registered_current_space(config, current)
    return context


def current_execution_context(config: Any) -> LocalExecutionContext:
    """Resolve receiving configuration and actual substrate, never a stored owner."""
    return _current_execution_context(config, registry_for_config(config))


def require_owner_identity(owner: str | None, config: Any, *, canonical_ref: bool = True) -> bool:
    """Return whether an owner is local; reject ambiguous legacy scope names."""
    if owner is None:
        raise ExecutionSpaceError("owner identity is unavailable")
    entries = registry_for_config(config)
    context = _current_execution_context(config, entries)
    if context.customization_key is None and owner == context.execution_machine:
        return True
    try:
        current = entries.get(context.customization_key) if context.customization_key else None
        target = find_machine_entry(entries, owner)
    except ValueError as exc:
        raise ExecutionSpaceError(str(exc)) from exc
    if current is not None and current.execution_platform:
        _require_registered_current_space(config, current)
        if target is None or not target.execution_platform or (canonical_ref and owner != target.key):
            raise ExecutionSpaceError(
                f"legacy owner identity {owner!r} is not an explicit execution-space key"
            )
        return target.key == current.key
    if current is not None and target is not None:
        return target is current
    return target is None and owner in (config.machine, context.execution_machine)


def require_current_execution_space(config: Any) -> None:
    current_execution_context(config)


def require_record_mutation(record: Any, config: Any, *, recover_receiving: bool = True) -> None:
    from . import record_machine_identity, tracking
    from . import config as cfg

    if record is None:
        return
    from . import retired_owner_finalization

    retired_owner_authorized = retired_owner_finalization.authorizes(record, config)
    reporting = getattr(record, "_reporting_context", None) is not None
    if reporting and record._reporting_context.environment != _platform_name():
        raise ExecutionSpaceError("reporter observations belong to another execution platform")
    if not reporting and getattr(record, "platform", _platform_name()) != _platform_name():
        raise ExecutionSpaceError(
            "record snapshot identity/platform belongs to a different execution space/platform; "
            "native execution platform required"
        )
    from .checkout_relocation_state import require_idle

    paths = {Path(record.yaml_path)} if getattr(record, "yaml_path", None) is not None else set()
    worktree_id = getattr(record, "worktree_id", None)
    repo_name = getattr(record, "repo", None)
    if (
        isinstance(repo_name, str) and repo_name and repo_name == getattr(config, "repo_name", None)
        and isinstance(worktree_id, str)
        and Path(worktree_id).name == worktree_id and "/" not in worktree_id and "\\" not in worktree_id
    ):
        paths.add(cfg.project_dir(repo_name) / "worktrees" / f"{worktree_id}.yaml")
    for path in paths:
        try:
            require_idle(path)
        except (ValueError, OSError) as exc:
            raise ExecutionSpaceError(str(exc)) from exc
    from . import retained_checkout

    local_record = retained_checkout.is_local(record, config)
    if not local_record:
        from .paired_cleanup_state import authorizes_retired_member

        local_record = authorizes_retired_member(record, config)
    if not local_record:
        require_current_execution_space(config)
    if (
        not getattr(record, "receiving_allocation_present", False)
        and getattr(record, "owner_ref", None) and getattr(record, "creation_nonce", None)
    ):
        from .receiving_allocation import has_retained_receiving_operation, recover_missing

        try:
            if recover_receiving:
                recover_missing(record, record.yaml_path.parent)
            elif not isinstance(getattr(record, "yaml_path", None), Path) or has_retained_receiving_operation(record, record.yaml_path.parent):
                raise ExecutionSpaceError(
                    "read-only proof cannot recover missing receiving allocation metadata; inspect through its owner"
                )
        except (ValueError, OSError, RuntimeError) as exc:
            action = "recovery" if recover_receiving else "inspection"
            raise ExecutionSpaceError(f"receiving allocation {action} is unproven: {exc}") from exc
    has_receiving_allocation = getattr(record, "receiving_allocation_present", False)
    if has_receiving_allocation:
        from .receiving_allocation import require_record

        try:
            require_record(record, config, local_record=local_record)
        except (ValueError, OSError, RuntimeError) as exc:
            raise ExecutionSpaceError(f"receiving allocation authority is unproven: {exc}") from exc
    if local_record:
        if record.owner_ref:
            owner = tracking.parse_claim_ref(record.owner_ref)
            if owner is None or not owner.is_qualified:
                raise ExecutionSpaceError("owned record has an unqualified owner reference")
            if not has_receiving_allocation and retained_checkout.resolve_owner(owner, config, child=record) is None:
                from .paired_cleanup_state import authorizes_retired_parent

                retired_finalized_parent = (
                    retained_checkout.retired_finalized_cleanup_active()
                    and getattr(record, "status", None) == "finalized"
                    and retained_checkout.resolve_retired_finalized_owner(owner, config, child=record) is not None
                )
                if not (retired_owner_authorized or authorizes_retired_parent(record, config) or retired_finalized_parent):
                    is_paired_companion_link = (
                        getattr(record, "is_paired", False)
                        and (
                            getattr(record, "pair_role", None) != "harness"
                            or record.owner_ref == getattr(record, "pair_ref", None)
                            or (getattr(record, "pair_claim_ref", None) is not None and owner == record.pair_claim_ref)
                        )
                    )
                    if is_paired_companion_link:
                        guidance = (
                            "Next step: inspect the paired worktree state and run "
                            "'agent-worktrees --project <harness-repo> cleanup --worktree-id <harness-id> --paired' "
                            "for joint pair cleanup."
                        )
                    elif owner.session:
                        guidance = (
                            f"Next step: inspect parent worktree '{owner.project}/{owner.worktree_id}' "
                            "and confirm it is finalized with its claim settled before retrying cleanup, "
                            f"or run 'agent-worktrees -p {record.repo} doctor --repair-orphaned-owner "
                            f"{record.worktree_id} --fix' if the parent record is permanently gone."
                        )
                    else:
                        guidance = (
                            f"Next step: run 'agent-worktrees finalize {record.worktree_id} --recover-retired-owner "
                            f"{record.owner_ref}' (archived parent) or 'agent-worktrees -p {record.repo} doctor "
                            f"--repair-orphaned-owner {record.worktree_id} --fix' (missing parent)."
                        )
                    raise OwnedChildParentUnprovenError(
                        f"owned local record requires its original receiving allocation or proven local parent. {guidance}"
                    )
        return
    if reporting:
        from .record_reporting import require_receiving_subject

        require_receiving_subject(record, config)
        return
    entries = registry_for_config(config)
    from .legacy_wsl_record_locality import resolve_legacy_wsl_owner_ref

    identity = record_machine_identity.machine_identity(record)
    if identity is not None:
        from .config import project_dir

        if identity.environment != _platform_name() or identity.environment != config.platform:
            raise ExecutionSpaceError("record belongs to a different execution space/platform")
        context = _current_execution_context(config, entries)
        if (
            context.machine != identity.machine
            or context.environment != identity.environment
            or context.execution_machine != identity.execution_machine
        ):
            raise ExecutionSpaceError("record tuple conflicts with its registered execution identity or local context")
        if not require_owner_identity(identity.execution_machine, config):
            raise ExecutionSpaceError("record belongs to a different execution space/platform")
        if record.repo != config.repo_name:
            raise ExecutionSpaceError("record does not belong to the receiving project")
        from .legacy_wsl_record_locality import record_namespace_matches

        if record.checkout_managed and not record_namespace_matches(record, config):
            raise ExecutionSpaceError("record identity conflicts with the receiving worktree namespace")
        path = project_dir(record.repo) / "worktrees" / f"{record.worktree_id}.yaml"
        if path.exists():
            proven = tracking.load_record(path)
            if (
                record_machine_identity.identity_fence(record) != record_machine_identity.identity_fence(proven)
                or any(
                    getattr(record, field) != getattr(proven, field)
                    for field in ("repo", "worktree_id", "worktree_path")
                )
            ):
                raise ExecutionSpaceError("record snapshot identity/platform does not match its proven ledger")
        if record.owner_ref:
            owner = tracking.parse_claim_ref(record.owner_ref)
            if owner is None or not owner.is_qualified:
                raise ExecutionSpaceError("owned record has an unqualified owner reference")
            if not has_receiving_allocation and not require_owner_identity(owner.machine, config):
                raise ExecutionSpaceError(
                    "cross-space parent ownership remains unsupported; settlement is blocked"
                )
        return
    legacy_path = None
    if (
        getattr(record, "repo", "") and getattr(record, "worktree_id", "")
        and getattr(record, "platform", "") in ("wsl", "windows", "linux")
    ):
        legacy_ref = tracking.parse_claim_ref(
            tracking.format_claim_ref(record.machine, record.repo, record.worktree_id),
        )
        if legacy_ref is None:
            raise ExecutionSpaceError("legacy record identity is unavailable")
        legacy_path = resolve_legacy_wsl_owner_ref(legacy_ref, config)
    if legacy_path is not None:
        proven = tracking.load_record(legacy_path)
        if any(
            getattr(record, field, None) != getattr(proven, field, None)
            for field in ("repo", "worktree_id", "machine", "platform", "worktree_path")
        ):
            raise ExecutionSpaceError("record snapshot identity/platform does not match its proven ledger")
        if record.owner_ref and any(entry.execution_platform for entry in entries.values()):
            owner = tracking.parse_claim_ref(record.owner_ref)
            if owner is None or not owner.is_qualified:
                raise ExecutionSpaceError("owned record has an unqualified owner reference")
            if (
                not has_receiving_allocation
                and resolve_legacy_wsl_owner_ref(owner, config) is None
                and not require_owner_identity(owner.machine, config)
            ):
                raise ExecutionSpaceError(
                    "cross-space parent ownership remains unsupported; settlement is blocked"
                )
        return
    if not _requires_scoped_identity(entries, config.machine, record.machine):
        return
    if getattr(record, "repo", None) and record.repo != config.repo_name:
        raise ExecutionSpaceError("record does not belong to the receiving project")
    if (
        getattr(record, "worktree_path", None)
        and _current_execution_context(config, entries).customization_key is None
    ):
        from .legacy_wsl_record_locality import record_namespace_matches

        if not record_namespace_matches(record, config):
            raise ExecutionSpaceError("record does not belong to the receiving worktree namespace")
    if not require_owner_identity(record.machine, config):
        raise ExecutionSpaceError(
            f"record {record.worktree_id!r} belongs to a different execution space"
        )
    if (
        getattr(record, "platform", None) != config.platform
        or record.platform != _platform_name()
    ):
        raise ExecutionSpaceError(
            f"record {record.worktree_id!r} has a different or unproven execution platform"
        )
    if record.owner_ref:
        owner = tracking.parse_claim_ref(record.owner_ref)
        if owner is None or not owner.is_qualified:
            raise ExecutionSpaceError("owned record has an unqualified owner reference")
        if not has_receiving_allocation and not require_owner_identity(owner.machine, config):
            raise ExecutionSpaceError(
                "cross-space parent ownership remains unsupported; settlement is blocked"
            )


def project_record_config(record: Any) -> Any:
    """Resolve registered receiving-side configuration under the shared fence."""
    from . import config as cfg

    try:
        with _project_config_lock:
            config = cfg.load_project_config(
                record.repo, include_control_plane_related_pr=False,
            )
        if record.repo not in config.repos:
            raise ValueError("requested project is not registered in receiving-side configuration")
        config = replace(config, repo_name=record.repo)
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as exc:
        raise ExecutionSpaceError(
            f"cannot establish receiving-side authority for project {record.repo!r}: {exc}"
        ) from exc
    return config


def require_project_record_mutation(record: Any) -> None:
    """Resolve receiving-side project authority, never caller-supplied identity."""
    require_record_mutation(record, project_record_config(record))


def require_cleanup_identity(record: Any, anchor: str | Path) -> bool:
    """Require tuple authority before considering legacy registry fallbacks.

    Resolves authority for ``record.repo`` (receiving-side), never ambient
    ``cfg.load_config()``: the caller's own active project can differ from
    the record being cleaned, and an ambient config pointing at an
    unscoped/legacy registry would make ``require_record_mutation``
    silently no-op, letting a foreign record be reaped.

    Returns whether the record is a verified retired checkout outside
    today's root: cleanup may then retire only its ledger, never a path or
    branch that now exists under that identity.
    """
    from . import config as cfg, record_machine_identity, retained_checkout

    if record_machine_identity.machine_identity(record) is not None:
        config = project_record_config(record)
        with (
            retained_checkout.retired_finalized_cleanup_scope()
            if getattr(record, "status", None) == "finalized"
            else contextlib.nullcontext()
        ):
            require_record_mutation(record, config)
        root = Path(config.default_repo.worktree_root).expanduser()
        checkout = Path(record.worktree_path)
        current_namespace = (
            checkout == root / record.worktree_id
            and checkout.resolve() == root.resolve() / record.worktree_id
        )
        outside = (
            record.worktree_id != "@anchor" and getattr(record, "checkout_managed", True)
            and not current_namespace
        )
        if outside and retained_checkout.recorded_branch_matches(record, config) is True:
            return False
        retired = outside and retained_checkout.retired_matches(record, config)
        if outside and not retired:
            from .paired_cleanup_state import authorizes_retired_member

            if not authorizes_retired_member(record, config):
                raise ExecutionSpaceError("retained checkout branch conflicts with its receiving incarnation")
        return retired

    try:
        entries = cfg.load_machines_yaml(anchor)
    except FileNotFoundError:
        return False
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as exc:
        raise ExecutionSpaceError(f"execution-space registry is invalid: {exc}") from exc
    if not any(entry.execution_platform for entry in entries.values()):
        return False
    with (
        retained_checkout.retired_finalized_cleanup_scope()
        if getattr(record, "status", None) == "finalized"
        else contextlib.nullcontext()
    ):
        require_project_record_mutation(record)
    return False
