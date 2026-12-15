"""Worktree-leased temporary local promoted-footprint deployment control.

Lets an active development worktree temporarily take control of a host's local
suite deployment under a time-bounded, renewable lease (<= 24 hours) tracked as
an outbound ``deploy-lease`` worktree claim:

- ``agent-worktrees deploy-lease status [--json]``
- ``agent-worktrees deploy-lease acquire [--staging-dir PATH] [--ttl-hours H]
  [--promote] [--source-checkout PATH] [--commit SHA] [--source-policy P]
  [--allow-dirty-worktree] [--update] [--update-cmd CMD] [--reason TEXT]
  [--force] [--json]``
- ``agent-worktrees deploy-lease renew [--ttl-hours H] [--reason TEXT] [--force] [--json]``
- ``agent-worktrees deploy-lease release [--reconverge] [--update-cmd CMD]
  [--prune-staging] [--force] [--json]``

The lease lives in ``~/.copilot-extensions/promoted-footprint-lease.json``,
leaving the host's standing ``promoted-footprint-override.json`` untouched.
Once released or expired, subsequent updates ignore the lease and automatically
reconverge onto the machine's standing install-source.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import secrets
import shutil
import time
from typing import Any

from plugin_resolve import (
    PROMOTED_DEFAULT_LEASE_TTL_SECONDS,
    PROMOTED_MAX_LEASE_TTL_SECONDS,
    PROMOTED_OVERRIDE_FILE_NAME,
    PromotedFootprintLease,
    PromotedLeaseError,
    PromotedOverrideError,
    configured_promoted_footprint_root,
    default_promoted_staging_dir,
    promoted_lease_lock,
    read_promoted_footprint_lease,
    remove_promoted_footprint_lease,
    restore_promoted_footprint_lease,
    validate_promoted_lease_ttl,
    write_promoted_footprint_lease,
)

from . import _deploy_lease_ops as _ops
from . import claim_history, claims_cli, claims_owner, config as cfg, output
from . import tracking, worktree_identity

DEPLOY_LEASE_CLAIM_KIND = "deploy-lease"
_CLAIM_REF_PREFIX = "deploy-lease:"


class DeployLeaseError(RuntimeError):
    """Raised when a deploy-lease operation cannot be safely completed."""


def default_suite_root() -> Path:
    return Path.home() / ".copilot-extensions"


def claim_ref_for_lease(lease_id: str) -> str:
    return f"{_CLAIM_REF_PREFIX}{lease_id}"


def _resolve_suite_root(args: argparse.Namespace) -> Path:
    raw = getattr(args, "suite_root", None)
    if isinstance(raw, str) and raw.strip():
        return Path(raw).expanduser().resolve()
    return default_suite_root()


def _resolve_worktree_context(
    args: argparse.Namespace,
) -> tuple[str, Path, tracking.WorktreeRecord, str]:
    """Return ``(worktree_id, record_path, record, qualified_owner_ref)``."""
    config = cfg.load_config()
    explicit = getattr(args, "worktree", None)
    wt_id = worktree_identity._infer_worktree_id(explicit, config)
    if not wt_id:
        raise DeployLeaseError("Cannot infer owning worktree id from cwd; pass --worktree <id>")
    rec_path = cfg.tracking_dir() / f"{wt_id}.yaml"
    if not rec_path.is_file():
        raise DeployLeaseError(f"Worktree record not found for {wt_id!r} ({rec_path})")
    record = tracking.load_record(rec_path)
    owner_ref = tracking.format_claim_ref(
        record.execution_machine,
        record.repo,
        record.worktree_id,
    )
    return wt_id, rec_path, record, owner_ref


def _owner_matches(lease: PromotedFootprintLease, owner_ref: str, worktree_id: str) -> bool:
    if lease.owner_ref == owner_ref:
        return True
    base_lease_owner = lease.owner_ref.split("#", 1)[0]
    base_caller = owner_ref.split("#", 1)[0]
    return base_lease_owner == base_caller and lease.worktree_id == worktree_id


def _standing_fallback_summary(suite_root: Path) -> dict[str, Any]:
    override_file = suite_root / PROMOTED_OVERRIDE_FILE_NAME
    if override_file.is_file():
        try:
            raw = json.loads(override_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("path"), str):
                return {"kind": "override-file", "path": raw["path"]}
        except (OSError, ValueError):
            return {"kind": "override-file-invalid", "path": str(override_file)}
    return {"kind": "default-main", "path": None}


def _journal_lease_claim(wt_id: str, rec_path: Path, lease: PromotedFootprintLease) -> dict[str, Any]:
    note = f"local deploy lease until {lease.expires_at} -> {lease.path}"
    if lease.reason:
        note = f"{note} ({lease.reason})"
    result = claims_cli._dispatch_claim(
        "claim_add",
        {
            "worktree_id": wt_id,
            "yaml_path": str(rec_path),
            "kind": DEPLOY_LEASE_CLAIM_KIND,
            "ref": claim_ref_for_lease(lease.lease_id),
            "note": note,
            "session_id": claim_history.current_session_id(),
        },
    )
    if result.get("error"):
        raise DeployLeaseError(
            f"Failed to journal {DEPLOY_LEASE_CLAIM_KIND} claim on {wt_id}: {result.get('message') or result['error']}"
        )
    return result


def _snapshot_live_lease_claims(rec_path: Path) -> list[str]:
    """Return currently live ``deploy-lease`` claim refs recorded on ``rec_path``."""
    if not rec_path.is_file():
        return []
    record = tracking.load_record(rec_path)
    return [c.ref for c in record.resources if c.kind == DEPLOY_LEASE_CLAIM_KIND and c.is_live]


def _release_specific_claim_refs(
    wt_id: str, rec_path: Path, refs: list[str], *, strict: bool = False,
) -> list[str]:
    """Release only the explicitly listed claim ``refs`` on ``wt_id``.

    Treats ``not_found`` as idempotent. When ``strict=True``, raises
    :class:`DeployLeaseError` on any other claim-release refusal (such as a busy
    record or reserved handoff) rather than silently reporting success.
    """
    if not rec_path.is_file() or not refs:
        return []
    released: list[str] = []
    seen: set[str] = set()
    for ref in refs:
        if ref in seen:
            continue
        seen.add(ref)
        res = claims_cli._dispatch_claim(
            "claim_release",
            {
                "worktree_id": wt_id,
                "yaml_path": str(rec_path),
                "ref": ref,
                "remove": False,
                "session_id": claim_history.current_session_id(),
            },
        )
        err = res.get("error")
        if not err:
            released.append(ref)
        elif err == "not_found":
            continue
        elif strict:
            raise DeployLeaseError(
                f"Failed to settle {DEPLOY_LEASE_CLAIM_KIND} claim {ref} on {wt_id}: "
                f"{res.get('message') or err}"
            )
    return released


def _confirm_lease_still_owned_after_journal(
    suite_root: Path,
    *,
    wt_id: str,
    rec_path: Path,
    published: PromotedFootprintLease,
) -> None:
    """After journaling outside the lock, verify ``published`` is still the exact live revision.

    Settles this claim only when its ``lease_id`` is no longer active (released or replaced
    by a different ID). When a newer revision of the *same* ``lease_id`` superseded this
    attempt, keeps the shared claim intact while failing this stale attempt.
    """
    with promoted_lease_lock(suite_root):
        current = read_promoted_footprint_lease(suite_root)
    if current is None or current.lease_id != published.lease_id:
        _release_specific_claim_refs(wt_id, rec_path, [claim_ref_for_lease(published.lease_id)], strict=True)
        raise DeployLeaseError(
            f"Deploy lease {published.lease_id} was released or superseded before claim journaling completed"
        )
    if current != published or current.is_expired():
        if current.is_expired():
            _release_specific_claim_refs(wt_id, rec_path, [claim_ref_for_lease(published.lease_id)], strict=True)
        raise DeployLeaseError(
            f"Deploy lease {published.lease_id} was superseded by a newer revision or expired before claim journaling completed"
        )


def _rollback_lease_write(
    suite_root: Path,
    *,
    published: PromotedFootprintLease,
    prior: PromotedFootprintLease | None,
) -> None:
    """Revision-guarded rollback: only undo if ``published`` is still the exact live file."""
    try:
        with promoted_lease_lock(suite_root):
            current = read_promoted_footprint_lease(suite_root)
            if current != published:
                return
            if prior is not None and not prior.is_expired() and prior.remaining_seconds() > 1.0:
                restore_promoted_footprint_lease(prior, root=suite_root)
            else:
                remove_promoted_footprint_lease(suite_root, expected_lease_id=published.lease_id)
    except Exception:
        pass


def _release_lease_claims_on_record(
    wt_id: str,
    rec_path: Path,
    *,
    lease_id: str | None = None,
) -> list[str]:
    """Release matching active ``deploy-lease`` claims on ``wt_id``; returns released refs."""
    if lease_id is not None:
        return _release_specific_claim_refs(wt_id, rec_path, [claim_ref_for_lease(lease_id)])
    return _release_specific_claim_refs(wt_id, rec_path, _snapshot_live_lease_claims(rec_path))


def _best_effort_release_displaced_claim(prior: PromotedFootprintLease) -> list[str]:
    """Best-effort release of a displaced holder's local ``deploy-lease`` claim on ``--force``."""
    ref = claim_ref_for_lease(prior.lease_id)
    released: list[str] = []
    try:
        owners = claims_owner.find_claim_owners(DEPLOY_LEASE_CLAIM_KIND, ref)
    except Exception:
        return released
    for entry in owners:
        project = entry.get("project")
        wt_id = entry.get("worktree_id")
        if not project or not wt_id:
            continue
        rec_path = cfg.project_dir(project) / "worktrees" / f"{wt_id}.yaml"
        if rec_path.is_file():
            try:
                released.extend(_release_lease_claims_on_record(wt_id, rec_path, lease_id=prior.lease_id))
            except Exception:
                pass
    return released


