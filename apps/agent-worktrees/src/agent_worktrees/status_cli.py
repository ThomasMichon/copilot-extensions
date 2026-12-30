"""Worktree status read surface extracted from ``__main__``."""

from __future__ import annotations

import argparse
import inspect
import os
import platform
import subprocess
import threading
import time
from typing import Any, cast

from . import batch_classify, charter_metadata, config as cfg
from . import git_ops, list_watchdog, output, profile_assignment, push_timeout, python_cache_diagnostics, sessions, startup_policy, tracking, worktree_identity
from . import worktree_git_facts

STATUS_DEADLINE_ENV = "AGENT_WORKTREES_STATUS_DEADLINE_SECONDS"
DEFAULT_STATUS_DEADLINE_SECONDS = 30.0
STATUS_FETCH_TIMEOUT_SECONDS = 10.0
STATUS_MUX_BUDGET_SECONDS = 5.0
_DEFAULT_MUX_STATUS_FOR_DISPLAY = sessions.mux_status_for_display


def _resolve_status_deadline_seconds() -> float:
    raw = os.environ.get(STATUS_DEADLINE_ENV, "").strip()
    if raw:
        try:
            value = float(raw)
            if 1.0 <= value <= 300.0:
                return value
        except ValueError:
            pass
    return DEFAULT_STATUS_DEADLINE_SECONDS


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        p.name == name or p.kind == inspect.Parameter.VAR_KEYWORD
        for p in params
    )


def _unavailable_session_context(
    records: list[tracking.WorktreeRecord],
) -> sessions.SessionContext:
    ctx = sessions.SessionContext()
    for rec in records:
        if rec.worktree_path:
            ctx.unavailable_paths.add(sessions._normalize_path(rec.worktree_path))
    return ctx


def _status_mux_bounded(
    wt_ids: list[str],
    deadline: list_watchdog.ListDeadline,
) -> tuple[dict[str, sessions.MuxInfo], bool, bool]:
    """Observe display mux status within a dedicated short slice of *deadline*.

    Returns ``(mux_map, degraded, deadline_exceeded)``.
    """
    if not wt_ids:
        return {}, False, False
    if deadline.expired():
        return {wt_id: sessions.MuxInfo(observed=False) for wt_id in wt_ids}, True, True
    if sessions.mux_status_for_display is not _DEFAULT_MUX_STATUS_FOR_DISPLAY:
        mux_map = sessions.mux_status_for_display(wt_ids)
        degraded = any(not getattr(info, "observed", True) for info in mux_map.values())
        return mux_map, degraded, False

    mux_budget = deadline.capped(STATUS_MUX_BUDGET_SECONDS, floor=0.0)
    if mux_budget <= 0.0:
        return {wt_id: sessions.MuxInfo(observed=False) for wt_id in wt_ids}, True, True

    if cast(Any, getattr(sessions, "platform", platform)).system() == "Windows":
        from .psmux_observation import display_status

        mux_map = display_status(wt_ids, timeout=mux_budget)
        unobserved = any(not getattr(info, "observed", True) for info in mux_map.values())
        return mux_map, unobserved, deadline.expired()

    mux_deadline = list_watchdog.ListDeadline(time.monotonic() + mux_budget)
    all_sessions = sessions._list_mux_sessions(timeout=mux_budget)
    if all_sessions is not None:
        return (
            {
                wt_id: (
                    sessions.MuxInfo(exists=True, clients=all_sessions[sess_name])
                    if (sess_name := sessions.mux_session_name(wt_id)) in all_sessions
                    else sessions.MuxInfo(exists=False, clients=0)
                )
                for wt_id in wt_ids
            },
            False,
            False,
        )

    result: dict[str, sessions.MuxInfo] = {}
    degraded = False
    timed_out = False
    for wt_id in wt_ids:
        rem = mux_deadline.remaining()
        if rem <= 0.0 or deadline.expired():
            result[wt_id] = sessions.MuxInfo(observed=False)
            degraded = True
            timed_out = True
            continue
        try:
            exists = sessions.has_mux_session(wt_id, strict=True, timeout=rem)
            result[wt_id] = sessions.MuxInfo(exists=exists, clients=None)
        except Exception:
            result[wt_id] = sessions.MuxInfo(observed=False)
            degraded = True
            if mux_deadline.expired() or deadline.expired():
                timed_out = True
    return result, degraded, timed_out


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

    budget = _resolve_status_deadline_seconds()
    with list_watchdog.list_guard(deadline_seconds=budget) as deadline:
        with push_timeout.probe_deadline_scope(deadline.deadline):
            return _cmd_status_fleet(args, deadline=deadline)


