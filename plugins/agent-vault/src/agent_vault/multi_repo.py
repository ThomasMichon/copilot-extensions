"""Multi-repository aggregate scoping and per-vault batching for agent-vault."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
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


def _target_for_repo(
    repo: DiscoveredVaultRepo,
    args: Any,
    *,
    include_entries: bool,
) -> ScopedTarget:
    with (
        use_configuration_root(str(repo.path)),
        use_invocation_scope(vault=None, projects=(), all_projects=False, repository_independent=False),
    ):
        context = config.resolve_context(str(repo.path), strict=True)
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
    5. Ambient checkout CWD (narrowly scoped when inside a repo with ``.agent-vault.json``).
    6. Outside a checkout: sweep all opted-in registered repos (falling back to the
       machine/global default target when no opted-in repo is registered).
    """
    selected_projects = projects_override()
    selected_vault = vault_override()
    all_projects = all_projects_override()
    explicit_root = invocation_configuration_root()

    if selected_projects:
        repos = [resolve_project_repo(name, home_dir=home_dir, strict=True) for name in selected_projects]
        targets = [_target_for_repo(repo, args, include_entries=include_entries) for repo in repos]
        if selected_vault is not None:
            targets = [t for t in targets if t.context.vault_name == selected_vault]
        return targets

    if all_projects:
        repos = discover_enabled_repos(home_dir=home_dir, strict=True)
        targets = [_target_for_repo(repo, args, include_entries=include_entries) for repo in repos]
        if selected_vault is not None:
            targets = [t for t in targets if t.context.vault_name == selected_vault]
        return targets

    if explicit_root is not None:
        return [_single_current_target(args, include_entries=include_entries)]

    if selected_vault is not None:
        repos = discover_enabled_repos(home_dir=home_dir, strict=True)
        matching = [
            _target_for_repo(repo, args, include_entries=include_entries)
            for repo in repos
        ]
        matching = [t for t in matching if t.context.vault_name == selected_vault]
        if matching:
            return matching
        return [_single_current_target(args, include_entries=include_entries)]

    if not is_repository_independent():
        repo_path, _ = config._discover_repo_config(None, strict=False)
        if repo_path is not None:
            return [_single_current_target(args, include_entries=include_entries)]

    repos = discover_enabled_repos(home_dir=home_dir, strict=True)
    if repos:
        return [_target_for_repo(repo, args, include_entries=include_entries) for repo in repos]
    return [_single_current_target(args, include_entries=include_entries)]


def group_targets_by_vault(targets: Sequence[ScopedTarget]) -> list[VaultBatch]:
    """Group scoped targets by backing vault so each distinct store unlocks at most once."""
    order: list[str] = []
    buckets: dict[str, list[ScopedTarget]] = {}
    for target in targets:
        key = f"{target.context.kpdb or ''}|{target.context.vault_name or ''}"
        if key not in buckets:
            order.append(key)
            buckets[key] = []
        buckets[key].append(target)

    batches: list[VaultBatch] = []
    for key in order:
        grouped = buckets[key]
        first = grouped[0]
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
                group=first.context.group,
                projects=projects,
                targets=tuple(grouped),
                entries=deduped_entries,
                service_owned=any(item.service_owned for item in grouped),
            )
        )
    return batches


def should_use_multi_repo_dispatch() -> bool:
    """True when an aggregate command should route through multi-repo scoping."""
    if projects_override() or all_projects_override():
        return True
    if invocation_configuration_root() is not None:
        return False
    if vault_override() is not None:
        return True
    if not is_repository_independent():
        repo_path, _ = config._discover_repo_config(None, strict=False)
        if repo_path is not None:
            return False
    return len(discover_enabled_repos(strict=False)) > 1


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
    import json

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
) -> int:
    """Execute an aggregate command once per backing vault batch."""
    import sys

    targets = resolve_aggregate_targets(args, include_entries=include_entries)
    if not targets:
        print("Error: no matching repositories or vaults selected.", file=sys.stderr)
        return 1
    batches = group_targets_by_vault(targets)
    exit_code = 0
    for batch in batches:
        primary = batch.targets[0]
        root = str(primary.root) if primary.root is not None else None
        extra_entries = [f"{entry}:{field}" for entry, field in batch.entries]
        if len(batches) > 1 and not getattr(args, "json", False):
            label = batch.vault_name or batch.kpdb or "(default)"
            projects_str = ", ".join(batch.projects) if batch.projects else "(default)"
            print(f"[{label}] projects: {projects_str}")
        batch_args = args
        if include_entries and len(batch.targets) > 1:
            from types import SimpleNamespace

            attrs = dict(vars(args))
            attrs["entry"] = extra_entries
            attrs["manifest"] = None
            batch_args = SimpleNamespace(**attrs)
        with (
            use_configuration_root(root),
            use_invocation_scope(
                vault=batch.vault_name if root is None else None,
                projects=(),
                all_projects=False,
                repository_independent=root is None,
            ),
        ):
            rc = int(single_runner(batch_args) or 0)
            if rc != 0 and (exit_code == 0 or rc == 1):
                exit_code = rc
    return exit_code