def _resolve_git_head(checkout: Path) -> str:
    return _ops.resolve_git_head(checkout, DeployLeaseError)


def _resolve_producer_checkout(explicit: str | None, worktree_path: str | None) -> Path:
    return _ops.resolve_producer_checkout(explicit, worktree_path, DeployLeaseError)


def _build_local_promotion_cmd(
    *, source_checkout: Path, staging_dir: Path, commit: str, source_policy: str, uv: str | None = None,
) -> list[str]:
    return _ops.build_local_promotion_cmd(
        source_checkout=source_checkout,
        staging_dir=staging_dir,
        commit=commit,
        source_policy=source_policy,
        uv=uv,
        error_type=DeployLeaseError,
    )


def _run_local_promotion(
    *, source_checkout: Path, staging_dir: Path, commit: str, source_policy: str, uv: str | None = None,
) -> dict[str, Any]:
    return _ops.run_local_promotion(
        source_checkout=source_checkout,
        staging_dir=staging_dir,
        commit=commit,
        source_policy=source_policy,
        uv=uv,
        error_type=DeployLeaseError,
    )


def _run_update_and_overlays(
    *,
    update_cmd: str | None,
    suite_root: Path,
    refresh_overlays: bool = True,
    expected_lease: PromotedFootprintLease | None = None,
    clear_override_env: bool = False,
) -> dict[str, Any]:
    return _ops.run_update_and_overlays(
        update_cmd=update_cmd,
        suite_root=suite_root,
        refresh_overlays=refresh_overlays,
        expected_lease=expected_lease,
        clear_override_env=clear_override_env,
        error_type=DeployLeaseError,
    )


