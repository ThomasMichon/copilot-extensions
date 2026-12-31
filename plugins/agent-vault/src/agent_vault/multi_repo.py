"""Multi-repository aggregate scoping and per-vault batching for agent-vault."""

from __future__ import annotations

import contextlib
import io
import json
import sys
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from . import config
from .cache_targets import CommandTargets, command_plan
from .config import ResolvedVault
from .invocation import (
    all_projects_override,
    configuration_root as invocation_configuration_root,
    is_repository_independent,
    projects_override,
    use_configuration_root,
    use_invocation_scope,
    vault_override,
)
from .repo_discovery import (
    DiscoveredVaultRepo,
    discover_enabled_repos,
    resolve_project_repo,
)

_IN_SCOPED_BATCH: ContextVar[bool] = ContextVar("vault_in_scoped_batch", default=False)


@dataclass(frozen=True)
class ScopedTarget:
    """One resolved repository/vault scope for an aggregate command."""

    project: str | None
    root: Path | None
    context: ResolvedVault
    entries: tuple[tuple[str, str], ...]
    service_owned: bool


@dataclass(frozen=True)
class VaultBatch:
    """One backing-vault execution batch combining one or more scoped targets."""

    vault_key: str
    vault_name: str | None
    kpdb: str | None
    group: str | None
    projects: tuple[str, ...]
    targets: tuple[ScopedTarget, ...]
    entries: tuple[tuple[str, str], ...]
    service_owned: bool


def _has_checkout_context() -> bool:
    """True when ambient CWD belongs to a repository with Vault configuration.

    Recognizes both ancestor ``.agent-vault.json`` files and adopted checkouts
    whose Vault configuration is supplied by bound knowledge or repository-
    machine layers via ``configuration.owner_report()``.
    """
    from configuration_context import RepositoryContextRequired

    from . import configuration

    repo_path, _ = config._discover_repo_config(None, strict=False)
    if repo_path is not None:
        return True
    try:
        report = configuration.owner_report(Path.cwd())
    except (RepositoryContextRequired, OSError, RuntimeError, ValueError):
        return False
    return report is not None


def _resolve_repo_context(repo: DiscoveredVaultRepo) -> ResolvedVault:
    with (
        use_configuration_root(str(repo.path)),
        use_invocation_scope(vault=None, projects=(), all_projects=False, repository_independent=False),
    ):
        return config.resolve_context(str(repo.path), strict=True)


def _target_for_repo(
    repo: DiscoveredVaultRepo,
    args: Any,
    *,
    include_entries: bool,
    resolved_context: ResolvedVault | None = None,
) -> ScopedTarget:
    with (
        use_configuration_root(str(repo.path)),
        use_invocation_scope(vault=None, projects=(), all_projects=False, repository_independent=False),
    ):
        context = resolved_context if resolved_context is not None else config.resolve_context(
            str(repo.path), strict=True,
        )
        entries: tuple[tuple[str, str], ...] = ()
        service_owned = False
        if include_entries:
            plan: CommandTargets | None = command_plan(args)
            if plan is None:
                raise RuntimeError(f"cache targets unavailable for project {repo.name!r}")
            entries = tuple(plan.entries)
            service_owned = plan.service_owned
    return ScopedTarget(
        project=repo.name,
        root=repo.path,
        context=context,
        entries=entries,
        service_owned=service_owned,
    )


def _targets_for_repos(
    repos: Sequence[DiscoveredVaultRepo],
    args: Any,
    *,
    include_entries: bool,
    selected_vault: str | None,
) -> list[ScopedTarget]:
    """Filter repositories by ``selected_vault`` before loading their cache plans."""
    targets: list[ScopedTarget] = []
    for repo in repos:
        ctx = _resolve_repo_context(repo)
        if selected_vault is not None and ctx.vault_name != selected_vault:
            continue
        targets.append(
            _target_for_repo(repo, args, include_entries=include_entries, resolved_context=ctx)
        )
    return targets


def _single_current_target(args: Any, *, include_entries: bool) -> ScopedTarget:
    context = config.resolve_context(strict=True)
    entries: tuple[tuple[str, str], ...] = ()
    service_owned = False
    if include_entries:
        plan = command_plan(args)
        if plan is None:
            raise RuntimeError("cache targets unavailable for selected configuration")
        entries = tuple(plan.entries)
        service_owned = plan.service_owned
    repo_path, _ = config._discover_repo_config(None, strict=False)
    root = repo_path.parent if repo_path is not None else None
    return ScopedTarget(
        project=root.name if root is not None else None,
        root=root,
        context=context,
        entries=entries,
        service_owned=service_owned,
    )


