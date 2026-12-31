"""Economical recorded ownership for one tracked PR-status selection."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, TextIO
import unicodedata

import yaml

from . import config as cfg, controller_lineage, execution_spaces, git_ops, providers, repos, tracking
from .claims_find_cli import canonical_authority
from .pr_ownership import OwnershipSnapshot, RecordKey, validate_ownership
from .pr_sweep import pr_identity

_READ_ERRORS = (OSError, ValueError, RuntimeError, TypeError, KeyError, yaml.YAMLError)


def _read_named_controller(
    machine: str, project: str, identity: str, config: cfg.Config,
) -> tracking.WorktreeRecord | None:
    # Mutation-oriented owner resolution can recover receiving metadata. Status
    # uses the existing read-only identity fence and named-record reader instead.
    if not execution_spaces.require_owner_identity(machine, config):
        return None
    record = controller_lineage._default_record_loader(project, identity)
    if record is None or (
        record.repo != project or record.worktree_id != identity
        or record.platform != config.platform or record.execution_machine != machine
    ):
        return None
    return record


def _pr_row(pr: tracking.PRRecord) -> dict[str, Any]:
    identity = pr_identity(pr.url)
    return {
        "provider": pr.provider, "repo": pr.repo, "number": pr.number,
        "url": pr.url, "branch": pr.branch, "state": pr.state,
        "authority": identity[0] if identity else None,
    }


def _refresh_routes(
    prs: list[tracking.PRRecord], config: cfg.Config, *, config_override: bool,
) -> list[dict[str, Any]]:
    identities = {
        (*identity[:2], pr.provider) if (identity := pr_identity(pr.url)) else (None, pr.repo, pr.provider)
        for pr in prs
    }
    if not identities:
        return []
    routes: list[dict[str, Any]] = []
    bindings: dict[str, tuple[str | None, str, str, str]] = {}
    registered: dict[str, list[tuple[str, str]]] = {}
    registry_error = ""
    if config_override or config.explicit_pr_target is not None:
        registry_error = "pr-sweep cannot reproduce the explicitly selected PR configuration"
    else:
        try:
            for entry in repos.list_repos(strict=True):
                slug = git_ops.slug_from_url(entry.remote)
                if slug:
                    registered.setdefault(slug.lower(), []).append((entry.name, slug))
        except _READ_ERRORS as failure:
            registry_error = f"Repository registry unavailable: {failure}"
    for authority, repo, recorded_provider in sorted(
        identities, key=lambda item: (item[0] or "", item[1], item[2]),
    ):
        route: dict[str, Any] = {
            "authority": authority, "repo": repo, "provider": recorded_provider, "status": "unavailable",
            "configured_authority": None, "command": None, "error": "",
        }
        routes.append(route)
        if not authority:
            route["error"] = "Recorded PR authority is unavailable"
            continue
        if repo not in bindings:
            configured_authority = None
            configured_provider = ""
            command_repo = ""
            error = registry_error
            if not error:
                matches = registered.get(repo.lower(), [])
                if not matches:
                    error = "No registered PR binding"
                elif len(matches) != 1:
                    error = "Ambiguous registered PR repository"
                elif matches[0][0] != config.repo_name:
                    error = "Foreign project qualification is deferred to an explicit repository sweep"
                else:
                    command_repo = matches[0][1]
            if not error:
                try:
                    binding = config.default_repo.pr
                    provider = providers.get_provider(binding.provider or "github")
                    configured_provider = provider.name
                    configured_authority = canonical_authority(
                        provider.authority_endpoint(binding.api_base or ""),
                    )
                    if not callable(getattr(provider, "list_open_pull_records", None)):
                        error = "Configured provider does not support repository PR inventories"
                except (*_READ_ERRORS, providers.ProviderError) as failure:
                    error = str(failure)
            bindings[repo] = configured_authority, configured_provider, command_repo, error
        configured_authority, configured_provider, command_repo, error = bindings[repo]
        route["configured_authority"] = configured_authority
        if error or configured_authority != authority:
            route["error"] = error or "Configured provider authority does not match this association"
        elif recorded_provider and recorded_provider != configured_provider:
            route["error"] = "Configured provider type does not match this association"
        else:
            route.update(status="configured", command=[
                "--project", config.repo_name, "pr-sweep", command_repo, "--json",
            ])
    return routes


def read_status(
    worktree_id: str, config: cfg.Config, *, config_override: bool = False,
) -> dict[str, Any]:
    """Read one record and its directly named local controllers, never a census."""
    result: dict[str, Any] = {
        "version": 1, "scope": "selected-record", "status": "unavailable",
        "checked_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "liveness": "not-observed", "binding": None, "source": None,
        "open_prs": None, "other_prs": None, "refresh_commands": [],
        "refresh_routes": [], "errors": [],
    }
    errors: list[str] = result["errors"]
    try:
        if not controller_lineage._safe_identity_token(worktree_id):
            raise ValueError("Invalid selected worktree identity")
        record = tracking.load_record(cfg.tracking_dir() / f"{worktree_id}.yaml")
        if record.worktree_id != worktree_id or record.repo != config.repo_name:
            raise ValueError("Selected record identity does not match the requested worktree")
    except _READ_ERRORS as error:
        errors.append(str(error))
        return result
    records: dict[RecordKey, tracking.WorktreeRecord] = {
        (record.repo, record.worktree_id): record,
    }
    resolved: dict[tuple[str, str, str], tracking.WorktreeRecord | None] = {}
    for relation in record.controllers:
        if relation.state != "active" or not relation.controller_ref:
            continue
        ref = tracking.parse_claim_ref(relation.controller_ref)
        if ref is None:
            continue
        key = (ref.machine or record.execution_machine, ref.project or record.repo, ref.worktree_id)
        if key in resolved:
            continue
        try:
            target = records.get((key[1], key[2]))
            if target is not record or key[0] != record.execution_machine:
                target = _read_named_controller(*key, config)
        except _READ_ERRORS as error:
            target = None
            errors.append(f"{relation.controller_ref}: {error}")
        resolved[key] = target
        if target is not None:
            records[(key[1], key[2])] = target

    snapshot = OwnershipSnapshot(
        records, lambda machine, project, identity: resolved.get((machine, project, identity)),
        local_machine=config.machine,
    )
    binding = snapshot.observe(record)
    findings = binding["controllers"]
    assert isinstance(findings, list)
    routes = _refresh_routes(record.prs, config, config_override=config_override)
    partial = bool(errors or record.controller_metadata_opaque or any(
        finding["binding_status"] == "unavailable" for finding in findings
    ) or any(route["status"] == "unavailable" for route in routes))
    prs = [_pr_row(pr) for pr in record.prs]
    result.update(
        status="partial" if partial else "ok",
        source={
            "project": record.repo, "worktree_id": record.worktree_id,
            "machine": record.execution_machine, "environment": record.platform,
        },
        binding=binding,
        open_prs=[pr for pr in prs if pr["state"] in ("open", "active")],
        other_prs=[pr for pr in prs if pr["state"] not in ("open", "active")],
        refresh_commands=[route["command"] for route in routes if route["command"] is not None],
        refresh_routes=routes,
    )
    return result


def print_human(message: str, *, file: TextIO | None = None) -> None:
    """Escape terminal controls without changing the underlying JSON values."""
    safe = "".join(
        character.encode("unicode_escape").decode("ascii")
        if unicodedata.category(character) in ("Cc", "Cf", "Cs", "Zl", "Zp")
        else character
        for character in message
    )
    print(safe, file=file)


def emit_binding(value: object, *, prefix: str = "  ") -> None:
    """Present the shared snapshot contract, including absent legacy evidence."""
    if value is None:
        print_human(prefix + "Ownership: not reported (unknown, not orphaned).")
        return
    try:
        validate_ownership(value)
    except ValueError:
        print_human(prefix + "Ownership: unavailable (unsupported or invalid evidence).")
        return
    assert isinstance(value, dict)
    print_human(
        f"{prefix}Recorded head: {value.get('bound_session_id') or '(none recorded)'}"
        f" [{value.get('bound_session_state') or 'unknown'}]; liveness: not observed"
    )
    if value.get("origin_session_id"):
        print_human(f"{prefix}Origin session: {value['origin_session_id']}")
    if value.get("claim_owner_ref"):
        print_human(f"{prefix}Recorded claim owner: {value['claim_owner_ref']}")
    if value["controller_metadata_opaque"]:
        print_human(prefix + "Controller metadata: incomplete; additional controllers may be unknown.")
    for finding in value["controllers"]:
        target = finding.get("controller_ref") or finding.get("controller_session_id") or "(unknown)"
        print_human(
            f"{prefix}Controller: {target} [{finding['binding_status']}; {finding['status']}]"
            f"; terminal: {finding.get('terminal_session_id') or '(unknown)'}"
            f"; recorded head: {finding.get('bound_session_id') or '(unknown)'}"
        )


def emit_status(result: dict[str, Any]) -> None:
    """Show all recorded open associations separately from active provider state."""
    print_human(f"  Ownership ({result['status']}; recorded, not a provider census):")
    source = result["source"]
    if source:
        print_human(
            f"    Source: {source['machine']}/{source['project']}/{source['worktree_id']}"
            f" [{source['environment']}]"
        )
    emit_binding(result["binding"], prefix="    ")
    for error in result["errors"]:
        print_human(f"    Unavailable: {error}")
    open_prs = result["open_prs"]
    if open_prs is not None:
        print_human(f"    Recorded open PRs ({len(open_prs)}):")
        for pr in open_prs:
            print_human(
                f"      {pr['url'] or '(URL unavailable)'}"
                f" [{pr['provider'] or 'unknown provider'}; {pr['state']}]"
                f" {pr['repo']} #{pr['number'] or '?'}"
            )
        pending = [pr for pr in result["other_prs"] if pr["state"] in ("", "creating")]
        if pending:
            print_human(f"    Unpublished/unknown-state associations: {len(pending)} (not counted as open).")
    for argv in result["refresh_commands"]:
        print_human("    Explicit full observation: " + " ".join(argv))
    for route in result["refresh_routes"]:
        if route["status"] == "unavailable":
            print_human(
                f"    Refresh unavailable for {route['authority'] or '(unknown authority)'}/{route['repo']}: "
                f"{route['error']}"
            )