def _load_footprint_liveness_modules() -> tuple[Any, Any] | None:
    return _ops.load_footprint_liveness_modules()


def _safe_prune_staging_dir(staging_dir: Path, suite_root: Path) -> dict[str, Any]:
    return _ops.safe_prune_staging_dir(staging_dir, suite_root, loader=_load_footprint_liveness_modules)


def _status_payload(suite_root: Path, *, now: float | None = None) -> dict[str, Any]:
    current = time.time() if now is None else float(now)
    lease = read_promoted_footprint_lease(suite_root)
    standing = _standing_fallback_summary(suite_root)
    effective_root = configured_promoted_footprint_root(root=suite_root)
    if lease is None:
        return {
            "ok": True,
            "state": "none",
            "active": False,
            "lease": None,
            "standing_fallback": standing,
            "effective_root": str(effective_root) if effective_root is not None else None,
        }
    expired = lease.is_expired(now=current)
    return {
        "ok": True,
        "state": "expired" if expired else "active",
        "active": not expired,
        "remaining_seconds": round(lease.remaining_seconds(now=current), 1),
        "lease": lease.to_dict(),
        "standing_fallback": standing,
        "effective_root": str(effective_root) if effective_root is not None else None,
    }


def _cmd_status(args: argparse.Namespace) -> int:
    suite_root = _resolve_suite_root(args)
    payload = _status_payload(suite_root)
    if getattr(args, "json", False):
        print(json.dumps(payload, sort_keys=True))
    else:
        if payload["active"]:
            lease = payload["lease"]
            output.ok(
                f"Active deploy lease {lease['lease_id']} held by {lease['owner_ref']} "
                f"(expires {lease['expires_at']}, {payload['remaining_seconds']}s left) -> {lease['path']}"
            )
        elif payload["state"] == "expired":
            lease = payload["lease"]
            output.warn(
                f"Expired deploy lease {lease['lease_id']} from {lease['owner_ref']} "
                f"(expired {lease['expires_at']}); effective source falls back to "
                f"{payload['standing_fallback']['kind']}"
            )
        else:
            output.info(
                f"No deploy lease active; standing install-source: {payload['standing_fallback']['kind']}"
                + (
                    f" ({payload['standing_fallback']['path']})"
                    if payload["standing_fallback"].get("path")
                    else ""
                )
            )
    return 0


