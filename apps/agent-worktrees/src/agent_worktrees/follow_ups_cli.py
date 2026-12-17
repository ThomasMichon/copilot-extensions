"""Follow-up obligation CLI surfaces extracted from ``__main__``."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from . import config as cfg
from . import output, tracking, tracking_claims, worktree_identity


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser(
        "follow-ups",
        help="List/add/resolve/dismiss itemized follow-up obligations on a "
        "worktree. Defaults to the current worktree; pass an id for "
        "another. An open (or pending-transfer) item counts as an open "
        "obligation the same way the legacy --follow-up flag did.",
    )
    p.add_argument(
        "target",
        nargs="*",
        default=None,
        help="[worktree_id] to list, OR 'add <summary>' to journal a new "
        "open follow-up, OR 'resolve <id>' to mark one done, OR "
        "'dismiss <id>' to mark one explicitly not requiring action; "
        "use id 'legacy' for the old boolean-only follow-up",
    )
    p.add_argument(
        "--ref",
        action="append",
        default=None,
        dest="follow_up_refs",
        metavar="KIND:VALUE",
        help="with add: a typed objective reference (kind: resource-claim | "
        "dispatch-task | issue | pull-request | file | effort | other), "
        "repeatable",
    )
    p.add_argument(
        "--result-ref",
        default=None,
        dest="follow_up_result_ref",
        help="with resolve: a reference to the result (required for id 'legacy')",
    )
    p.add_argument(
        "--reason",
        default="",
        dest="follow_up_reason",
        help="with dismiss: required explanation for why no action is needed",
    )
    p.add_argument(
        "--worktree",
        default=None,
        dest="follow_up_worktree",
        help="the owner worktree (default: current)",
    )
    p.add_argument("--json", action="store_true", help="JSON output mode (stdout is JSON only)")
    from . import closeout_plan_cli

    closeout_plan_cli.add_parsers(sub)


def _parse_follow_up_refs(raw: list[str] | None) -> list[tracking_claims.FollowUpRef]:
    """Parse repeatable ``--ref kind:value`` CLI args into ``FollowUpRef``s."""
    valid_kinds = {"resource-claim", "dispatch-task", "issue", "pull-request", "file", "effort", "other"}
    refs: list[tracking_claims.FollowUpRef] = []
    for item in raw or []:
        kind, sep, value = item.partition(":")
        if not sep:
            refs.append(tracking_claims.FollowUpRef(kind="other", ref=item))
            continue
        parsed_kind = kind.strip() if kind.strip() in valid_kinds else "other"
        refs.append(
            tracking_claims.FollowUpRef(
                kind=cast(tracking_claims.FollowUpRefKind, parsed_kind),
                ref=value.strip(),
            )
        )
    return refs


def _follow_up_to_json(fu: tracking_claims.FollowUpRecord) -> dict[str, Any]:
    return {
        "id": fu.id,
        "summary": fu.summary,
        "state": fu.state,
        "revision": fu.revision,
        "created_at": fu.created_at,
        "updated_at": fu.updated_at,
        "refs": [{"kind": r.kind, "ref": r.ref} for r in fu.refs],
        **({"result_ref": fu.result_ref} if fu.result_ref else {}),
        **({"reason": fu.reason} if fu.reason else {}),
    }


def _timestamp_sort_key(raw: str) -> tuple[int, datetime, str]:
    """Parse an ISO timestamp to a UTC-normalized instant for chronological comparison."""
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return (0, datetime.min.replace(tzinfo=timezone.utc), raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return (1, dt, raw)


def _last_session_timestamp(rec: tracking.WorktreeRecord) -> str | None:
    """Return the newest non-empty session, activation, or resume timestamp on ``rec``."""
    stamps: list[str] = []
    for entry in rec.sessions or ():
        if entry.ended_at:
            stamps.append(entry.ended_at)
        if entry.started_at:
            stamps.append(entry.started_at)
        for activation in entry.activations or ():
            if activation.ended_at:
                stamps.append(activation.ended_at)
            if activation.started_at:
                stamps.append(activation.started_at)
    if rec.last_resumed_at:
        stamps.append(rec.last_resumed_at)
    if rec.started_at:
        stamps.append(rec.started_at)
    return max(stamps, key=_timestamp_sort_key) if stamps else None


def _legacy_follow_up_provenance(
    rec: tracking.WorktreeRecord,
    worktree_id: str,
    *,
    project: str | None = None,
) -> dict[str, Any]:
    """Best-available provenance for a legacy boolean ``follow_up=true`` flag."""
    effort_focus = rec.active_effort.to_dict() if rec.active_effort is not None else None
    selected_project = (project or rec.repo or "").strip()
    project_prefix = f"--project {selected_project} " if selected_project else ""
    return {
        "status_note_at": rec.status_note_at or None,
        "activity": rec.activity or None,
        "activity_at": rec.activity_at or None,
        "summary": rec.summary or None,
        "effort_focus": effort_focus,
        "last_session_at": _last_session_timestamp(rec),
        "resolution_commands": {
            "resolve": (
                f"agent-worktrees {project_prefix}follow-ups resolve legacy"
                f" --worktree {worktree_id} --result-ref <ref>"
            ),
            "dismiss": (
                f"agent-worktrees {project_prefix}follow-ups dismiss legacy"
                f' --worktree {worktree_id} --reason "<why>"'
            ),
        },
    }


def _dispatch_follow_up(verb: str, verb_args: dict[str, Any]) -> dict[str, Any]:
    """Dispatch one of the follow-up verbs (``follow_up_add``/``_resolve``/
    ``_dismiss``, see ``tracking_followup_write.py``) through the resident
    daemon's write path when reachable, falling back to the identical
    in-process code (logged) when it is not (agent-worktrees-authoritative-
    daemon effort, Phase 3). Raises ``tracking_write.AmbiguousWriteOutcome``
    for the one genuinely unsafe case (a request that reached the daemon and
    then failed) -- callers must handle it, never silently retry.
    """
    from . import locks as _locks
    from . import status_monitor_runtime as _smr
    from . import tracking_write

    return tracking_write.dispatch(
        verb,
        verb_args,
        read_lock_data=lambda: _locks.read_lock(_smr._monitor_lock_path()),
        ensure_monitor=_smr._ensure_status_monitor if _smr._status_monitor_enabled() else None,
        min_version=2 if (verb == "follow_up_add" or verb_args.get("follow_up_id") == "legacy") else 1,
    )


def cmd_follow_ups(args: argparse.Namespace) -> int:
    """Dispatch the follow-ups verb."""
    target = list(getattr(args, "target", None) or [])
    if target and target[0] == "add":
        if len(target) < 2:
            msg = "follow-ups add: usage 'add <summary>'"
            if args.json:
                return output._json_error(msg, 2)
            output.err(msg)
            return 2
        return _follow_ups_add(args, " ".join(target[1:]))
    if target and target[0] == "resolve":
        if len(target) < 2:
            msg = "follow-ups resolve: missing <id>"
            if args.json:
                return output._json_error(msg, 2)
            output.err(msg)
            return 2
        return _follow_ups_resolve(args, target[1])
    if target and target[0] == "dismiss":
        if len(target) < 2:
            msg = "follow-ups dismiss: missing <id>"
            if args.json:
                return output._json_error(msg, 2)
            output.err(msg)
            return 2
        return _follow_ups_dismiss(args, target[1])
    worktree_id = target[0] if target else None
    return _follow_ups_show(args, worktree_id)


def _follow_ups_record_path(args: argparse.Namespace, config: cfg.Config) -> tuple[str | None, Path]:
    wt_id = worktree_identity._infer_worktree_id(getattr(args, "follow_up_worktree", None), config)
    return wt_id, cfg.tracking_dir() / f"{wt_id}.yaml"


def _follow_ups_show(args: argparse.Namespace, worktree_id: str | None) -> int:
    config = cfg.load_config()
    wt_id = worktree_identity._infer_worktree_id(worktree_id, config)
    rec_path = cfg.tracking_dir() / f"{wt_id}.yaml"
    if not wt_id or not rec_path.exists():
        if args.json:
            return output._json_error(f"worktree not found: {wt_id}")
        output.err(f"worktree not found: {wt_id}")
        return 1
    rec = tracking.load_record(rec_path)
    items = [_follow_up_to_json(fu) for fu in rec.follow_ups]
    open_count = tracking.effective_open_follow_up_count(rec)
    legacy_provenance = (
        _legacy_follow_up_provenance(
            rec, wt_id, project=cfg.active_project() or rec.repo,
        )
        if rec.follow_up and not items
        else None
    )
    if args.json:
        payload: dict[str, Any] = {
            "worktree_id": wt_id,
            "follow_ups": items,
            "open_count": open_count,
            "legacy_follow_up": rec.follow_up,
            "legacy_resolution_supported": True,
        }
        if legacy_provenance is not None:
            payload["legacy_provenance"] = legacy_provenance
        output._json_output(payload)
        return 0
    print(f"Follow-ups for {wt_id} -- {open_count} open")
    if not items:
        if rec.follow_up and legacy_provenance is not None:
            print("  (legacy boolean follow_up=true, no itemized entries)")
            for field in ("status_note_at", "activity", "activity_at", "summary", "last_session_at"):
                value = legacy_provenance.get(field)
                if value:
                    print(f"    {field}: {value}")
            effort = legacy_provenance.get("effort_focus")
            if isinstance(effort, dict):
                parts = [effort.get("path", ""), effort.get("slice", "")]
                label = " :: ".join(p for p in parts if p)
                if label:
                    print(f"    effort_focus: {label}")
            cmds = legacy_provenance.get("resolution_commands")
            if isinstance(cmds, dict):
                print(f"    resolve: {cmds['resolve']}")
                print(f"    dismiss: {cmds['dismiss']}")
        else:
            print("  (none)")
        return 0
    for fu in items:
        refs = ", ".join(f"{r['kind']}:{r['ref']}" for r in fu["refs"])
        line = f"  [{fu['state']}] {fu['id']}: {fu['summary']}"
        if refs:
            line += f"  ({refs})"
        print(line)
    return 0


def _follow_ups_add(args: argparse.Namespace, summary: str) -> int:
    from . import claims_cli, tracking_write

    config = cfg.load_config()
    blocked = claims_cli._require_coordination_readiness(config, json_out=args.json)
    if blocked is not None:
        return blocked
    wt_id, rec_path = _follow_ups_record_path(args, config)
    if not rec_path.exists():
        if args.json:
            return output._json_error(f"worktree not found: {wt_id}")
        output.err(f"worktree not found: {wt_id}")
        return 1
    refs = _parse_follow_up_refs(getattr(args, "follow_up_refs", None))
    try:
        result = _dispatch_follow_up(
            "follow_up_add",
            {
                "worktree_id": wt_id,
                "yaml_path": str(rec_path),
                "summary": summary,
                "refs": [{"kind": r.kind, "ref": r.ref} for r in refs],
            },
        )
    except tracking_write.AmbiguousWriteOutcome as exc:
        msg = f"follow-ups add: write to {wt_id} is in an unknown state: {exc}"
        if args.json:
            return output._json_error(msg)
        output.err(msg)
        return 1
    if result.get("error") == "frozen":
        if args.json:
            return output._json_error(result["message"])
        output.err(result["message"])
        return 1
    item = result["follow_up"]
    reopened = result["reopened"]
    if args.json:
        output._json_output({"worktree_id": wt_id, **item, "reopened": reopened})
        return 0
    print(f"added follow-up {item['id']} on {wt_id}: {item['summary']}")
    if reopened:
        print(f"  reopened {wt_id}: finalized -> active (new open follow-up)")
    return 0


def _follow_ups_resolve(args: argparse.Namespace, follow_up_id: str) -> int:
    from . import tracking_write

    if follow_up_id == "legacy" and not (
        getattr(args, "follow_up_result_ref", None) or ""
    ).strip():
        msg = "follow-ups resolve legacy: requires --result-ref"
        if args.json:
            return output._json_error(msg, 2)
        output.err(msg)
        return 2
    config = cfg.load_config()
    wt_id, rec_path = _follow_ups_record_path(args, config)
    if not rec_path.exists():
        if args.json:
            return output._json_error(f"worktree not found: {wt_id}")
        output.err(f"worktree not found: {wt_id}")
        return 1
    try:
        result = _dispatch_follow_up(
            "follow_up_resolve",
            {
                "worktree_id": wt_id,
                "yaml_path": str(rec_path),
                "follow_up_id": follow_up_id,
                "result_ref": getattr(args, "follow_up_result_ref", None),
            },
        )
    except tracking_write.AmbiguousWriteOutcome as exc:
        msg = f"follow-ups resolve: write to {wt_id} is in an unknown state: {exc}"
        if args.json:
            return output._json_error(msg)
        output.err(msg)
        return 1
    if result.get("error") == "legacy_refused":
        return _follow_ups_refused(args, result)
    if result.get("error") == "not_found":
        msg = f"follow-ups resolve: no such follow-up {follow_up_id!r} on {wt_id}"
        if args.json:
            return output._json_error(msg)
        output.err(msg)
        return 1
    item = result["follow_up"]
    if args.json:
        output._json_output({"worktree_id": wt_id, **item})
        return 0
    print(f"resolved follow-up {item['id']} on {wt_id}")
    return 0


def _follow_ups_dismiss(args: argparse.Namespace, follow_up_id: str) -> int:
    from . import tracking_write

    config = cfg.load_config()
    reason = (getattr(args, "follow_up_reason", "") or "").strip()
    if not reason:
        msg = "follow-ups dismiss: requires --reason"
        if args.json:
            return output._json_error(msg, 2)
        output.err(msg)
        return 2
    wt_id, rec_path = _follow_ups_record_path(args, config)
    if not rec_path.exists():
        if args.json:
            return output._json_error(f"worktree not found: {wt_id}")
        output.err(f"worktree not found: {wt_id}")
        return 1
    try:
        result = _dispatch_follow_up(
            "follow_up_dismiss",
            {
                "worktree_id": wt_id,
                "yaml_path": str(rec_path),
                "follow_up_id": follow_up_id,
                "reason": reason,
            },
        )
    except tracking_write.AmbiguousWriteOutcome as exc:
        msg = f"follow-ups dismiss: write to {wt_id} is in an unknown state: {exc}"
        if args.json:
            return output._json_error(msg)
        output.err(msg)
        return 1
    if result.get("error") == "legacy_refused":
        return _follow_ups_refused(args, result)
    if result.get("error") == "not_found":
        msg = f"follow-ups dismiss: no such follow-up {follow_up_id!r} on {wt_id}"
        if args.json:
            return output._json_error(msg)
        output.err(msg)
        return 1
    item = result["follow_up"]
    if args.json:
        output._json_output({"worktree_id": wt_id, **item})
        return 0
    print(f"dismissed follow-up {item['id']} on {wt_id}: {reason}")
    return 0


def _follow_ups_error(message: str, code: int = 1) -> int:
    output.err(message)
    return code


def _follow_ups_refused(args: argparse.Namespace, result: dict[str, Any]) -> int:
    if args.json:
        return output._json_error(str(result["message"]))
    return _follow_ups_error(str(result["message"]))
