"""Worktree status read surface extracted from ``__main__``."""

from __future__ import annotations

import argparse
from typing import Any, cast

from . import charter_metadata, config as cfg
from . import git_ops, output, profile_assignment, python_cache_diagnostics, sessions, startup_policy, tracking, worktree_identity
from . import worktree_git_facts


def _core() -> Any:
    from . import __main__ as core

    return core


def _write_charter_sidecar(
    args: argparse.Namespace,
    *,
    charter_kind: str | None,
    root_goal: str | None,
    effort_ref: str | None,
    delivery_bar: str | None,
    emit_output: bool,
) -> int:
    config = cfg.load_config()
    wid = worktree_identity._infer_worktree_id(getattr(args, "worktree_id", None), config)
    if not wid:
        output.err("Could not determine worktree ID. Run from inside a worktree or pass --worktree-id.")
        return 1
    wid = worktree_identity._resolve_worktree_id(wid)
    tracking_dir = cfg.tracking_dir()
    if not (tracking_dir / f"{wid}.yaml").exists():
        output.err(f"Tracking file not found for {wid}. Cannot update charter metadata.")
        return 1
    try:
        updated = charter_metadata.update_charter(
            tracking_dir,
            wid,
            charter_kind=charter_kind,
            root_goal=root_goal,
            effort_ref=effort_ref,
            delivery_bar=delivery_bar,
        )
    except ValueError as exc:
        output.err(str(exc))
        return 1
    if emit_output:
        if getattr(args, "json", False):
            output._json_output(
                {
                    "ok": True,
                    "worktree_id": wid,
                    "charter": updated.to_dict() if updated is not None else None,
                }
            )
        else:
            output.ok(f"Updated charter metadata for {wid}")
    return 0


def _write_startup_sidecar(
    args: argparse.Namespace,
    *,
    policy: str | None,
    clear_recovery: bool,
    emit_output: bool,
) -> int:
    config = cfg.load_config()
    wid = worktree_identity._infer_worktree_id(getattr(args, "worktree_id", None), config)
    if not wid:
        output.err("Could not determine worktree ID. Run from inside a worktree or pass --worktree-id.")
        return 1
    wid = worktree_identity._resolve_worktree_id(wid)
    tracking_dir = cfg.tracking_dir()
    if not (tracking_dir / f"{wid}.yaml").exists():
        output.err(f"Tracking file not found for {wid}. Cannot update startup policy.")
        return 1
    try:
        updated = startup_policy.update_startup_state(
            tracking_dir,
            wid,
            startup_policy=policy,
            recovery_candidate=False if clear_recovery else None,
        )
    except ValueError as exc:
        output.err(str(exc))
        return 1
    if emit_output:
        if getattr(args, "json", False):
            output._json_output(
                {
                    "ok": True,
                    "worktree_id": wid,
                    "startup": updated.to_public_dict(),
                }
            )
        else:
            output.ok(
                f"Updated startup state for {wid}: startup_policy={updated.startup_policy}"
                + (" (recovery_candidate cleared)" if clear_recovery else "")
            )
    return 0