def _cmd_acquire(args: argparse.Namespace) -> int:
    suite_root = _resolve_suite_root(args)
    ttl_hours = getattr(args, "ttl_hours", None)
    ttl_seconds = (
        PROMOTED_DEFAULT_LEASE_TTL_SECONDS
        if ttl_hours is None
        else float(ttl_hours) * 3600.0
    )
    validate_promoted_lease_ttl(ttl_seconds)

    wt_id, rec_path, record, owner_ref = _resolve_worktree_context(args)
    reason = getattr(args, "reason", None)
    force = bool(getattr(args, "force", False))
    dry_run = bool(getattr(args, "dry_run", False))
    do_promote = bool(getattr(args, "promote", False)) or bool(getattr(args, "source_checkout", None))
    raw_staging = getattr(args, "staging_dir", None)
    if raw_staging:
        staging_dir = Path(raw_staging).expanduser().resolve()
    elif do_promote:
        # Allocate a fresh immutable staging slot per promotion so prior active footprints
        # remain untouched for running sessions and clean rollback.
        staging_dir = default_promoted_staging_dir(f"{wt_id}-{secrets.token_hex(4)}", root=suite_root)
    else:
        staging_dir = default_promoted_staging_dir(wt_id, root=suite_root)
    standing_root = _ops.read_standing_override_path(suite_root)
    if standing_root is not None and _ops.paths_overlap(staging_dir, standing_root):
        raise DeployLeaseError(
            f"Staging directory {staging_dir} overlaps the host's standing override ({standing_root}); "
            "use an isolated alternate folder so release/expiry restores the standing source"
        )
    if do_promote and (staging_dir.exists() or staging_dir.is_symlink()):
        raise DeployLeaseError(
            f"Staging directory {staging_dir} already exists; pass a fresh --staging-dir "
            "or omit --staging-dir so each promotion publishes to an immutable slot"
        )
    source_commit: str | None = getattr(args, "commit", None)
    if source_commit is not None and not do_promote:
        raise DeployLeaseError(
            "--commit is only valid with --promote or --source-checkout; "
            "without promotion, the lease records the validated staging manifest's source_commit"
        )
    promotion_result: dict[str, Any] | None = None

    # Pre-check exclusivity before an expensive promotion build.
    existing_pre = read_promoted_footprint_lease(suite_root)
    if (
        existing_pre is not None
        and not existing_pre.is_expired()
        and not _owner_matches(existing_pre, owner_ref, wt_id)
        and not force
    ):
        raise DeployLeaseError(
            f"Deploy lease is already held by {existing_pre.owner_ref} "
            f"(lease_id={existing_pre.lease_id}, expires {existing_pre.expires_at}); "
            "wait for release/expiry or pass --force to take over"
        )

    planned_promote_cmd: list[str] | None = None
    src_checkout: Path | None = None
    if do_promote:
        src_checkout = _resolve_producer_checkout(getattr(args, "source_checkout", None), record.worktree_path)
        if not source_commit:
            source_commit = _resolve_git_head(src_checkout)
        planned_promote_cmd = _build_local_promotion_cmd(
            source_checkout=src_checkout,
            staging_dir=staging_dir,
            commit=source_commit,
            source_policy=getattr(args, "source_policy", "seasoned-public"),
            uv=getattr(args, "uv", None),
        )

    update_cmd = getattr(args, "update_cmd", None)
    if getattr(args, "update", False) and not update_cmd:
        update_cmd = f"{record.repo} update" if shutil.which(record.repo) else "worktree-manager update"

    if dry_run:
        if not do_promote:
            validated_pre = _ops.validate_complete_promoted_footprint(staging_dir, error_type=DeployLeaseError)
            if source_commit is None:
                source_commit = validated_pre.source_commit
        plan = {
            "ok": True,
            "dry_run": True,
            "action": "dry_run",
            "planned_action": (
                "renew"
                if (existing_pre is not None and not existing_pre.is_expired() and _owner_matches(existing_pre, owner_ref, wt_id))
                else "acquire"
            ),
            "owner_ref": owner_ref,
            "worktree_id": wt_id,
            "staging_dir": str(staging_dir),
            "ttl_seconds": ttl_seconds,
            "source_commit": source_commit,
            "claim_kind": DEPLOY_LEASE_CLAIM_KIND,
            "would_supersede": (
                {"lease_id": existing_pre.lease_id, "owner_ref": existing_pre.owner_ref, "was_expired": existing_pre.is_expired()}
                if existing_pre is not None and not _owner_matches(existing_pre, owner_ref, wt_id)
                else None
            ),
            "planned_promote_cmd": planned_promote_cmd,
            "planned_update_cmd": update_cmd,
            "planned_refresh_overlays": bool(update_cmd or getattr(args, "refresh_overlays", False)),
        }
        if getattr(args, "json", False):
            print(json.dumps(plan, sort_keys=True))
        else:
            output.info(f"[dry-run] Would {plan['planned_action']} deploy lease for {owner_ref} -> {staging_dir} ({ttl_seconds / 3600:g}h)")
        return 0

    build_dir: Path | None = None
    if do_promote and src_checkout is not None and source_commit is not None:
        if _ops.paths_overlap(staging_dir, src_checkout):
            raise DeployLeaseError(
                f"Staging directory {staging_dir} overlaps source checkout {src_checkout}; "
                "choose an isolated staging directory"
            )
        # Build into an isolated per-attempt sibling outside the lease lock so a rejected
        # caller can never overwrite an incumbent worktree's active staging directory.
        staging_dir.parent.mkdir(parents=True, exist_ok=True)
        build_dir = staging_dir.parent / f".{staging_dir.name}.build-{secrets.token_hex(6)}"
        try:
            promotion_result = _run_local_promotion(
                source_checkout=src_checkout,
                staging_dir=build_dir,
                commit=source_commit,
                source_policy=getattr(args, "source_policy", "seasoned-public"),
                uv=getattr(args, "uv", None),
            )
            _ops.validate_complete_promoted_footprint(build_dir, error_type=DeployLeaseError)
        except Exception:
            if build_dir.exists():
                shutil.rmtree(build_dir, ignore_errors=True)
            raise

    displaced_prior: PromotedFootprintLease | None = None
    expired_self_lease_id: str | None = None
    prior_for_rollback: PromotedFootprintLease | None = None
    # Admit ownership, install any staged build into a fresh immutable slot, validate
    # staging_dir, AND publish the lease inside the same promoted_lease_lock critical section.
    try:
        with promoted_lease_lock(suite_root):
            prior = read_promoted_footprint_lease(suite_root)
            prior_for_rollback = prior
            same_owner = prior is not None and _owner_matches(prior, owner_ref, wt_id)
            if prior is not None and not prior.is_expired() and not same_owner and not force:
                raise DeployLeaseError(
                    f"Deploy lease is already held by {prior.owner_ref} "
                    f"(lease_id={prior.lease_id}, expires {prior.expires_at}); pass --force to take over"
                )
            if build_dir is not None:
                _ops.publish_staged_build(
                    build_dir,
                    staging_dir,
                    source_checkout=src_checkout,
                    error_type=DeployLeaseError,
                )
                build_dir = None
            validated = _ops.validate_complete_promoted_footprint(staging_dir, error_type=DeployLeaseError)
            if source_commit is None:
                source_commit = validated.source_commit
            if prior is not None and same_owner and prior.is_expired():
                expired_self_lease_id = prior.lease_id
            if prior is not None and not same_owner:
                displaced_prior = prior
            reuse_id = prior.lease_id if (same_owner and prior is not None and not prior.is_expired()) else None
            reuse_acquired = prior.acquired_at if reuse_id is not None and prior is not None else None
            lease = write_promoted_footprint_lease(
                path=validated.footprint_root,
                owner_ref=owner_ref,
                worktree_id=wt_id,
                ttl_seconds=ttl_seconds,
                root=suite_root,
                lease_id=reuse_id,
                acquired_at=reuse_acquired,
                worktree_path=record.worktree_path or None,
                source_commit=source_commit,
                reason=reason,
            )
    finally:
        if build_dir is not None and build_dir.exists():
            shutil.rmtree(build_dir, ignore_errors=True)

    try:
        _journal_lease_claim(wt_id, rec_path, lease)
    except Exception:
        _rollback_lease_write(suite_root, published=lease, prior=prior_for_rollback)
        raise

    _confirm_lease_still_owned_after_journal(
        suite_root, wt_id=wt_id, rec_path=rec_path, published=lease,
    )

    # Only settle displaced or expired prior claims AFTER replacement claim journaling succeeded,
    # and outside the file lock.
    superseded: dict[str, Any] | None = None
    if displaced_prior is not None:
        displaced_refs = _best_effort_release_displaced_claim(displaced_prior)
        superseded = {
            "lease_id": displaced_prior.lease_id,
            "owner_ref": displaced_prior.owner_ref,
            "was_expired": displaced_prior.is_expired(),
            "released_claims": displaced_refs,
        }
    if expired_self_lease_id is not None:
        _release_specific_claim_refs(wt_id, rec_path, [claim_ref_for_lease(expired_self_lease_id)])

    post_update: dict[str, Any] = {}
    if update_cmd or getattr(args, "refresh_overlays", False):
        post_update = _run_update_and_overlays(
            update_cmd=update_cmd,
            suite_root=suite_root,
            refresh_overlays=True,
            expected_lease=lease,
        )

    payload: dict[str, Any] = {
        "ok": True,
        "action": "renewed" if reuse_id is not None else "acquired",
        "claim_kind": DEPLOY_LEASE_CLAIM_KIND,
        "claim_ref": claim_ref_for_lease(lease.lease_id),
        "lease": lease.to_dict(),
        "marketplace_dir": str(validated.marketplace_dir),
        **({"promotion": promotion_result} if promotion_result is not None else {}),
        **({"superseded": superseded} if superseded is not None else {}),
        **post_update,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, sort_keys=True))
    else:
        output.ok(
            f"Deploy lease {payload['action']} ({lease.lease_id}) for {owner_ref} "
            f"until {lease.expires_at} -> {lease.path}"
        )
    return 0


