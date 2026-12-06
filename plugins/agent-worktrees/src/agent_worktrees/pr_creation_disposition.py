"""Resident-owned local retirement; provider publication remains a separate gate."""

from __future__ import annotations

import getpass
import os
from pathlib import Path
from typing import Any

from . import config as cfg, locks, pr_creation_reconcile, resident_push, tracking, tracking_write

SCHEMA = "agent-worktrees.pr-creation-disposition"
VERSION = 1
VERB = "pr_creation_disposition"
_FIELDS = {"schema", "version", "project", "config_path", "worktree_id", "actor", "confirmation"}
_CONFIRMATION = {
    "creation_id", "expected_revision", "expected_head", "merged_pr", "reason", "confirm",
}


def invocation_id(explicit: str | None, config: cfg.Config) -> str | None:
    if explicit:
        return explicit
    from .worktree_identity import tracked_invocation_record

    record = tracked_invocation_record(
        Path.cwd(), project=config.repo_name,
        anchor=Path(config.default_repo.anchor) if config.default_repo.anchor else None,
    )
    return record.worktree_id if record is not None else None


def _validate(args: dict[str, Any]) -> None:
    if set(args) != _FIELDS or args["schema"] != SCHEMA or type(args["version"]) is not int or args["version"] != VERSION:
        raise ValueError("Unsupported local-disposition request.")
    project = args["project"]
    if not isinstance(project, str) or not cfg._PROJECT_NAME_RE.fullmatch(project) or project in (".", ".."):
        raise ValueError("Local disposition requires a valid project.")
    wid = args["worktree_id"]
    if not isinstance(wid, str) or not wid.strip() or wid in (".", "..") or any(c in wid for c in "/\\\0"):
        raise ValueError("Local disposition requires an exact worktree ID.")
    actor = args["actor"]
    if not isinstance(actor, str) or not actor.strip() or "\0" in actor:
        raise ValueError("Local disposition requires caller attribution.")
    path = args["config_path"]
    if path is not None and (
        not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_file()
    ):
        raise ValueError("Explicit local-disposition configuration is unavailable.")
    confirmation = args["confirmation"]
    if not isinstance(confirmation, dict) or set(confirmation) != _CONFIRMATION:
        raise ValueError("Local disposition requires its complete confirmation.")
    if any(not isinstance(confirmation[key], str) for key in ("creation_id", "expected_head", "reason")):
        raise ValueError("Invalid local-disposition confirmation text.")
    if type(confirmation["confirm"]) is not bool or any(
        confirmation[key] is not None and type(confirmation[key]) is not int
        for key in ("expected_revision", "merged_pr")
    ):
        raise ValueError("Invalid local-disposition confirmation values.")


def apply(args: dict[str, Any]) -> dict[str, Any]:
    invoked = False
    try:
        _validate(args)
        project = args["project"]
        with cfg.project_scope(project):
            path = Path(args["config_path"]) if args["config_path"] else None
            config = cfg.load_config(path, project=project)
            if config.repo_name != project:
                raise ValueError("Local-disposition configuration selects another project.")
            invoked = True
            result = pr_creation_reconcile.reconcile(
                args["worktree_id"], config, actor=args["actor"], **args["confirmation"],
            )
            if result.get("success"):
                try:
                    record = tracking.load_record(cfg.tracking_dir(project) / f"{args['worktree_id']}.yaml")
                    changed = record.worktree_path
                except (OSError, ValueError):
                    changed = None
                resident_push.notify(changed)
            return result
    except (OSError, ValueError) as exc:
        return {
            "success": False, "error": str(exc),
            "request_outcome": "unknown" if invoked else "refused",
            **({"reconciliation_pending": True} if invoked else {}),
        }


def _read_owner() -> dict[str, Any] | None:
    from . import status_monitor_runtime

    return locks.read_lock(status_monitor_runtime._monitor_lock_path())


def request(
    worktree_id: str, config: cfg.Config, *, config_path: str | None = None,
    **confirmation: Any,
) -> dict[str, Any]:
    from . import status_monitor_runtime

    args = {
        "schema": SCHEMA, "version": VERSION, "project": config.repo_name,
        "config_path": str(Path(config_path).resolve()) if config_path else None,
        "worktree_id": worktree_id,
        "actor": os.environ.get("COPILOT_AGENT_SESSION_ID") or f"user:{getpass.getuser()}",
        "confirmation": confirmation,
    }

    def unavailable() -> dict[str, Any]:
        return {
            "success": False, "error_code": "resident_operation_unavailable",
            "request_outcome": "not-accepted",
            "error": "The selected resident owner does not support local disposition; no caller-side retirement was run.",
        }

    try:
        _validate(args)
        return tracking_write.write_with_boot(
            read_lock_data=_read_owner,
            ensure_monitor=(
                status_monitor_runtime._ensure_status_monitor
                if status_monitor_runtime._status_monitor_enabled() else None
            ),
            payload={"verb": VERB, "args": args},
            fallback=unavailable, request_deadline_s=None, min_version=VERSION,
        )
    except tracking_write.AmbiguousWriteOutcome as exc:
        return {
            "success": False, "error_code": "resident_operation_unknown",
            "request_outcome": "unknown", "reconciliation_pending": True,
            "error": f"Local-disposition reply was lost; retain the exact confirmation and inspect its receipt. {exc}",
        }
    except (OSError, ValueError) as exc:
        return {"success": False, "error": str(exc), "request_outcome": "refused"}


tracking_write.register_verb(VERB, apply, version=VERSION)
