"""Live fleet-cache reconciliation, 4-hour guidance freshness, and actionable PR checks."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import datetime, timezone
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

_TERMINAL_STATES = frozenset({"finalized", "completed", "complete", "archived"})
_RUNNING_STATES = frozenset({"running", "active"})
_ACTIONABLE_REVIEW_STATES = frozenset({"changes_requested", "request_changes"})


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
            "state": str(raw.get("state") or "open").strip().lower(),
        }
        for key in ("url", "review_state", "checks_state", "merge_ready", "provider", "head_sha"):
            if raw.get(key) is not None and raw.get(key) != "":
                entry[key] = raw[key]
        return entry
    if isinstance(raw, str) and "#" in raw:
        repo, num_s = raw.rsplit("#", 1)
        if num_s.strip().isdigit():
            return {"repo": repo.strip(), "number": int(num_s.strip()), "state": "open"}
    return None


def _merge_pr_lists(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge live PR observations into existing tracked PR list without dropping richer review metadata."""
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
        merged = {**prev, **norm}
        by_key[key] = merged
    return [by_key[k] for k in sorted(by_key)]


def _extract_bridge_observations(payload: Any, default_project: str = "") -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Extract normalized worktree observations from ``agent-bridge list --fleet`` or ``/api/v1/fleet-snapshot``."""
    obs: dict[str, dict[str, Any]] = {}
    meta: dict[str, Any] = {}
    if not isinstance(payload, dict):
        return obs, meta

    if "bridges" in payload and isinstance(payload["bridges"], list):
        meta["source"] = "agent-bridge-fleet"
        meta["fleet_summary"] = payload.get("fleet_summary")
        meta["unreachable_hosts"] = payload.get("unreachable_hosts") or []
        for b in payload["bridges"]:
            if not isinstance(b, dict):
                continue
            wid = str(b.get("worktree_id") or "").strip()
            if not wid:
                continue
            raw_disp = b.get("disposition")
            disp: dict[str, Any] = raw_disp if isinstance(raw_disp, dict) else {}
            status = str(b.get("status") or "").strip().lower()
            live = b.get("live") is True or status in _RUNNING_STATES
            obs[wid] = {
                "worktree_id": wid,
                "short_id": derive_short_id(wid),
                "host": str(b.get("machine") or "").strip(),
                "project": str(b.get("project") or default_project).strip(),
                "live_running": live,
                "finalized": status in _TERMINAL_STATES,
                "title": str(b.get("title") or "").strip(),
                "activity": str(disp.get("activity") or "").strip(),
                "summary": str(disp.get("summary") or "").strip(),
                "follow_up": disp.get("follow_up"),
                "open_prs": [],
                "pending_question": "",
            }
    elif "worktrees" in payload and isinstance(payload["worktrees"], list):
        meta["source"] = payload.get("source") or "fleet-snapshot"
        meta["inventory_freshness"] = payload.get("inventory_freshness")
        for item in payload["worktrees"]:
            if not isinstance(item, dict):
                continue
            wid = str(item.get("worktree_id") or item.get("id") or "").strip()
            if not wid:
                continue
            state = str(item.get("state") or item.get("status") or "").strip().lower()
            prs = [
                p for p in (_normalize_pr_entry(x) for x in (item.get("open_prs") or []))
                if p is not None
            ]
            obs[wid] = {
                "worktree_id": wid,
                "short_id": derive_short_id(wid),
                "host": str(item.get("machine") or item.get("host") or "").strip(),
                "project": str(item.get("repo") or item.get("project") or default_project).strip(),
                "live_running": state in _RUNNING_STATES,
                "finalized": state in _TERMINAL_STATES,
                "title": str(item.get("title") or "").strip(),
                "activity": str(item.get("activity") or item.get("recent_activity") or "").strip(),
                "summary": str(item.get("summary") or "").strip(),
                "effort": str(item.get("effort") or "").strip(),
                "open_prs": prs,
                "pending_question": str(item.get("pending_question") or "").strip(),
            }
    return obs, meta


def _extract_worktrees_observations(payload: Any, default_project: str = "") -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Extract normalized observations from ``agent-worktrees fleet --json`` or ``list --passive --json``."""
    obs: dict[str, dict[str, Any]] = {}
    meta: dict[str, Any] = {"source": "agent-worktrees-cache"}
    rows_with_host: list[tuple[str, dict[str, Any]]] = []

    if isinstance(payload, list):
        rows_with_host = [("", r) for r in payload if isinstance(r, dict)]
    elif isinstance(payload, dict):
        if isinstance(payload.get("hosts"), list):
            unreachable: list[str] = []
            for host_entry in payload["hosts"]:
                if not isinstance(host_entry, dict):
                    continue
                hname = str(host_entry.get("machine") or host_entry.get("host") or "").strip()
                if host_entry.get("reachable") is False:
                    if hname:
                        unreachable.append(hname)
                    continue
                for w in host_entry.get("worktrees") or []:
                    if isinstance(w, dict):
                        rows_with_host.append((hname, w))
            meta["unreachable_hosts"] = unreachable
        elif isinstance(payload.get("worktrees"), list):
            for w in payload["worktrees"]:
                if isinstance(w, dict):
                    rows_with_host.append(("", w))

    for fallback_host, w in rows_with_host:
        wid = str(w.get("id") or w.get("worktree_id") or "").strip()
        if not wid:
            continue
        lifecycle = str(w.get("status") or "").strip().lower()
        derived = str(w.get("state") or "").strip().lower()
        host = str(w.get("execution_machine") or w.get("machine") or w.get("host") or fallback_host).strip()
        prs: list[dict[str, Any]] = []
        raw_pr = w.get("pr")
        if isinstance(raw_pr, dict) and raw_pr.get("number") is not None:
            norm = _normalize_pr_entry(raw_pr)
            if norm is not None:
                prs.append(norm)
        for p in w.get("open_prs") or []:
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
            "live_running": derived == "active",
            "finalized": lifecycle in _TERMINAL_STATES or derived in _TERMINAL_STATES,
            "title": str(w.get("title") or "").strip(),
            "activity": str(w.get("activity") or "").strip(),
            "summary": str(w.get("summary") or "").strip(),
            "effort": str(active_effort.get("path") or "").strip(),
            "open_prs": prs,
            "pending_question": "",
        }
    return obs, meta