def _cmd_renew(args: argparse.Namespace) -> int:
    suite_root = _resolve_suite_root(args)
    ttl_hours = getattr(args, "ttl_hours", None)
    ttl_seconds = (
        PROMOTED_DEFAULT_LEASE_TTL_SECONDS
        if ttl_hours is None
        else float(ttl_hours) * 3600.0
    )
    validate_promoted_lease_ttl(ttl_seconds)

    wt_id, rec_path, record, owner_ref = _resolve_worktree_context(args)
    force = bool(getattr(args, "force", False))
    dry_run = bool(getattr(args, "dry_run", False))
    reason = getattr(args, "reason", None)

    if dry_run:
        prior = read_promoted_footprint_lease(suite_root)
        if prior is None:
            raise DeployLeaseError("No deploy lease exists to renew; run `deploy-lease acquire` first")
        if prior.is_expired():
            raise DeployLeaseError(
                f"Deploy lease {prior.lease_id} already expired at {prior.expires_at}; "
                "run `deploy-lease acquire` to establish a new lease"
            )
        same_owner = _owner_matches(prior, owner_ref, wt_id)
        if not same_owner and not force:
            raise DeployLeaseError(
                f"Deploy lease {prior.lease_id} is held by {prior.owner_ref}, not {owner_ref}"
            )
        _ops.validate_complete_promoted_footprint(prior.path, error_type=DeployLeaseError)
        plan = {
            "ok": True,
            "dry_run": True,
            "action": "dry_run",
            "planned_action": "takeover_renew" if not same_owner else "renew",
            "lease_id": prior.lease_id,
            "owner_ref": owner_ref,
            "staging_dir": str(prior.path),
            "ttl_seconds": ttl_seconds,
            "would_supersede": (
                {"lease_id": prior.lease_id, "owner_ref": prior.owner_ref}
                if not same_owner
                else None
            ),
        }
        if getattr(args, "json", False):
            print(json.dumps(plan, sort_keys=True))
        else:
            output.info(f"[dry-run] Would renew deploy lease {prior.lease_id} for {owner_ref} ({ttl_seconds / 3600:g}h)")
        return 0

    displaced_prior: PromotedFootprintLease | None = None
    with promoted_lease_lock(suite_root):
        prior = read_promoted_footprint_lease(suite_root)
        if prior is None:
            raise DeployLeaseError("No deploy lease exists to renew; run `deploy-lease acquire` first")
        if prior.is_expired():
            raise DeployLeaseError(
                f"Deploy lease {prior.lease_id} already expired at {prior.expires_at}; "
                "run `deploy-lease acquire` to establish a new lease"
            )
        same_owner = _owner_matches(prior, owner_ref, wt_id)
        if not same_owner and not force:
            raise DeployLeaseError(
                f"Deploy lease {prior.lease_id} is held by {prior.owner_ref}, not {owner_ref}"
            )
        _ops.validate_complete_promoted_footprint(prior.path, error_type=DeployLeaseError)
        if not same_owner:
            displaced_prior = prior
        renewed = write_promoted_footprint_lease(
            path=prior.path,
            owner_ref=owner_ref if not same_owner else prior.owner_ref,
            worktree_id=wt_id if not same_owner else prior.worktree_id,
            ttl_seconds=ttl_seconds,
            root=suite_root,
            # Mint a fresh lease_id on forced ownership transfer so old and new claims stay distinct.
            lease_id=prior.lease_id if same_owner else None,
            acquired_at=prior.acquired_at if same_owner else None,
            worktree_path=(record.worktree_path or None) if not same_owner else prior.worktree_path,
            source_commit=prior.source_commit,
            reason=reason if reason is not None else prior.reason,
        )

    try:
        _journal_lease_claim(wt_id, rec_path, renewed)
    except Exception:
        _rollback_lease_write(suite_root, published=renewed, prior=prior)
        raise

    _confirm_lease_still_owned_after_journal(
        suite_root, wt_id=wt_id, rec_path=rec_path, published=renewed,
    )

    superseded: dict[str, Any] | None = None
    if displaced_prior is not None:
        displaced_refs = _best_effort_release_displaced_claim(displaced_prior)
        superseded = {
            "lease_id": displaced_prior.lease_id,
            "owner_ref": displaced_prior.owner_ref,
            "released_claims": displaced_refs,
        }

    payload: dict[str, Any] = {
        "ok": True,
        "action": "renewed",
        "claim_ref": claim_ref_for_lease(renewed.lease_id),
        "lease": renewed.to_dict(),
        **({"superseded": superseded} if superseded is not None else {}),
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, sort_keys=True))
    else:
        output.ok(f"Renewed deploy lease {renewed.lease_id} until {renewed.expires_at}")
    return 0


