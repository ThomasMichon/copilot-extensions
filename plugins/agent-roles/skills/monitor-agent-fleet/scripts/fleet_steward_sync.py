"""Live fleet-cache reconciliation, 4-hour guidance freshness, and actionable PR checks."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fleet_steward_deps import solve_dependency_graph
from fleet_steward_schema import (
    DEFAULT_GUIDANCE_MAX_AGE_S,
    DEFAULT_SYNC_MAX_AGE_S,
    LedgerError,
    derive_short_id,
    row_to_worktree,
    utc_now,
)
from fleet_steward_store import upsert_worktree

# Finalization comes from explicit lifecycle status, never derived git state "completed".
_FINALIZED_LIFECYCLE = frozenset({"finalized", "archived"})
_LIVE_BRIDGE_STATES = frozenset({"running", "live"})
_LIVE_WORKTREE_STATES = frozenset({"running", "active", "live"})
_INACTIVE_SNAPSHOT_STATES = frozenset({"dormant", "inactive", "exited", "stopped"})
_INACTIVE_WORKTREE_STATES = frozenset(
    {"idle", "dormant", "merged", "completed", "complete", "wip", "dirty", "unused", "convo"}
)
_ACTIONABLE_REVIEW_STATES = frozenset({"changes_requested", "request_changes"})
_TERMINAL_PR_STATES = frozenset({"merged", "closed"})


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row is not None else None


def _meta_set(conn: sqlite3.Connection, key: str, value: str, *, commit: bool = True) -> None:
    conn.execute(
        "INSERT INTO schema_meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    if commit:
        conn.commit()


def _normalize_pr_entry(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        num = raw.get("number")
        if num is None:
            return None
        entry: dict[str, Any] = {
            "number": int(num) if str(num).isdigit() else num,
            "repo": str(raw.get("repo") or "").strip(),
        }
        raw_state = raw.get("state")
        if isinstance(raw_state, str) and raw_state.strip():
            entry["state"] = raw_state.strip().lower()
        for key in ("url", "review_state", "checks_state", "merge_ready", "provider", "head_sha"):
            if key in raw and raw.get(key) is not None and raw.get(key) != "":
                entry[key] = raw[key]
        return entry
    if isinstance(raw, str) and "#" in raw:
        repo, num_s = raw.rsplit("#", 1)
        if num_s.strip().isdigit():
            # Bare string PR reference carries no lifecycle state; omit 'state' so it cannot overwrite terminal state.
            return {"repo": repo.strip(), "number": int(num_s.strip())}
    return None


def _merge_pr_lists(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge live PR observations into existing tracked PR list without clobbering richer or terminal state."""
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in existing:
        norm = _normalize_pr_entry(item)
        if norm is not None:
            by_key[(norm["repo"].lower(), str(norm["number"]))] = dict(norm)
    for item in incoming:
        norm = _normalize_pr_entry(item)
        if norm is None:
            continue
        key = (norm["repo"].lower(), str(norm["number"]))
        prev = by_key.get(key, {})
        merged = dict(prev)
        prev_sha = str(prev.get("head_sha") or "").strip()
        new_sha = str(norm.get("head_sha") or "").strip()
        if prev_sha and new_sha and prev_sha != new_sha:
            for stale_k in ("review_state", "checks_state", "merge_ready"):
                merged.pop(stale_k, None)
        for k, v in norm.items():
            if k == "state":
                prev_st = str(prev.get("state") or "").lower()
                if prev_st in _TERMINAL_PR_STATES and str(v).lower() not in _TERMINAL_PR_STATES:
                    continue
            merged[k] = v
        if "state" not in merged:
            merged["state"] = "open"
        by_key[key] = merged
    return [by_key[k] for k in sorted(by_key)]


