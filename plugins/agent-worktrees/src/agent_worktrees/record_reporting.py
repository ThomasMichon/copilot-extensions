"""Operation-scoped reporter naming, separate from durable tracking data."""

from __future__ import annotations

import copy
import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, cast

import yaml
from machine_transport import LocalExecutionContext, MachineEntry, resolve_local_execution_context

from . import config as cfg
from .config_cache import memoize_in_scope
from .record_config import RepositoryUnconfigured, configured_registry_anchor, configured_repository_paths

if TYPE_CHECKING:
    from .tracking import WorktreeRecord


@dataclass(frozen=True)
class UnavailableReportingContext(LocalExecutionContext):
    unavailable: bool = True


def _hostname() -> str:
    return cast(Callable[[], str], getattr(cfg, "socket").gethostname)()


def _platform() -> str:
    return cast(Callable[[], str], getattr(cfg, "detect_platform"))()


def current_context(project: str) -> LocalExecutionContext:
    """Resolve the selected reporter without a full Config, Git, or CLI spawn.

    Memoized only inside an active config-cache scope (e.g. a resident
    monitor's TTL-bounded one): each lookup re-reads the project config,
    repository registry and machine registry and re-detects the platform,
    which dominated per-record loads in monitor sweeps. Outside a scope every
    call stays fresh.
    """
    return memoize_in_scope(_current_context_uncached, project)


def _current_context_uncached(project: str) -> LocalExecutionContext:
    entries: dict[str, MachineEntry]
    try:
        anchor = configured_registry_anchor(project, configured_repository_paths(project)[project])
    except RepositoryUnconfigured:
        entries = {}
    else:
        entries = cfg.load_machines_yaml(anchor, require_alias=False) if any(
            (anchor / name).is_file() for name in (".agent-worktrees/machines.yaml", "machines.yaml")
        ) else {}
    return resolve_local_execution_context(
        entries, hostname=_hostname(), environment=_platform(),
    )


def _resolve_dir(path: Path) -> Path:
    return path.resolve()


def _project_worktrees_dir(project: str) -> Path:
    return (cfg.project_dir(project) / "worktrees").resolve()


def local_context(path: Path, repository: str) -> LocalExecutionContext:
    """Use a receiving project's configuration, never a record's naming fields."""
    candidates = [repository]
    try:
        candidates.insert(0, cfg.project_name())
    except RuntimeError:
        pass
    parent = memoize_in_scope(_resolve_dir, path.parent)
    for project in dict.fromkeys(candidates):
        if not isinstance(project, str) or not cfg._PROJECT_NAME_RE.fullmatch(project):
            continue
        if parent == memoize_in_scope(_project_worktrees_dir, project):
            return current_context(project)
    if isinstance(repository, str) and cfg._PROJECT_NAME_RE.fullmatch(repository):
        return current_context(repository)
    return resolve_local_execution_context(
        {}, hostname=_hostname(), environment=_platform(),
    )


def apply_context(record: WorktreeRecord, context: LocalExecutionContext) -> None:
    """Attach reporting facts only after a local or remote owner supplied them."""
    from .worktree_machine_identity import WorktreeMachineIdentity

    record.machine = context.machine
    record.platform = context.environment
    record.machine_identity = WorktreeMachineIdentity(
        context.machine, context.environment, context.execution_machine,
    )
    record._reporting_context = context


def same_reporter(left: WorktreeRecord, right: WorktreeRecord) -> bool:
    """Different project customizations may describe the same observed execution."""
    first = getattr(left, "_reporting_context", None)
    second = getattr(right, "_reporting_context", None)
    if first is not None and second is not None:
        return (
            not any(getattr(context, "unavailable", False) for context in (first, second))
            and first.hostname.casefold() == second.hostname.casefold()
            and first.environment == second.environment
        )
    return left.execution_machine == right.execution_machine and left.platform == right.platform


def load_local(
    path: Path, *, copy_result: bool = True, reporting_context: LocalExecutionContext | None = None,
    stat_result: os.stat_result | None = None,
) -> WorktreeRecord:
    """Keep naming outside the durable-data cache, including its no-copy path."""
    from . import record_cache, record_machine_identity, tracking
    from .pr_publication_state import loaded

    record = record_cache.cached_load(
        path, tracking._load_record_uncached, copy_result=copy_result, stat_result=stat_result,
    )
    if not copy_result:
        record = copy.copy(record)
    try:
        context = reporting_context or local_context(path, record.repo)
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        observed = resolve_local_execution_context(
            {}, hostname=_hostname(), environment=_platform(),
        )
        context = UnavailableReportingContext(**vars(observed))
    apply_context(record, context)
    if copy_result:
        record = loaded(record)
        record_machine_identity.remember_loaded_subject(record, path)
    return record


def refresh_for_save(record: WorktreeRecord, path: Path, current: WorktreeRecord | None) -> None:
    context = current._reporting_context if current is not None else None
    apply_context(record, context or local_context(path, record.repo))