def _cmd_release(args: argparse.Namespace) -> int:
    suite_root = _resolve_suite_root(args)
    wt_id, rec_path, record, owner_ref = _resolve_worktree_context(args)
    force = bool(getattr(args, "force", False))
    dry_run = bool(getattr(args, "dry_run", False))

    update_cmd = getattr(args, "update_cmd", None)
    if getattr(args, "reconverge", False) and not update_cmd:
        update_cmd = f"{record.repo} update" if shutil.which(record.repo) else "worktree-manager update"

    # Snapshot caller's existing live deploy-lease claim refs BEFORE unlinking so a concurrent
    # acquisition by another session of this worktree after the lock drops is never wiped.
    snapshotted_claims = _snapshot_live_lease_claims(rec_path)

    if dry_run:
        prior = read_promoted_footprint_lease(suite_root)
        if prior is not None:
            same_owner = _owner_matches(prior, owner_ref, wt_id)
            if not same_owner and not prior.is_expired() and not force:
                raise DeployLeaseError(
                    f"Deploy lease {prior.lease_id} is held by {prior.owner_ref}, not {owner_ref}; "
                    "pass --force to release another worktree's active lease"
                )
        plan = {
            "ok": True,
            "dry_run": True,
            "action": "dry_run",
            "planned_action": "release" if (prior is not None or snapshotted_claims) else "noop",
            "would_remove_lease": prior is not None,
            "would_release_claims": (
                sorted(set(snapshotted_claims) | ({claim_ref_for_lease(prior.lease_id)} if (prior is not None and _owner_matches(prior, owner_ref, wt_id)) else set()))
            ),
            "planned_update_cmd": update_cmd,
            "planned_refresh_overlays": bool(update_cmd or getattr(args, "reconverge", False)),
            "planned_prune_staging": str(prior.path) if (getattr(args, "prune_staging", False) and prior is not None) else None,
            "standing_fallback": _standing_fallback_summary(suite_root),
        }
        if getattr(args, "json", False):
            print(json.dumps(plan, sort_keys=True))
        else:
            output.info(f"[dry-run] Would {plan['planned_action']} deploy lease for {owner_ref}")
        return 0

    removed = False
    released_lease: PromotedFootprintLease | None = None
    refs_to_release_on_caller: list[str] = []

    with promoted_lease_lock(suite_root):
        prior = read_promoted_footprint_lease(suite_root)
        if prior is not None:
            same_owner = _owner_matches(prior, owner_ref, wt_id)
            if not same_owner and not prior.is_expired() and not force:
                raise DeployLeaseError(
                    f"Deploy lease {prior.lease_id} is held by {prior.owner_ref}, not {owner_ref}; "
                    "pass --force to release another worktree's active lease"
                )
            removed = remove_promoted_footprint_lease(suite_root, expected_lease_id=prior.lease_id)
            released_lease = prior
            if same_owner:
                refs_to_release_on_caller = list(dict.fromkeys([*snapshotted_claims, claim_ref_for_lease(prior.lease_id)]))
            else:
                refs_to_release_on_caller = list(snapshotted_claims)
        else:
            # No lease file existed under lock -> all snapshotted caller claims are stale and safe to settle.
            refs_to_release_on_caller = list(snapshotted_claims)

    released_claims = _release_specific_claim_refs(
        wt_id, rec_path, refs_to_release_on_caller, strict=True,
    )
    if released_lease is not None and not _owner_matches(released_lease, owner_ref, wt_id):
        released_claims.extend(_best_effort_release_displaced_claim(released_lease))

    post_reconverge: dict[str, Any] = {}
    if update_cmd or getattr(args, "reconverge", False):
        post_reconverge = _run_update_and_overlays(
            update_cmd=update_cmd,
            suite_root=suite_root,
            refresh_overlays=True,
            clear_override_env=True,
        )

    prune_info: dict[str, Any] | None = None
    if getattr(args, "prune_staging", False) and released_lease is not None:
        prune_info = _safe_prune_staging_dir(released_lease.path, suite_root)

    payload: dict[str, Any] = {
        "ok": True,
        "action": "released" if (removed or released_claims) else "noop",
        "lease_removed": removed,
        "released_claims": released_claims,
        "standing_fallback": _standing_fallback_summary(suite_root),
        **({"lease": released_lease.to_dict()} if released_lease is not None else {}),
        **({"staging_prune": prune_info} if prune_info is not None else {}),
        **post_reconverge,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, sort_keys=True))
    else:
        output.ok(
            f"Deploy lease {payload['action']}; standing fallback: "
            f"{payload['standing_fallback']['kind']}"
        )
    return 0