def add_parsers(sub: Any) -> None:
    # status
    p = sub.add_parser(
        "status",
        help="Show worktree git status (read); annotate this worktree's disposition (write)",
    )
    p.add_argument("--json", action="store_true")
    p.add_argument(
        "--mux-details",
        action="store_true",
        help="Include mux session attached/detached status (JSON only)",
    )
    p.add_argument(
        "--summary",
        default=None,
        help="Set this worktree's one-line disposition summary (write mode). "
        "A broader recap -- update it OCCASIONALLY, to fold newly completed "
        "work into the existing summary, not on every sub-task (use "
        "--activity for that).",
    )
    p.add_argument(
        "--activity",
        default=None,
        help="Set this worktree's CURRENT sub-task (write mode). The most "
        "frequently-updated of the three disposition fields -- pass this "
        "every time the immediate focus shifts, even within the same "
        "overall summary/title. Rendered as the Picker row's live "
        "second-line activity when no fresher live-pulse intent is "
        "available.",
    )
    p.add_argument(
        "--title",
        default=None,
        help="Set this worktree's title -- the Picker's headline label "
        "(write mode). Name the worktree's PERSISTENT goal or standing role, "
        "not the current task: set it as soon as that is clear (replacing an "
        "auto-derived first-message title) and revise it only when the "
        "charter, root goal or role changes (use --activity/--summary for "
        "progress). Keep "
        "it identifying (up to 512 normalized characters); compact displays "
        "shorten it without changing the stored title. Put recaps in --summary.",
    )
    p.add_argument(
        "--follow-up",
        dest="follow_up",
        action="store_true",
        help="Flag this worktree as having actionable follow-ups (write mode)",
    )
    p.add_argument(
        "--resolved",
        action="store_true",
        help="Clear the follow-up flag -- this worktree is resolved (write mode)",
    )
    p.add_argument(
        "--paused",
        action="store_true",
        help="Flag this worktree as intentionally idle for now -- purely "
        "informational, never affects finalize/cleanup eligibility "
        "(write mode)",
    )
    p.add_argument(
        "--unpaused",
        action="store_true",
        help="Clear the paused flag (write mode)",
    )
    p.add_argument(
        "--charter-kind",
        default=None,
        choices=(*charter_metadata.VALID_CHARTER_KINDS, ""),
        help="Set owner-authored charter kind: completion, standing, exploratory, or '' to clear",
    )
    p.add_argument(
        "--root-goal",
        default=None,
        help="Set owner-authored outcome-shaped root goal in the worktree charter sidecar",
    )
    p.add_argument(
        "--effort-ref",
        default=None,
        help="Set owner-authored effort path/ref in the worktree charter sidecar",
    )
    p.add_argument(
        "--delivery-bar",
        default=None,
        help="Set owner-authored delivery bar (e.g. merged, live-verified) in the worktree charter sidecar",
    )
    p.add_argument(
        "--startup-policy",
        dest="startup_policy",
        default=None,
        choices=startup_policy.VALID_STARTUP_POLICIES,
        help="Set explicit opt-in startup policy: manual (default), reopen-tab, or auto-embody",
    )
    p.add_argument(
        "--clear-recovery-candidate",
        dest="clear_recovery_candidate",
        action="store_true",
        help="Clear the evidence-only recovery_candidate crash flag on this worktree",
    )
    p.add_argument(
        "--worktree-id",
        default=None,
        help="Target worktree id for write mode (default: inferred from CWD)",
    )
    p.add_argument(
        "--history",
        action="store_true",
        help="Show this worktree's disposition history (summary/title "
        "changes over time); read mode, honors --json / --limit",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=None,
        help="With --history, show only the most recent N entries",
    )


