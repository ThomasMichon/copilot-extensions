"""``agent-machines`` command-line entry point.

Verbs:
* ``version``  -- print the engine version
* ``discover`` -- show this machine's requirement-package set (from repos.yaml)
* ``doctor``   -- diagnose canonical, legacy, mixed, and malformed package layouts
* ``migrate``  -- move one legacy repo layout to the canonical namespace
* ``plan``     -- read-only restore plan (managed surfaces + drift key)
* ``validate`` -- run the conflict validator over the package union
* ``restore``  -- converge the machine (``--dry-run`` prints the plan; apply lands in #4006)
* ``self-update`` -- run unattended watchdog / sweep tiers
* ``fleet-update`` -- run the unattended daily worktree-manager update sweep
* ``health report`` -- summarize explicit local telemetry without activating a service
* ``preferences preview`` -- inspect explicit portable defaults without applying them
* ``preferences accept`` / ``publish`` -- preview/token-check explicit local snapshot exchange
* ``installation-repair`` -- observe or explicitly repair selected enabled owner modules
* ``git-config rollback`` -- preview or explicitly reverse a recorded global-file transaction
* ``bootstrap-killswitch`` -- pause/resume every plugin's sessionStart
  reconcile at once (for hand-diagnosing a venv/install)
* ``provision-playwright-cli`` -- converge the machine-local Playwright CLI workspace
* ``capture`` / ``prune`` -- harvest / GC verbs (issue #4006)
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
import json
import sys
from pathlib import Path
from typing import Any, cast

from . import cli_fleet_update
from . import cli_git_config
from . import cli_copilot
from . import cli_maintenance
from . import discover as _discover
from . import identity as _identity
from . import killswitch_cli
from . import pretool_killswitch
from . import layout as _layout
from . import playwright_cli as _playwright_cli
from . import reconcile as _reconcile
from . import resources as _resources
from . import self_update as _self_update
from . import self_update_state as _self_update_state
from . import validator as _validator
from .manifest import ManifestError, RequirementPackage
from .surfaces._common import SurfaceStateError
from .self_update_tasks import ScheduledTaskReconcileResult
from .cli_version import LazyVersionAction as _LazyVersionAction

__all__ = ["_discover", "_layout", "_reconcile", "_validator", "main"]


def _collect_all_packages(
    machine: str,
    accepted_machines: tuple[str, ...] | None = None,
) -> list[RequirementPackage]:
    packages: list[RequirementPackage] = []
    repos = (
        _discover.discover(machine, accepted_machines=accepted_machines)
        if accepted_machines is not None
        else _discover.discover(machine)
    )
    for repo in repos:
        packages.extend(repo.packages)
    return packages


def _collect_native_reconcile_packages(
    args: argparse.Namespace,
    machine: str,
    accepted_machines: tuple[str, ...] | None = None,
) -> tuple[list[RequirementPackage], str]:
    """Select the package scope shared by plan, validate, and restore."""
    if getattr(args, "all_projects", False):
        return _collect_all_packages(machine, accepted_machines), "all-projects"
    selector = getattr(args, "repo", None)
    if selector:
        candidate = _discover.resolve_registered_repo(selector)
        if candidate is not None:
            repo_name, repo_path = candidate
            if not repo_path.is_dir():
                raise ManifestError(f"registered repo {repo_name!r} is unavailable at {repo_path}")
            repo_anchor = repo_path
        else:
            repo_path = Path(selector).expanduser()
            if not repo_path.is_dir():
                raise ManifestError(
                    f"repo {selector!r} is neither a directory nor a registered repo name"
                )
            try:
                repo_name, repo_path, repo_anchor = _layout.resolve_cwd_repo(repo_path)
            except _layout.NotGitRepositoryError as exc:
                raise ManifestError(f"repo path {selector!r} is not a Git repository") from exc
    else:
        try:
            repo_name, repo_path, repo_anchor = _layout.resolve_cwd_repo()
        except _layout.NotGitRepositoryError:
            return _collect_all_packages(machine, accepted_machines), "all-projects"
        project_repos = _discover.project_scope_repos(
            repo_name,
            repo_path,
            project_anchor=repo_anchor,
        )
        if project_repos is not None:
            packages = []
            for index, project_repo in enumerate(project_repos):
                if not project_repo.path.is_dir():
                    owners = ", ".join(project_repo.required_by) or repo_name
                    raise ManifestError(
                        f"project {owners!r} requires supplemental repo "
                        f"{project_repo.name!r}, but it is unavailable at "
                        f"{project_repo.path}; pass --repo {str(repo_path)!r} to "
                        "reconcile only the current repository"
                    )
                packages.extend(
                    _discover.packages_in_repo(
                        project_repo.path,
                        project_repo.name,
                        machine,
                        source_anchor=repo_anchor if index == 0 else project_repo.path,
                        accepted_machines=accepted_machines,
                    )
                )
            scope_kind = "project" if len(project_repos) > 1 else "repo"
            return packages, f"{scope_kind}:{repo_name}"
    return (
        _discover.packages_in_repo(
            repo_path,
            repo_name,
            machine,
            source_anchor=repo_anchor,
            accepted_machines=accepted_machines,
        ),
        f"repo:{repo_name}",
    )


def _collect_reconcile_packages(
    args: argparse.Namespace,
    machine: str,
    accepted_machines: tuple[str, ...] | None = None,
) -> tuple[list[RequirementPackage], str]:
    from .configuration import prepare_defaults

    packages, scope = _collect_native_reconcile_packages(args, machine, accepted_machines)
    selector = getattr(args, "repo", None)
    repo_root = (
        (_discover.resolve_registered_repo(selector) or (None, Path(selector).expanduser()))[1]
        if selector and scope.startswith("repo:") else None
    )
    return prepare_defaults(packages, machine, accepted_machines, repository_root=repo_root), scope


def _resolve_machine_identity(args: argparse.Namespace) -> _identity.MachineIdentity:
    topology_repos: list[Path] = []
    selector = getattr(args, "repo", None)
    if selector:
        registered = _discover.resolve_registered_repo(selector)
        if registered is not None:
            topology_repos.append(registered[1])
        else:
            candidate = Path(selector).expanduser()
            if candidate.is_dir():
                try:
                    topology_repos.append(_layout.resolve_cwd_repo(candidate)[2])
                except _layout.NotGitRepositoryError:
                    topology_repos.append(candidate)
    else:
        topology_repos.extend(candidate.path for candidate in _discover.candidate_repos())
        try:
            topology_repos.append(_layout.resolve_cwd_repo()[2])
        except (_layout.NotGitRepositoryError, _layout.GitProbeError):
            # CWD topology is optional; package scope is resolved separately.
            pass
    return _identity.resolve_machine(
        getattr(args, "machine", None),
        topology_repos=topology_repos,
    )


def _emit_identity_warnings(identity: _identity.MachineIdentity) -> None:
    for warning in identity.warnings:
        print(f"warning: {warning}", file=sys.stderr)


def _cmd_version(_args: argparse.Namespace) -> int:
    from . import __version__

    print(f"agent-machines {__version__}")
    return 0


def _cmd_discover(args: argparse.Namespace) -> int:
    identity = _resolve_machine_identity(args)
    if args.json:
        out = [
            {
                "repo": r.name,
                "path": str(r.path),
                "enabled": r.enabled,
                "packages": [p.name for p in r.packages],
            }
            for r in _discover.discover(
                identity.canonical,
                accepted_machines=identity.accepted,
            )
        ]
        print(
            json.dumps(
                {
                    "machine": identity.canonical,
                    "machine_raw": identity.raw,
                    "machine_aliases": list(identity.accepted),
                    "machine_identity_warnings": list(identity.warnings),
                    "repos": out,
                },
                indent=2,
            )
        )
        return 0
    _emit_identity_warnings(identity)
    return _discover._main(
        machine=identity.canonical,
        accepted_machines=identity.accepted,
        raw_machine=identity.raw,
    )


def _cmd_doctor(args: argparse.Namespace) -> int:
    from . import storage_advice as _storage_advice

    identity = _resolve_machine_identity(args)
    machine = identity.canonical
    reports = _layout.inspect_layouts(
        machine,
        repo=args.repo,
        accepted_machines=identity.accepted,
    )
    storage_advisories = _storage_advice.inspect_windows_storage()
    ok = all(report.ok for report in reports)
    if args.json:
        print(
            json.dumps(
                {
                    "machine": machine,
                    "machine_raw": identity.raw,
                    "machine_aliases": list(identity.accepted),
                    "machine_identity_warnings": list(identity.warnings),
                    "ok": ok,
                    "repos": [report.to_dict() for report in reports],
                    "storage_advisories": storage_advisories,
                },
                indent=2,
            )
        )
        return 0 if ok else 1

    print(f"doctor for {machine}")
    for warning in identity.warnings:
        print(f"  [advisory] machine-topology: {warning}")
    for advisory in storage_advisories:
        print(f"  [advisory] {advisory['code']}: {advisory['message']}")
    if not reports:
        print("  no adopted repos found")
        return 0
    for report in reports:
        print(f"  {report.repo} [{report.status}] ({report.path})")
        if report.package_count:
            print(f"      {report.package_count} applicable package(s)")
        for finding in report.findings:
            print(f"      [{finding.level}] {finding.code}: {finding.message}")
    return 0 if ok else 1


def _cmd_migrate(args: argparse.Namespace) -> int:
    repo_name, repo_path = _layout.resolve_repo(args.repo)
    result = _layout.migrate_repo_layout(repo_path, repo_name, apply=args.apply)
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
        return 0

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"migrate [{mode}] {result.repo} ({result.path}): {result.status}")
    for move in result.moves:
        verb = "moved" if args.apply else "would move"
        print(f"  {verb}: {move.source} -> {move.target}")
    if result.status == "would-migrate":
        print("  re-run with --apply to perform the migration")
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    identity = _resolve_machine_identity(args)
    _emit_identity_warnings(identity)
    machine = identity.canonical
    packages, scope = _collect_reconcile_packages(
        args,
        machine,
        identity.accepted,
    )
    plan = _reconcile.plan(
        packages,
        machine,
        accepted_machines=identity.accepted,
    )
    if args.json:
        payload = _reconcile.plan_to_dict(plan)
        payload["scope"] = scope
        payload["machine_raw"] = identity.raw
        payload["machine_aliases"] = list(identity.accepted)
        payload["machine_identity_warnings"] = list(identity.warnings)
        print(json.dumps(payload, indent=2))
        return 0
    print(f"plan for {machine} [{scope}]  (drift-key {plan.drift_key})")
    if not plan.surfaces and not plan.modules and not plan.resources:
        print("  no managed surfaces, resources, or modules (no requirement packages apply)")
        return 0
    for surface in plan.surfaces:
        owners = ", ".join(surface.contributing_packages)
        print(f"  surface {surface.key}  [{surface.disposition}]  <- {owners}")
    for removal in plan.removals:
        owners = ", ".join(removal["contributors"])
        print(f"    - enabledPlugins.{removal['item']}  <- {owners}")
    for mod in plan.modules:
        print(
            f"  module  {mod['name']}  "
            f"[authority {mod['authority']}; {mod['authority_mode']}]  "
            f"<- {mod['source_repo']}:{mod['package']}"
        )
    for res in plan.resources:
        owners = ", ".join(res.get("contributors", []))
        print(f"  resource {res['type']}:{res['id']}  [{res['summary']}]  <- {owners}")
    _print_authority_decisions(plan.authority_decisions)
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    identity = _resolve_machine_identity(args)
    _emit_identity_warnings(identity)
    machine = identity.canonical
    packages, scope = _collect_reconcile_packages(
        args,
        machine,
        identity.accepted,
    )
    resolved = _reconcile.resolve_union(
        packages,
        machine,
        identity.accepted,
    )
    findings = _validator.validate(resolved, machine)
    if args.json:
        print(json.dumps([f.__dict__ for f in findings], indent=2))
    else:
        print(f"validator [{scope}]")
        if not findings:
            print("  no findings")
        for f in findings:
            print(f"  [{f.level}] {f.code}: {f.message}")
    return 1 if _validator.has_errors(findings) else 0


def _cmd_installer_readiness(args: argparse.Namespace) -> int:
    from .installer_readiness import emit, evaluate

    identity = _resolve_machine_identity(args)
    _emit_identity_warnings(identity)
    reports = _layout.inspect_layouts(
        identity.canonical,
        accepted_machines=identity.accepted,
    )
    return emit(evaluate(reports))


def _cmd_installation_repair(args: argparse.Namespace) -> int:
    from .installation_repair_cli import command

    return command(args)


def _cmd_installation_configuration(args: argparse.Namespace) -> int:
    from .installation_configuration import command

    return command(args)


def _fmt_val(v: object) -> str:
    s = json.dumps(v) if not isinstance(v, str) else v
    return s if len(s) <= 80 else s[:77] + "..."


def _print_authority_decisions(decisions: list[dict[str, Any]]) -> None:
    for decision in decisions:
        identity = decision["identity"]
        if isinstance(identity, dict):
            key = ":".join(
                [str(identity.get("type", ""))] + [str(item) for item in identity.get("key", [])]
            )
            label = f"{key}.{identity.get('field', '')}"
        else:
            label = str(identity)
        selected = ", ".join(
            f"{item['source_repo']}:{item['package']}@{item['authority']}"
            for item in decision.get("selected", [])
        )
        superseded = ", ".join(
            f"{item['source_repo']}:{item['package']}@{item['authority']}"
            for item in decision.get("superseded", [])
        )
        print(f"  authority {decision['domain']} {label}: {selected} supersedes {superseded}")


def _cmd_restore(args: argparse.Namespace) -> int:
    identity = _resolve_machine_identity(args)
    _emit_identity_warnings(identity)
    machine = identity.canonical
    dry_run = not args.apply
    packages, scope = _collect_reconcile_packages(
        args,
        machine,
        identity.accepted,
    )
    resolved = _reconcile.resolve_union(
        packages,
        machine,
        identity.accepted,
    )
    findings = _validator.validate(resolved, machine)
    if _validator.has_errors(findings):
        print("restore refused: validator reported errors:", file=sys.stderr)
        for f in findings:
            if f.level == "error":
                print(f"  {f.code}: {f.message}", file=sys.stderr)
        return 1

    try:
        result = _reconcile.restore(
            packages,
            machine,
            dry_run=dry_run,
            only=args.only,
            maintenance_safe=args.maintenance_safe,
            accepted_machines=identity.accepted,
            git_config_plan_sha256=getattr(args, "git_config_plan_sha", None),
            resource_types=getattr(args, "resource_types", None),
        )
    except (_reconcile.RestoreValidationError, SurfaceStateError) as exc:
        print(f"restore refused: {exc}", file=sys.stderr)
        return 1
    if args.json:
        payload = _reconcile.restore_result_to_dict(result)
        payload["scope"] = scope
        payload["machine_raw"] = identity.raw
        payload["machine_aliases"] = list(identity.accepted)
        payload["machine_identity_warnings"] = list(identity.warnings)
        print(json.dumps(payload, indent=2))
        return 5 if result.deferred else 0 if result.ok else 2
    header = "DRY-RUN (preview only; re-run with --apply to make changes)" if dry_run else "APPLY"
    print(f"restore [{header}] for {machine} [{scope}]  (drift-key {result.plan.drift_key})")
    _print_authority_decisions(result.plan.authority_decisions)

    if not result.surface_results:
        print("  surfaces: none")
    for s in result.surface_results:
        if s.skipped_reason:
            print(f"  surface {s.surface}: skipped ({s.skipped_reason})")
        elif s.changed:
            verb = "would change" if s.dry_run else "changed"
            backup = f"  (backup {s.backup_path})" if s.backup_path else ""
            print(f"  surface {s.surface} [{s.file}]: {verb}{backup}")
            for ch in s.changes:  # what changes and why
                if ch.get("op") == "remove":
                    for item in ch["items"]:
                        print(f"      - {ch['key']}.{item}")
                elif "added" in ch:
                    for item in ch["added"]:
                        print(f"      + {ch.get('key', ch.get('location'))}: {_fmt_val(item)}")
                else:
                    before, after = _fmt_val(ch["before"]), _fmt_val(ch["after"])
                    print(f"      ~ {ch['key']}: {before} -> {after}")
        else:
            print(f"  surface {s.surface} [{s.file}]: up-to-date")

    if not result.resource_results:
        print("  resources: none")
    for r in result.resource_results:
        label = f"{r.type}:{r.id}"
        if r.change_plan:
            cli_git_config.print_plan(r.change_plan)
        if r.status == "error":
            print(f"  resource {label}: ERROR {r.detail}", file=sys.stderr)
            if r.changed:
                state = "planned changes" if r.dry_run else "changed before failure"
                print(f"      {state}", file=sys.stderr)
            if r.backup_path:
                print(f"      Recovery backup: {r.backup_path}", file=sys.stderr)
        elif r.blocked_reason:
            print(f"  resource {label}: BLOCKED ({r.blocked_reason})", file=sys.stderr)
            if r.detail:
                print(f"      {r.detail}", file=sys.stderr)
        elif r.deferred_reason:
            print(f"  resource {label}: deferred ({r.deferred_reason})")
            if r.detail:
                print(f"      {r.detail}")
            for cmd in r.commands:
                print(f"      $ {' '.join(cmd)}")
        elif r.skipped_reason:
            print(f"  resource {label}: skipped ({r.skipped_reason})")
        elif r.changed:
            verb = "would" if r.dry_run else "did"
            backup = f"  (backup {r.backup_path})" if r.backup_path else ""
            print(f"  resource {label}: {verb} {r.action}{backup}")
            if r.detail:
                print(f"      {r.detail}")
            for cmd in r.commands:
                print(f"      $ {' '.join(cmd)}")
        else:
            print(f"  resource {label}: up-to-date")

    if not result.module_results:
        print("  modules: none")
    # A dry-run *is* a preview, so surface each module's captured output by
    # default; for --apply keep it terse unless --verbose (or a failure).
    show_output = getattr(args, "verbose", False) or dry_run
    for module_result in result.module_results:
        if module_result.ran:
            status = "ok" if module_result.returncode == 0 else f"FAILED rc={module_result.returncode}"
            owner = (
                f"{module_result.source_repo}:{module_result.package}"
                if module_result.package else module_result.source_repo
            )
            print(
                f"  module {module_result.name} <- {owner}: {status} "
                f"[authority {module_result.authority}; {module_result.authority_mode}]"
            )
            if show_output and module_result.stdout_tail:
                for line in module_result.stdout_tail.rstrip().splitlines():
                    print(f"      {line}")
            if module_result.returncode not in (0, None) and module_result.stderr_tail:
                print(f"      {module_result.stderr_tail.strip().splitlines()[-1]}", file=sys.stderr)
        else:
            owner = (
                f"{module_result.source_repo}:{module_result.package}"
                if module_result.package else module_result.source_repo
            )
            print(
                f"  module {module_result.name} <- {owner}: skipped ({module_result.skipped_reason}) "
                f"[authority {module_result.authority}; {module_result.authority_mode}]"
            )
    return 5 if result.deferred else 0 if result.ok else 2


def _self_update_packages(
    machine: str,
    accepted_machines: tuple[str, ...] | None = None,
) -> list[RequirementPackage]:
    return (
        _collect_all_packages(machine, accepted_machines)
        if accepted_machines is not None
        else _collect_all_packages(machine)
    )


def _resolve_self_update_resources(
    args: argparse.Namespace,
) -> tuple[_identity.MachineIdentity, str, dict[str, object]] | None:
    identity = _resolve_machine_identity(args)
    _emit_identity_warnings(identity)
    machine = identity.canonical
    packages = _self_update_packages(machine, identity.accepted)
    resolved = _reconcile.resolve_union(packages, machine, identity.accepted)
    findings = _validator.validate(resolved, machine)
    if _validator.has_errors(findings):
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "validator reported errors",
                        "findings": [f.__dict__ for f in findings],
                    },
                    indent=2,
                )
            )
        else:
            print("self-update refused: validator reported errors:", file=sys.stderr)
            for finding in findings:
                if finding.level == "error":
                    print(f"  {finding.code}: {finding.message}", file=sys.stderr)
        return None
    resolved_resources, _ = _resources.resolve_resources(
        resolved,
        machine,
        _discover.current_platform(),
    )
    return (
        identity,
        machine,
        _self_update_state.selected_tiers_from_resolved(resolved_resources),
    )


def _selected_self_update_tiers(args: argparse.Namespace) -> list[str]:
    selected = getattr(args, "tier", None)
    if not selected:
        return sorted(_self_update_state.TIER_SPECS)
    return list(dict.fromkeys(selected))


def _cmd_self_update_run(args: argparse.Namespace) -> int:
    resolved_state = _resolve_self_update_resources(args)
    if resolved_state is None:
        return 1
    identity, machine, selected_resources = resolved_state
    resource = selected_resources.get(args.tier)
    result = _self_update.run_tier(
        args.tier,
        opted_in=_self_update_state.tier_enabled(resource),
        machine=machine,
        discovered_repos=(
            _discover.discover(
                machine,
                accepted_machines=identity.accepted,
            )
            if args.tier in (_self_update_state.SWEEP_TIER, _self_update_state.SSH_TIER)
            else None
        ),
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(_self_update.format_result(result))
    return 0 if result.ok else 2


def _cmd_self_update_install(args: argparse.Namespace) -> int:
    resolved_state = _resolve_self_update_resources(args)
    if resolved_state is None:
        return 1
    _identity, _machine, selected_resources = resolved_state
    results = []
    for tier in _selected_self_update_tiers(args):
        resource = selected_resources.get(tier)
        if not _self_update_state.tier_enabled(resource):
            results.append(
                ScheduledTaskReconcileResult(
                    tier=tier,
                    desired_state="absent",
                    status="skipped",
                    changed=False,
                    detail=f"tier {tier!r} is not opted in",
                )
            )
            continue
        results.append(
            _self_update.reconcile_scheduled_task(
                tier,
                desired_present=True,
                machine=_machine,
            )
        )
    if args.json:
        payload = {
            "ok": all(result.ok for result in results),
            "tiers": [r.to_dict() for r in results],
        }
        print(json.dumps(payload, indent=2))
    else:
        for result in results:
            print(f"{result.tier}: {result.status}")
            print(f"  {result.detail}")
    return 0 if all(result.ok or result.status == "skipped" for result in results) else 2


def _cmd_self_update_status(args: argparse.Namespace) -> int:
    resolved_state = _resolve_self_update_resources(args)
    if resolved_state is None:
        return 1
    _identity, _machine, selected_resources = resolved_state
    results = []
    for tier in _selected_self_update_tiers(args):
        resource = selected_resources.get(tier)
        results.append(
            _self_update.scheduled_task_status(
                tier,
                opted_in=_self_update_state.tier_enabled(resource),
                machine=_machine,
            )
        )
    if args.json:
        print(
            json.dumps(
                {"ok": True, "tiers": [result.to_dict() for result in results]},
                indent=2,
            )
        )
    else:
        for result in results:
            print(
                f"{result.tier}: opted-in={'yes' if result.opted_in else 'no'}; "
                f"registered={'yes' if result.registered else 'no'}; "
                f"matching={'yes' if result.matching else 'no'}"
            )
            print(f"  {result.detail}")
            if result.last_attempt:
                print(f"  last-attempt: {result.last_attempt}")
            if result.last_success:
                print(f"  last-success: {result.last_success}")
    return 0


def _cmd_self_update_uninstall(args: argparse.Namespace) -> int:
    machine = _resolve_machine_identity(args).canonical
    results = [
        _self_update.reconcile_scheduled_task(
            tier,
            desired_present=False,
            machine=machine,
        )
        for tier in _selected_self_update_tiers(args)
    ]
    if args.json:
        print(
            json.dumps(
                {
                    "ok": all(result.ok for result in results),
                    "tiers": [r.to_dict() for r in results],
                },
                indent=2,
            )
        )
    else:
        for result in results:
            print(f"{result.tier}: {result.status}")
            print(f"  {result.detail}")
    return 0 if all(result.ok or result.status == "skipped" for result in results) else 2


def _cmd_todo(args: argparse.Namespace) -> int:
    print(f"'{args.verb}' is delivered by the surfaces package (issue #4006)", file=sys.stderr)
    return 2


def _cmd_provision_playwright_cli(args: argparse.Namespace) -> int:
    result = _playwright_cli.provision_playwright_cli(apply=args.apply)
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
        return 0 if result.ok else 2

    label = "APPLY" if args.apply else "DRY-RUN"
    print(f"provision-playwright-cli [{label}] in {result.home}")
    for action in result.actions:
        print(f"  {action.status}: {' '.join(action.argv)}")
    if not result.actions and result.ok:
        print("  up-to-date")
    if result.error is not None:
        print(f"provision-playwright-cli failed: {result.error}", file=sys.stderr)
        for command in result.commands:
            print(
                f"  command (exit {command.returncode}): {' '.join(command.argv)}",
                file=sys.stderr,
            )
            if command.stdout_tail:
                print("  stdout:", file=sys.stderr)
                print(command.stdout_tail, file=sys.stderr)
            if command.stderr_tail:
                print("  stderr:", file=sys.stderr)
                print(command.stderr_tail, file=sys.stderr)
        return 2
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-machines", description=__doc__)
    parser.add_argument(
        "--version",
        action=_LazyVersionAction,
        help="show program's version number and exit",
    )
    sub = parser.add_subparsers(dest="command")

    def add(name: str, func: Callable[[argparse.Namespace], int]) -> argparse.ArgumentParser:
        p = sub.add_parser(name)
        p.add_argument("--machine", help="override the target machine name")
        p.add_argument("--json", action="store_true", help="emit JSON")
        p.set_defaults(func=func)
        return p

    add("version", _cmd_version)
    add("discover", _cmd_discover)
    from .cli_health import add_parser as add_health_parser
    from .cli_preferences import add_parser as add_preferences_parser

    add_health_parser(sub)
    add_preferences_parser(sub)
    doctor = add("doctor", _cmd_doctor)
    doctor.add_argument(
        "--repo",
        help="inspect one adopted repo name or directory (default: every adopted repo)",
    )
    migrate = sub.add_parser("migrate")
    migrate.add_argument("--json", action="store_true", help="emit JSON")
    migrate.set_defaults(func=_cmd_migrate)
    migrate.add_argument(
        "--repo",
        required=True,
        help="adopted repo name or directory to migrate",
    )
    migrate.add_argument(
        "--apply",
        action="store_true",
        help="perform the migration (default is a dry-run preview)",
    )

    def add_reconcile_scope(command: argparse.ArgumentParser) -> None:
        command.description = (
            "By default, use the adopted project and its directly required supplemental "
            "repository, or just the current Git repository if it is not an adopted "
            "project. Outside Git, use all projects."
        )
        scope = command.add_mutually_exclusive_group()
        scope.add_argument(
            "--repo",
            help="reconcile exactly one repository by registered name or path",
        )
        scope.add_argument(
            "--all-projects",
            action="store_true",
            help="reconcile all projects even from inside a Git repository",
        )

    plan = add("plan", _cmd_plan)
    add_reconcile_scope(plan)
    validate = add("validate", _cmd_validate)
    add_reconcile_scope(validate)
    add("installer-readiness", _cmd_installer_readiness)
    installation_repair = add("installation-repair", _cmd_installation_repair)
    installation_repair.add_argument("--project-root", type=Path, default=Path.cwd())
    repair_selection = installation_repair.add_mutually_exclusive_group()
    repair_selection.add_argument("--module", action="append", default=[])
    repair_selection.add_argument(
        "--required", action="store_true",
        help="select every required enabled owner module and its prerequisites",
    )
    installation_repair.add_argument("--apply", action="store_true")
    installation_repair.add_argument(
        "--refresh", action="store_true",
        help="on apply, run selected manifest installers even when readiness passes",
    )
    installation_repair.add_argument(
        "--caller-owned-readiness", action="store_true",
        help="read required modules inside the explicit caller's native containment",
    )
    installation_repair.add_argument("--expected-plan-digest")
    installation_repair.add_argument(
        "--confirm-restart", metavar="PENDING_DIGEST",
        help="operator attestation that every restart in the exact pending batch completed",
    )
    installation_repair.add_argument(
        "--confirm-cleanup", metavar="FENCE_DIGEST",
        help="operator attestation that all transient actions in the exact fence are retired; never stops processes",
    )
    installation_repair.add_argument("--readiness-timeout", type=float, default=15)
    installation_repair.add_argument("--installer-timeout", type=float, default=300)
    installation_configuration = add("installation-configuration", _cmd_installation_configuration)
    installation_configuration.add_argument("--project", required=True)
    installation_configuration.add_argument("--stream", action="store_true")
    installation_configuration.add_argument("--progress", action="store_true")
    installation_configuration.add_argument("--apply", action="store_true")
    installation_configuration.add_argument("--expected-plan-digest")
    restore = add("restore", _cmd_restore)
    add_reconcile_scope(restore)
    restore.add_argument(
        "--apply", action="store_true", help="make changes (default is a dry-run preview)"
    )
    restore.add_argument(
        "--git-config-plan-sha", type=cli_git_config.plan_sha,
        help="consent to the exact declared Git configuration preview",
    )
    restore.add_argument(
        "--only",
        action="append",
        metavar="NAME",
        help="restrict to named surfaces/modules (repeatable)",
    )
    restore.add_argument(
        "--maintenance-safe",
        action="store_true",
        help="limit resources to maintenance-safe declarations/pinned version realignment "
             "and modules to explicit maintenance_safe opt-ins (unless named by --only)",
    )
    restore.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="show each module's captured output (shown by default in a dry-run)",
    )
    cli_git_config.register(sub)
    cli_copilot.register(sub)
    self_update = sub.add_parser(
        "self-update",
        help="Run or manage unattended self-update tiers.",
    )
    self_update.add_argument("--machine", help="override the target machine name")
    self_update.add_argument("--json", action="store_true", help="emit JSON")
    self_update_sub = self_update.add_subparsers(dest="self_update_command")
    self_update_run = self_update_sub.add_parser(
        "run",
        help="Run one unattended self-update tier now.",
    )
    self_update_run.add_argument(
        "--tier",
        required=True,
        choices=sorted(_self_update_state.TIER_SPECS),
        help="the unattended self-update tier to run",
    )
    self_update_run.add_argument("--machine", help="override the target machine name")
    self_update_run.add_argument("--json", action="store_true", help="emit JSON")
    self_update_run.set_defaults(func=_cmd_self_update_run)
    for subcommand, func, help_text in (
        (
            "install",
            _cmd_self_update_install,
            "Register opted-in self-update Scheduled Tasks.",
        ),
        (
            "status",
            _cmd_self_update_status,
            "Inspect self-update opt-in and Scheduled Task state.",
        ),
        ("uninstall", _cmd_self_update_uninstall, "Remove self-update Scheduled Tasks."),
    ):
        current = self_update_sub.add_parser(subcommand, help=help_text)
        current.add_argument(
            "--tier",
            action="append",
            choices=sorted(_self_update_state.TIER_SPECS),
            help="restrict to one unattended self-update tier (repeatable)",
        )
        current.add_argument("--machine", help="override the target machine name")
        current.add_argument("--json", action="store_true", help="emit JSON")
        current.set_defaults(func=func)
    cli_fleet_update.register_parser(sub)
    cli_maintenance.register_parser(sub)
    killswitch_cli.register_parser(sub)
    pretool_killswitch.register_parser(sub)
    playwright = sub.add_parser("provision-playwright-cli")
    playwright.add_argument("--json", action="store_true", help="emit JSON")
    playwright_mode = playwright.add_mutually_exclusive_group()
    playwright_mode.add_argument(
        "--dry-run",
        dest="apply",
        action="store_false",
        help="query registry latest and preview required package or skill changes (default)",
    )
    playwright_mode.add_argument(
        "--apply",
        action="store_true",
        help="converge the latest package and bundled skill tree",
    )
    playwright.set_defaults(func=_cmd_provision_playwright_cli, apply=False)
    for verb in ("capture", "prune"):
        p = add(verb, _cmd_todo)
        p.set_defaults(verb=verb)
    from .cli_convergence import augment_machines_parser

    augment_machines_parser(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    from .cli_convergence import rewrite_legacy_argv, validate_dry_run_and_format_guards

    argv = rewrite_legacy_argv(argv)
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    guard_rc = validate_dry_run_and_format_guards(args)
    if guard_rc is not None:
        return guard_rc
    try:
        command = cast(Callable[[argparse.Namespace], int], args.func)
        return command(args)
    except ManifestError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"manifest error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