def sync_fleet_state(
    conn: sqlite3.Connection,
    *,
    bridge_payload: Any = None,
    worktrees_payload: Any = None,
    default_project: str = "",
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Reconcile live fleet status cache snapshots into the steward ledger."""
    if bridge_payload is None and worktrees_payload is None:
        raise LedgerError("Provide --bridge-fleet and/or --worktrees-fleet input", exit_code=2)

    now = now_iso or utc_now()
    b_obs, b_meta = _extract_bridge_observations(bridge_payload, default_project)
    w_obs, w_meta = _extract_worktrees_observations(worktrees_payload, default_project)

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
            "live_running": bool(b.get("live_running") or w.get("live_running")),
            "finalized": bool(w.get("finalized") or b.get("finalized")),
            "title": b.get("title") or w.get("title") or "",
            "activity": b.get("activity") or w.get("activity") or "",
            "summary": b.get("summary") or w.get("summary") or "",
            "effort": w.get("effort") or b.get("effort") or "",
            "open_prs": merged_prs,
            "pending_question": b.get("pending_question") or "",
        }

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

    inserted: list[str] = []
    updated: list[str] = []
    transitions: list[dict[str, str]] = []
    newly_finalized: list[str] = []

    conn.execute("BEGIN IMMEDIATE")
    try:
        for wid, item in combined.items():
            prev = existing_rows.get(wid)
            live_brief = item["activity"] or item["summary"] or item["title"]
            if prev is None:
                if item["finalized"]:
                    continue  # do not flood ledger with historical already-finalized worktrees
                disp = "running" if item["live_running"] else "dormant"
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
            if item["finalized"] and prev_disp != "finalized":
                new_disp = "finalized"
                newly_finalized.append(wid)
            elif item["live_running"] and prev_disp not in ("running", "productive_wait", "waste"):
                new_disp = "running"
            elif not item["live_running"] and not item["finalized"] and prev_disp == "running":
                # Live session exited: return to dormant queue unless structured open deps hold it.
                new_disp = "required_wait" if wid in open_dep_wts else "dormant"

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
                    active_prs=updated_prs if prs_changed else None,
                    last_delta_at=now if (new_disp is not None or prs_changed) else None,
                    brief=brief_update,
                    updated_at=now,
                    commit=False,
                )
                updated.append(wid)
                if new_disp is not None:
                    transitions.append({"worktree_id": wid, "from": prev_disp, "to": new_disp})

        sync_summary = {
            "synced_at": now,
            "observed_count": len(combined),
            "inserted_count": len(inserted),
            "updated_count": len(updated),
            "transitions": transitions,
            "sources": [m for m in (b_meta, w_meta) if m],
        }
        _meta_set(conn, "last_fleet_sync_at", now, commit=False)
        _meta_set(conn, "last_fleet_sync_summary_json", json.dumps(sync_summary, sort_keys=True), commit=False)
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise

    # Automatically solve the dependency graph after syncing so finalized worktrees / merged PRs unblock dependents.
    solver = solve_dependency_graph(conn, now_iso=now, apply=True)
    return {
        "synced_at": now,
        "observed_count": len(combined),
        "inserted": inserted,
        "updated": updated,
        "transitions": transitions,
        "newly_finalized": newly_finalized,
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
        res = subprocess.run(
            ["git", "-C", str(worktree_dir), "rev-list", "--count", "HEAD..@{u}"],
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


def _dir_newest_mtime(directory: Path) -> float | None:
    if not directory.is_dir():
        return None
    newest: float | None = None
    for p in directory.rglob("*"):
        if p.is_file() and "__pycache__" not in p.parts:
            mt = p.stat().st_mtime
            if newest is None or mt > newest:
                newest = mt
    return newest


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
        inst_mt = _dir_newest_mtime(Path(installed_plugin_dir).expanduser())
        prom_mt = _dir_newest_mtime(Path(promoted_plugin_dir).expanduser())
        if inst_mt is not None and prom_mt is not None and prom_mt > inst_mt + 60.0:
            live_plugin_drift = True
            reasons.append(
                "installed-plugins payload is older than local-promoted-footprint "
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
            elif merge_ready:
                reason = "merge_ready"
            elif checks_state in ("failure", "error"):
                reason = "checks_failed"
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