def _parse_epoch_or_iso(raw: Any) -> datetime | None:
    if isinstance(raw, (int, float)) and raw > 0:
        try:
            return datetime.fromtimestamp(float(raw), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(raw, str):
        return _parse_iso_utc(raw)
    return None


def _combine_liveness(a: str, b: str) -> str:
    """Combine tri-state liveness ('live' > 'inactive' > 'unknown')."""
    if a == "live" or b == "live":
        return "live"
    if a == "inactive" or b == "inactive":
        return "inactive"
    return "unknown"


def _extract_bridge_observations(payload: Any, default_project: str = "") -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Extract normalized observations from ``agent-bridge list --fleet`` or ``/api/v1/fleet-snapshot``."""
    obs: dict[str, dict[str, Any]] = {}
    meta: dict[str, Any] = {}
    if not isinstance(payload, dict):
        return obs, meta

    if "bridges" in payload and isinstance(payload["bridges"], list):
        meta["source"] = "agent-bridge-fleet"
        raw_fs = payload.get("fleet_summary")
        fleet_summary: dict[str, Any] = raw_fs if isinstance(raw_fs, dict) else {}
        meta["fleet_summary"] = fleet_summary or None
        meta["unreachable_hosts"] = payload.get("unreachable_hosts") or []
        reachable_count = fleet_summary.get("reachable_count")
        meta["usable"] = (
            reachable_count > 0 if isinstance(reachable_count, int) else len(payload["bridges"]) > 0
        )
        observed_dt = _parse_epoch_or_iso(payload.get("observed_at") or payload.get("generated_at"))
        if observed_dt is not None:
            meta["observed_at"] = observed_dt.replace(microsecond=0).isoformat()
        for b in payload["bridges"]:
            if not isinstance(b, dict):
                continue
            wid = str(b.get("worktree_id") or "").strip()
            if not wid:
                continue
            raw_disp = b.get("disposition")
            disp: dict[str, Any] = raw_disp if isinstance(raw_disp, dict) else {}
            status = str(b.get("status") or "").strip().lower()
            live_flag = b.get("live")
            if live_flag is True or status in _LIVE_BRIDGE_STATES:
                liveness = "live"
            elif status == "dormant" and live_flag is False:
                liveness = "inactive"
            else:
                liveness = "unknown"
            obs[wid] = {
                "worktree_id": wid,
                "short_id": derive_short_id(wid),
                "host": str(b.get("machine") or "").strip(),
                "project": str(b.get("project") or default_project).strip(),
                "liveness": liveness,
                "finalized": status in _FINALIZED_LIFECYCLE,
                "title": str(b.get("title") or "").strip(),
                "activity": str(disp.get("activity") or "").strip(),
                "summary": str(disp.get("summary") or "").strip(),
                "follow_up": disp.get("follow_up"),
                "open_prs": [],
                "pending_question": "",
            }
    else:
        raw_items = payload.get("agents") if isinstance(payload.get("agents"), list) else payload.get("worktrees")
        if isinstance(raw_items, list):
            meta["source"] = payload.get("source") or "fleet-snapshot"
            freshness = str(payload.get("inventory_freshness") or "").strip().lower()
            meta["inventory_freshness"] = freshness or None
            meta["usable"] = freshness == "fresh"
            snap_dt = _parse_epoch_or_iso(payload.get("snapshot_at") or payload.get("observed_at"))
            age_s = payload.get("snapshot_age_s")
            if snap_dt is not None:
                if isinstance(age_s, (int, float)) and age_s > 0:
                    snap_dt = snap_dt - timedelta(seconds=float(age_s))
                meta["observed_at"] = snap_dt.replace(microsecond=0).isoformat()
            if freshness in ("stale", "advisory", "unavailable", "unknown"):
                # Stale/unproven snapshot is coverage evidence only; do not overwrite ledger rows.
                meta["stale_row_count"] = len(raw_items)
                return obs, meta
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                wid = str(item.get("worktree_id") or item.get("id") or "").strip()
                if not wid:
                    continue
                state = str(item.get("state") or item.get("status") or "").strip().lower()
                turn_state = str(item.get("turn_state") or "").strip().lower()
                # Snapshot 'active' reflects lifecycle status, not confirmed session liveness.
                if state in _LIVE_BRIDGE_STATES or turn_state == "running":
                    liveness = "live"
                elif state in _INACTIVE_SNAPSHOT_STATES:
                    liveness = "inactive"
                else:
                    liveness = "unknown"
                prs = [
                    p for p in (_normalize_pr_entry(x) for x in (item.get("open_prs") or []))
                    if p is not None
                ]
                obs[wid] = {
                    "worktree_id": wid,
                    "short_id": derive_short_id(wid),
                    "host": str(item.get("machine") or item.get("host") or "").strip(),
                    "project": str(item.get("repo") or item.get("project") or default_project).strip(),
                    "liveness": liveness,
                    "finalized": state in _FINALIZED_LIFECYCLE,
                    "title": str(item.get("title") or "").strip(),
                    "activity": str(item.get("activity") or item.get("recent_activity") or "").strip(),
                    "summary": str(item.get("summary") or "").strip(),
                    "effort": str(item.get("effort") or "").strip(),
                    "open_prs": prs,
                    "pending_question": str(item.get("pending_question") or "").strip(),
                }
    return obs, meta


def _is_stale_or_unproven(obj: dict[str, Any]) -> bool:
    """Return True when a worktree roster payload/host is explicitly stale, advisory, or unproven."""
    raw_avail = obj.get("availability")
    avail: dict[str, Any] = raw_avail if isinstance(raw_avail, dict) else {}
    avail_status = str(avail.get("status") or "").strip().lower()
    if avail_status in ("stale", "advisory", "unavailable", "unknown"):
        return True
    raw_proj = obj.get("projection")
    proj: dict[str, Any] = raw_proj if isinstance(raw_proj, dict) else {}
    freshness = proj.get("freshness")
    if isinstance(freshness, dict):
        if freshness.get("fresh") is False or freshness.get("stale") is True:
            return True
        f_status = str(freshness.get("status") or "").strip().lower()
        if f_status in ("stale", "advisory", "expired", "unavailable", "unknown"):
            return True
    elif isinstance(freshness, str) and freshness.strip().lower() in (
        "stale",
        "advisory",
        "expired",
        "unavailable",
        "unknown",
    ):
        return True
    return False


def _extract_worktrees_observations(payload: Any, default_project: str = "") -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Extract normalized observations from ``agent-worktrees fleet --json`` or ``list --passive --json``."""
    obs: dict[str, dict[str, Any]] = {}
    meta: dict[str, Any] = {"source": "agent-worktrees-cache", "usable": False}
    rows_with_host: list[tuple[str, dict[str, Any], bool]] = []
    source_dts: list[datetime] = []

    if isinstance(payload, list):
        rows_with_host = [("", r, False) for r in payload if isinstance(r, dict)]
        meta["usable"] = True
    elif isinstance(payload, dict):
        top_stale = _is_stale_or_unproven(payload)
        raw_proj = payload.get("projection")
        proj: dict[str, Any] = raw_proj if isinstance(raw_proj, dict) else {}
        pdt = _parse_epoch_or_iso(proj.get("observed_at") or payload.get("observed_at"))
        if pdt is not None and not top_stale:
            source_dts.append(pdt)
        if isinstance(payload.get("hosts"), list):
            unreachable: list[str] = []
            stale_hosts: list[str] = []
            fresh_reachable_hosts = 0
            for host_entry in payload["hosts"]:
                if not isinstance(host_entry, dict):
                    continue
                hname = str(host_entry.get("machine") or host_entry.get("host") or "").strip()
                if host_entry.get("reachable") is False:
                    if hname:
                        unreachable.append(hname)
                    continue
                host_stale = top_stale or _is_stale_or_unproven(host_entry)
                if host_stale:
                    if hname:
                        stale_hosts.append(hname)
                    # Stale/advisory host rosters are coverage evidence only; never mutate ledger rows.
                    continue
                fresh_reachable_hosts += 1
                raw_hproj = host_entry.get("projection")
                hproj: dict[str, Any] = raw_hproj if isinstance(raw_hproj, dict) else {}
                hdt = _parse_epoch_or_iso(hproj.get("observed_at") or host_entry.get("observed_at"))
                if hdt is not None:
                    source_dts.append(hdt)
                for w in host_entry.get("worktrees") or []:
                    if isinstance(w, dict):
                        rows_with_host.append((hname, w, False))
            meta["unreachable_hosts"] = unreachable
            meta["stale_hosts"] = stale_hosts
            meta["usable"] = fresh_reachable_hosts > 0
        elif isinstance(payload.get("worktrees"), list):
            meta["stale"] = top_stale
            meta["usable"] = not top_stale
            if not top_stale:
                for w in payload["worktrees"]:
                    if isinstance(w, dict):
                        rows_with_host.append(("", w, False))

    if source_dts:
        meta["observed_at"] = min(source_dts).replace(microsecond=0).isoformat()

    for fallback_host, w, row_stale in rows_with_host:
        if row_stale or _is_stale_or_unproven(w):
            continue
        wid = str(w.get("id") or w.get("worktree_id") or "").strip()
        if not wid:
            continue
        lifecycle = str(w.get("status") or "").strip().lower()
        derived = str(w.get("state") or "").strip().lower()
        host = str(w.get("execution_machine") or w.get("machine") or w.get("host") or fallback_host).strip()

        lock_live = w.get("session_lock_live")
        bound_live = w.get("session_bound_live")
        bridge_live = w.get("session_bridge_live")
        raw_sids = w.get("live_session_ids")
        live_sids: list[Any] = raw_sids if isinstance(raw_sids, list) else []
        has_live_signal = (
            derived in _LIVE_WORKTREE_STATES
            or lock_live is True
            or bound_live is True
            or bridge_live is True
            or len(live_sids) > 0
        )
        if has_live_signal:
            liveness = "live"
        elif derived in _INACTIVE_WORKTREE_STATES:
            liveness = "inactive"
        else:
            liveness = "unknown"

        prs: list[dict[str, Any]] = []
        raw_pr = w.get("pr")
        if isinstance(raw_pr, dict) and raw_pr.get("number") is not None:
            norm = _normalize_pr_entry(raw_pr)
            if norm is not None:
                prs.append(norm)
        for key in ("prs", "open_prs"):
            raw_list = w.get(key)
            if isinstance(raw_list, list):
                for p in raw_list:
                    norm = _normalize_pr_entry(p)
                    if norm is not None:
                        prs.append(norm)
        raw_effort = w.get("active_effort")
        active_effort: dict[str, Any] = raw_effort if isinstance(raw_effort, dict) else {}
        obs[wid] = {
            "worktree_id": wid,
            "short_id": derive_short_id(wid),
            "host": host,
            "project": str(w.get("repo") or w.get("project") or default_project).strip(),
            "liveness": liveness,
            "finalized": lifecycle in _FINALIZED_LIFECYCLE,
            "title": str(w.get("title") or "").strip(),
            "activity": str(w.get("activity") or "").strip(),
            "summary": str(w.get("summary") or "").strip(),
            "effort": str(active_effort.get("path") or "").strip(),
            "open_prs": prs,
            "pending_question": "",
        }
    return obs, meta


def _extract_pr_status_enrichment(payload: Any) -> dict[tuple[str, str], dict[str, Any]]:
    """Parse ``agent-pull-requests status --json`` / ``pr-status --json`` / ``gh pr view --json``."""
    entries: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        if isinstance(payload.get("prs"), list):
            entries = [x for x in payload["prs"] if isinstance(x, dict)]
        elif isinstance(payload.get("items"), list):
            entries = [x for x in payload["items"] if isinstance(x, dict)]
        else:
            entries = [payload]
    elif isinstance(payload, list):
        entries = [x for x in payload if isinstance(x, dict)]

    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in entries:
        num = item.get("pr") if item.get("pr") is not None else item.get("number")
        if num is None:
            continue
        repo = str(item.get("repo") or "").strip()
        raw_live = item.get("live")
        live_block: dict[str, Any] = raw_live if isinstance(raw_live, dict) else {}
        pr_state = str(
            item.get("pr_state") or live_block.get("pr_state") or item.get("state") or live_block.get("state") or "open"
        ).strip().lower()
        if item.get("merged") is True or live_block.get("merged") is True or item.get("mergedAt"):
            pr_state = "merged"

        review_observed = False
        review_state = ""
        if "review_state" in item:
            review_observed = True
            review_state = str(item.get("review_state") or "").strip().lower()
        elif "verdict" in live_block:
            review_observed = True
            v_str = str(live_block.get("verdict") or "").strip().lower()
            review_state = "changes_requested" if v_str == "request_changes" else v_str
        elif isinstance(item.get("reviewDecision"), str) and item["reviewDecision"].strip():
            review_observed = True
            review_state = item["reviewDecision"].strip().lower()
        elif isinstance(item.get("reviews"), list):
            review_observed = True
            latest_by_reviewer: dict[str, str] = {}
            for idx, rv in enumerate(item["reviews"]):
                if not isinstance(rv, dict) or rv.get("dismissed") or rv.get("stale"):
                    continue
                st = str(rv.get("state") or "").strip().lower()
                if st not in ("changes_requested", "request_changes", "approved"):
                    continue
                norm_st = "changes_requested" if st == "request_changes" else st
                raw_author = rv.get("author") or rv.get("user")
                reviewer = (
                    str(raw_author.get("login") or "").strip().lower()
                    if isinstance(raw_author, dict)
                    else str(raw_author or f"anon:{idx}").strip().lower()
                )
                latest_by_reviewer[reviewer] = norm_st
            if any(v == "changes_requested" for v in latest_by_reviewer.values()):
                review_state = "changes_requested"
            elif any(v == "approved" for v in latest_by_reviewer.values()):
                review_state = "approved"
        elif "reviewDecision" in item:
            review_observed = True
            review_state = ""

        checks_observed = False
        checks_state = ""
        if "checks_state" in item:
            checks_observed = True
            checks_state = str(item.get("checks_state") or "").strip().lower()
        elif "checks_state" in live_block:
            checks_observed = True
            checks_state = str(live_block.get("checks_state") or "").strip().lower()
        rollup = item.get("statusCheckRollup")
        if isinstance(rollup, list) and rollup and not checks_observed:
            checks_observed = True
            states = [
                str(c.get("conclusion") or c.get("state") or "").strip().lower()
                for c in rollup
                if isinstance(c, dict)
            ]
            if any(v in ("failure", "error", "timed_out") for v in states):
                checks_state = "failure"
            elif states:
                checks_state = "success"

        raw_merge = item.get("merge")
        merge_info: dict[str, Any] = raw_merge if isinstance(raw_merge, dict) else {}
        merge_ready_observed = False
        merge_ready_val = False
        if "merge_ready" in item and isinstance(item["merge_ready"], bool):
            merge_ready_observed = True
            merge_ready_val = item["merge_ready"]
        elif "ready_for_direct_merge" in merge_info and isinstance(merge_info["ready_for_direct_merge"], bool):
            merge_ready_observed = True
            merge_ready_val = merge_info["ready_for_direct_merge"]

        enriched: dict[str, Any] = {
            "repo": repo,
            "number": int(num) if str(num).isdigit() else num,
            "state": pr_state,
        }
        if review_observed:
            enriched["review_state"] = review_state
        if checks_observed:
            enriched["checks_state"] = checks_state
        if merge_ready_observed:
            enriched["merge_ready"] = merge_ready_val
        by_key[(repo.lower(), str(enriched["number"]))] = enriched
    return by_key


def sync_fleet_state(
    conn: sqlite3.Connection,
    *,
    bridge_payload: Any = None,
    worktrees_payload: Any = None,
    pr_status_payload: Any = None,
    default_project: str = "",
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Reconcile live fleet status cache snapshots and optional PR-status payloads into the ledger."""
    if bridge_payload is None and worktrees_payload is None and pr_status_payload is None:
        raise LedgerError("Provide --bridge-fleet, --worktrees-fleet, and/or --pr-status input", exit_code=2)

    now = now_iso or utc_now()
    now_dt = _parse_iso_utc(now) or datetime.now(timezone.utc)
    b_obs, b_meta = _extract_bridge_observations(bridge_payload, default_project)
    w_obs, w_meta = _extract_worktrees_observations(worktrees_payload, default_project)
    pr_enrich = _extract_pr_status_enrichment(pr_status_payload)

    combined: dict[str, dict[str, Any]] = {}
    for wid in sorted(set(b_obs) | set(w_obs)):
        b = b_obs.get(wid, {})
        w = w_obs.get(wid, {})
        merged_prs = _merge_pr_lists(w.get("open_prs") or [], b.get("open_prs") or [])
        combined[wid] = {
            "worktree_id": wid,
            "short_id": b.get("short_id") or w.get("short_id") or derive_short_id(wid),
            "host": w.get("host") or b.get("host") or "unknown",
            "project": w.get("project") or b.get("project") or default_project,
            "liveness": _combine_liveness(str(b.get("liveness") or "unknown"), str(w.get("liveness") or "unknown")),
            "finalized": bool(w.get("finalized") or b.get("finalized")),
            "title": b.get("title") or w.get("title") or "",
            "activity": b.get("activity") or w.get("activity") or "",
            "summary": b.get("summary") or w.get("summary") or "",
            "effort": w.get("effort") or b.get("effort") or "",
            "open_prs": merged_prs,
            "pending_question": b.get("pending_question") or "",
        }

    inserted: list[str] = []
    updated: list[str] = []
    transitions: list[dict[str, str]] = []
    newly_finalized: list[str] = []
    effective_sync_at: str | None = None

    conn.execute("BEGIN IMMEDIATE")
    try:
        existing_rows = {
            str(r["worktree_id"]): row_to_worktree(r)
            for r in conn.execute("SELECT * FROM worktrees").fetchall()
        }
        open_dep_wts = {
            str(r["worktree_id"])
            for r in conn.execute(
                "SELECT DISTINCT worktree_id FROM worktree_dependencies WHERE status = 'open'"
            ).fetchall()
        }
        referenced_upstreams = {
            str(r["dep_ref"])
            for r in conn.execute(
                "SELECT DISTINCT dep_ref FROM worktree_dependencies WHERE status = 'open' AND dep_kind = 'worktree'"
            ).fetchall()
        }

        for wid, item in combined.items():
            prev = existing_rows.get(wid)
            live_brief = item["activity"] or item["summary"] or item["title"]
            if prev is None:
                if item["finalized"]:
                    if wid not in referenced_upstreams:
                        continue
                    upsert_worktree(
                        conn,
                        wid,
                        short_id=item["short_id"],
                        host=item["host"],
                        project=item["project"],
                        root_goal=item["title"],
                        root_source="agent-stated" if item["title"] else "missing",
                        effort_ref=item["effort"],
                        disposition="finalized",
                        triage_status="aligned",
                        active_prs=item["open_prs"],
                        last_delta_at=now,
                        brief=live_brief,
                        updated_at=now,
                        commit=False,
                    )
                    inserted.append(wid)
                    newly_finalized.append(wid)
                    continue
                disp = "running" if item["liveness"] == "live" else ("dormant" if item["liveness"] == "inactive" else "unknown")
                upsert_worktree(
                    conn,
                    wid,
                    short_id=item["short_id"],
                    host=item["host"],
                    project=item["project"],
                    root_goal=item["title"],
                    root_source="agent-stated" if item["title"] else "missing",
                    effort_ref=item["effort"],
                    disposition=disp,
                    triage_status="unreviewed",
                    active_prs=item["open_prs"],
                    last_delta_at=now,
                    brief=live_brief,
                    updated_at=now,
                    commit=False,
                )
                inserted.append(wid)
                continue

            prev_disp = prev["disposition"]
            new_disp: str | None = None
            clear_wait_fields = False
            if item["finalized"]:
                if prev_disp != "finalized":
                    new_disp = "finalized"
                    newly_finalized.append(wid)
            elif prev_disp == "finalized":
                # Do not oscillate an already-finalized row back to running on stale session info.
                new_disp = None
            elif item["liveness"] == "live" and prev_disp not in ("running", "productive_wait", "waste"):
                new_disp = "running"
            elif item["liveness"] == "inactive" and prev_disp == "running":
                # Confirmed inactive: retain required_wait if open structured deps or explicit blocker exist; else requeue.
                has_blocker = bool((prev.get("blocker") or "").strip())
                if wid in open_dep_wts or has_blocker:
                    new_disp = "required_wait"
                else:
                    new_disp = "dormant"
                    clear_wait_fields = True

            updated_prs: list[dict[str, Any]] | None = (
                _merge_pr_lists(prev.get("active_prs") or [], item["open_prs"])
                if item["open_prs"]
                else None
            )
            prs_changed = updated_prs is not None and updated_prs != (prev.get("active_prs") or [])
            brief_update = live_brief if (live_brief and live_brief != prev.get("brief")) else None
            effort_update = item["effort"] if (item["effort"] and not prev.get("effort_ref")) else None
            project_update = item["project"] if (item["project"] and not prev.get("project")) else None

            if new_disp is not None or prs_changed or brief_update or effort_update or project_update:
                upsert_worktree(
                    conn,
                    wid,
                    project=project_update,
                    effort_ref=effort_update,
                    disposition=new_disp,
                    wait_class="" if clear_wait_fields else None,
                    blocker="" if clear_wait_fields else None,
                    active_prs=updated_prs if prs_changed else None,
                    last_delta_at=now if (new_disp is not None or prs_changed) else None,
                    brief=brief_update,
                    updated_at=now,
                    commit=False,
                )
                updated.append(wid)
                if new_disp is not None:
                    transitions.append({"worktree_id": wid, "from": prev_disp, "to": new_disp})

        # Apply explicit PR-status enrichment across tracked worktrees.
        if pr_enrich:
            all_rows = [row_to_worktree(r) for r in conn.execute("SELECT * FROM worktrees WHERE disposition != 'finalized'").fetchall()]
            repos_by_num: dict[str, set[str]] = {}
            for wt in all_rows:
                for pr in wt.get("active_prs") or []:
                    if isinstance(pr, dict) and pr.get("number") is not None:
                        repos_by_num.setdefault(str(pr["number"]), set()).add(str(pr.get("repo") or "").strip().lower())
            for wt in all_rows:
                cur_prs = wt.get("active_prs") or []
                if not cur_prs:
                    continue
                new_prs: list[dict[str, Any]] = []
                changed = False
                for pr in cur_prs:
                    if not isinstance(pr, dict) or pr.get("number") is None:
                        new_prs.append(pr)
                        continue
                    repo_l = str(pr.get("repo") or "").strip().lower()
                    num_s = str(pr.get("number"))
                    match = pr_enrich.get((repo_l, num_s))
                    if match is None and ("", num_s) in pr_enrich and len(repos_by_num.get(num_s, set())) == 1:
                        match = {**pr_enrich[("", num_s)], "repo": str(pr.get("repo") or "").strip()}
                    elif match is None and not repo_l:
                        cands = [v for (rk, nk), v in pr_enrich.items() if nk == num_s]
                        if len(cands) == 1:
                            match = cands[0]
                    if match is not None:
                        merged_pr = {**pr, **match}
                        if merged_pr != pr:
                            changed = True
                        new_prs.append(merged_pr)
                    else:
                        new_prs.append(pr)
                if changed:
                    upsert_worktree(
                        conn,
                        wt["worktree_id"],
                        active_prs=new_prs,
                        last_delta_at=now,
                        updated_at=now,
                        commit=False,
                    )
                    if wt["worktree_id"] not in updated:
                        updated.append(wt["worktree_id"])

        sources = [m for m in (b_meta, w_meta) if m]
        usable_sources = [m for m in sources if m.get("usable")]
        source_obs_dts = [
            dt for dt in (_parse_iso_utc(str(m.get("observed_at") or "")) for m in usable_sources) if dt is not None
        ]
        _meta_set(conn, "last_fleet_sync_attempt_at", now, commit=False)
        if usable_sources:
            eff_dt = min(now_dt, min(source_obs_dts)) if source_obs_dts else now_dt
            effective_sync_at = eff_dt.replace(microsecond=0).isoformat()
            _meta_set(conn, "last_fleet_sync_at", effective_sync_at, commit=False)

        sync_summary = {
            "attempted_at": now,
            "synced_at": effective_sync_at,
            "observed_count": len(combined),
            "inserted_count": len(inserted),
            "updated_count": len(updated),
            "transitions": transitions,
            "sources": sources,
        }
        _meta_set(conn, "last_fleet_sync_summary_json", json.dumps(sync_summary, sort_keys=True), commit=False)
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise

    # Automatically solve the dependency graph after syncing so finalized worktrees / merged PRs unblock dependents.
    solver = solve_dependency_graph(conn, now_iso=now, apply=True)
    return {
        "attempted_at": now,
        "synced_at": effective_sync_at,
        "observed_count": len(combined),
        "inserted": inserted,
        "updated": updated,
        "transitions": transitions,
        "newly_finalized": newly_finalized,
        "sources": sources,
        "dependency_solver": {
            "auto_satisfied_count": len(solver["auto_satisfied"]),
            "unblocked_worktrees": solver["unblocked_worktrees"],
            "ready_queue_count": len(solver["ready_queue"]),
        },
    }


def record_guidance_refresh(
    conn: sqlite3.Connection,
    *,
    worktree_head: str = "",
    upstream_behind: int = 0,
    plugin_ref: str = "",
    plugin_drift: bool = False,
    re_read_files: list[str] | None = None,
    note: str = "",
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Record a completed steward worktree pull-forward + instruction re-read."""
    if upstream_behind < 0:
        raise LedgerError("--behind must be >= 0", exit_code=2)
    now = now_iso or utc_now()
    record = {
        "refreshed_at": now,
        "worktree_head": worktree_head.strip(),
        "upstream_behind": int(upstream_behind),
        "plugin_ref": plugin_ref.strip(),
        "plugin_drift": bool(plugin_drift),
        "re_read_files": [str(f).strip() for f in (re_read_files or []) if str(f).strip()],
        "note": note.strip(),
    }
    _meta_set(conn, "guidance_refresh_json", json.dumps(record, sort_keys=True), commit=True)
    return record


def _git_behind_count(worktree_dir: Path) -> int | None:
    try:
        sym = subprocess.run(
            ["git", "-C", str(worktree_dir), "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        target_ref = sym.stdout.strip() if sym.returncode == 0 and sym.stdout.strip() else "@{u}"
        res = subprocess.run(
            ["git", "-C", str(worktree_dir), "rev-list", "--count", f"HEAD..{target_ref}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip().isdigit():
            return int(res.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _dir_content_digest(directory: Path) -> str | None:
    """Compute a deterministic SHA-256 digest of relative file paths and bytes under *directory*."""
    if not directory.is_dir():
        return None
    hasher = hashlib.sha256()
    files = sorted(
        (
            p
            for p in directory.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
        ),
        key=lambda p: p.relative_to(directory).as_posix(),
    )
    for p in files:
        rel = p.relative_to(directory).as_posix().encode("utf-8")
        hasher.update(rel + b"\0")
        try:
            hasher.update(p.read_bytes())
        except OSError:
            return None
        hasher.update(b"\0")
    return hasher.hexdigest()


def check_guidance_freshness(
    conn: sqlite3.Connection,
    *,
    max_age_s: int = DEFAULT_GUIDANCE_MAX_AGE_S,
    worktree_dir: str | None = None,
    installed_plugin_dir: str | None = None,
    promoted_plugin_dir: str | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Check whether steward worktree guidance and plugin payload meet the <=4h freshness SLA."""
    now = now_iso or utc_now()
    now_dt = _parse_iso_utc(now) or datetime.now(timezone.utc)
    raw = _meta_get(conn, "guidance_refresh_json")
    record: dict[str, Any] = {}
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                record = parsed
        except json.JSONDecodeError:
            record = {}

    reasons: list[str] = []
    age_s: int | None = None
    refreshed_at = record.get("refreshed_at")
    if not refreshed_at:
        reasons.append("never refreshed (run worktree pull-forward + instruction re-read + `guidance record`)")
    else:
        dt = _parse_iso_utc(str(refreshed_at))
        if dt is None:
            reasons.append(f"unparseable guidance refresh timestamp {refreshed_at!r}")
        else:
            age_s = max(0, int((now_dt - dt).total_seconds()))
            if age_s > max_age_s:
                hours = round(age_s / 3600.0, 1)
                limit_h = round(max_age_s / 3600.0, 1)
                reasons.append(f"guidance refresh is {hours}h old (exceeds {limit_h}h SLA)")

    recorded_behind = int(record.get("upstream_behind") or 0)
    if recorded_behind > 0:
        reasons.append(f"steward worktree is {recorded_behind} commit(s) behind upstream")
    if record.get("plugin_drift"):
        reasons.append("installed plugin payload lags promoted footprint (escalate to 4h maintainer)")

    live_behind: int | None = None
    if worktree_dir:
        live_behind = _git_behind_count(Path(worktree_dir).expanduser())
        if live_behind is not None and live_behind > 0:
            reasons.append(f"live worktree {worktree_dir} is {live_behind} commit(s) behind upstream")

    live_plugin_drift = False
    if installed_plugin_dir and promoted_plugin_dir:
        inst_digest = _dir_content_digest(Path(installed_plugin_dir).expanduser())
        prom_digest = _dir_content_digest(Path(promoted_plugin_dir).expanduser())
        if inst_digest is None or prom_digest is None:
            live_plugin_drift = True
            reasons.append(
                "installed-plugins or local-promoted-footprint path unavailable "
                "(cannot verify plugin convergence)"
            )
        elif inst_digest != prom_digest:
            live_plugin_drift = True
            reasons.append(
                "installed-plugins payload content differs from local-promoted-footprint "
                "(invoke promoted scripts & escalate to 4h maintainer)"
            )

    status = "fresh" if not reasons else ("missing" if not refreshed_at else "stale")
    return {
        "fresh": not reasons,
        "status": status,
        "checked_at": now,
        "refreshed_at": refreshed_at,
        "age_s": age_s,
        "max_age_s": max_age_s,
        "live_behind": live_behind,
        "live_plugin_drift": live_plugin_drift,
        "record": record,
        "reasons": reasons,
    }


def check_fleet_sync_freshness(
    conn: sqlite3.Connection,
    *,
    max_age_s: int = DEFAULT_SYNC_MAX_AGE_S,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Check whether live fleet status cache was synced into the ledger recently."""
    now = now_iso or utc_now()
    now_dt = _parse_iso_utc(now) or datetime.now(timezone.utc)
    synced_at = _meta_get(conn, "last_fleet_sync_at")
    if not synced_at:
        return {
            "fresh": False,
            "status": "missing",
            "synced_at": None,
            "age_s": None,
            "max_age_s": max_age_s,
            "reason": "no live fleet-cache sync recorded (`sync --bridge-fleet ... --worktrees-fleet ...`)",
        }
    dt = _parse_iso_utc(synced_at)
    if dt is None:
        return {
            "fresh": False,
            "status": "invalid",
            "synced_at": synced_at,
            "age_s": None,
            "max_age_s": max_age_s,
            "reason": f"invalid last_fleet_sync_at {synced_at!r}",
        }
    age_s = max(0, int((now_dt - dt).total_seconds()))
    fresh = age_s <= max_age_s
    return {
        "fresh": fresh,
        "status": "fresh" if fresh else "stale",
        "synced_at": synced_at,
        "age_s": age_s,
        "max_age_s": max_age_s,
        "reason": "" if fresh else f"fleet sync is {round(age_s / 60.0, 1)}m old (exceeds {round(max_age_s / 60.0, 1)}m)",
    }


def detect_pr_actions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Surface open PRs needing immediate author follow-up (changes_requested, failing CI, or merge-ready)."""
    actions: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT worktree_id, short_id, host, disposition, active_prs_json FROM worktrees WHERE disposition != 'finalized'"
    ).fetchall()
    for r in rows:
        try:
            prs = json.loads(r["active_prs_json"] or "[]")
        except json.JSONDecodeError:
            continue
        if not isinstance(prs, list):
            continue
        for pr in prs:
            if not isinstance(pr, dict):
                continue
            state = str(pr.get("state") or "open").strip().lower()
            if state in ("merged", "closed", "draft"):
                continue
            review_state = str(pr.get("review_state") or "").strip().lower()
            checks_state = str(pr.get("checks_state") or "").strip().lower()
            merge_ready = pr.get("merge_ready") is True
            reason = ""
            if review_state in _ACTIONABLE_REVIEW_STATES:
                reason = "changes_requested"
            elif checks_state in ("failure", "error"):
                reason = "checks_failed"
            elif merge_ready:
                reason = "merge_ready"
            if reason:
                repo = str(pr.get("repo") or "").strip()
                num = pr.get("number")
                pr_label = f"{repo}#{num}" if repo else f"#{num}"
                actions.append(
                    {
                        "worktree_id": str(r["worktree_id"]),
                        "short_id": str(r["short_id"]),
                        "host": str(r["host"]),
                        "disposition": str(r["disposition"]),
                        "pr": pr_label,
                        "reason": reason,
                    }
                )
    actions.sort(key=lambda a: (0 if a["reason"] == "changes_requested" else 1, a["short_id"], a["pr"]))
    return actions
