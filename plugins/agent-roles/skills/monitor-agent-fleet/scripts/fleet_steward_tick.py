"""Compact above-the-fold tick digest, delta tracking, and full on-demand audit renderer."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from fleet_steward_deps import solve_dependency_graph
from fleet_steward_reports import _fit_lines_budget, _md_cell
from fleet_steward_schema import (
    DEFAULT_CHECKPOINT_MAX_BYTES,
    DISPOSITION_PRIORITY,
    LedgerError,
    utc_now,
)
from fleet_steward_sync import (
    check_fleet_sync_freshness,
    check_guidance_freshness,
    detect_pr_actions,
)

_SHORT_OMISSION_TPL = "- (+{omitted} omitted)"
_DRILLDOWN_FULL = (
    "- Targeted lookup: `worktree get <worktree_id>` | "
    "Bulk views: `tick digest --full`, `thread list`, "
    "`worktree list --triage-status <status>`, `grant list --kind hold`"
)
_DRILLDOWN_COMPACT = (
    "- Targeted: `worktree get <worktree_id>` | "
    "Bulk: `tick digest --full`, `thread list`, `worktree list`, `grant list`"
)
_SQLITE_MAX_INT64 = (1 << 63) - 1
_MIN_SAFE_FLOOR_DT = datetime(1, 1, 3, tzinfo=timezone.utc)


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


def _indexed_iso_floor(baseline_dt: datetime) -> str:
    """Return a conservative YYYY-MM-DD lower bound safe for B-tree range scans across all RFC-3339 offsets."""
    if baseline_dt <= _MIN_SAFE_FLOOR_DT:
        return ""
    return (baseline_dt - timedelta(hours=25)).strftime("%Y-%m-%d")


def _compare_against_baseline(ts: str | None, baseline: datetime | None) -> str | None:
    """Compare *ts* against *baseline*, preserving same-second mutations conservatively."""
    if baseline is None:
        return None
    parsed = _parse_iso_utc(ts)
    if parsed is None:
        return None
    if parsed > baseline:
        return "after"
    if parsed == baseline:
        return "same_second"
    return None


def _worktree_delta_relation(wt: dict[str, Any], baseline: datetime | None) -> str | None:
    rel_u = _compare_against_baseline(wt.get("updated_at"), baseline)
    rel_d = _compare_against_baseline(wt.get("last_delta_at"), baseline)
    if rel_u == "after" or rel_d == "after":
        return "after"
    if rel_u == "same_second" or rel_d == "same_second":
        return "same_second"
    return None


def _steer_delta_relation(st: dict[str, Any], baseline: datetime | None) -> str | None:
    rel_s = _compare_against_baseline(st.get("sent_at"), baseline)
    rel_a = _compare_against_baseline(st.get("adopted_at"), baseline)
    if rel_s == "after" or rel_a == "after":
        return "after"
    if rel_s == "same_second" or rel_a == "same_second":
        return "same_second"
    return None


def _display_wt_id(wt: dict[str, Any], ambiguous_short_ids: set[str]) -> str:
    short_id = str(wt["short_id"])
    if short_id.lower() in ambiguous_short_ids:
        return str(wt["worktree_id"])
    return short_id


def _markdown_fence(text: str) -> str:
    longest = 0
    current = 0
    for ch in text:
        if ch == "`":
            current += 1
            if current > longest:
                longest = current
        else:
            current = 0
    return "`" * max(3, longest + 1)


def _fit_sections_with_delta_reserve(
    header: list[str],
    attention_lines: list[str],
    delta_lines: list[str],
    omission_tpl: str,
    top_budget: int,
) -> str:
    """Fit header + attention + delta within *top_budget*, reserving sweep + first change when alerts crowd out deltas."""
    body: list[str] = []
    if attention_lines:
        body.append("## Attention")
        body.extend(attention_lines)
    if delta_lines:
        body.append("## Change From Last Time")
        body.extend(delta_lines)
    full_top = "\n".join(header + body)
    if len(full_top.encode("utf-8")) <= top_budget:
        return full_top

    if attention_lines and delta_lines:
        # Reserve "## Change From Last Time" plus up to the first 2 delta lines (sweep summary + first actual change).
        pinned_count = min(len(delta_lines), 2)
        extra_deltas = delta_lines[pinned_count:]
        pinned_delta = ["## Change From Last Time", *delta_lines[:pinned_count]]
        if extra_deltas:
            pinned_delta.append(f"- (+{len(extra_deltas)} more delta lines)")
        pinned_block = "\n".join(pinned_delta)
        pinned_bytes = len(("\n" + pinned_block).encode("utf-8"))
        attn_body = ["## Attention", *attention_lines]
        min_attn = "\n".join(header + [omission_tpl.format(omitted=len(attn_body))])
        if len(min_attn.encode("utf-8")) + pinned_bytes <= top_budget:
            attn_budget = top_budget - pinned_bytes
            attn_md = _fit_lines_budget(header, attn_body, omission_tpl, attn_budget)
            # If extra budget remains after fitting alerts, expand remaining delta lines before falling back.
            remaining_budget = top_budget - len(attn_md.encode("utf-8")) - 1
            delta_md = _fit_lines_budget(
                ["## Change From Last Time"],
                delta_lines,
                "- (+{omitted} more delta lines)",
                remaining_budget,
            )
            candidate = f"{attn_md}\n{delta_md}"
            if len(candidate.encode("utf-8")) <= top_budget:
                return candidate
            fallback = f"{attn_md}\n{pinned_block}"
            if len(fallback.encode("utf-8")) <= top_budget:
                return fallback

    return _fit_lines_budget(header, body, omission_tpl, top_budget)


def _try_with_footer(
    header: list[str],
    attention_lines: list[str],
    delta_lines: list[str],
    omission_tpl: str,
    footer_lines: list[str],
    max_bytes: int,
) -> str | None:
    body_count = (
        (1 + len(attention_lines) if attention_lines else 0)
        + (1 + len(delta_lines) if delta_lines else 0)
    )
    footer_block = "\n".join(footer_lines)
    footer_bytes = len(("\n" + footer_block).encode("utf-8"))
    min_top_lines = header + ([omission_tpl.format(omitted=body_count)] if body_count else [])
    min_top_bytes = len("\n".join(min_top_lines).encode("utf-8"))
    if min_top_bytes + footer_bytes > max_bytes:
        return None
    top_budget = max_bytes - footer_bytes
    top_md = _fit_sections_with_delta_reserve(
        header, attention_lines, delta_lines, omission_tpl, top_budget
    )
    candidate = f"{top_md}\n{footer_block}"
    if len(candidate.encode("utf-8")) <= max_bytes:
        return candidate
    return None


def _assemble_compact_digest(
    header: list[str],
    attention_lines: list[str],
    delta_lines: list[str],
    below_lines: list[str],
    max_bytes: int,
) -> str:
    # Always use the concise omission notice because the footer already includes `tick digest --full`.
    tiers: list[list[str]] = [
        below_lines,
        ["## Below the Fold", _DRILLDOWN_FULL],
        [_DRILLDOWN_FULL],
        [_DRILLDOWN_COMPACT],
    ]
    for footer_lines in tiers:
        fitted = _try_with_footer(
            header, attention_lines, delta_lines, _SHORT_OMISSION_TPL, footer_lines, max_bytes
        )
        if fitted is not None:
            return fitted
    # Last resort when header itself leaves no room for an omission line + compact footer.
    minimal = "\n".join(header + [_DRILLDOWN_COMPACT])
    if len(minimal.encode("utf-8")) <= max_bytes:
        return minimal
    body: list[str] = []
    if attention_lines:
        body.extend(["## Attention", *attention_lines])
    if delta_lines:
        body.extend(["## Change From Last Time", *delta_lines])
    return _fit_lines_budget(header, [_DRILLDOWN_COMPACT] + body, _SHORT_OMISSION_TPL, max_bytes)


def _resolve_ambiguous_short_ids(
    conn: sqlite3.Connection,
    displayed_worktrees: list[dict[str, Any]],
) -> set[str]:
    """Find displayed short_ids that are non-unique or shadowed by another row's canonical worktree_id.

    Probes only the displayed worktrees using the ``lower(short_id)`` expression index
    and ``worktree_id`` primary key (O(K log N)), avoiding O(N^2) or full-history scans.
    """
    if not displayed_worktrees:
        return set()
    # Map each displayed short_id (exact + lower) to the worktree_ids displaying it.
    exact_sids = sorted({str(w["short_id"]) for w in displayed_worktrees})
    lower_sids = sorted({s.lower() for s in exact_sids})
    by_exact_sid: dict[str, set[str]] = {}
    for w in displayed_worktrees:
        by_exact_sid.setdefault(str(w["short_id"]), set()).add(str(w["worktree_id"]))

    ambiguous: set[str] = set()
    chunk_size = 400
    for i in range(0, len(lower_sids), chunk_size):
        chunk = lower_sids[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        for r in conn.execute(
            f"""
            SELECT lower(short_id) AS sid
            FROM worktrees
            WHERE lower(short_id) IN ({placeholders})
            GROUP BY lower(short_id)
            HAVING COUNT(*) > 1
            """,
            chunk,
        ).fetchall():
            ambiguous.add(str(r["sid"]))

    for i in range(0, len(exact_sids), chunk_size):
        chunk = exact_sids[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        for r in conn.execute(
            f"""
            SELECT worktree_id
            FROM worktrees
            WHERE worktree_id IN ({placeholders})
            """,
            chunk,
        ).fetchall():
            exact_wid = str(r["worktree_id"])
            # Shadowed if any displayed row uses exact_wid as its short_id while having a different worktree_id.
            owners = by_exact_sid.get(exact_wid, set())
            if any(wid != exact_wid for wid in owners):
                ambiguous.add(exact_wid.lower())

    return ambiguous


def _fetch_digest_snapshot(
    conn: sqlite3.Connection,
    *,
    since_sweep_id: int | None,
    full: bool,
) -> dict[str, Any]:
    """Read all digest inputs inside one short SQLite read snapshot, then release it."""
    started_tx = False
    if not conn.in_transaction:
        conn.execute("BEGIN DEFERRED")
        started_tx = True
    try:
        sweep_limit = 5 if full else 2
        recent_sweeps = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, at, healthy_streak, coverage_gaps_count, waste_count, cadence
                FROM sweeps
                ORDER BY id DESC
                LIMIT ?
                """,
                (sweep_limit,),
            ).fetchall()
        ]
        latest: dict[str, Any] | None = recent_sweeps[0] if recent_sweeps else None
        prev: dict[str, Any] | None = recent_sweeps[1] if len(recent_sweeps) > 1 else None

        baseline: dict[str, Any] | None
        if since_sweep_id is not None:
            row = conn.execute(
                """
                SELECT id, at, healthy_streak, coverage_gaps_count, waste_count, cadence
                FROM sweeps
                WHERE id = ?
                """,
                (since_sweep_id,),
            ).fetchone()
            if row is None:
                raise LedgerError(f"Sweep #{since_sweep_id} not found", exit_code=2)
            baseline = dict(row)
        else:
            baseline = latest

        baseline_dt = _parse_iso_utc(baseline["at"]) if baseline is not None else None
        baseline_valid = baseline is None or baseline_dt is not None

        # Counts computed in SQL (avoids loading finalized/closed/inactive history rows).
        disp_counts = {
            str(r["disposition"]): int(r["cnt"])
            for r in conn.execute(
                "SELECT disposition, COUNT(*) AS cnt FROM worktrees GROUP BY disposition"
            ).fetchall()
        }
        triage_counts = {
            str(r["triage_status"]): int(r["cnt"])
            for r in conn.execute(
                """
                SELECT triage_status, COUNT(*) AS cnt
                FROM worktrees
                WHERE disposition != 'finalized'
                GROUP BY triage_status
                """
            ).fetchall()
        }
        thread_counts = {
            str(r["status"]): int(r["cnt"])
            for r in conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM threads GROUP BY status"
            ).fetchall()
        }
        grant_counts = {
            str(r["kind"]): int(r["cnt"])
            for r in conn.execute(
                "SELECT kind, COUNT(*) AS cnt FROM grants_holds WHERE status = 'active' GROUP BY kind"
            ).fetchall()
        }

        # Targeted Attention queries (only columns needed).
        alert_worktrees = [
            dict(r)
            for r in conn.execute(
                """
                SELECT worktree_id, short_id, host, disposition, blocker, brief
                FROM worktrees
                WHERE disposition IN ('waste', 'unknown', 'unobserved')
                """
            ).fetchall()
        ]
        alert_worktrees.sort(
            key=lambda w: (
                DISPOSITION_PRIORITY.get(w["disposition"], 99),
                w["host"],
                w["short_id"],
                w["worktree_id"],
            )
        )
        unreviewed_dormant = [
            dict(r)
            for r in conn.execute(
                """
                SELECT worktree_id, short_id, host
                FROM worktrees
                WHERE disposition = 'dormant' AND triage_status = 'unreviewed'
                ORDER BY host ASC, short_id ASC, worktree_id ASC
                """
            ).fetchall()
        ]
        unreviewed_waiting = [
            dict(r)
            for r in conn.execute(
                """
                SELECT worktree_id, short_id, host
                FROM worktrees
                WHERE disposition IN ('required_wait', 'productive_wait')
                  AND triage_status = 'unreviewed'
                ORDER BY host ASC, short_id ASC, worktree_id ASC
                """
            ).fetchall()
        ]
        rotation_ready = [
            dict(r)
            for r in conn.execute(
                """
                SELECT worktree_id, short_id, host, disposition
                FROM worktrees
                WHERE disposition IN ('dormant', 'required_wait')
                  AND triage_status = 'aligned'
                  AND (blocker IS NULL OR trim(blocker) = '')
                ORDER BY host ASC, short_id ASC, worktree_id ASC
                """
            ).fetchall()
        ]
        recheck_waits = [
            dict(r)
            for r in conn.execute(
                """
                SELECT worktree_id, short_id, host
                FROM worktrees
                WHERE disposition = 'required_wait'
                  AND triage_status = 'aligned'
                  AND blocker IS NOT NULL
                  AND trim(blocker) != ''
                ORDER BY host ASC, short_id ASC, worktree_id ASC
                """
            ).fetchall()
        ]
        open_steers = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, worktree_id, issue_key, delivery_stage, revisit_at
                FROM steers
                WHERE status = 'open'
                ORDER BY id ASC
                """
            ).fetchall()
        ]
        attention_threads = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, status, owner, next_check
                FROM threads
                WHERE status IN ('open', 'blocked') AND kind != 'main'
                ORDER BY CASE status WHEN 'blocked' THEN 0 ELSE 1 END, id ASC
                """
            ).fetchall()
        ]

        # Targeted Delta queries using indexed B-tree range scans (25h floor covers all RFC-3339 offsets;
        # `< '0'` branch catches legacy/imported leading-whitespace timestamps via the same index)
        # with exact cross-timezone datetime filtering in Python.
        delta_wt_candidates: list[dict[str, Any]] = []
        delta_th_candidates: list[dict[str, Any]] = []
        delta_gh_candidates: list[dict[str, Any]] = []
        delta_st_candidates: list[dict[str, Any]] = []
        if baseline_dt is not None:
            floor = _indexed_iso_floor(baseline_dt)
            delta_wt_candidates = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT worktree_id, short_id, host, disposition, triage_status,
                           brief, blocker, root_goal, updated_at, last_delta_at
                    FROM worktrees
                    WHERE updated_at >= ? OR updated_at < '0'
                    UNION
                    SELECT worktree_id, short_id, host, disposition, triage_status,
                           brief, blocker, root_goal, updated_at, last_delta_at
                    FROM worktrees
                    WHERE last_delta_at >= ? OR last_delta_at < '0'
                    """,
                    (floor, floor),
                ).fetchall()
            ]
            delta_th_candidates = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT id, status, owner, updated_at
                    FROM threads
                    WHERE updated_at >= ? OR updated_at < '0'
                    ORDER BY id ASC
                    """,
                    (floor,),
                ).fetchall()
            ]
            delta_gh_candidates = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT id, kind, status, updated_at
                    FROM grants_holds
                    WHERE updated_at >= ? OR updated_at < '0'
                    ORDER BY kind ASC, id ASC
                    """,
                    (floor,),
                ).fetchall()
            ]
            delta_st_candidates = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT id, worktree_id, issue_key, status, sent_at, adopted_at
                    FROM steers
                    WHERE sent_at >= ? OR sent_at < '0'
                    UNION
                    SELECT id, worktree_id, issue_key, status, sent_at, adopted_at
                    FROM steers
                    WHERE adopted_at >= ? OR adopted_at < '0'
                    ORDER BY id ASC
                    """,
                    (floor, floor),
                ).fetchall()
            ]

        # Full audit queries (only executed when full=True).
        open_threads_full: list[dict[str, Any]] = []
        active_worktrees_full: list[dict[str, Any]] = []
        holds_and_dirs_full: list[dict[str, Any]] = []
        if full:
            open_threads_full = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT id, kind, owner, status, next_check, exit_criterion
                    FROM threads
                    WHERE status != 'closed'
                    ORDER BY CASE status WHEN 'blocked' THEN 0 WHEN 'open' THEN 1 WHEN 'waiting' THEN 2 ELSE 3 END, id ASC
                    """
                ).fetchall()
            ]
            active_worktrees_full = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT worktree_id, short_id, host, disposition, triage_status, blocker, brief, root_goal
                    FROM worktrees
                    WHERE disposition != 'finalized'
                    """
                ).fetchall()
            ]
            active_worktrees_full.sort(
                key=lambda w: (
                    DISPOSITION_PRIORITY.get(w["disposition"], 99),
                    w["host"],
                    w["short_id"],
                    w["worktree_id"],
                )
            )
            holds_and_dirs_full = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT id, kind, target_or_class, verbatim_text
                    FROM grants_holds
                    WHERE status = 'active' AND kind IN ('hold', 'directive', 'exclusion')
                    ORDER BY kind ASC, id ASC
                    """
                ).fetchall()
            ]

        displayed_worktrees = (
            alert_worktrees
            + unreviewed_dormant[:6]
            + unreviewed_waiting[:6]
            + rotation_ready[:6]
            + recheck_waits[:6]
            + delta_wt_candidates
            + active_worktrees_full
        )
        ambiguous_short_ids = _resolve_ambiguous_short_ids(conn, displayed_worktrees)

        return {
            "recent_sweeps": recent_sweeps,
            "latest": latest,
            "prev": prev,
            "baseline": baseline,
            "baseline_dt": baseline_dt,
            "baseline_valid": baseline_valid,
            "disp_counts": disp_counts,
            "triage_counts": triage_counts,
            "thread_counts": thread_counts,
            "grant_counts": grant_counts,
            "ambiguous_short_ids": ambiguous_short_ids,
            "alert_worktrees": alert_worktrees,
            "unreviewed_dormant": unreviewed_dormant,
            "unreviewed_waiting": unreviewed_waiting,
            "rotation_ready": rotation_ready,
            "recheck_waits": recheck_waits,
            "open_steers": open_steers,
            "attention_threads": attention_threads,
            "delta_wt_candidates": delta_wt_candidates,
            "delta_th_candidates": delta_th_candidates,
            "delta_gh_candidates": delta_gh_candidates,
            "delta_st_candidates": delta_st_candidates,
            "open_threads_full": open_threads_full,
            "active_worktrees_full": active_worktrees_full,
            "holds_and_dirs_full": holds_and_dirs_full,
        }
    finally:
        if started_tx and conn.in_transaction:
            conn.rollback()


def render_tick_digest(
    conn: sqlite3.Connection,
    *,
    since_sweep_id: int | None = None,
    max_bytes: int = DEFAULT_CHECKPOINT_MAX_BYTES,
    full: bool = False,
) -> dict[str, Any]:
    """Build a cheap, byte-bounded tick digest (or full on-demand audit report).

    Surfaces high-priority attention items and changes since the baseline sweep
    above the fold, summarizes quiet counts and targeted/bulk drill-down handles
    below the fold, and assembles the complete picture when ``full=True``.
    """
    if not full and max_bytes < 256:
        raise LedgerError("--max-bytes must be >= 256", exit_code=2)
    if since_sweep_id is not None and (since_sweep_id < 1 or since_sweep_id > _SQLITE_MAX_INT64):
        raise LedgerError(
            f"--since-sweep must be between 1 and {_SQLITE_MAX_INT64} (got {since_sweep_id})",
            exit_code=2,
        )

    snap = _fetch_digest_snapshot(conn, since_sweep_id=since_sweep_id, full=full)
    recent_sweeps: list[dict[str, Any]] = snap["recent_sweeps"]
    latest: dict[str, Any] | None = snap["latest"]
    prev: dict[str, Any] | None = snap["prev"]
    baseline: dict[str, Any] | None = snap["baseline"]
    baseline_dt: datetime | None = snap["baseline_dt"]
    baseline_valid: bool = snap["baseline_valid"]
    ambiguous_short_ids: set[str] = snap["ambiguous_short_ids"]
    has_charter = conn.execute("SELECT 1 FROM charter LIMIT 1").fetchone() is not None
    guidance_freshness = check_guidance_freshness(conn)
    fleet_sync_freshness = check_fleet_sync_freshness(conn)
    pr_actions = detect_pr_actions(conn)
    dep_graph = solve_dependency_graph(conn, apply=False)
    blocks_map: dict[str, int] = dep_graph["blocks_count_by_worktree"]

    # 1) Above-the-fold attention items (ordered by urgency).
    attention_lines: list[str] = []
    if not guidance_freshness["fresh"] and (guidance_freshness["status"] == "stale" or has_charter):
        reason_txt = "; ".join(guidance_freshness["reasons"][:2])
        attention_lines.append(f"- STALE GUIDANCE: {_md_cell(reason_txt, 95)}")
    if not fleet_sync_freshness["fresh"] and (fleet_sync_freshness["status"] == "stale" or has_charter):
        attention_lines.append(
            f"- STALE FLEET SYNC: {_md_cell(fleet_sync_freshness['reason'], 95)}"
        )
    for wt in snap["alert_worktrees"]:
        detail = wt["blocker"] or wt["brief"] or wt["disposition"]
        label = _display_wt_id(wt, ambiguous_short_ids)
        attention_lines.append(
            f"- ALERT `{label}` ({wt['host']}): `{wt['disposition']}` — {_md_cell(detail, 85)}"
        )
    for cyc in dep_graph["cycles"][:3]:
        attention_lines.append(f"- CYCLE ALERT: {' -> '.join(cyc)}")
    if pr_actions:
        items = ", ".join(f"`{a['short_id']}` {a['pr']} ({a['reason']})" for a in pr_actions[:4])
        extra = f" +{len(pr_actions) - 4}" if len(pr_actions) > 4 else ""
        attention_lines.append(f"- PR NEEDS ACTION ({len(pr_actions)}): {items}{extra}")
    if dep_graph["unblocked_worktrees"]:
        items = ", ".join(
            f"`{u['short_id']}` ({u['host']})" for u in dep_graph["unblocked_worktrees"][:6]
        )
        extra = f" +{len(dep_graph['unblocked_worktrees']) - 6}" if len(dep_graph["unblocked_worktrees"]) > 6 else ""
        attention_lines.append(
            f"- DEP UNBLOCKED ({len(dep_graph['unblocked_worktrees'])} ready; run `dep solve --apply`): {items}{extra}"
        )
    for st in snap["open_steers"]:
        attention_lines.append(
            f"- STEER #{st['id']} `{st['worktree_id']}` [{st['issue_key']}] "
            f"stage=`{st['delivery_stage']}` revisit={st['revisit_at'] or 'next-sweep'}"
        )
    open_dep_wt_ids = {
        str(r["worktree_id"])
        for r in conn.execute(
            "SELECT DISTINCT worktree_id FROM worktree_dependencies WHERE status = 'open'"
        ).fetchall()
    }
    queue_rank = {
        str(item["worktree_id"]): idx
        for idx, item in enumerate(dep_graph["ready_queue"])
    }
    rotation_ready: list[dict[str, Any]] = sorted(
        (w for w in snap["rotation_ready"] if w["worktree_id"] not in open_dep_wt_ids),
        key=lambda w: (
            queue_rank.get(w["worktree_id"], 10**9),
            -blocks_map.get(w["worktree_id"], 0),
            w["host"],
            w["short_id"],
            w["worktree_id"],
        ),
    )
    if rotation_ready:
        def _fmt_rot(w: dict[str, Any]) -> str:
            lbl = _display_wt_id(w, ambiguous_short_ids)
            bc = blocks_map.get(w["worktree_id"], 0)
            return f"`{lbl}` ({w['host']}, unlocks {bc})" if bc > 0 else f"`{lbl}` ({w['host']})"
        ids = ", ".join(_fmt_rot(w) for w in rotation_ready[:6])
        extra = f" +{len(rotation_ready) - 6}" if len(rotation_ready) > 6 else ""
        attention_lines.append(
            f"- ROTATE READY ({len(rotation_ready)} aligned inactive, no blocker): {ids}{extra}"
        )
    recheck_waits: list[dict[str, Any]] = snap["recheck_waits"]
    if recheck_waits:
        ids = ", ".join(
            f"`{_display_wt_id(w, ambiguous_short_ids)}`" for w in recheck_waits[:6]
        )
        extra = f" +{len(recheck_waits) - 6}" if len(recheck_waits) > 6 else ""
        attention_lines.append(
            f"- RECHECK WAITS ({len(recheck_waits)} aligned required_wait): {ids}{extra}"
        )
    unreviewed_dormant: list[dict[str, Any]] = snap["unreviewed_dormant"]
    if unreviewed_dormant:
        ids = ", ".join(
            f"`{_display_wt_id(w, ambiguous_short_ids)}`" for w in unreviewed_dormant[:6]
        )
        extra = f" +{len(unreviewed_dormant) - 6}" if len(unreviewed_dormant) > 6 else ""
        attention_lines.append(
            f"- TRIAGE NEEDED ({len(unreviewed_dormant)} unreviewed dormant): {ids}{extra}"
        )
    unreviewed_waiting: list[dict[str, Any]] = snap["unreviewed_waiting"]
    if unreviewed_waiting:
        ids = ", ".join(
            f"`{_display_wt_id(w, ambiguous_short_ids)}`" for w in unreviewed_waiting[:6]
        )
        extra = f" +{len(unreviewed_waiting) - 6}" if len(unreviewed_waiting) > 6 else ""
        attention_lines.append(
            f"- TRIAGE NEEDED ({len(unreviewed_waiting)} unreviewed waiting): {ids}{extra}"
        )
    top_shared = [b for b in dep_graph["shared_blockers"] if b["blocked_count"] >= 2]
    if top_shared:
        items = ", ".join(
            f"{b['dep_kind']}:{b['dep_ref']} (blocks {b['blocked_count']})" for b in top_shared[:3]
        )
        attention_lines.append(f"- SHARED BLOCKERS: {items}")
    for th in snap["attention_threads"]:
        attention_lines.append(
            f"- THREAD `{th['id']}` ({th['status']}, owner=`{th['owner']}`): "
            f"next={_md_cell(th['next_check'] or 'due', 45)}"
        )

    # 2) Change from last time (cross-timezone instant comparison, conservative on same-second writes).
    changed_worktrees: list[tuple[dict[str, Any], str]] = []
    for wt in snap["delta_wt_candidates"]:
        rel = _worktree_delta_relation(wt, baseline_dt)
        if rel is not None:
            changed_worktrees.append((wt, rel))
    changed_worktrees.sort(
        key=lambda item: (
            DISPOSITION_PRIORITY.get(item[0]["disposition"], 99),
            item[0]["host"],
            item[0]["short_id"],
            item[0]["worktree_id"],
        )
    )

    changed_threads: list[tuple[dict[str, Any], str]] = []
    for th in snap["delta_th_candidates"]:
        rel = _compare_against_baseline(th.get("updated_at"), baseline_dt)
        if rel is not None:
            changed_threads.append((th, rel))

    changed_grants: list[tuple[dict[str, Any], str]] = []
    for gh in snap["delta_gh_candidates"]:
        rel = _compare_against_baseline(gh.get("updated_at"), baseline_dt)
        if rel is not None:
            changed_grants.append((gh, rel))

    new_steers: list[tuple[dict[str, Any], str]] = []
    for st in snap["delta_st_candidates"]:
        rel = _steer_delta_relation(st, baseline_dt)
        if rel is not None:
            new_steers.append((st, rel))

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

    if baseline is not None and not baseline_valid:
        delta_lines.append(
            f"- WARNING: Baseline Sweep #{baseline['id']} has unparseable timestamp {baseline['at']!r}; "
            "delta comparison skipped (pass `--since-sweep <id>` or run `tick digest --full`)."
        )
    else:
        for wt, rel in changed_worktrees:
            triage = wt.get("triage_status", "unreviewed")
            label = _display_wt_id(wt, ambiguous_short_ids)
            tag = " [same-second; possible change]" if rel == "same_second" else ""
            delta_lines.append(
                f"- WT `{label}` -> `{wt['disposition']}`/`{triage}`{tag}: "
                f"{_md_cell(wt['brief'] or wt['blocker'] or wt['root_goal'] or '-', 75)}"
            )
        for th, rel in changed_threads:
            tag = " [same-second; possible change]" if rel == "same_second" else ""
            delta_lines.append(f"- THREAD `{th['id']}` -> `{th['status']}` (owner=`{th['owner']}`){tag}")
        for gh, rel in changed_grants:
            tag = " [same-second; possible change]" if rel == "same_second" else ""
            delta_lines.append(f"- {gh['kind'].upper()} `{gh['id']}` -> `{gh['status']}`{tag}")
        for st, rel in new_steers:
            tag = " [same-second; possible change]" if rel == "same_second" else ""
            delta_lines.append(
                f"- STEER #{st['id']} `{st['worktree_id']}` [{st['issue_key']}] -> `{st['status']}`{tag}"
            )
        if baseline is not None and len(delta_lines) <= (1 if latest is not None else 0):
            delta_lines.append(
                f"- No changes detected in tracked fields since Sweep #{baseline['id']}."
            )

    # 3) Below-the-fold discovery counts & targeted/bulk drill-down handles.
    disp_counts: dict[str, int] = snap["disp_counts"]
    triage_counts: dict[str, int] = snap["triage_counts"]
    thread_counts: dict[str, int] = snap["thread_counts"]
    grant_counts: dict[str, int] = snap["grant_counts"]

    below_fold = {
        "worktrees_by_disposition": dict(sorted(disp_counts.items())),
        "active_worktrees_by_triage": dict(sorted(triage_counts.items())),
        "threads_by_status": dict(sorted(thread_counts.items())),
        "active_grants_by_kind": dict(sorted(grant_counts.items())),
        "open_steers": len(snap["open_steers"]),
        "rotation_ready": len(rotation_ready),
        "recheck_waits": len(recheck_waits),
        "open_dependencies": dep_graph["open_dependencies_count"],
        "unblocked_dependencies": len(dep_graph["unblocked_worktrees"]),
        "unstructured_waits": len(dep_graph["unstructured_waits"]),
        "pr_actions": len(pr_actions),
        "guidance_fresh": guidance_freshness["fresh"],
        "fleet_sync_fresh": fleet_sync_freshness["fresh"],
    }

    def _fmt_counts(counts: dict[str, int]) -> str:
        return ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"

    below_lines = [
        "## Below the Fold (Discovery & Drill-Down)",
        f"- Worktrees: {_fmt_counts(disp_counts)} | Triage: {_fmt_counts(triage_counts)}",
        f"- Threads: {_fmt_counts(thread_counts)} | Active authority: {_fmt_counts(grant_counts)}",
        _DRILLDOWN_FULL,
    ]

    if full:
        baseline_label = f"#{baseline['id']}" if baseline else "none"
        if baseline is not None and not baseline_valid:
            baseline_label += " (INVALID TIMESTAMP)"
        open_threads_full: list[dict[str, Any]] = snap["open_threads_full"]
        active_worktrees_full: list[dict[str, Any]] = snap["active_worktrees_full"]
        holds_and_dirs_full: list[dict[str, Any]] = snap["holds_and_dirs_full"]

        full_lines: list[str] = [
            "# Fleet Steward Full Audit Digest",
            f"_Generated {utc_now()} | Baseline sweep: {baseline_label}_",
            "",
            f"## Attention ({len(attention_lines)})",
            *(attention_lines or ["- None."]),
            "",
            "## Change From Last Time",
            *(delta_lines or ["- None."]),
            "",
            f"## All Non-Closed Threads ({len(open_threads_full)})",
        ]
        for th in open_threads_full:
            exit_text = str(th["exit_criterion"] or "")
            next_text = str(th["next_check"] or "due")
            full_lines.append(
                f"- `{th['id']}` [{th['status']}] kind=`{th['kind']}` owner=`{th['owner']}`"
            )
            if "\n" in next_text:
                fence = _markdown_fence(next_text)
                full_lines.extend(["  next_check:", f"{fence}text", next_text, fence])
            else:
                full_lines.append(f"  next_check: {next_text}")
            if "\n" in exit_text:
                fence = _markdown_fence(exit_text)
                full_lines.extend(["  exit_criterion:", f"{fence}text", exit_text, fence])
            else:
                full_lines.append(f"  exit_criterion: {exit_text or '-'}")

        full_lines.extend(["", f"## All Non-Finalized Worktrees ({len(active_worktrees_full)})"])
        for wt in active_worktrees_full:
            label = _display_wt_id(wt, ambiguous_short_ids)
            detail_text = str(wt["blocker"] or wt["brief"] or wt["root_goal"] or "-")
            if "\n" in detail_text:
                fence = _markdown_fence(detail_text)
                full_lines.append(
                    f"- `{label}` ({wt['host']}) `{wt['disposition']}` / `{wt.get('triage_status', 'unreviewed')}`:"
                )
                full_lines.extend([f"{fence}text", detail_text, fence])
            else:
                full_lines.append(
                    f"- `{label}` ({wt['host']}) `{wt['disposition']}` / `{wt.get('triage_status', 'unreviewed')}`: "
                    f"{detail_text}"
                )

        full_lines.extend(["", f"## Active Holds, Directives & Exclusions ({len(holds_and_dirs_full)})"])
        for gh in holds_and_dirs_full:
            raw_text = str(gh["verbatim_text"] or "")
            if "\n" in raw_text:
                fence = _markdown_fence(raw_text)
                full_lines.append(f"- `{gh['id']}` ({gh['kind']}, target=`{gh['target_or_class']}`):")
                full_lines.extend([f"{fence}text", raw_text, fence])
            else:
                full_lines.append(
                    f"- `{gh['id']}` ({gh['kind']}, target=`{gh['target_or_class']}`): {raw_text}"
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
        if baseline is not None and not baseline_valid:
            summary_line = (
                f"- Attention: {len(attention_lines)} | "
                f"Baseline sweep #{baseline['id']} has invalid timestamp; delta skipped"
            )
        else:
            summary_line = (
                f"- Attention: {len(attention_lines)} | Changes since sweep #{baseline['id'] if baseline else 'none'}: "
                f"wt={len(changed_worktrees)}, th={len(changed_threads)}, gh={len(changed_grants)}, st={len(new_steers)}"
            )
        header = ["# Fleet Steward Tick Digest", summary_line]
        md = _assemble_compact_digest(header, attention_lines, delta_lines, below_lines, max_bytes)

    return {
        "markdown": md,
        "bytes": len(md.encode("utf-8")),
        "max_bytes": None if full else max_bytes,
        "full": full,
        "baseline_sweep_id": baseline["id"] if baseline else None,
        "baseline_valid": baseline_valid,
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