def require_current_subject(record: WorktreeRecord, config: cfg.Config) -> None:
    """Verify the actual receiving ledger, incarnation and execution namespace."""
    from . import execution_spaces, record_cache, record_machine_identity, tracking
    from .legacy_wsl_record_locality import record_namespace_matches

    error = execution_spaces.ExecutionSpaceError
    if record.repo != config.repo_name:
        raise error("record does not belong to the receiving project")
    if (
        not isinstance(record.worktree_id, str)
        or Path(record.worktree_id).name != record.worktree_id
        or "/" in record.worktree_id or "\\" in record.worktree_id
    ):
        raise error("record has no exact receiving ledger identity")
    ledger = cfg.project_dir(record.repo) / "worktrees" / f"{record.worktree_id}.yaml"
    if (
        record.yaml_path is None or record.yaml_path.resolve() != ledger.resolve()
        or ledger.is_symlink() or not ledger.is_file()
    ):
        raise error("record snapshot does not match its receiving ledger")
    proven = record_cache.cached_load(ledger, tracking._load_record_uncached, copy_result=False)
    if (
        record_machine_identity.subject_fence(record, ledger)
        != record_machine_identity.subject_fence(proven, ledger)
        or record.creation_nonce != proven.creation_nonce
    ):
        raise error("record snapshot identity does not match its proven receiving subject")
    if config.platform != _platform():
        raise error("receiving configuration belongs to a different execution platform")
    if record.checkout_managed and not (
        record_namespace_matches(record, config) or _relocating_namespace_matches(record, config)
    ):
        raise error("record conflicts with the receiving worktree namespace")


def _relocating_namespace_matches(record: WorktreeRecord, config: cfg.Config) -> bool:
    """Qualify the original subject between Git repair and its ledger rebind."""
    from . import checkout_relocation as relocation
    from . import checkout_relocation_state as location, git_ops, retained_checkout

    ledger = record.yaml_path
    if ledger is None or record.receiving_allocation_present:
        return False
    try:
        revision = location.read(ledger)
        if (
            revision is None or revision["schema"] not in {relocation.SCHEMA, location.LEGACY_SCHEMA}
            or revision["phase"] not in {"published", "git-repaired"}
            or revision["source"] != record.worktree_path
            or not relocation._identity_matches(record, revision["identity"])
        ):
            return False
        before = ledger.lstat()
        if (
            not stat.S_ISREG(before.st_mode) or ledger.is_symlink()
            or getattr(before, "st_file_attributes", 0) & 0x400 or before.st_size > 64 * 1024
        ):
            return False
        with ledger.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            raw = stream.read(64 * 1024 + 1)
        if (
            not os.path.samestat(before, opened) or len(raw) > 64 * 1024
            or hashlib.sha256(raw).hexdigest() != revision["ledger_sha256"]
        ):
            return False
        relocation._require_receiver(record, revision, config)
        target = Path(revision["destination"])
        retained_checkout.require_git_checkout(target, Path(config.default_repo.anchor), record.branch)
        if relocation._git(target, "rev-parse", "HEAD") != revision["head"]:
            return False
        after = ledger.lstat()
        return (
            os.path.samestat(opened, after)
            and (opened.st_size, opened.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
            and location.read(ledger) == revision
        )
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, yaml.YAMLError, git_ops.GitError):
        return False


def locally_proven_subject(record: WorktreeRecord) -> bool:
    """Historical naming alone cannot qualify an allocation or self-session ref."""
    from . import execution_spaces, retained_checkout

    context = getattr(record, "_reporting_context", None)
    if context is None or getattr(context, "unavailable", False):
        return False
    try:
        receiving = execution_spaces.project_record_config(record)
        require_receiving_subject(record, receiving)
        if Path(record.worktree_path).exists():
            return retained_checkout.is_local(record, receiving)
        return bool(record.creation_nonce)
    except (OSError, ValueError, RuntimeError, TypeError, yaml.YAMLError):
        return False


def historical_owner_is_local(record: WorktreeRecord, machine: str) -> bool:
    """A retained alias cannot override an explicitly foreign configured selector."""
    from machine_transport import find_machine_entry
    from . import execution_spaces

    if machine.casefold() == record.execution_machine.casefold():
        return True
    if not locally_proven_subject(record):
        return False
    try:
        receiving = execution_spaces.project_record_config(record)
        entries = execution_spaces.registry_for_config(receiving)
        if find_machine_entry(entries, machine, reject_ambiguous=True) is not None:
            return execution_spaces.require_owner_identity(machine, receiving, canonical_ref=False)
        return True
    except (OSError, ValueError, RuntimeError, TypeError, yaml.YAMLError):
        return False


def require_receiving_subject(record: WorktreeRecord, config: cfg.Config) -> None:
    """Reporter naming cannot substitute for receiving-ledger/checkout proof."""
    from . import execution_spaces, tracking
    from .legacy_wsl_record_locality import resolve_legacy_wsl_owner_ref

    require_current_subject(record, config)
    error = execution_spaces.ExecutionSpaceError
    if record.owner_ref:
        owner = tracking.parse_claim_ref(record.owner_ref)
        if owner is None or not owner.is_qualified:
            raise error("owned record has an unqualified owner reference")
        if not record.receiving_allocation_present:
            try:
                local_parent = execution_spaces.require_owner_identity(owner.machine, config)
            except error:
                local_parent = False
            if not local_parent:
                from .retained_checkout import resolve_owner

                local_parent = resolve_owner(owner, config, child=record) is not None
            if not local_parent and resolve_legacy_wsl_owner_ref(owner, config) is None:
                raise error("cross-space parent ownership remains unsupported; settlement is blocked")
