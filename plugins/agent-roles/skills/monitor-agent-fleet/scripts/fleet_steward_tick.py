"""Compact above-the-fold tick digest, delta tracking, and full on-demand audit renderer."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from fleet_steward_reports import _fit_lines_budget, _md_cell
from fleet_steward_schema import DEFAULT_CHECKPOINT_MAX_BYTES, LedgerError, utc_now
from fleet_steward_store import (
    _row_to_sweep,
    list_grants_holds,
    list_steers,
    list_threads,
    list_worktrees,
    sweep_history,
)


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
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_after(ts: str | None, baseline: datetime | None) -> bool:
    if baseline is None:
        return False
    parsed = _parse_iso_utc(ts)
    return parsed is not None and parsed > baseline


def render_tick_digest(
    conn: sqlite3.Connection,
    *,
    since_sweep_id: int | None = None,
    max_bytes: int = DEFAULT_CHECKPOINT_MAX_BYTES,
    full: bool = False,
) -> dict[str, Any]:
    """Build a cheap, byte-bounded tick digest (or full on-demand audit report).

    Surfaces high-priority attention items and changes since the baseline sweep
    above the fold, summarizes quiet counts and O(1) drill-down handles below
    the fold, and assembles the complete picture when ``full=True``.
    """
    if not full and max_bytes < 256:
        raise LedgerError("--max-bytes must be >= 256", exit_code=2)

    recent_sweeps = sweep_history(conn, limit=5)
    latest = recent_sweeps[0] if recent_sweeps else None
    prev = recent_sweeps[1] if len(recent_sweeps) > 1 else None

    baseline: dict[str, Any] | None
    if since_sweep_id is not None:
        row = conn.execute("SELECT * FROM sweeps WHERE id = ?", (since_sweep_id,)).fetchone()
        if row is None:
            raise LedgerError(f"Sweep #{since_sweep_id} not found", exit_code=2)
        baseline = _row_to_sweep(row)
    else:
        baseline = latest

    baseline_dt = _parse_iso_utc(baseline["at"]) if baseline is not None else None

    all_worktrees = list_worktrees(conn, include_finalized=True)
    active_worktrees = [w for w in all_worktrees if w["disposition"] != "finalized"]
    all_threads = list_threads(conn, include_closed=True)
    open_threads = [t for t in all_threads if t["status"] != "closed"]
    all_grants = list_grants_holds(conn, status="all")
    active_grants = [g for g in all_grants if g["status"] == "active"]
    open_steers = list_steers(conn, status="open")

    # 1) Above-the-fold attention items (ordered by urgency).
    attention_lines: list[str] = []
    for wt in active_worktrees:
        if wt["disposition"] in ("waste", "unknown", "unobserved"):
            detail = wt["blocker"] or wt["brief"] or wt["disposition"]
            attention_lines.append(
                f"- ALERT `{wt['short_id']}` ({wt['host']}): `{wt['disposition']}` — {_md_cell(detail, 85)}"
            )
    for st in open_steers:
        attention_lines.append(
            f"- STEER #{st['id']} `{st['worktree_id']}` [{st['issue_key']}] "
            f"stage=`{st['delivery_stage']}` revisit={st['revisit_at'] or 'next-sweep'}"
        )
    for th in open_threads:
        if th["status"] in ("open", "blocked") and th["kind"] != "main":
            attention_lines.append(
                f"- THREAD `{th['id']}` ({th['status']}, owner=`{th['owner']}`): "
                f"next={_md_cell(th['next_check'] or 'due', 45)}"
            )
    unreviewed_dormant = [
        w
        for w in active_worktrees
        if w["disposition"] == "dormant" and w.get("triage_status", "unreviewed") == "unreviewed"
    ]
    if unreviewed_dormant:
        ids = ", ".join(f"`{w['short_id']}`" for w in unreviewed_dormant[:6])
        extra = f" +{len(unreviewed_dormant) - 6}" if len(unreviewed_dormant) > 6 else ""
        attention_lines.append(
            f"- TRIAGE NEEDED ({len(unreviewed_dormant)} unreviewed dormant): {ids}{extra}"
        )

    # 2) Change from last time (cross-timezone instant comparison against baseline sweep).
    changed_worktrees = [
        w
        for w in all_worktrees
        if _is_after(w.get("updated_at"), baseline_dt) or _is_after(w.get("last_delta_at"), baseline_dt)
    ]
    changed_threads = [t for t in all_threads if _is_after(t.get("updated_at"), baseline_dt)]
    changed_grants = [g for g in all_grants if _is_after(g.get("updated_at"), baseline_dt)]
    new_steers = [s for s in open_steers if _is_after(s.get("sent_at"), baseline_dt)]

    delta_lines: list[str] = []
    if latest is not None:
        if prev is not None and since_sweep_id is None:
            streak_str = f"{prev['healthy_streak']}->{latest['healthy_streak']}"
        elif baseline is not None and since_sweep_id is not None:
            streak_str = f"{baseline['healthy_streak']}->{latest['healthy_streak']}"
        else:
            streak_str = str(latest["healthy_streak"])
        delta_lines.append(
            f"- Sweep #{latest['id']} ({latest['at']}): G5a streak={streak_str}, "
            f"gaps={latest['coverage_gaps_count']}, waste={latest['waste_count']}, cadence=`{latest['cadence']}`"
        )
    for wt in changed_worktrees:
        triage = wt.get("triage_status", "unreviewed")
        delta_lines.append(
            f"- WT `{wt['short_id']}` -> `{wt['disposition']}`/`{triage}`: "
            f"{_md_cell(wt['brief'] or wt['blocker'] or wt['root_goal'] or '-', 75)}"
        )
    for th in changed_threads:
        delta_lines.append(f"- THREAD `{th['id']}` -> `{th['status']}` (owner=`{th['owner']}`)")
    for gh in changed_grants:
        delta_lines.append(f"- {gh['kind'].upper()} `{gh['id']}` -> `{gh['status']}`")
    for st in new_steers:
        delta_lines.append(f"- STEER #{st['id']} `{st['worktree_id']}` [{st['issue_key']}]")
    if baseline is not None and len(delta_lines) <= (1 if latest is not None else 0):
        delta_lines.append(f"- No ledger mutations since Sweep #{baseline['id']}.")

    # 3) Below-the-fold discovery counts & drill-down handles.
    disp_counts: dict[str, int] = {}
    triage_counts: dict[str, int] = {}
    for w in all_worktrees:
        disp_counts[w["disposition"]] = disp_counts.get(w["disposition"], 0) + 1
        if w["disposition"] != "finalized":
            ts = w.get("triage_status", "unreviewed")
            triage_counts[ts] = triage_counts.get(ts, 0) + 1
    thread_counts: dict[str, int] = {}
    for t in all_threads:
        thread_counts[t["status"]] = thread_counts.get(t["status"], 0) + 1
    grant_counts: dict[str, int] = {}
    for g in active_grants:
        grant_counts[g["kind"]] = grant_counts.get(g["kind"], 0) + 1

    below_fold = {
        "worktrees_by_disposition": dict(sorted(disp_counts.items())),
        "active_worktrees_by_triage": dict(sorted(triage_counts.items())),
        "threads_by_status": dict(sorted(thread_counts.items())),
        "active_grants_by_kind": dict(sorted(grant_counts.items())),
        "open_steers": len(open_steers),
    }

    def _fmt_counts(counts: dict[str, int]) -> str:
        return ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"

    below_lines = [
        "## Below the Fold (Discovery & Drill-Down)",
        f"- Worktrees: {_fmt_counts(disp_counts)} | Triage: {_fmt_counts(triage_counts)}",
        f"- Threads: {_fmt_counts(thread_counts)} | Active authority: {_fmt_counts(grant_counts)}",
        "- Drill down: `tick digest --full` | `thread list` | `worktree list --triage-status <status>` | `grant list --kind hold`",
    ]

    if full:
        full_lines: list[str] = [
            "# Fleet Steward Full Audit Digest",
            f"_Generated {utc_now()} | Baseline sweep: #{baseline['id'] if baseline else 'none'}_",
            "",
            f"## Attention ({len(attention_lines)})",
            *(attention_lines or ["- None."]),
            "",
            "## Change From Last Time",
            *(delta_lines or ["- None."]),
            "",
            f"## All Non-Closed Threads ({len(open_threads)})",
        ]
        for th in open_threads:
            full_lines.append(
                f"- `{th['id']}` [{th['status']}] kind=`{th['kind']}` owner=`{th['owner']}` "
                f"next={_md_cell(th['next_check'] or 'due', 50)} | exit: {_md_cell(th['exit_criterion'] or '-', 120)}"
            )
        full_lines.extend(["", f"## All Non-Finalized Worktrees ({len(active_worktrees)})"])
        for wt in active_worktrees:
            full_lines.append(
                f"- `{wt['short_id']}` ({wt['host']}) `{wt['disposition']}` / `{wt.get('triage_status', 'unreviewed')}`: "
                f"{_md_cell(wt['blocker'] or wt['brief'] or wt['root_goal'] or '-', 110)}"
            )
        holds_and_dirs = [g for g in active_grants if g["kind"] in ("hold", "directive", "exclusion")]
        full_lines.extend(["", f"## Active Holds, Directives & Exclusions ({len(holds_and_dirs)})"])
        for gh in holds_and_dirs:
            full_lines.append(
                f"- `{gh['id']}` ({gh['kind']}, target=`{gh['target_or_class']}`): {_md_cell(gh['verbatim_text'], 120)}"
            )
        if recent_sweeps:
            full_lines.extend(["", f"## Recent Sweeps ({len(recent_sweeps)})"])
            for sw in recent_sweeps:
                full_lines.append(
                    f"- #{sw['id']} ({sw['at']}): streak={sw['healthy_streak']} gaps={sw['coverage_gaps_count']} "
                    f"waste={sw['waste_count']} cadence=`{sw['cadence']}`"
                )
        full_lines.extend(["", *below_lines])
        md = "\n".join(full_lines)
    else:
        header = [
            "# Fleet Steward Tick Digest",
            f"- Attention: {len(attention_lines)} | Changes since sweep #{baseline['id'] if baseline else 'none'}: "
            f"wt={len(changed_worktrees)}, th={len(changed_threads)}, gh={len(changed_grants)}, st={len(new_steers)}",
        ]
        body: list[str] = []
        if attention_lines:
            body.append("## Attention")
            body.extend(attention_lines)
        if delta_lines:
            body.append("## Change From Last Time")
            body.extend(delta_lines)
        below_block = "\n".join(below_lines)
        below_bytes = len(("\n" + below_block).encode("utf-8"))
        if max_bytes > below_bytes + 180:
            top_budget = max_bytes - below_bytes
            top_md = _fit_lines_budget(
                header,
                body,
                "- (+{omitted} more lines; run `tick digest --full` for the complete picture)",
                top_budget,
            )
            md = f"{top_md}\n{below_block}"
        else:
            md = _fit_lines_budget(
                header,
                body + below_lines,
                "- (+{omitted} more lines; run `tick digest --full` for the complete picture)",
                max_bytes,
            )

    return {
        "markdown": md,
        "bytes": len(md.encode("utf-8")),
        "max_bytes": None if full else max_bytes,
        "full": full,
        "baseline_sweep_id": baseline["id"] if baseline else None,
        "latest_sweep_id": latest["id"] if latest else None,
        "attention_count": len(attention_lines),
        "delta_counts": {
            "worktrees": len(changed_worktrees),
            "threads": len(changed_threads),
            "grants_holds": len(changed_grants),
            "steers": len(new_steers),
        },
        "below_fold": below_fold,
    }