def resolve_aggregate_targets(
    args: Any,
    *,
    include_entries: bool = True,
    home_dir: Path | None = None,
) -> list[ScopedTarget]:
    """Resolve one or more scoped targets for an aggregate CLI command.

    Precedence:
    1. Explicit ``--project`` (one or more; overrides ambient CWD).
    2. Explicit ``--all-projects`` (sweeps all opted-in registered repos, even inside a checkout).
    3. Explicit ``--configuration-root`` (narrowly scoped to that checkout).
    4. Explicit ``--vault`` (matching opted-in repos, or the vault directly if none match).
    5. Ambient checkout CWD (narrowly scoped when inside an adopted/configured checkout).
    6. Outside a checkout: sweep all opted-in registered repos (falling back to the
       machine/global default target when no opted-in repo is registered).
    """
    selected_projects = projects_override()
    selected_vault = vault_override()
    all_projects = all_projects_override()
    explicit_root = invocation_configuration_root()

    if selected_projects:
        repos = [resolve_project_repo(name, home_dir=home_dir, strict=True) for name in selected_projects]
        return _targets_for_repos(
            repos, args, include_entries=include_entries, selected_vault=selected_vault,
        )

    if all_projects:
        repos = discover_enabled_repos(home_dir=home_dir, strict=True)
        return _targets_for_repos(
            repos, args, include_entries=include_entries, selected_vault=selected_vault,
        )

    if explicit_root is not None:
        return [_single_current_target(args, include_entries=include_entries)]

    if selected_vault is not None:
        # Validate explicit vault name up front even when matching repos are checked.
        config.resolve_context(strict=True)
        repos = discover_enabled_repos(home_dir=home_dir, strict=True)
        matching = _targets_for_repos(
            repos, args, include_entries=include_entries, selected_vault=selected_vault,
        )
        if matching:
            return matching
        return [_single_current_target(args, include_entries=include_entries)]

    if not is_repository_independent() and _has_checkout_context():
        return [_single_current_target(args, include_entries=include_entries)]

    repos = discover_enabled_repos(home_dir=home_dir, strict=True)
    if repos:
        return _targets_for_repos(
            repos, args, include_entries=include_entries, selected_vault=None,
        )
    return [_single_current_target(args, include_entries=include_entries)]


def _qualify_entry_for_batch(entry: str, group: str | None) -> str:
    """Root-qualify an entry with its owning repository's group so distinct groups never collide."""
    # Pass explicit "" (never None) so normalize_entry never falls back to ambient CWD's group.
    normalized = config.normalize_entry(entry, group or "")
    return f"/{normalized}" if normalized and not normalized.startswith("/") else normalized


def group_targets_by_vault(targets: Sequence[ScopedTarget]) -> list[VaultBatch]:
    """Group scoped targets by backing vault and maintenance ownership.

    Each distinct ``(kpdb, vault_name, service_owned)`` partition executes in one
    batch so each distinct backing store unlocks at most once while preserving
    every target's group scope and cache-maintenance ownership boundary.
    ``selected-service`` targets also keep distinct group bindings separated so
    ``service_cache_store.binding_for()`` stores/verifies under the right group
    while reusing the unlocked service vault.
    """
    order: list[str] = []
    buckets: dict[str, list[ScopedTarget]] = {}
    for target in targets:
        group_part = (target.context.group or "") if target.service_owned else ""
        key = (
            f"{target.context.kpdb or ''}|{target.context.vault_name or ''}|"
            f"{int(target.service_owned)}|{group_part}"
        )
        if key not in buckets:
            order.append(key)
            buckets[key] = []
        buckets[key].append(target)

    batches: list[VaultBatch] = []
    for key in order:
        grouped = buckets[key]
        first = grouped[0]
        distinct_groups = {item.context.group for item in grouped}
        needs_group_qualification = len(grouped) > 1 and len(distinct_groups) > 1
        if needs_group_qualification:
            deduped_entries = tuple(
                dict.fromkeys(
                    (_qualify_entry_for_batch(entry, item.context.group), field)
                    for item in grouped
                    for entry, field in item.entries
                )
            )
        else:
            deduped_entries = tuple(
                dict.fromkeys(pair for item in grouped for pair in item.entries)
            )
        projects = tuple(
            dict.fromkeys(item.project for item in grouped if item.project)
        )
        batches.append(
            VaultBatch(
                vault_key=key,
                vault_name=first.context.vault_name,
                kpdb=first.context.kpdb,
                group=first.context.group if len(distinct_groups) == 1 else None,
                projects=projects,
                targets=tuple(grouped),
                entries=deduped_entries,
                service_owned=first.service_owned,
            )
        )
    return batches


def should_use_multi_repo_dispatch() -> bool:
    """True when an aggregate command should route through multi-repo scoping."""
    if _IN_SCOPED_BATCH.get():
        return False
    if projects_override() or all_projects_override():
        return True
    if invocation_configuration_root() is not None:
        return False
    if vault_override() is not None:
        return True
    if not is_repository_independent() and _has_checkout_context():
        return False
    return bool(discover_enabled_repos(strict=False))


def missing_context_message() -> str:
    """Actionable stderr message when repository context is missing or ambiguous."""
    from .repo_discovery import ambiguous_enabled_repos

    competing = ambiguous_enabled_repos()
    if competing:
        names = ", ".join(competing)
        return (
            f"Error: Agent Vault context is ambiguous across opted-in repositories ({names}). "
            "Pass --project <repo>, --vault <name>, use '<repo> vault ...', or configure default_vault."
        )
    return (
        "Error: Agent Vault repository context is missing. Run from an adopted "
        "repository or use '<repo> vault unlock' from any directory."
    )


