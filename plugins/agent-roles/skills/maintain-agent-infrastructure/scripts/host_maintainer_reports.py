"""Bounded Markdown renderers and JSON import/export for the host maintainer SQLite ledger."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from host_maintainer_schema import (
    DEFAULT_CHECKPOINT_MAX_BYTES,
    DEFAULT_LEDGER_MAX_BYTES,
    DEFAULT_SUMMARY_MAX_BYTES,
    SCHEMA_VERSION,
    LedgerError,
    read_tx,
    row_to_action_item,
    row_to_charter,
    row_to_check,
    row_to_check_run,
    row_to_grant,
    row_to_sweep,
    utc_now,
    write_tx,
)
from host_maintainer_store import (
    get_charter,
    latest_sweep,
    list_action_items,
    list_checks,
    list_grants_holds,
    recent_check_runs,
    sweep_history,
)


def _truncate_utf8(text: str, max_bytes: int, suffix: str = "...") -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    if max_bytes <= len(suffix_bytes):
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    return encoded[: max_bytes - len(suffix_bytes)].decode("utf-8", errors="ignore") + suffix


def _fit_lines_budget(
    header_lines: list[str],
    item_lines: list[str],
    footer_template: str,
    max_bytes: int,
) -> str:
    full = "\n".join(header_lines + item_lines)
    if len(full.encode("utf-8")) <= max_bytes:
        return full
    kept: list[str] = []
    total = len(item_lines)
    for idx, line in enumerate(item_lines):
        omitted = total - (idx + 1)
        footer = footer_template.format(omitted=omitted) if omitted > 0 else ""
        candidate = "\n".join(header_lines + kept + [line] + ([footer] if footer else []))
        if len(candidate.encode("utf-8")) <= max_bytes:
            kept.append(line)
        else:
            break
    omitted = total - len(kept)
    final_lines = header_lines + kept + (
        [footer_template.format(omitted=omitted)] if omitted > 0 else []
    )
    result = "\n".join(final_lines)
    if len(result.encode("utf-8")) > max_bytes:
        return _truncate_utf8(result, max_bytes, "\n...(truncated)")
    return result


def _md_cell(value: str, max_len: int = 72) -> str:
    cleaned = " ".join(str(value).replace("|", "/").split())
    return cleaned if len(cleaned) <= max_len else cleaned[: max_len - 3] + "..."


def _fmt_interval(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def render_checkpoint(
    conn: sqlite3.Connection,
    db_path: Path,
    *,
    max_bytes: int = DEFAULT_CHECKPOINT_MAX_BYTES,
    next_action: str = "",
) -> str:
    """Render a strictly byte-capped (<2 KiB default) cross-session checkpoint."""
    if max_bytes < 128:
        raise LedgerError("--max-bytes must be >= 128", exit_code=2)
    charter = get_charter(conn)
    sweep = latest_sweep(conn)
    open_actions = list_action_items(conn, status="open")
    active_holds = list_grants_holds(conn, status="active", kind="hold")
    due_checks = list_checks(conn, only_due=True)

    header: list[str] = ["# Host Maintainer Checkpoint", f"- Ledger: `{db_path}`"]
    if charter is not None:
        layers = ",".join(charter["layers"]) or "none"
        header.append(
            f"- Charter: host=`{charter['host']}` owner=`{charter['owner_worktree_id']}` "
            f"rev={charter['revision']} layers=[{layers}] wake=`{charter['wake_handle'] or 'none'}`"
        )
    else:
        header.append("- Charter: unset")
    if sweep is not None:
        header.append(
            f"- Last sweep: #{sweep['id']} at {sweep['at']} | "
            f"run={sweep['checks_run']}/{sweep['checks_due']} pass={sweep['checks_passed']} "
            f"fail={sweep['checks_failed']} unknown={sweep['checks_unknown']} "
            f"gaps={sweep['coverage_gaps_count']} streak={sweep['healthy_streak']}"
        )
    else:
        header.append("- Last sweep: none recorded")
    unassigned_count = sum(
        1 for a in open_actions if a["commission_status"] == "unassigned" or not a["assigned_agent"]
    )
    header.append(
        f"- Counts: open_actions={len(open_actions)} (unassigned={unassigned_count}), "
        f"due_checks={len(due_checks)}, active_holds={len(active_holds)}"
    )
    if next_action:
        header.append(f"- Next action: {next_action}")

    items: list[str] = []
    for act in open_actions:
        ref = act["issue_url"] or act["dispatch_task_id"] or "untracked"
        assign_tag = (
            f"driver={act['assigned_agent']}({act['commission_status']})"
            if act["assigned_agent"]
            else f"UNASSIGNED({act['commission_status']})"
        )
        items.append(
            f"- ACTION #{act['id']} [{act['severity']}/{act['status']}/{assign_tag}] "
            f"`{act['check_id']}` ({act['symptom_key']}): {ref}"
        )
    for hl in active_holds:
        items.append(f"- HOLD `{hl['id']}` ({hl['target_or_class']}): {hl['origin_ref']}")
    for chk in due_checks[:8]:
        items.append(
            f"- DUE T{chk['tier']} `{chk['check_id']}` ({chk['layer']}, "
            f"every {_fmt_interval(chk['current_interval_s'])}, last={chk['last_status'] or 'never'})"
        )

    return _fit_lines_budget(
        header,
        items,
        "- (+{omitted} more items in ledger; query with host_maintainer_ledger)",
        max_bytes,
    )


def render_rolling_summary(
    conn: sqlite3.Connection,
    *,
    title: str = "Host Maintainer Rolling Summary",
    max_bytes: int = DEFAULT_SUMMARY_MAX_BYTES,
) -> str:
    """Render a strictly byte-capped (<15 KiB default) Markdown rolling summary."""
    if max_bytes < 512:
        raise LedgerError("--max-bytes must be >= 512", exit_code=2)
    charter = get_charter(conn)
    sweep = latest_sweep(conn)
    checks = list_checks(conn, include_disabled=True)
    open_actions = list_action_items(conn, status="open")
    active_grants = list_grants_holds(conn, status="active")
    sweeps = sweep_history(conn, limit=5)

    header: list[str] = [f"# {title}", f"_Generated at {utc_now()}_", ""]
    if charter is not None:
        header.append(
            f"- **Host:** `{charter['host']}` | **Owner:** `{charter['owner_worktree_id']}` "
            f"| **Rev:** {charter['revision']} | **Layers:** `{', '.join(charter['layers'])}` "
            f"| **Cadence:** `{charter['base_cadence']}` | **Wake:** `{charter['wake_handle'] or 'none'}`"
        )
    if sweep is not None:
        header.append(
            f"- **Latest sweep:** #{sweep['id']} ({sweep['at']}) — "
            f"run {sweep['checks_run']}/{sweep['checks_due']}, pass {sweep['checks_passed']}, "
            f"fail {sweep['checks_failed']}, unknown {sweep['checks_unknown']}, "
            f"open actions {sweep['open_action_items']}, healthy streak {sweep['healthy_streak']}"
        )
    header.append("")

    body: list[str] = []
    body.append("## Open action items")
    if open_actions:
        body.append("| # | Check | Symptom | Sev | Status | Fix Driver / Commission | Issue / Task |")
        body.append("|---|---|---|---|---|---|---|")
        for act in open_actions:
            ref = act["issue_url"] or act["dispatch_task_id"] or "-"
            driver = (
                f"{_md_cell(act['assigned_agent'], 24)} ({act['commission_status']})"
                if act["assigned_agent"]
                else f"**UNASSIGNED** ({act['commission_status']})"
            )
            body.append(
                f"| {act['id']} | `{act['check_id']}` | {_md_cell(act['symptom_key'], 36)} "
                f"| {act['severity']} | {act['status']} | {driver} | {_md_cell(ref, 44)} |"
            )
    else:
        body.append("_None._")
    body.append("")

    body.append("## Checklist posture (reliability-adaptive)")
    if checks:
        body.append("| T | Layer | Check | Gate | Interval | Streak / Rate | Last |")
        body.append("|---|---|---|---|---|---|---|")
        for chk in checks:
            gate = chk["plugin_gate"] or "-"
            if chk["os_gate"] != "all":
                gate = f"{gate}/{chk['os_gate']}"
            if not chk["enabled"]:
                status_txt = f"n/a ({_md_cell(chk['not_applicable_reason'], 24)})"
            else:
                status_txt = chk["last_status"] or "never"
            streak = (
                f"+{chk['consecutive_passes']}"
                if chk["consecutive_passes"]
                else (f"-{chk['consecutive_failures']}" if chk["consecutive_failures"] else "0")
            )
            rate = f"{int(round(chk['rolling_failure_rate'] * 100))}%"
            body.append(
                f"| T{chk['tier']} | {chk['layer']} | `{chk['check_id']}` | {gate} "
                f"| {_fmt_interval(chk['current_interval_s'])} | {streak} ({rate}) | {status_txt} |"
            )
    else:
        body.append("_No checks synced._")
    body.append("")

    body.append("## Active grants and holds")
    if active_grants:
        for gr in active_grants:
            body.append(
                f"- `{gr['id']}` ({gr['kind']}, target `{gr['target_or_class']}`): "
                f"{_md_cell(gr['verbatim_text'], 110)} [{gr['origin_ref']}]"
            )
    else:
        body.append("_None recorded._")
    body.append("")

    body.append("## Recent sweeps")
    if sweeps:
        for sw in sweeps:
            body.append(
                f"- #{sw['id']} `{sw['at']}`: run={sw['checks_run']}/{sw['checks_due']} "
                f"pass={sw['checks_passed']} fail={sw['checks_failed']} unknown={sw['checks_unknown']} "
                f"open_actions={sw['open_action_items']} streak={sw['healthy_streak']} "
                f"{('— ' + _md_cell(sw['summary'], 70)) if sw['summary'] else ''}".rstrip()
            )
    else:
        body.append("_None recorded._")

    return _fit_lines_budget(
        header,
        body,
        "\n_...({omitted} lines omitted to fit rolling-summary byte cap; query SQLite ledger for full history)_",
        max_bytes,
    )


def render_ledger_md(
    conn: sqlite3.Connection,
    *,
    title: str = "Host Maintainer Ledger (Newest First)",
    max_bytes: int = DEFAULT_LEDGER_MAX_BYTES,
    limit: int = 50,
) -> str:
    """Render a newest-first Markdown activity ledger capped to ``max_bytes``."""
    if max_bytes < 512:
        raise LedgerError("--max-bytes must be >= 512", exit_code=2)
    sweeps = sweep_history(conn, limit=limit)
    runs = recent_check_runs(conn, limit=limit)

    header = [f"# {title}", f"_Newest first; generated at {utc_now()}_", ""]
    items: list[str] = ["## Sweeps"]
    if sweeps:
        for sw in sweeps:
            note = f" — {_md_cell(sw['summary'], 90)}" if sw["summary"] else ""
            items.append(
                f"- **{sw['at']}** (sweep #{sw['id']}, host `{sw['host']}`): "
                f"run {sw['checks_run']}/{sw['checks_due']}, pass {sw['checks_passed']}, "
                f"fail {sw['checks_failed']}, unknown {sw['checks_unknown']}, "
                f"open actions {sw['open_action_items']}, streak {sw['healthy_streak']}{note}"
            )
    else:
        items.append("_No sweeps recorded._")

    items.append("")
    items.append("## Check runs")
    if runs:
        for rn in runs:
            act_txt = f" [action #{rn['action_item_id']}]" if rn["action_item_id"] else ""
            ev = f" ({_md_cell(rn['evidence_ref'], 48)})" if rn["evidence_ref"] else ""
            summ = f" — {_md_cell(rn['summary'], 80)}" if rn["summary"] else ""
            items.append(
                f"- **{rn['run_at']}** `{rn['check_id']}`: **{rn['status']}** "
                f"({rn['duration_ms']}ms){act_txt}{summ}{ev}"
            )
    else:
        items.append("_No check runs recorded._")

    return _fit_lines_budget(
        header,
        items,
        "\n_...({omitted} older lines omitted; full history lives in SQLite)_",
        max_bytes,
    )


def export_ledger(conn: sqlite3.Connection) -> dict[str, Any]:
    with read_tx(conn):
        return {
            "schema_version": SCHEMA_VERSION,
            "exported_at": utc_now(),
            "charter": [
                row_to_charter(r)
                for r in conn.execute("SELECT * FROM charter ORDER BY host ASC").fetchall()
            ],
            "grants_holds": [
                row_to_grant(r)
                for r in conn.execute("SELECT * FROM grants_holds ORDER BY id ASC").fetchall()
            ],
            "checks": [
                row_to_check(r)
                for r in conn.execute("SELECT * FROM checks ORDER BY check_id ASC").fetchall()
            ],
            "sweeps": [
                row_to_sweep(r)
                for r in conn.execute("SELECT * FROM sweeps ORDER BY id ASC").fetchall()
            ],
            "action_items": [
                row_to_action_item(r)
                for r in conn.execute("SELECT * FROM action_items ORDER BY id ASC").fetchall()
            ],
            "check_runs": [
                row_to_check_run(r)
                for r in conn.execute("SELECT * FROM check_runs ORDER BY id ASC").fetchall()
            ],
        }


def import_ledger(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, int]:
    if not isinstance(payload, dict):
        raise LedgerError("Import payload must be a JSON object", exit_code=2)
    version = payload.get("schema_version")
    if version != SCHEMA_VERSION:
        raise LedgerError(
            f"Unsupported import schema_version {version!r}; expected {SCHEMA_VERSION}",
            exit_code=2,
        )
    counts = {
        "charter": 0,
        "grants_holds": 0,
        "checks": 0,
        "sweeps": 0,
        "action_items": 0,
        "check_runs": 0,
    }
    with write_tx(conn):
        for table in ("charter", "grants_holds", "checks", "sweeps", "action_items", "check_runs"):
            existing = conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()
            if existing is not None and int(existing["cnt"]) > 0:
                raise LedgerError(
                    f"Refusing to import into nonempty ledger (table {table!r} already has "
                    f"{existing['cnt']} row(s)); target a fresh database path to avoid destructive overwrites",
                    exit_code=2,
                )
        for ch in payload.get("charter", []):
            conn.execute(
                """
                INSERT INTO charter (
                    host, owner_worktree_id, layers_json, base_cadence,
                    wake_handle, charter_ref, revision, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ch["host"],
                    ch["owner_worktree_id"],
                    json.dumps(ch.get("layers", [])),
                    ch.get("base_cadence", "1h"),
                    ch.get("wake_handle", ""),
                    ch.get("charter_ref", ""),
                    int(ch.get("revision", 1)),
                    ch["updated_at"],
                ),
            )
            counts["charter"] += 1
        for gr in payload.get("grants_holds", []):
            conn.execute(
                """
                INSERT INTO grants_holds (
                    id, target_or_class, kind, verbatim_text, origin_ref,
                    created_at, updated_at, status, superseded_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    gr["id"],
                    gr["target_or_class"],
                    gr["kind"],
                    gr["verbatim_text"],
                    gr["origin_ref"],
                    gr["created_at"],
                    gr["updated_at"],
                    gr["status"],
                    gr.get("superseded_by"),
                ),
            )
            counts["grants_holds"] += 1
        for chk in payload.get("checks", []):
            conn.execute(
                """
                INSERT INTO checks (
                    check_id, layer, name, description, plugin_gate, os_gate, mode, tier,
                    base_interval_s, current_interval_s, min_interval_s, max_interval_s,
                    consecutive_passes, consecutive_failures, recovery_hold_remaining,
                    rolling_failure_rate, enabled, not_applicable_reason, last_status,
                    last_run_at, last_failed_at, next_due_at, last_evidence, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chk["check_id"],
                    chk["layer"],
                    chk["name"],
                    chk.get("description", ""),
                    chk.get("plugin_gate"),
                    chk.get("os_gate", "all"),
                    chk.get("mode", "read-only"),
                    int(chk.get("tier", 2)),
                    int(chk["base_interval_s"]),
                    int(chk["current_interval_s"]),
                    int(chk["min_interval_s"]),
                    int(chk["max_interval_s"]),
                    int(chk.get("consecutive_passes", 0)),
                    int(chk.get("consecutive_failures", 0)),
                    int(chk.get("recovery_hold_remaining", 0)),
                    float(chk.get("rolling_failure_rate", 0.0)),
                    1 if chk.get("enabled", True) else 0,
                    chk.get("not_applicable_reason", ""),
                    chk.get("last_status"),
                    chk.get("last_run_at"),
                    chk.get("last_failed_at"),
                    chk.get("next_due_at"),
                    chk.get("last_evidence", ""),
                    chk["updated_at"],
                ),
            )
            counts["checks"] += 1
        for sw in payload.get("sweeps", []):
            conn.execute(
                """
                INSERT INTO sweeps (
                    id, at, host, checks_due, checks_run, checks_passed, checks_failed,
                    checks_unknown, open_action_items, healthy_streak, coverage_gaps_count, summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(sw["id"]),
                    sw["at"],
                    sw["host"],
                    int(sw["checks_due"]),
                    int(sw["checks_run"]),
                    int(sw["checks_passed"]),
                    int(sw["checks_failed"]),
                    int(sw.get("checks_unknown", 0)),
                    int(sw["open_action_items"]),
                    int(sw["healthy_streak"]),
                    int(sw["coverage_gaps_count"]),
                    sw.get("summary", ""),
                ),
            )
            counts["sweeps"] += 1
        for act in payload.get("action_items", []):
            conn.execute(
                """
                INSERT INTO action_items (
                    id, check_id, symptom_key, status, severity, first_seen_at, last_seen_at,
                    resolved_at, issue_url, dispatch_task_id, notified_at, owner,
                    assigned_agent, commission_status, evidence_ref, notes, transferred_to
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(act["id"]),
                    act["check_id"],
                    act["symptom_key"],
                    act["status"],
                    act["severity"],
                    act["first_seen_at"],
                    act["last_seen_at"],
                    act.get("resolved_at"),
                    act.get("issue_url", ""),
                    act.get("dispatch_task_id", ""),
                    act.get("notified_at"),
                    act.get("owner", ""),
                    act.get("assigned_agent", ""),
                    act.get("commission_status", "unassigned"),
                    act.get("evidence_ref", ""),
                    act.get("notes", ""),
                    act.get("transferred_to", ""),
                ),
            )
            counts["action_items"] += 1
        for rn in payload.get("check_runs", []):
            conn.execute(
                """
                INSERT INTO check_runs (
                    id, sweep_id, check_id, run_at, status, duration_ms,
                    summary, evidence_ref, action_item_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(rn["id"]),
                    rn.get("sweep_id"),
                    rn["check_id"],
                    rn["run_at"],
                    rn["status"],
                    int(rn.get("duration_ms", 0)),
                    rn.get("summary", ""),
                    rn.get("evidence_ref", ""),
                    rn.get("action_item_id"),
                ),
            )
            counts["check_runs"] += 1
    return counts