def _cmd_status_fleet(
    args: argparse.Namespace,
    *,
    deadline: list_watchdog.ListDeadline,
) -> int:
    degraded = False
    deadline_exceeded = False

    if deadline.expired():
        degraded = True
        deadline_exceeded = True
    else:
        if _accepts_kwarg(profile_assignment.maintain, "deadline"):
            profile_assignment.maintain(deadline=deadline)
        else:
            profile_assignment.maintain()
        if deadline.expired():
            degraded = True
            deadline_exceeded = True
    tracking_path = cfg.tracking_dir()

    records = tracking.list_records(tracking_path)
    if not records:
        if args.json:
            empty_payload: dict[str, Any] = {
                "worktrees": [],
                "python_cache": python_cache_diagnostics.report(),
            }
            if degraded:
                empty_payload["degraded"] = True
            if deadline_exceeded:
                empty_payload["deadline_exceeded"] = True
            output._json_output(empty_payload)
            return 0
        print("No tracked worktrees.")
        python_cache_diagnostics.render()
        return 0

    config = cfg.load_config()
    repo = config.default_repo

    # Scan for live sessions to feed into classification
    if deadline.expired():
        session_ctx = _unavailable_session_context(records)
        degraded = True
        deadline_exceeded = True
    else:
        if _accepts_kwarg(sessions.scan_sessions_fast, "deadline"):
            session_ctx = sessions.scan_sessions_fast(records, deadline=deadline)
        else:
            session_ctx = sessions.scan_sessions_fast(records)
        if session_ctx.unavailable_paths:
            degraded = True
            if deadline.expired():
                deadline_exceeded = True
    active_paths = _core()._build_active_paths(records, session_ctx)

    # Mux status (bounded batch query if requested)
    mux_map: dict[str, sessions.MuxInfo] = {}
    if getattr(args, "mux_details", False):
        wt_ids = [rec.worktree_id for rec in records]
        mux_map, mux_degraded, mux_timed_out = _status_mux_bounded(wt_ids, deadline)
        degraded = degraded or mux_degraded
        deadline_exceeded = deadline_exceeded or mux_timed_out

    # worktree-status-core / #3070: fetch at most once against the default anchor
    # when stale, bounded by the shared command deadline, and confirm freshness
    # only for repo identities backed by that anchor.
    configured_repos = getattr(config, "repos", None) or {}
    default_repo_name = getattr(config, "repo_name", "")
    default_keys = {default_repo_name} | {
        name for name, cfg_repo in configured_repos.items()
        if cfg_repo is repo or cfg_repo == repo
    }
    anchor_repos = {
        r.repo for r in records
        if r.repo and (r.repo in default_keys or r.repo not in configured_repos)
    }
    if any(not cast(Any, tracking).is_repo_fetch_fresh(r) for r in anchor_repos):
        if deadline.expired():
            degraded = True
            deadline_exceeded = True
        else:
            try:
                has_rem = git_ops.has_remote(repo.remote, cwd=repo.anchor)
            except subprocess.TimeoutExpired:
                has_rem = False
                degraded = True
                if deadline.expired():
                    deadline_exceeded = True
            if has_rem:
                fetch_timeout = deadline.capped(STATUS_FETCH_TIMEOUT_SECONDS, floor=0.0)
                if fetch_timeout <= 0.0:
                    degraded = True
                    deadline_exceeded = True
                else:
                    fetch_kwargs: dict[str, Any] = {"cwd": repo.anchor}
                    if _accepts_kwarg(git_ops.fetch, "timeout"):
                        fetch_kwargs["timeout"] = fetch_timeout
                    if repo.default_branch and _accepts_kwarg(git_ops.fetch, "branch"):
                        fetch_kwargs["branch"] = repo.default_branch
                    try:
                        git_ops.fetch(repo.remote, **fetch_kwargs)
                    except Exception:
                        degraded = True
                        if deadline.expired():
                            deadline_exceeded = True
                    else:
                        for _r in anchor_repos:
                            cast(Any, tracking).record_repo_fetch_confirmed(_r)

    skipped_lock = threading.Lock()
    unavailable_ids: set[str] = set()
    deadline_skipped_ids: set[str] = set()
    completed_ids: set[str] = set()
    cleanup_errors: list[push_timeout.ObservationCleanupError] = []
    windows_obs = git_ops._windows_observation()
    accepts_obs_deadline = _accepts_kwarg(git_ops.classify_worktree, "observation_deadline")

    def _retain_cleanup_error(err: push_timeout.ObservationCleanupError) -> None:
        with skipped_lock:
            if not any(existing is err for existing in cleanup_errors):
                cleanup_errors.append(err)

    def _classify_one(
        rec: tracking.WorktreeRecord,
        *,
        repo: cfg.RepoConfig,
        active_paths: set[str],
        session_ctx: sessions.SessionContext | None = None,
    ) -> git_ops.WorktreeStateInfo:
        del session_ctx
        if deadline.expired() or (
            windows_obs and deadline.remaining() <= push_timeout.OBSERVATION_CLEANUP_SECONDS
        ):
            with skipped_lock:
                unavailable_ids.add(rec.worktree_id)
                deadline_skipped_ids.add(rec.worktree_id)
            return git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNKNOWN)
        classify_kwargs: dict[str, Any] = {
            "fetch": False,
            "remote": repo.remote,
            "default_branch": repo.default_branch,
            "active_paths": active_paths,
        }
        if windows_obs and accepts_obs_deadline:
            classify_kwargs["observation_deadline"] = deadline.deadline
        info = git_ops.classify_worktree(rec.worktree_path, rec.branch, **classify_kwargs)
        with skipped_lock:
            if info.state == git_ops.WorktreeState.UNKNOWN:
                unavailable_ids.add(rec.worktree_id)
                if deadline.expired() or (
                    windows_obs and deadline.remaining() <= push_timeout.OBSERVATION_CLEANUP_SECONDS
                ):
                    deadline_skipped_ids.add(rec.worktree_id)
            else:
                completed_ids.add(rec.worktree_id)
        return info

    results: list[dict[str, Any]] = []
    with cast(Any, cfg).cached_load_config_scope():
        try:
            state_map = batch_classify.classify_records_bounded(
                records,
                session_ctx,
                repo=repo,
                active_paths=active_paths,
                classify_one=_classify_one,
                deadline=deadline,
                on_cleanup_error=_retain_cleanup_error,
            )
        except push_timeout.ObservationCleanupError as exc:
            _retain_cleanup_error(exc)
            cancellation: BaseException | None = None
            unresolved: push_timeout.ObservationCleanupError | None = None
            settle_until = time.monotonic() + min(1.0, max(0.0, deadline.remaining()))
            for err in cleanup_errors:
                cause = getattr(err, "operation_error", None)
                if cancellation is None and isinstance(cause, (KeyboardInterrupt, SystemExit)):
                    cancellation = cause
                settled = bool(getattr(err, "_settled", False))
                while not settled:
                    try:
                        settled = err.try_settle() is True
                    except Exception:
                        settled = False
                        break
                    if settled or time.monotonic() >= settle_until:
                        break
                    time.sleep(0.05)
                if not settled and unresolved is None:
                    unresolved = err
            if cancellation is not None:
                raise cancellation from (unresolved or exc)
            if unresolved is not None:
                raise unresolved
            state_map = {}
            degraded = True
            for rec in records:
                unavailable_ids.add(rec.worktree_id)

        for rec in records:
            if rec.worktree_id not in completed_ids or rec.worktree_id not in state_map:
                unavailable_ids.add(rec.worktree_id)
                if rec.worktree_id not in state_map or deadline.expired():
                    deadline_skipped_ids.add(rec.worktree_id)

        if unavailable_ids:
            degraded = True
        if deadline_skipped_ids:
            deadline_exceeded = True

        for rec in records:
            if rec.worktree_id in unavailable_ids:
                result_entry = _core()._worktree_to_dict(
                    rec,
                    state_info=None,
                    mux_info=mux_map.get(rec.worktree_id),
                    session_ctx=session_ctx,
                )
                result_entry["state"] = git_ops.WorktreeState.UNKNOWN.value
                result_entry["classification_unavailable"] = True
                info_title = ""
            else:
                info = worktree_git_facts.apply_tracking_override(rec, state_map[rec.worktree_id])
                result_entry = _core()._worktree_to_dict(
                    rec,
                    state_info=info,
                    mux_info=mux_map.get(rec.worktree_id),
                    session_ctx=session_ctx,
                )
                info_title = info.title
            # Add display helpers for table output
            short_id = rec.worktree_id[-4:] if len(rec.worktree_id) > 4 else rec.worktree_id
            result_entry["short_id"] = short_id
            display_title = rec.title if (rec.title and rec.title != "null") else None
            if not display_title:
                norm = sessions._normalize_path(rec.worktree_path)
                display_title = session_ctx.latest_summary.get(norm)
            if not display_title:
                display_title = info_title or "(none)"
            result_entry["title"] = display_title
            results.append(result_entry)

    if args.json:
        payload: dict[str, Any] = {
            "worktrees": results,
            "python_cache": python_cache_diagnostics.report(),
        }
        if degraded:
            payload["degraded"] = True
        if deadline_exceeded:
            payload["deadline_exceeded"] = True
        output._json_output(payload)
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
    elif deadline_skipped_ids:
        print(f"Status degraded: {len(deadline_skipped_ids)} worktree(s) skipped after deadline.")
    elif unavailable_ids:
        print(f"Status degraded: {len(unavailable_ids)} worktree(s) could not be classified.")
    elif degraded:
        print("Status degraded: some observations were unavailable.")
    else:
        print("All worktrees are active.")

    python_cache_diagnostics.render()
    return 0