def run_scoped_which(args: Any) -> int:
    """Render ``which`` across one or more explicitly or automatically scoped repos."""
    targets = resolve_aggregate_targets(args, include_entries=False)
    if len(targets) == 1:
        target = targets[0]
        ctx = target.context
        payload = {
            "vault_name": ctx.vault_name,
            "kpdb": ctx.kpdb,
            "group": ctx.group,
            "port": ctx.port,
            "sources": ctx.sources,
        }
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0
        print(f"vault: {ctx.vault_name or '(none)'} ({ctx.sources.get('vault')})")
        print(f"kpdb: {ctx.kpdb or '(none)'} ({ctx.sources.get('kpdb')})")
        print(f"group: {ctx.group or '(none)'} ({ctx.sources.get('group')})")
        print(f"port: {ctx.port} ({ctx.sources.get('port')})")
        return 0

    rows = [
        {
            "project": target.project,
            "root": str(target.root) if target.root is not None else None,
            "vault_name": target.context.vault_name,
            "kpdb": target.context.kpdb,
            "group": target.context.group,
            "port": target.context.port,
            "sources": target.context.sources,
        }
        for target in targets
    ]
    if getattr(args, "json", False):
        print(json.dumps({"projects": rows}, indent=2, sort_keys=True))
        return 0
    for row in rows:
        label = row["project"] or "(default)"
        print(
            f"{label}: vault={row['vault_name'] or '(none)'} "
            f"kpdb={row['kpdb'] or '(none)'} group={row['group'] or '(none)'}"
        )
    return 0


def run_scoped_aggregate(
    args: Any,
    single_runner: Any,
    *,
    include_entries: bool = True,
    always_json: bool = False,
) -> int:
    """Execute an aggregate command once per backing vault batch."""
    targets = resolve_aggregate_targets(args, include_entries=include_entries)
    if not targets:
        print("Error: no matching repositories or vaults selected.", file=sys.stderr)
        return 1
    batches = group_targets_by_vault(targets)
    if include_entries:
        local_vault_keys: dict[tuple[str, str], str] = {}
        for batch in batches:
            if batch.service_owned:
                continue
            vault_id = batch.kpdb or batch.vault_name or "(default)"
            for entry, field in batch.entries:
                norm_key = (config.normalize_entry(entry, batch.group or ""), field)
                previous = local_vault_keys.get(norm_key)
                if previous is not None and previous != vault_id:
                    print(
                        f"Error: local credential cache cannot isolate identical entry "
                        f"{norm_key[0]!r} [{field}] across distinct vaults "
                        f"({previous} vs {vault_id}); narrow with --project or --vault, "
                        "or use selected-service cache maintenance.",
                        file=sys.stderr,
                    )
                    return 2
                local_vault_keys[norm_key] = vault_id
    emit_json = always_json or bool(getattr(args, "json", False))
    envelope_batches: list[dict[str, Any]] = []
    exit_code = 0
    for batch in batches:
        primary = batch.targets[0]
        root = str(primary.root) if primary.root is not None else None
        if len(batches) > 1 and not emit_json:
            label = batch.vault_name or batch.kpdb or "(default)"
            projects_str = ", ".join(batch.projects) if batch.projects else "(default)"
            print(f"[{label}] projects: {projects_str}")
        batch_args = args
        if include_entries:
            attrs = dict(vars(args))
            attrs["_preplanned_targets"] = CommandTargets(
                list(batch.entries), batch.service_owned,
            )
            batch_args = SimpleNamespace(**attrs)
        token = _IN_SCOPED_BATCH.set(True)
        try:
            with (
                use_configuration_root(root),
                use_invocation_scope(
                    vault=batch.vault_name if root is None else None,
                    projects=(),
                    all_projects=False,
                    repository_independent=root is None,
                ),
            ):
                if len(batches) > 1 and emit_json:
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = int(single_runner(batch_args) or 0)
                    raw_out = buf.getvalue().strip()
                    parsed: Any
                    try:
                        parsed = json.loads(raw_out) if raw_out else None
                    except json.JSONDecodeError:
                        parsed = raw_out
                    envelope_batches.append({
                        "vault_name": batch.vault_name,
                        "kpdb": batch.kpdb,
                        "projects": list(batch.projects),
                        "service_owned": batch.service_owned,
                        "exit_code": rc,
                        "result": parsed,
                    })
                else:
                    rc = int(single_runner(batch_args) or 0)
                if rc != 0 and (exit_code == 0 or rc == 1):
                    exit_code = rc
        finally:
            _IN_SCOPED_BATCH.reset(token)
    if len(batches) > 1 and emit_json:
        print(json.dumps({"batches": envelope_batches}, indent=2, sort_keys=True))
    return exit_code