def add_parsers(sub: Any) -> None:
    """Register the ``deploy-lease`` subcommand group on ``sub``."""
    sp = sub.add_parser(
        "deploy-lease",
        help="Manage temporary worktree-leased local promoted-footprint deployment overrides (<= 24h)",
        allow_abbrev=False,
    )
    sp.add_argument("--suite-root", default=None, help=argparse.SUPPRESS)
    sub_cmd = sp.add_subparsers(dest="deploy_lease_action", metavar="ACTION")

    p_status = sub_cmd.add_parser("status", help="Show active or expired deploy lease status")
    p_status.add_argument("--suite-root", default=None, help=argparse.SUPPRESS)
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")

    p_acq = sub_cmd.add_parser("acquire", help="Acquire (or update) this worktree's temporary deploy lease")
    p_acq.add_argument("--worktree", default=None, help="Owning worktree id (default: infer from cwd)")
    p_acq.add_argument("--staging-dir", default=None, help="Alternate staging promoted-footprint path")
    p_acq.add_argument(
        "--ttl-hours",
        type=float,
        default=None,
        help=f"Lease duration in hours (default: {PROMOTED_DEFAULT_LEASE_TTL_SECONDS / 3600:g}, max: {PROMOTED_MAX_LEASE_TTL_SECONDS / 3600:g})",
    )
    p_acq.add_argument("--reason", default=None, help="Short reason for taking local deployment control")
    p_acq.add_argument("--promote", action="store_true", help="Run local_promoted_footprint.py into staging-dir before acquiring")
    p_acq.add_argument("--source-checkout", default=None, help="copilot-extensions checkout to promote from (implies --promote)")
    p_acq.add_argument("--commit", default=None, help="Commit SHA to promote (default: source checkout HEAD)")
    p_acq.add_argument(
        "--source-policy",
        choices=("governed", "seasoned-public"),
        default="seasoned-public",
        help="Toolchain source policy passed to local_promoted_footprint.py",
    )
    p_acq.add_argument("--uv", default=None, help="Optional uv executable path for local promotion")
    p_acq.add_argument("--update", action="store_true", help="Run `<project> update` + refresh overlays after acquiring")
    p_acq.add_argument("--update-cmd", default=None, help="Explicit update command to run after acquiring")
    p_acq.add_argument("--refresh-overlays", action="store_true", help="Refresh promoted marketplace overlays after acquiring")
    p_acq.add_argument("--force", action="store_true", help="Take over an active lease held by another worktree")
    p_acq.add_argument("-n", "--dry-run", action="store_true", help="Report planned actions without modifying files or claims")
    p_acq.add_argument("--suite-root", default=None, help=argparse.SUPPRESS)
    p_acq.add_argument("--json", action="store_true", help="Emit JSON output")

    p_ren = sub_cmd.add_parser("renew", help="Extend an active deploy lease (capped at 24h from now)")
    p_ren.add_argument("--worktree", default=None, help="Owning worktree id (default: infer from cwd)")
    p_ren.add_argument("--ttl-hours", type=float, default=None, help="New lease duration in hours from now (max 24)")
    p_ren.add_argument("--reason", default=None, help="Optional updated reason")
    p_ren.add_argument("--force", action="store_true", help="Take over and renew a lease held by another worktree")
    p_ren.add_argument("-n", "--dry-run", action="store_true", help="Report planned renewal without modifying files or claims")
    p_ren.add_argument("--suite-root", default=None, help=argparse.SUPPRESS)
    p_ren.add_argument("--json", action="store_true", help="Emit JSON output")

    p_rel = sub_cmd.add_parser("release", help="Release the temporary deploy lease and settle this worktree's claim")
    p_rel.add_argument("--worktree", default=None, help="Owning worktree id (default: infer from cwd)")
    p_rel.add_argument("--reconverge", action="store_true", help="Run `<project> update` + refresh overlays to restore standing source")
    p_rel.add_argument("--update-cmd", default=None, help="Explicit update command to run after releasing")
    p_rel.add_argument("--prune-staging", action="store_true", help="Remove unreferenced staging folder under worktree-footprints/")
    p_rel.add_argument("--force", action="store_true", help="Release an active lease held by another worktree")
    p_rel.add_argument("-n", "--dry-run", action="store_true", help="Report planned release without modifying files or claims")
    p_rel.add_argument("--suite-root", default=None, help=argparse.SUPPRESS)
    p_rel.add_argument("--json", action="store_true", help="Emit JSON output")


add_parser = add_parsers


def cmd_deploy_lease(args: argparse.Namespace) -> int:
    """CLI entrypoint for ``agent-worktrees deploy-lease``."""
    action = getattr(args, "deploy_lease_action", None) or "status"
    try:
        if action == "status":
            return _cmd_status(args)
        if action == "acquire":
            return _cmd_acquire(args)
        if action == "renew":
            return _cmd_renew(args)
        if action == "release":
            return _cmd_release(args)
        raise DeployLeaseError(f"Unknown deploy-lease action: {action!r}")
    except (DeployLeaseError, PromotedLeaseError, PromotedOverrideError, TimeoutError, OSError, ValueError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        else:
            output.err(f"deploy-lease {action}: {exc}")
        return 1
