"""Explicit operator recovery for confirmed-stale unconfirmed launch seeds."""

from __future__ import annotations

import argparse

from . import config as cfg
from . import launch_seed_state, output, tracking_write, worktree_identity


def _emit_error(message: str, *, as_json: bool, exit_code: int) -> int:
    if as_json:
        return int(output._json_error(message, exit_code=exit_code))
    output.err(message)
    return exit_code


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser(
        "launch-seed-clear",
        help="Clear a confirmed-stale unconfirmed launch-seed state via the daemon-mediated store",
    )
    p.add_argument("--worktree-id", required=True, help="Target worktree id (full or 4-char suffix)")
    p.add_argument(
        "--handoff-id", default=None,
        help="Require the staged seed's handoff_id to match this exact value before clearing",
    )
    p.add_argument(
        "--include-unclaimed", action="store_true",
        help="Also allow clearing a staged seed that has no handoff_id yet",
    )
    p.add_argument(
        "-n", "--dry-run", action="store_true",
        help="Read-only preview without modifying launch-seed state or creating lock sidecars",
    )
    p.add_argument("--json", action="store_true", help="JSON output")


def clear_launch_seed(args: argparse.Namespace) -> int:
    """Clear a confirmed-stale unconfirmed launch-seed state via launch_seed_state.remove()."""
    as_json = bool(getattr(args, "json", False))
    expected_handoff_id: str | None = getattr(args, "handoff_id", None)
    include_unclaimed = bool(getattr(args, "include_unclaimed", False))
    dry_run = bool(getattr(args, "dry_run", False))
    try:
        wt_id = worktree_identity._resolve_worktree_id(str(args.worktree_id))
        yaml_path = cfg.tracking_dir() / f"{wt_id}.yaml"
    except Exception as exc:
        return _emit_error(str(exc), as_json=as_json, exit_code=1)
    if not yaml_path.is_file():
        return _emit_error(f"Worktree not found: {wt_id}", as_json=as_json, exit_code=1)
    try:
        current = launch_seed_state.peek(yaml_path, read_only=dry_run)
    except (OSError, ValueError) as exc:
        return _emit_error(
            f"Could not inspect launch-seed state for {wt_id}: {exc}",
            as_json=as_json, exit_code=3,
        )
    if current is None:
        if expected_handoff_id:
            return _emit_error(
                f"No staged launch seed is present for {wt_id} to match --handoff-id {expected_handoff_id!r}.",
                as_json=as_json, exit_code=3,
            )
        payload = {
            "ok": True,
            "worktree_id": wt_id,
            **({"dry_run": True, "would_clear": False} if dry_run else {"cleared": False}),
            "reason": "no-pending-seed",
        }
        if as_json:
            output._json_output(payload)
        else:
            print(f"No staged launch seed to clear for {wt_id}.")
        return 0
    if not current.handoff_id and not include_unclaimed:
        return _emit_error(
            f"Staged launch prompt for {wt_id} has no unconfirmed handoff_id; "
            "pass --include-unclaimed to clear an unclaimed seed.",
            as_json=as_json, exit_code=3,
        )
    if expected_handoff_id and current.handoff_id != expected_handoff_id:
        return _emit_error(
            f"Staged launch prompt handoff_id ({current.handoff_id!r}) does not match "
            f"--handoff-id ({expected_handoff_id!r}) for {wt_id}.",
            as_json=as_json, exit_code=3,
        )
    if dry_run:
        preview = {
            "ok": True,
            "dry_run": True,
            "worktree_id": wt_id,
            "would_clear": True,
            "seed_id": current.seed_id,
            "kind": current.kind,
            "handoff_id": current.handoff_id,
        }
        if as_json:
            output._json_output(preview)
        else:
            print(
                f"[dry-run] Would clear launch-seed state for {wt_id} "
                f"(seed_id={current.seed_id}, kind={current.kind}, handoff_id={current.handoff_id})."
            )
        return 0
    try:
        removed = launch_seed_state.remove(
            yaml_path,
            remove_record=False,
            expected_seed_id=current.seed_id,
            expected_handoff_id=expected_handoff_id if expected_handoff_id is not None else current.handoff_id,
            require_handoff=not include_unclaimed,
        )
    except (
        ValueError, OSError, TimeoutError,
        tracking_write.AmbiguousWriteOutcome, tracking_write.ResidentRecoveryHeld,
    ) as exc:
        return _emit_error(
            f"Could not clear launch-seed state for {wt_id}: {exc}",
            as_json=as_json, exit_code=3,
        )
    result = {
        "ok": True,
        "worktree_id": wt_id,
        "cleared": bool(removed.get("removed")),
        "seed_id": removed.get("seed_id", current.seed_id),
        "kind": removed.get("kind", current.kind),
        "handoff_id": removed.get("handoff_id", current.handoff_id),
    }
    if as_json:
        output._json_output(result)
    else:
        print(
            f"Cleared launch-seed state for {wt_id} "
            f"(seed_id={result['seed_id']}, kind={result['kind']}, handoff_id={result['handoff_id']})."
        )
    return 0
