"""Economical recorded ownership for one tracked PR-status selection."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, TextIO
import unicodedata

import yaml

from . import config as cfg, controller_lineage, execution_spaces, tracking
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


def read_status(worktree_id: str, config: cfg.Config) -> dict[str, Any]:
    """Read one record and its directly named local controllers, never a census."""
    result: dict[str, Any] = {
        "version": 1, "scope": "selected-record", "status": "unavailable",
        "checked_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "liveness": "not-observed", "binding": None, "source": None,
        "open_prs": None, "other_prs": None, "refresh_commands": [], "errors": [],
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
    partial = bool(errors or record.controller_metadata_opaque or any(
        finding["binding_status"] == "unavailable" for finding in findings
    ))
    prs = [_pr_row(pr) for pr in record.prs]
    repositories = sorted({
        identity[1] for pr in record.prs if (identity := pr_identity(pr.url)) is not None
    })
    result.update(
        status="partial" if partial else "ok",
        source={
            "project": record.repo, "worktree_id": record.worktree_id,
            "machine": record.execution_machine, "environment": record.platform,
        },
        binding=binding,
        open_prs=[pr for pr in prs if pr["state"] in ("open", "active")],
        other_prs=[pr for pr in prs if pr["state"] not in ("open", "active")],
        refresh_commands=[["pr-sweep", repo, "--json"] for repo in repositories],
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