def cmd_status(args: argparse.Namespace) -> int:
    # worktree-status-core: write mode. When any disposition flag is present,
    # annotate THIS worktree (from CWD) and return -- leaving the fleet-wide
    # read path (`status` / `status --json`, no write flags) untouched.
    _summary = getattr(args, "summary", None)
    _title = getattr(args, "title", None)
    _activity = getattr(args, "activity", None)
    _fu = getattr(args, "follow_up", False)
    _res = getattr(args, "resolved", False)
    if _fu and _res:
        output.err("Pass only one of --follow-up / --resolved.")
        return 1
    _follow = True if _fu else (False if _res else None)
    _pa = getattr(args, "paused", False)
    _unpa = getattr(args, "unpaused", False)
    if _pa and _unpa:
        output.err("Pass only one of --paused / --unpaused.")
        return 1
    _paused = True if _pa else (False if _unpa else None)
    _charter_kind = getattr(args, "charter_kind", None)
    _root_goal = getattr(args, "root_goal", None)
    _effort_ref = getattr(args, "effort_ref", None)
    _delivery_bar = getattr(args, "delivery_bar", None)
    _startup_policy = getattr(args, "startup_policy", None)
    _clear_recovery = bool(getattr(args, "clear_recovery_candidate", False))
    has_charter = any(
        val is not None
        for val in (_charter_kind, _root_goal, _effort_ref, _delivery_bar)
    )
    has_startup = _startup_policy is not None or _clear_recovery
    has_disp = (
        _summary is not None or _title is not None or _activity is not None
        or _follow is not None or _paused is not None
    )
    if has_disp or has_charter or has_startup:
        emitted = False
        if has_disp:
            rc = cast(int, _core()._cmd_status_write(
                args, summary=_summary, title=_title, activity=_activity,
                follow_up=_follow, paused=_paused,
            ))
            if rc != 0:
                return rc
            emitted = True
        if has_charter:
            rc = _write_charter_sidecar(
                args,
                charter_kind=_charter_kind,
                root_goal=_root_goal,
                effort_ref=_effort_ref,
                delivery_bar=_delivery_bar,
                emit_output=not emitted and not has_startup,
            )
            if rc != 0:
                return rc
            if not emitted and not has_startup:
                emitted = True
        if has_startup:
            return _write_startup_sidecar(
                args,
                policy=_startup_policy,
                clear_recovery=_clear_recovery,
                emit_output=not emitted,
            )
        return 0

    # worktree-status-core: history read mode (per-worktree), orthogonal to the
    # fleet read below.
    if getattr(args, "history", False):
        return cast(int, _core()._cmd_status_history(args))

    profile_assignment.maintain()
    tracking_path = cfg.tracking_dir()

    records = tracking.list_records(tracking_path)
    if not records:
        if args.json:
            output._json_output({"worktrees": [], "python_cache": python_cache_diagnostics.report()})
            return 0
        print("No tracked worktrees.")
        python_cache_diagnostics.render()
        return 0

    config = cfg.load_config()
    repo = config.default_repo

    # Scan for live sessions to feed into classification
    session_ctx = sessions.scan_sessions_fast(records)
    active_paths = _core()._build_active_paths(records, session_ctx)

    # Mux status (batch query if requested)
    mux_map: dict[str, sessions.MuxInfo] = {}
    if getattr(args, "mux_details", False):
        wt_ids = [rec.worktree_id for rec in records]
        mux_map = sessions.mux_status_for_display(wt_ids)

    # worktree-status-core / #3070: this fleet-wide read used to fetch once PER
    # WORKTREE via `classify_worktree(..., fetch=True, ...)` -- N real, sequential
    # `git fetch` subprocesses (each individually bounded, but with no shared
    # budget) for what is, per repo, the *same* remote-tracking refs. Those refs
    # live in the `.git` common dir a repo's worktrees all share, so one fetch
    # against the **anchor** (mirrors `cmd_sync`'s own "one fetch refreshes the
    # shared upstream ref for every worktree of this repo" pattern) is sufficient
    # -- and only when the repo's own freshness ledger
    # (`tracking.is_repo_fetch_fresh` / `record_repo_fetch_confirmed`, the same
    # ledger the resident status-monitor already relies on for this dedup in
    # `session_catalog.py::_maybe_refresh_repo_freshness`) says it's actually
    # stale, so this command, `cmd_sync`, and the monitor never redundantly
    # re-fetch a repo any of the others just refreshed.
    _distinct_repos = {r.repo for r in records if r.repo}
    if any(not cast(Any, tracking).is_repo_fetch_fresh(r) for r in _distinct_repos):
        if git_ops.has_remote(repo.remote, cwd=repo.anchor):
            try:
                git_ops.fetch(repo.remote, cwd=repo.anchor)
            except Exception:
                pass
            else:
                for _r in _distinct_repos:
                    cast(Any, tracking).record_repo_fetch_confirmed(_r)

    results: list[dict[str, Any]] = []
    with cast(Any, cfg).cached_load_config_scope():
        for rec in records:
            info = git_ops.classify_worktree(
                rec.worktree_path,
                rec.branch,
                fetch=False,
                remote=repo.remote,
                default_branch=repo.default_branch,
                active_paths=active_paths,
            )
            info = worktree_git_facts.apply_tracking_override(rec, info)
            result_entry = _core()._worktree_to_dict(
                rec,
                state_info=info,
                mux_info=mux_map.get(rec.worktree_id),
                session_ctx=session_ctx,
            )
            # Add display helpers for table output
            short_id = rec.worktree_id[-4:] if len(rec.worktree_id) > 4 else rec.worktree_id
            result_entry["short_id"] = short_id
            display_title = rec.title if (rec.title and rec.title != "null") else None
            if not display_title:
                norm = sessions._normalize_path(rec.worktree_path)
                display_title = session_ctx.latest_summary.get(norm)
            if not display_title:
                display_title = info.title or "(none)"
            result_entry["title"] = display_title
            results.append(result_entry)

    if args.json:
        output._json_output({"worktrees": results, "python_cache": python_cache_diagnostics.report()})
        return 0

    # Table output
    STATE_COLORS = {
        "active": "36",
        "unused": "2",
        "completed": "32",
        "wip": "33",
        "dirty": "31",
        "gone": "31",
        "orphan": "35",
    }

    print()
    print(f"🌳 {config.repo_name.replace('-', ' ').title()} -- Worktree Status")
    print()
    print(f"{'ID':<6} {'State':<11} {'Ahead':<7} {'Behind':<8} Title")
    print(f"{'─' * 5:<6} {'─' * 10:<11} {'─' * 6:<7} {'─' * 7:<8} {'─' * 30}")

    for r in results:
        color = STATE_COLORS.get(r.get("state", ""), "0")
        state_str = (
            f"\033[{color}m{r.get('state', ''):<11}\033[0m"
            if output._COLOR
            else f"{r.get('state', ''):<11}"
        )
        print(
            f"{r['short_id']:<6} {state_str} {r.get('ahead', ''):<7} "
            f"{r.get('behind', ''):<8} {r['title']}"
        )

    # Summary
    unused_count = sum(1 for r in results if r.get("state") == "unused")
    completed_count = sum(1 for r in results if r.get("state") == "completed")
    cleanable = unused_count + completed_count

    print()
    if cleanable > 0:
        parts = []
        if completed_count:
            parts.append(f"{completed_count} completed")
        if unused_count:
            parts.append(f"{unused_count} unused")
        print(f"{cleanable} worktree(s) can be cleaned up ({', '.join(parts)}).")
    else:
        print("All worktrees are active.")

    python_cache_diagnostics.render()
    return 0
