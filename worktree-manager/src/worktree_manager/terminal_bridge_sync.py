"""Reactive tab auto-open, duplicate-agent dedup, focus preservation, and manual-close cooldown."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from . import terminal_bridge

DEFAULT_CLOSE_COOLDOWN_S = 300.0


def is_confirmed_agent_tab_pane(
    pane: Mapping[str, Any],
    wt_id: str,
    tab_pane_counts: Mapping[tuple[int | None, int], int],
) -> bool:
    """True only for a single-pane tab with explicit agent identity (never splits or cwd-only shells)."""
    tab_id = pane.get("tab_id")
    if type(tab_id) is not int:
        return False
    raw_wid = pane.get("window_id")
    wid = raw_wid if type(raw_wid) is int else None
    if tab_pane_counts.get((wid, tab_id), 1) > 1:
        return False
    if str(pane.get("origin_env_id") or "").strip():
        return True
    raw_uv = pane.get("user_vars")
    if isinstance(raw_uv, Mapping) and str(raw_uv.get("WT_ID") or "").strip() == wt_id:
        return True
    tab_title = str(pane.get("tab_title") or "").strip()
    return bool(tab_title and wt_id in tab_title)


def select_duplicate_agent_closes(
    existing: Sequence[Mapping[str, Any]],
    *,
    wt_id: str,
    origin_env_id: str,
    machine: str = "",
    env: str = "",
    is_local: bool = True,
    tab_pane_counts: Mapping[tuple[int | None, int], int],
    focused_pane_ids: set[int] | frozenset[int],
    seen_dup_close_panes: set[int],
) -> tuple[list[Mapping[str, Any]], list[dict[str, Any]]]:
    """Select confirmed duplicate single-pane agent tabs across distinct ``tab_id``s to close."""
    confirmed = [
        p for p in existing
        if is_confirmed_agent_tab_pane(p, wt_id, tab_pane_counts)
    ]
    distinct_tabs = {
        (p.get("window_id") if type(p.get("window_id")) is int else None, p["tab_id"])
        for p in confirmed
    }
    if len(distinct_tabs) <= 1:
        return list(existing), []
    ordered = sorted(
        confirmed,
        key=lambda p: (
            0 if (p.get("is_focused") is True or p.get("pane_id") in focused_pane_ids) else 1,
            p.get("tab_id") if type(p.get("tab_id")) is int else 10**9,
            p.get("pane_id") if type(p.get("pane_id")) is int else 10**9,
        ),
    )
    kept_pid = ordered[0].get("pane_id")
    closed_here: set[int] = set()
    closes: list[dict[str, Any]] = []
    for dup in ordered[1:]:
        dup_pid = dup.get("pane_id")
        if type(dup_pid) is int and dup_pid != kept_pid and dup_pid not in seen_dup_close_panes:
            seen_dup_close_panes.add(dup_pid)
            closed_here.add(dup_pid)
            closes.append({
                "op": "close",
                "pane_id": dup_pid,
                "tab_id": dup.get("tab_id"),
                "window_id": dup.get("window_id"),
                "worktree_id": wt_id,
                "origin_env_id": origin_env_id,
                "machine": machine,
                "env": env,
                "is_local": is_local,
                "kept_pane_id": kept_pid,
                "reason": "duplicate-agent",
            })
    return [p for p in existing if p.get("pane_id") not in closed_here], closes


def is_confirmed_agent_identity(pane: Mapping[str, Any], wt_id: str) -> bool:
    """True when *pane* carries explicit agent identity (not an untitled cwd-only shell)."""
    if str(pane.get("origin_env_id") or "").strip():
        return True
    raw_uv = pane.get("user_vars")
    if isinstance(raw_uv, Mapping) and str(raw_uv.get("WT_ID") or "").strip() == wt_id:
        return True
    tab_title = str(pane.get("tab_title") or "").strip()
    return bool(tab_title and wt_id in tab_title)


def revalidate_duplicate_close(
    item: Mapping[str, Any],
    *,
    terminal_caller: Callable[[dict[str, Any]], dict[str, Any]],
    duplicate_wt_ids: set[str] | frozenset[str],
    duplicate_tags_for_wt: Mapping[str, set[str]],
) -> tuple[bool, str]:
    """Re-list live panes before auto-closing a duplicate so recycled or cross-origin tabs are never killed."""
    listed = terminal_caller({"op": "list"})
    if listed.get("ok") is not True or not isinstance(listed.get("panes"), list):
        return False, "could not revalidate live panes before closing duplicate tab"
    live_panes = [p for p in listed["panes"] if isinstance(p, Mapping)]
    tab_counts: dict[tuple[int | None, int], int] = {}
    for p in live_panes:
        tid = p.get("tab_id")
        if type(tid) is int:
            raw_wid = p.get("window_id")
            wid = raw_wid if type(raw_wid) is int else None
            tab_counts[(wid, tid)] = tab_counts.get((wid, tid), 0) + 1
    target_pid = item.get("pane_id")
    expected_tid = item.get("tab_id")
    expected_wid = item.get("window_id")
    wt_id = str(item.get("worktree_id") or "").strip()
    origin_env_id = str(item.get("origin_env_id") or "").strip().lower()
    explicit_origin = bool(origin_env_id)
    target_pane = next((p for p in live_panes if p.get("pane_id") == target_pid), None)
    if target_pane is None:
        return False, f"pane {target_pid} is no longer open"
    if type(expected_tid) is int and target_pane.get("tab_id") != expected_tid:
        return False, f"pane {target_pid} tab_id changed (recycled after mux restart)"
    if type(expected_wid) is int and target_pane.get("window_id") != expected_wid:
        return False, f"pane {target_pid} window_id changed (recycled after mux restart)"
    if not terminal_bridge.pane_matches_entry(
        target_pane,
        item,
        duplicate_wt_ids=duplicate_wt_ids,
        duplicate_tags_for_wt=duplicate_tags_for_wt,
        explicit_origin=explicit_origin,
    ):
        return False, f"pane {target_pid} no longer matches origin/worktree {origin_env_id or wt_id!r}"
    if not is_confirmed_agent_tab_pane(target_pane, wt_id, tab_counts):
        return False, f"pane {target_pid} is no longer a confirmed single-pane agent tab"
    # Verify a distinct surviving confirmed tab for the EXACT same origin+worktree is still open.
    target_tab_key = (
        target_pane.get("window_id") if type(target_pane.get("window_id")) is int else None,
        target_pane.get("tab_id"),
    )
    has_survivor = any(
        p.get("pane_id") != target_pid
        and (
            p.get("window_id") if type(p.get("window_id")) is int else None,
            p.get("tab_id"),
        ) != target_tab_key
        and terminal_bridge.pane_matches_entry(
            p,
            item,
            duplicate_wt_ids=duplicate_wt_ids,
            duplicate_tags_for_wt=duplicate_tags_for_wt,
            explicit_origin=explicit_origin,
        )
        and is_confirmed_agent_tab_pane(p, wt_id, tab_counts)
        for p in live_panes
    )
    if not has_survivor:
        return False, f"no distinct surviving duplicate tab remains for {origin_env_id or wt_id!r}"
    return True, ""


def extract_focused_pane_id(
    panes_resp: Mapping[str, Any],
    panes: Sequence[Mapping[str, Any]],
) -> tuple[dict[int | None, int], int | None]:
    """Resolve unambiguous focused pane ID(s) per window and globally.

    Prefers explicit ``focused_pane_id`` / ``is_focused`` metadata reported by
    ``wezterm cli list-clients``; falls back to the single-``is_active``-per-window
    heuristic for drivers that do not emit explicit focus metadata.
    """
    focused_by_window: dict[int | None, list[int]] = {}
    all_focused: list[int] = []
    top_focused = panes_resp.get("focused_pane_id")
    if type(top_focused) is int and top_focused >= 0:
        for pane in panes:
            if pane.get("pane_id") == top_focused:
                raw_wid = pane.get("window_id")
                wid = raw_wid if type(raw_wid) is int else None
                return ({wid: top_focused}, top_focused)
        return ({None: top_focused}, top_focused)

    for pane in panes:
        if pane.get("is_focused") is True and type(pane.get("pane_id")) is int:
            pid = pane["pane_id"]
            raw_wid = pane.get("window_id")
            wid = raw_wid if type(raw_wid) is int else None
            focused_by_window.setdefault(wid, []).append(pid)
            all_focused.append(pid)
    if all_focused:
        per_win = {w: pids[0] for w, pids in focused_by_window.items() if len(pids) == 1}
        return per_win, (all_focused[0] if len(all_focused) == 1 else None)

    active_by_window: dict[int | None, list[int]] = {}
    all_active: list[int] = []
    for pane in panes:
        if pane.get("is_active") is True and type(pane.get("pane_id")) is int:
            pid = pane["pane_id"]
            raw_wid = pane.get("window_id")
            wid = raw_wid if type(raw_wid) is int else None
            active_by_window.setdefault(wid, []).append(pid)
            all_active.append(pid)
    per_win_active = {w: pids[0] for w, pids in active_by_window.items() if len(pids) == 1}
    unique_active = all_active[0] if len(all_active) == 1 else None
    return per_win_active, unique_active


def auto_open_mux_signature(snapshot: Mapping[str, Any], *, include_remote: bool) -> str:
    """Stable digest of CLI mux-roster, attach-readiness, age & source-availability fields."""
    raw_entries = snapshot.get("entries")
    rows: list[tuple[str, str, bool, bool, bool, bool, str, str]] = []
    if isinstance(raw_entries, list):
        for entry in raw_entries:
            if not isinstance(entry, Mapping):
                continue
            wt_id = str(entry.get("worktree_id") or "").strip()
            if not wt_id:
                continue
            is_local = bool(entry.get("is_local", True))
            if not is_local and not include_remote:
                continue
            origin = str(entry.get("origin_env_id") or "").strip().lower()
            status = str(entry.get("status") or "").strip().lower()
            state = str(entry.get("state") or "").strip().lower()
            is_terminal = status in terminal_bridge._TERMINAL_STATES or state in terminal_bridge._TERMINAL_STATES
            raw_attach = entry.get("attach_argv")
            attach_ready = isinstance(raw_attach, list) and len(raw_attach) > 0
            iface = str(entry.get("interface") or "cli").strip().lower()
            started_at = str(entry.get("started_at") or "").strip()
            rows.append((
                origin, wt_id, is_local, bool(entry.get("mux_live", False)),
                is_terminal, attach_ready, iface, started_at,
            ))
    rows.sort()
    payload = {
        "local_available": bool(snapshot.get("local_available", True)),
        "mirror_available": bool(snapshot.get("mirror_available", True)),
        "rows": rows,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _unpack_closed_record(raw: Any) -> tuple[bool, float | None]:
    """Decode ``user_closed_targets`` values (supports ``(is_local, closed_at)`` and legacy ``bool``)."""
    if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[0], bool):
        ts = float(raw[1]) if isinstance(raw[1], (int, float)) else None
        return raw[0], ts
    return bool(raw), None


def sync_auto_open_tabs(
    project: str,
    snapshot: Mapping[str, Any],
    *,
    include_remote: bool,
    terminal_caller: Callable[[dict[str, Any]], dict[str, Any]],
    last_open_targets: dict[tuple[str, str], bool],
    user_closed_targets: dict[tuple[str, str], Any],
    terminal_state: dict[str, Any] | None = None,
    close_cooldown_s: float = DEFAULT_CLOSE_COOLDOWN_S,
    now_fn: Callable[[], float] | None = None,
) -> int:
    """Auto-open tabs for active CLI agents, dedup active-agent duplicates, preserve focus, and honor close cooldown."""
    raw_entries = snapshot.get("entries")
    entries: list[Mapping[str, Any]] = (
        [e for e in raw_entries if isinstance(e, Mapping)]
        if isinstance(raw_entries, list)
        else []
    )
    local_available = bool(snapshot.get("local_available", True))
    mirror_available = bool(snapshot.get("mirror_available", True))
    panes_resp = terminal_caller({"op": "list"})
    if panes_resp.get("ok") is not True or not isinstance(panes_resp.get("panes"), list):
        # Never cold-launch a terminal in the background when no terminal window is active
        # or when the active driver is open-only (unsupported-op).
        # Clear any scheduled cooldown wakeup so a closed GUI never busy-loops while retaining
        # user_closed_targets for when the terminal returns.
        if terminal_state is not None:
            terminal_state["available"] = False
            terminal_state["had_errors"] = False
            terminal_state["next_cooldown_expiry"] = None
        return 0
    if terminal_state is not None:
        terminal_state["available"] = True
        terminal_state["had_errors"] = False
    panes: list[Mapping[str, Any]] = [p for p in panes_resp["panes"] if isinstance(p, Mapping)]

    now_mono = now_fn() if now_fn is not None else time.monotonic()
    cooldown = max(0.0, float(close_cooldown_s))
    dup_wt_ids, dup_tags = terminal_bridge._origin_collision_sets(entries)
    current_open: dict[tuple[str, str], bool] = {}
    current_live_cli: dict[tuple[str, str], bool] = {}
    for entry in entries:
        wt_id = str(entry.get("worktree_id") or "").strip()
        if not wt_id:
            continue
        is_local = bool(entry.get("is_local", True))
        if not is_local and not include_remote:
            continue
        status = str(entry.get("status") or "").strip().lower()
        state = str(entry.get("state") or "").strip().lower()
        origin = str(entry.get("origin_env_id") or "").strip().lower()
        key = (origin, wt_id)
        is_terminal = status in terminal_bridge._TERMINAL_STATES or state in terminal_bridge._TERMINAL_STATES
        if (
            not is_terminal
            and bool(entry.get("mux_live", False))
            and terminal_bridge.is_cli_agent_entry(entry)
        ):
            current_live_cli[key] = is_local
        if any(
            terminal_bridge.pane_matches_entry(
                p, entry, duplicate_wt_ids=dup_wt_ids, duplicate_tags_for_wt=dup_tags,
            )
            for p in panes
        ):
            current_open[key] = is_local

    # Targets that disappeared from open panes while their CLI mux stayed live were closed manually.
    for vanished, van_is_local in list(last_open_targets.items()):
        if vanished not in current_open and vanished in current_live_cli:
            if vanished not in user_closed_targets:
                user_closed_targets[vanished] = (van_is_local, now_mono)

    # Clear suppression when reopened, stopped, or cooldown has elapsed.
    earliest_expiry: float | None = None
    for suppressed, raw_rec in list(user_closed_targets.items()):
        sup_is_local, closed_at = _unpack_closed_record(raw_rec)
        if suppressed in current_open:
            user_closed_targets.pop(suppressed, None)
            continue
        source_avail = local_available if sup_is_local else mirror_available
        if source_avail and suppressed not in current_live_cli:
            user_closed_targets.pop(suppressed, None)
            continue
        if closed_at is not None and cooldown >= 0.0:
            expiry = closed_at + cooldown
            if now_mono >= expiry:
                user_closed_targets.pop(suppressed, None)
                continue
            if earliest_expiry is None or expiry < earliest_expiry:
                earliest_expiry = expiry
    if terminal_state is not None:
        terminal_state["next_cooldown_expiry"] = earliest_expiry

    active_pane_by_window, unique_fallback_pane = extract_focused_pane_id(panes_resp, panes)
    resolved_focused_ids: set[int] = set(active_pane_by_window.values())
    if unique_fallback_pane is not None:
        resolved_focused_ids.add(unique_fallback_pane)
    plan = terminal_bridge.plan_tab_reconcile(
        entries, panes, include_remote=include_remote, startup_only=False,
        focused_pane_ids=resolved_focused_ids,
    )
    filtered_open = tuple(
        item for item in plan.open_background_mux
        if (str(item.get("origin_env_id") or "").strip().lower(), str(item.get("worktree_id") or "").strip())
        not in user_closed_targets
    )
    opened_count = 0
    newly_opened: dict[tuple[str, str], bool] = {}
    if filtered_open or plan.update_titles or plan.close_duplicate_tabs:
        closed_dup_ids = {
            int(item["pane_id"])
            for item in plan.close_duplicate_tabs
            if type(item.get("pane_id")) is int
        }
        filtered_plan = terminal_bridge.TabReconcilePlan(
            open_background_mux=filtered_open,
            open_parked_recovery=(),
            update_titles=plan.update_titles,
            stale_final_tabs=plan.stale_final_tabs,
            close_duplicate_tabs=plan.close_duplicate_tabs,
            duplicate_wt_ids=plan.duplicate_wt_ids,
            duplicate_tags_for_wt=plan.duplicate_tags_for_wt,
        )
        outcome = terminal_bridge.apply_tab_reconcile(
            filtered_plan, project=project, dry_run=False, terminal_caller=terminal_caller,
        )
        raw_errors = outcome.get("errors")
        if terminal_state is not None:
            terminal_state["had_errors"] = bool(
                outcome.get("ok") is not True
                or (isinstance(raw_errors, list) and len(raw_errors) > 0)
            )
        planned_locality = {
            (str(item.get("origin_env_id") or "").strip().lower(), str(item.get("worktree_id") or "").strip()): bool(item.get("is_local", True))
            for item in filtered_open
        }
        affected_windows: set[int | None] = set()
        raw_applied = outcome.get("applied")
        if isinstance(raw_applied, list):
            for rec in raw_applied:
                if isinstance(rec, Mapping) and rec.get("action") == "background-mux":
                    opened_count += 1
                    nested_res = rec.get("result")
                    raw_rec_wid = (
                        nested_res.get("window_id")
                        if isinstance(nested_res, Mapping) and nested_res.get("window_id") is not None
                        else rec.get("window_id")
                    )
                    affected_windows.add(raw_rec_wid if type(raw_rec_wid) is int else None)
                    wt_opened = str(rec.get("worktree_id") or "").strip()
                    origin_opened = str(rec.get("origin_env_id") or "").strip().lower()
                    if wt_opened:
                        pair = (origin_opened, wt_opened)
                        newly_opened[pair] = planned_locality.get(pair, True)
        open_errored = isinstance(raw_errors, list) and any(
            isinstance(err, Mapping) and err.get("action") == "background-mux"
            for err in raw_errors
        )
        if filtered_open and (opened_count > 0 or open_errored):
            if open_errored and not affected_windows:
                affected_windows.add(None)
            restored: set[int] = set()
            for wid in affected_windows:
                restore_pid = (
                    active_pane_by_window.get(wid)
                    if wid is not None
                    else unique_fallback_pane
                )
                if restore_pid is None and unique_fallback_pane is not None:
                    restore_pid = unique_fallback_pane
                if (
                    restore_pid is not None
                    and restore_pid not in restored
                    and restore_pid not in closed_dup_ids
                ):
                    restored.add(restore_pid)
                    try:
                        terminal_caller({"op": "focus", "pane_id": restore_pid})
                    except Exception:
                        pass

    retained_unavailable = {
        key: is_loc
        for key, is_loc in last_open_targets.items()
        if not (local_available if is_loc else mirror_available)
    }
    last_open_targets.clear()
    last_open_targets.update(retained_unavailable)
    last_open_targets.update(current_open)
    last_open_targets.update(newly_opened)
    return opened_count
