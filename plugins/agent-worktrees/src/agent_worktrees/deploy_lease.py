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
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any

from plugin_resolve import (
    PROMOTED_DEFAULT_LEASE_TTL_SECONDS,
    PROMOTED_MAX_LEASE_TTL_SECONDS,
    PROMOTED_OVERRIDE_FILE_NAME,
    PROMOTED_WORKTREE_FOOTPRINTS_DIR,
    PromotedFootprintLease,
    PromotedLeaseError,
    PromotedOverrideError,
    active_promoted_footprint_lease,
    configured_promoted_footprint_root,
    default_promoted_staging_dir,
    promoted_lease_lock,
    read_promoted_footprint_lease,
    remove_promoted_footprint_lease,
    resolve_promoted_marketplace_override,
    validate_promoted_lease_ttl,
    write_promoted_footprint_lease,
)

from . import claim_history, claims_cli, claims_owner, config as cfg, output
from . import promoted_footprint_overlay as pfo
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


def _release_lease_claims_on_record(
    wt_id: str,
    rec_path: Path,
    *,
    lease_id: str | None = None,
) -> list[str]:
    """Release matching active ``deploy-lease`` claims on ``wt_id``; returns released refs."""
    if not rec_path.is_file():
        return []
    record = tracking.load_record(rec_path)
    target_ref = claim_ref_for_lease(lease_id) if lease_id else None
    refs = [
        c.ref
        for c in record.resources
        if c.kind == DEPLOY_LEASE_CLAIM_KIND
        and c.is_live
        and (target_ref is None or c.ref == target_ref)
    ]
    released: list[str] = []
    for ref in refs:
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
        if not res.get("error"):
            released.append(ref)
    return released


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
    proc = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise DeployLeaseError(
            f"Cannot resolve HEAD commit in source checkout {checkout}: {proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def _resolve_producer_checkout(explicit: str | None, worktree_path: str | None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser().resolve())
    if worktree_path:
        candidates.append(Path(worktree_path).expanduser().resolve())
    cwd = Path.cwd().resolve()
    candidates.append(cwd)
    for cand in candidates:
        if (cand / "tools" / "local_promoted_footprint.py").is_file():
            return cand
    raise DeployLeaseError(
        "Cannot locate tools/local_promoted_footprint.py; pass --source-checkout <copilot-extensions-checkout>"
    )


def _run_local_promotion(
    *,
    source_checkout: Path,
    staging_dir: Path,
    commit: str,
    source_policy: str,
    allow_dirty: bool,
    uv: str | None = None,
) -> dict[str, Any]:
    producer = source_checkout / "tools" / "local_promoted_footprint.py"
    if not producer.is_file():
        raise DeployLeaseError(f"Missing local promotion producer: {producer}")
    cmd = [
        sys.executable,
        str(producer),
        "--source-checkout",
        str(source_checkout),
        "--output",
        str(staging_dir),
        "--commit",
        commit,
        "--source-policy",
        source_policy,
    ]
    if allow_dirty:
        cmd.append("--allow-dirty-worktree")
    if uv:
        cmd.extend(["--uv", uv])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise DeployLeaseError(f"Local promotion into {staging_dir} failed: {detail[:600]}")
    try:
        parsed = json.loads(proc.stdout)
        return parsed if isinstance(parsed, dict) else {"raw": proc.stdout.strip()}
    except ValueError:
        return {"raw": proc.stdout.strip()}


def _run_update_and_overlays(
    *,
    update_cmd: str | None,
    suite_root: Path,
    refresh_overlays: bool = True,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if update_cmd:
        argv = shlex.split(update_cmd, posix=(sys.platform != "win32"))
        if not argv:
            raise DeployLeaseError("--update-cmd must be non-empty")
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
        result["update"] = {
            "command": argv,
            "returncode": proc.returncode,
            "stdout_tail": proc.stdout[-500:] if proc.stdout else "",
            "stderr_tail": proc.stderr[-500:] if proc.stderr else "",
        }
        if proc.returncode != 0:
            raise DeployLeaseError(
                f"Update command {' '.join(argv)} failed (exit {proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()[-400:]}"
            )
    if refresh_overlays:
        report = pfo.refresh_managed_overlays(suite_root=suite_root)
        result["overlays"] = {
            "override_active": report.get("override_active"),
            "marketplace_dir": report.get("marketplace_dir"),
            "processed": report.get("processed"),
            "changed": report.get("changed"),
            "errors": report.get("errors"),
        }
        if report.get("errors"):
            raise DeployLeaseError(
                f"Overlay refresh reported {len(report['errors'])} error(s)"
            )
    return result


def _safe_prune_staging_dir(staging_dir: Path, suite_root: Path) -> dict[str, Any]:
    """Remove ``staging_dir`` only if it lives under ``<suite_root>/worktree-footprints``."""
    allowed_parent = (suite_root / PROMOTED_WORKTREE_FOOTPRINTS_DIR).resolve()
    resolved_target = staging_dir.resolve()
    if resolved_target == allowed_parent or not resolved_target.is_relative_to(allowed_parent):
        return {
            "pruned": False,
            "reason": "outside_worktree_footprints_root",
            "path": str(staging_dir),
        }
    if not staging_dir.exists():
        return {"pruned": False, "reason": "already_absent", "path": str(staging_dir)}
    # Guard against deleting an active footprint still referenced by another running process.
    if sys.platform != "win32" and Path("/proc").is_dir():
        needle = os.fsencode(str(resolved_target))
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            pdir = Path(entry.path)
            for fname in ("environ", "cmdline"):
                try:
                    if needle in (pdir / fname).read_bytes():
                        return {
                            "pruned": False,
                            "reason": f"referenced_by_live_pid_{entry.name}",
                            "path": str(staging_dir),
                        }
                except OSError:
                    continue
    shutil.rmtree(resolved_target)
    return {"pruned": True, "path": str(resolved_target)}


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
    raw_staging = getattr(args, "staging_dir", None)
    staging_dir = (
        Path(raw_staging).expanduser().resolve()
        if raw_staging
        else default_promoted_staging_dir(wt_id, root=suite_root)
    )
    reason = getattr(args, "reason", None)
    force = bool(getattr(args, "force", False))
    do_promote = bool(getattr(args, "promote", False)) or bool(getattr(args, "source_checkout", None))
    source_commit: str | None = getattr(args, "commit", None)
    promotion_result: dict[str, Any] | None = None

    # Pre-check exclusivity before an expensive promotion build.
    existing_pre = active_promoted_footprint_lease(suite_root)
    if existing_pre is not None and not _owner_matches(existing_pre, owner_ref, wt_id) and not force:
        raise DeployLeaseError(
            f"Deploy lease is already held by {existing_pre.owner_ref} "
            f"(lease_id={existing_pre.lease_id}, expires {existing_pre.expires_at}); "
            "wait for release/expiry or pass --force to take over"
        )

    if do_promote:
        src = _resolve_producer_checkout(getattr(args, "source_checkout", None), record.worktree_path)
        if not source_commit:
            source_commit = _resolve_git_head(src)
        promotion_result = _run_local_promotion(
            source_checkout=src,
            staging_dir=staging_dir,
            commit=source_commit,
            source_policy=getattr(args, "source_policy", "seasoned-public"),
            allow_dirty=bool(getattr(args, "allow_dirty_worktree", False)),
            uv=getattr(args, "uv", None),
        )

    validated = resolve_promoted_marketplace_override(explicit=staging_dir)
    if validated is None:
        raise DeployLeaseError(f"Staging directory {staging_dir} is not a valid promoted footprint")
    if source_commit is None:
        source_commit = validated.source_commit

    superseded: dict[str, Any] | None = None
    expired_self_lease_id: str | None = None
    prior_for_rollback: PromotedFootprintLease | None = None
    with promoted_lease_lock(suite_root):
        prior = read_promoted_footprint_lease(suite_root)
        prior_for_rollback = prior
        same_owner = prior is not None and _owner_matches(prior, owner_ref, wt_id)
        if prior is not None and not prior.is_expired() and not same_owner and not force:
            raise DeployLeaseError(
                f"Deploy lease is already held by {prior.owner_ref} "
                f"(lease_id={prior.lease_id}, expires {prior.expires_at}); pass --force to take over"
            )
        if prior is not None and same_owner and prior.is_expired():
            expired_self_lease_id = prior.lease_id
        if prior is not None and not same_owner:
            displaced_refs = _best_effort_release_displaced_claim(prior)
            superseded = {
                "lease_id": prior.lease_id,
                "owner_ref": prior.owner_ref,
                "was_expired": prior.is_expired(),
                "released_claims": displaced_refs,
            }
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

    try:
        _journal_lease_claim(wt_id, rec_path, lease)
    except Exception:
        # Roll back the lease file if claim journaling fails so no untracked lease lingers.
        try:
            with promoted_lease_lock(suite_root):
                if prior_for_rollback is None:
                    remove_promoted_footprint_lease(suite_root, expected_lease_id=lease.lease_id)
                elif not prior_for_rollback.is_expired():
                    rem = prior_for_rollback.remaining_seconds()
                    if rem > 1.0:
                        write_promoted_footprint_lease(
                            path=prior_for_rollback.path,
                            owner_ref=prior_for_rollback.owner_ref,
                            worktree_id=prior_for_rollback.worktree_id,
                            ttl_seconds=min(rem, PROMOTED_MAX_LEASE_TTL_SECONDS),
                            root=suite_root,
                            lease_id=prior_for_rollback.lease_id,
                            acquired_at=prior_for_rollback.acquired_at,
                            worktree_path=prior_for_rollback.worktree_path,
                            source_commit=prior_for_rollback.source_commit,
                            reason=prior_for_rollback.reason,
                        )
        except Exception:
            pass
        raise

    if expired_self_lease_id is not None:
        _release_lease_claims_on_record(wt_id, rec_path, lease_id=expired_self_lease_id)

    update_cmd = getattr(args, "update_cmd", None)
    if getattr(args, "update", False) and not update_cmd:
        update_cmd = f"{record.repo} update" if shutil.which(record.repo) else "worktree-manager update"
    post_update: dict[str, Any] = {}
    if update_cmd or getattr(args, "refresh_overlays", False):
        post_update = _run_update_and_overlays(
            update_cmd=update_cmd,
            suite_root=suite_root,
            refresh_overlays=True,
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

    wt_id, rec_path, _record, owner_ref = _resolve_worktree_context(args)
    force = bool(getattr(args, "force", False))
    reason = getattr(args, "reason", None)

    with promoted_lease_lock(suite_root):
        prior = read_promoted_footprint_lease(suite_root)
        if prior is None:
            raise DeployLeaseError("No deploy lease exists to renew; run `deploy-lease acquire` first")
        if prior.is_expired():
            raise DeployLeaseError(
                f"Deploy lease {prior.lease_id} already expired at {prior.expires_at}; "
                "run `deploy-lease acquire` to establish a new lease"
            )
        if not _owner_matches(prior, owner_ref, wt_id) and not force:
            raise DeployLeaseError(
                f"Deploy lease {prior.lease_id} is held by {prior.owner_ref}, not {owner_ref}"
            )
        resolve_promoted_marketplace_override(explicit=prior.path)
        renewed = write_promoted_footprint_lease(
            path=prior.path,
            owner_ref=prior.owner_ref if not force else owner_ref,
            worktree_id=prior.worktree_id if not force else wt_id,
            ttl_seconds=ttl_seconds,
            root=suite_root,
            lease_id=prior.lease_id,
            acquired_at=prior.acquired_at,
            worktree_path=prior.worktree_path,
            source_commit=prior.source_commit,
            reason=reason if reason is not None else prior.reason,
        )

    _journal_lease_claim(wt_id, rec_path, renewed)
    payload = {
        "ok": True,
        "action": "renewed",
        "claim_ref": claim_ref_for_lease(renewed.lease_id),
        "lease": renewed.to_dict(),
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
    removed = False
    released_lease: PromotedFootprintLease | None = None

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

    released_claims = _release_lease_claims_on_record(wt_id, rec_path)
    if released_lease is not None and not _owner_matches(released_lease, owner_ref, wt_id):
        released_claims.extend(_best_effort_release_displaced_claim(released_lease))

    post_reconverge: dict[str, Any] = {}
    update_cmd = getattr(args, "update_cmd", None)
    if getattr(args, "reconverge", False) and not update_cmd:
        update_cmd = f"{record.repo} update" if shutil.which(record.repo) else "worktree-manager update"
    if update_cmd or getattr(args, "reconverge", False):
        post_reconverge = _run_update_and_overlays(
            update_cmd=update_cmd,
            suite_root=suite_root,
            refresh_overlays=True,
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
    p_acq.add_argument("--allow-dirty-worktree", action="store_true", help="Forward --allow-dirty-worktree when promoting")
    p_acq.add_argument("--uv", default=None, help="Optional uv executable path for local promotion")
    p_acq.add_argument("--update", action="store_true", help="Run `<project> update` + refresh overlays after acquiring")
    p_acq.add_argument("--update-cmd", default=None, help="Explicit update command to run after acquiring")
    p_acq.add_argument("--refresh-overlays", action="store_true", help="Refresh promoted marketplace overlays after acquiring")
    p_acq.add_argument("--force", action="store_true", help="Take over an active lease held by another worktree")
    p_acq.add_argument("--suite-root", default=None, help=argparse.SUPPRESS)
    p_acq.add_argument("--json", action="store_true", help="Emit JSON output")

    p_ren = sub_cmd.add_parser("renew", help="Extend an active deploy lease (capped at 24h from now)")
    p_ren.add_argument("--worktree", default=None, help="Owning worktree id (default: infer from cwd)")
    p_ren.add_argument("--ttl-hours", type=float, default=None, help="New lease duration in hours from now (max 24)")
    p_ren.add_argument("--reason", default=None, help="Optional updated reason")
    p_ren.add_argument("--force", action="store_true", help="Renew a lease held by another worktree")
    p_ren.add_argument("--suite-root", default=None, help=argparse.SUPPRESS)
    p_ren.add_argument("--json", action="store_true", help="Emit JSON output")

    p_rel = sub_cmd.add_parser("release", help="Release the temporary deploy lease and settle this worktree's claim")
    p_rel.add_argument("--worktree", default=None, help="Owning worktree id (default: infer from cwd)")
    p_rel.add_argument("--reconverge", action="store_true", help="Run `<project> update` + refresh overlays to restore standing source")
    p_rel.add_argument("--update-cmd", default=None, help="Explicit update command to run after releasing")
    p_rel.add_argument("--prune-staging", action="store_true", help="Remove unreferenced staging folder under worktree-footprints/")
    p_rel.add_argument("--force", action="store_true", help="Release an active lease held by another worktree")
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
