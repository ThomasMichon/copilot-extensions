"""SQLite store operations and reliability-adaptive scheduling for the host maintainer ledger."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from typing import Any

from host_maintainer_schema import (
    FLAKY_FAILURE_RATE_THRESHOLD,
    MIN_INTERVAL_FLOOR_S,
    OPEN_ACTION_STATUSES,
    ROLLING_WINDOW_RUNS,
    VALID_ACTION_STATUSES,
    VALID_CHECK_MODES,
    VALID_CHECK_STATUSES,
    VALID_COMMISSION_STATUSES,
    VALID_GRANT_KINDS,
    VALID_GRANT_STATUSES,
    VALID_LAYERS,
    VALID_OS_GATES,
    VALID_SEVERITIES,
    VALID_TIERS,
    LedgerError,
    parse_iso_utc,
    row_to_action_item,
    row_to_charter,
    row_to_check,
    row_to_check_run,
    row_to_grant,
    row_to_sweep,
    sanitize_host,
    utc_now,
    validate_check_id,
    validate_choice,
)


def set_charter(
    conn: sqlite3.Connection,
    *,
    host: str,
    owner_worktree_id: str,
    layers: list[str] | None = None,
    base_cadence: str = "1h",
    wake_handle: str = "",
    charter_ref: str = "",
) -> dict[str, Any]:
    clean_host = sanitize_host(host)
    if not owner_worktree_id.strip():
        raise LedgerError("owner_worktree_id must not be empty", exit_code=2)
    now = utc_now()
    existing = conn.execute(
        "SELECT * FROM charter WHERE host = ?", (clean_host,)
    ).fetchone()
    revision = (existing["revision"] + 1) if existing is not None else 1
    layers_list = layers if layers is not None else (
        json.loads(existing["layers_json"]) if existing is not None else ["base"]
    )
    conn.execute(
        """
        INSERT INTO charter (
            host, owner_worktree_id, layers_json, base_cadence,
            wake_handle, charter_ref, revision, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(host) DO UPDATE SET
            owner_worktree_id = excluded.owner_worktree_id,
            layers_json = excluded.layers_json,
            base_cadence = excluded.base_cadence,
            wake_handle = excluded.wake_handle,
            charter_ref = excluded.charter_ref,
            revision = excluded.revision,
            updated_at = excluded.updated_at
        """,
        (
            clean_host,
            owner_worktree_id.strip(),
            json.dumps(layers_list),
            base_cadence.strip() or "1h",
            wake_handle.strip(),
            charter_ref.strip(),
            revision,
            now,
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM charter WHERE host = ?", (clean_host,)).fetchone()
    assert row is not None
    return row_to_charter(row)


def get_charter(conn: sqlite3.Connection, host: str | None = None) -> dict[str, Any] | None:
    if host:
        row = conn.execute(
            "SELECT * FROM charter WHERE host = ?", (sanitize_host(host),)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM charter ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
    return row_to_charter(row) if row is not None else None


def add_grant_hold(
    conn: sqlite3.Connection,
    *,
    grant_id: str,
    target_or_class: str,
    kind: str,
    verbatim_text: str,
    origin_ref: str,
    status: str = "active",
    superseded_by: str | None = None,
) -> dict[str, Any]:
    if not grant_id.strip():
        raise LedgerError("grant id must not be empty", exit_code=2)
    validate_choice("kind", kind, VALID_GRANT_KINDS)
    validate_choice("status", status, VALID_GRANT_STATUSES)
    now = utc_now()
    existing = conn.execute(
        "SELECT created_at FROM grants_holds WHERE id = ?", (grant_id.strip(),)
    ).fetchone()
    created_at = existing["created_at"] if existing is not None else now
    conn.execute(
        """
        INSERT INTO grants_holds (
            id, target_or_class, kind, verbatim_text, origin_ref,
            created_at, updated_at, status, superseded_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            target_or_class = excluded.target_or_class,
            kind = excluded.kind,
            verbatim_text = excluded.verbatim_text,
            origin_ref = excluded.origin_ref,
            updated_at = excluded.updated_at,
            status = excluded.status,
            superseded_by = excluded.superseded_by
        """,
        (
            grant_id.strip(),
            target_or_class.strip(),
            kind,
            verbatim_text,
            origin_ref.strip(),
            created_at,
            now,
            status,
            superseded_by,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM grants_holds WHERE id = ?", (grant_id.strip(),)
    ).fetchone()
    assert row is not None
    return row_to_grant(row)


def update_grant_status(
    conn: sqlite3.Connection,
    grant_id: str,
    *,
    status: str,
    superseded_by: str | None = None,
) -> dict[str, Any]:
    validate_choice("status", status, VALID_GRANT_STATUSES)
    existing = conn.execute(
        "SELECT * FROM grants_holds WHERE id = ?", (grant_id.strip(),)
    ).fetchone()
    if existing is None:
        raise LedgerError(f"Unknown grant/hold id {grant_id!r}", exit_code=1)
    conn.execute(
        "UPDATE grants_holds SET status = ?, superseded_by = ?, updated_at = ? WHERE id = ?",
        (status, superseded_by if superseded_by is not None else existing["superseded_by"], utc_now(), grant_id.strip()),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM grants_holds WHERE id = ?", (grant_id.strip(),)).fetchone()
    assert row is not None
    return row_to_grant(row)


def list_grants_holds(
    conn: sqlite3.Connection,
    *,
    status: str = "active",
    target: str | None = None,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status != "all":
        validate_choice("status", status, VALID_GRANT_STATUSES)
        clauses.append("status = ?")
        params.append(status)
    if target is not None:
        clauses.append("target_or_class = ?")
        params.append(target)
    if kind is not None:
        validate_choice("kind", kind, VALID_GRANT_KINDS)
        clauses.append("kind = ?")
        params.append(kind)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM grants_holds {where} ORDER BY created_at ASC, id ASC", params
    ).fetchall()
    return [row_to_grant(r) for r in rows]


def _extract_layer_entries(layer: str, payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        checks = payload.get("checks")
        if not isinstance(checks, list):
            raise LedgerError(
                f"Layer {layer!r} object must contain a JSON array at 'checks'",
                exit_code=2,
            )
        return checks
    if isinstance(payload, list):
        return payload
    raise LedgerError(
        f"Layer {layer!r} payload must be a JSON object with 'checks' or a JSON array",
        exit_code=2,
    )


def _validate_intervals(min_s: int, base_s: int, max_s: int, check_id: str) -> None:
    if min_s < MIN_INTERVAL_FLOOR_S:
        raise LedgerError(
            f"Check {check_id!r} min_interval_s ({min_s}) must be >= {MIN_INTERVAL_FLOOR_S}",
            exit_code=2,
        )
    if not (min_s <= base_s <= max_s):
        raise LedgerError(
            f"Check {check_id!r} intervals must satisfy min ({min_s}) <= base ({base_s}) <= max ({max_s})",
            exit_code=2,
        )


def sync_checks(
    conn: sqlite3.Connection,
    layer_payloads: list[tuple[str, Any]],
) -> dict[str, Any]:
    """Merge declarative checklist layers in order (base -> harness -> knowledge) by check_id.

    Later layers may add new checks, override intervals/tier/gates/description, or explicitly
    mark a check ``not_applicable: true`` with a reason. Omitting a check in a later layer
    never drops a check declared in an earlier layer, and existing runtime history is preserved.
    """
    layer_order = {name: idx for idx, name in enumerate(VALID_LAYERS)}
    ordered = sorted(
        [(validate_choice("layer", layer, VALID_LAYERS), payload) for layer, payload in layer_payloads],
        key=lambda item: layer_order[item[0]],
    )
    merged: dict[str, dict[str, Any]] = {}
    for layer, payload in ordered:
        for idx, raw in enumerate(_extract_layer_entries(layer, payload)):
            if not isinstance(raw, dict):
                raise LedgerError(
                    f"Layer {layer!r} entry #{idx} must be a JSON object", exit_code=2
                )
            if "check_id" not in raw or not isinstance(raw["check_id"], str):
                raise LedgerError(
                    f"Layer {layer!r} entry #{idx} missing string 'check_id'", exit_code=2
                )
            cid = validate_check_id(raw["check_id"])
            if cid not in merged:
                if raw.get("not_applicable") is True:
                    raise LedgerError(
                        f"Check {cid!r} marked not_applicable in {layer!r} without an existing definition",
                        exit_code=2,
                    )
                if "name" not in raw or not str(raw["name"]).strip():
                    raise LedgerError(f"Check {cid!r} missing 'name'", exit_code=2)
                tier = int(raw.get("tier", 2))
                validate_choice("tier", tier, VALID_TIERS)
                base_s = int(raw["base_interval_s"])
                min_s = int(raw.get("min_interval_s", base_s))
                max_s = int(raw.get("max_interval_s", base_s))
                _validate_intervals(min_s, base_s, max_s, cid)
                os_gate = validate_choice("os_gate", str(raw.get("os_gate", "all")), VALID_OS_GATES)
                mode = validate_choice("mode", str(raw.get("mode", "read-only")), VALID_CHECK_MODES)
                plugin_gate = raw.get("plugin_gate")
                if plugin_gate is not None and not isinstance(plugin_gate, str):
                    raise LedgerError(f"Check {cid!r} plugin_gate must be string or null", exit_code=2)
                merged[cid] = {
                    "check_id": cid,
                    "layer": layer,
                    "name": str(raw["name"]).strip(),
                    "description": str(raw.get("description", "")).strip(),
                    "plugin_gate": plugin_gate.strip() if isinstance(plugin_gate, str) and plugin_gate.strip() else None,
                    "os_gate": os_gate,
                    "mode": mode,
                    "tier": tier,
                    "base_interval_s": base_s,
                    "min_interval_s": min_s,
                    "max_interval_s": max_s,
                    "enabled": 1 if raw.get("enabled", True) else 0,
                    "not_applicable_reason": "",
                }
            else:
                spec = merged[cid]
                if "name" in raw and str(raw["name"]).strip():
                    spec["name"] = str(raw["name"]).strip()
                if "description" in raw:
                    spec["description"] = str(raw["description"]).strip()
                if "plugin_gate" in raw:
                    pg = raw["plugin_gate"]
                    if pg is not None and not isinstance(pg, str):
                        raise LedgerError(f"Check {cid!r} plugin_gate must be string or null", exit_code=2)
                    spec["plugin_gate"] = pg.strip() if isinstance(pg, str) and pg.strip() else None
                if "os_gate" in raw:
                    spec["os_gate"] = validate_choice("os_gate", str(raw["os_gate"]), VALID_OS_GATES)
                if "mode" in raw:
                    spec["mode"] = validate_choice("mode", str(raw["mode"]), VALID_CHECK_MODES)
                if "tier" in raw:
                    tier = int(raw["tier"])
                    validate_choice("tier", tier, VALID_TIERS)
                    spec["tier"] = tier
                if "base_interval_s" in raw:
                    spec["base_interval_s"] = int(raw["base_interval_s"])
                if "min_interval_s" in raw:
                    spec["min_interval_s"] = int(raw["min_interval_s"])
                if "max_interval_s" in raw:
                    spec["max_interval_s"] = int(raw["max_interval_s"])
                _validate_intervals(
                    spec["min_interval_s"], spec["base_interval_s"], spec["max_interval_s"], cid
                )
                if raw.get("not_applicable") is True:
                    reason = str(raw.get("not_applicable_reason", "")).strip()
                    if not reason:
                        raise LedgerError(
                            f"Check {cid!r} marked not_applicable requires a non-empty not_applicable_reason",
                            exit_code=2,
                        )
                    spec["enabled"] = 0
                    spec["not_applicable_reason"] = reason
                elif "enabled" in raw:
                    spec["enabled"] = 1 if raw["enabled"] else 0
                    if spec["enabled"]:
                        spec["not_applicable_reason"] = ""

    now = utc_now()
    created = 0
    updated = 0
    for cid, spec in merged.items():
        existing = conn.execute(
            "SELECT * FROM checks WHERE check_id = ?", (cid,)
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO checks (
                    check_id, layer, name, description, plugin_gate, os_gate, mode, tier,
                    base_interval_s, current_interval_s, min_interval_s, max_interval_s,
                    enabled, not_applicable_reason, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    spec["check_id"],
                    spec["layer"],
                    spec["name"],
                    spec["description"],
                    spec["plugin_gate"],
                    spec["os_gate"],
                    spec["mode"],
                    spec["tier"],
                    spec["base_interval_s"],
                    spec["base_interval_s"],
                    spec["min_interval_s"],
                    spec["max_interval_s"],
                    spec["enabled"],
                    spec["not_applicable_reason"],
                    now,
                ),
            )
            created += 1
        else:
            clamped_current = max(
                spec["min_interval_s"],
                min(spec["max_interval_s"], int(existing["current_interval_s"])),
            )
            conn.execute(
                """
                UPDATE checks SET
                    layer = ?, name = ?, description = ?, plugin_gate = ?, os_gate = ?,
                    mode = ?, tier = ?, base_interval_s = ?, current_interval_s = ?,
                    min_interval_s = ?, max_interval_s = ?, enabled = ?,
                    not_applicable_reason = ?, updated_at = ?
                WHERE check_id = ?
                """,
                (
                    spec["layer"],
                    spec["name"],
                    spec["description"],
                    spec["plugin_gate"],
                    spec["os_gate"],
                    spec["mode"],
                    spec["tier"],
                    spec["base_interval_s"],
                    clamped_current,
                    spec["min_interval_s"],
                    spec["max_interval_s"],
                    spec["enabled"],
                    spec["not_applicable_reason"],
                    now,
                    cid,
                ),
            )
            updated += 1
    conn.commit()
    return {
        "created": created,
        "updated": updated,
        "total_synced": len(merged),
        "layers": [layer for layer, _ in ordered],
    }


def list_checks(
    conn: sqlite3.Connection,
    *,
    layer: str | None = None,
    tier: int | None = None,
    only_due: bool = False,
    now: str | None = None,
    current_os: str | None = None,
    enabled_plugins: set[str] | None = None,
    include_disabled: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if not include_disabled:
        clauses.append("enabled = 1")
    if layer is not None:
        validate_choice("layer", layer, VALID_LAYERS)
        clauses.append("layer = ?")
        params.append(layer)
    if tier is not None:
        validate_choice("tier", tier, VALID_TIERS)
        clauses.append("tier = ?")
        params.append(tier)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM checks {where} ORDER BY tier ASC, COALESCE(next_due_at, '') ASC, check_id ASC",
        params,
    ).fetchall()
    now_dt = parse_iso_utc(now) if now else parse_iso_utc(utc_now())
    if current_os is not None:
        validate_choice("current_os", current_os, VALID_OS_GATES)
    results: list[dict[str, Any]] = []
    for row in rows:
        item = row_to_check(row)
        if current_os is not None and current_os != "all" and item["os_gate"] != "all":
            if item["os_gate"] != current_os:
                continue
        if enabled_plugins is not None and item["plugin_gate"] is not None:
            if item["plugin_gate"] not in enabled_plugins:
                continue
        if only_due:
            if item["next_due_at"] is not None and parse_iso_utc(item["next_due_at"]) > now_dt:
                continue
        results.append(item)
    return results


def compute_next_interval(
    *,
    base_interval_s: int,
    current_interval_s: int,
    min_interval_s: int,
    max_interval_s: int,
    consecutive_passes: int,
    consecutive_failures: int,
    recovery_hold_remaining: int,
    status: str,
    rolling_failure_rate: float,
    has_open_action_item: bool,
) -> tuple[int, int, int, int]:
    """Return ``(next_interval_s, next_passes, next_failures, next_recovery_hold)``."""
    validate_choice("status", status, VALID_CHECK_STATUSES)
    if status == "fail":
        next_interval = max(min_interval_s, current_interval_s // 2)
        return (next_interval, 0, consecutive_failures + 1, 2)
    if status == "pass":
        next_passes = consecutive_passes + 1
        if recovery_hold_remaining > 0:
            # Anti-flap hold: keep verifying at min_interval_s for 2 clean passes after a failure.
            return (min_interval_s, next_passes, 0, recovery_hold_remaining - 1)
        if next_passes >= 3 and not has_open_action_item:
            cap = (
                base_interval_s
                if rolling_failure_rate > FLAKY_FAILURE_RATE_THRESHOLD
                else max_interval_s
            )
            grown = max(current_interval_s, int(round(current_interval_s * 1.5)))
            next_interval = min(cap, max(min_interval_s, grown))
            return (next_interval, next_passes, 0, 0)
        return (current_interval_s, next_passes, 0, 0)
    if status == "unknown":
        return (base_interval_s, consecutive_passes, consecutive_failures, recovery_hold_remaining)
    return (current_interval_s, consecutive_passes, consecutive_failures, recovery_hold_remaining)


def _compute_rolling_failure_rate(conn: sqlite3.Connection, check_id: str) -> float:
    rows = conn.execute(
        """
        SELECT status FROM check_runs
        WHERE check_id = ? AND status IN ('pass', 'fail')
        ORDER BY run_at DESC, id DESC
        LIMIT ?
        """,
        (check_id, ROLLING_WINDOW_RUNS),
    ).fetchall()
    if not rows:
        return 0.0
    failures = sum(1 for r in rows if r["status"] == "fail")
    return round(failures / len(rows), 4)


def open_or_update_action_item(
    conn: sqlite3.Connection,
    *,
    check_id: str,
    symptom_key: str,
    severity: str = "medium",
    issue_url: str = "",
    dispatch_task_id: str = "",
    notified_at: str | None = None,
    owner: str = "",
    assigned_agent: str = "",
    commission_status: str | None = None,
    evidence_ref: str = "",
    notes: str = "",
    seen_at: str | None = None,
) -> dict[str, Any]:
    cid = validate_check_id(check_id)
    sym = symptom_key.strip()
    if not sym:
        raise LedgerError("symptom_key must not be empty", exit_code=2)
    validate_choice("severity", severity, VALID_SEVERITIES)
    if commission_status is not None:
        validate_choice("commission_status", commission_status, VALID_COMMISSION_STATUSES)
    effective_commission = commission_status or ("assigned" if assigned_agent.strip() else "unassigned")
    exists = conn.execute("SELECT 1 FROM checks WHERE check_id = ?", (cid,)).fetchone()
    if exists is None:
        raise LedgerError(f"Unknown check_id {cid!r}", exit_code=1)
    now = parse_iso_utc(seen_at).isoformat() if seen_at else utc_now()
    open_row = conn.execute(
        """
        SELECT * FROM action_items
        WHERE check_id = ? AND symptom_key = ? AND status IN ('open', 'dispatched', 'mitigated')
        """,
        (cid, sym),
    ).fetchone()
    if open_row is None:
        cur = conn.execute(
            """
            INSERT INTO action_items (
                check_id, symptom_key, status, severity, first_seen_at, last_seen_at,
                issue_url, dispatch_task_id, notified_at, owner, assigned_agent,
                commission_status, evidence_ref, notes
            ) VALUES (?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cid,
                sym,
                severity,
                now,
                now,
                issue_url.strip(),
                dispatch_task_id.strip(),
                notified_at,
                owner.strip(),
                assigned_agent.strip(),
                effective_commission,
                evidence_ref.strip(),
                notes.strip(),
            ),
        )
        action_id = cur.lastrowid
    else:
        action_id = open_row["id"]
        merged_notes = open_row["notes"]
        if notes.strip() and notes.strip() not in merged_notes:
            merged_notes = f"{merged_notes}\n{notes.strip()}".strip() if merged_notes else notes.strip()
        next_assigned = assigned_agent.strip() or open_row["assigned_agent"]
        if commission_status is not None:
            next_commission = commission_status
        elif assigned_agent.strip() and open_row["commission_status"] == "unassigned":
            next_commission = "assigned"
        else:
            next_commission = open_row["commission_status"]
        conn.execute(
            """
            UPDATE action_items SET
                severity = ?,
                last_seen_at = ?,
                issue_url = COALESCE(NULLIF(?, ''), issue_url),
                dispatch_task_id = COALESCE(NULLIF(?, ''), dispatch_task_id),
                notified_at = COALESCE(?, notified_at),
                owner = COALESCE(NULLIF(?, ''), owner),
                assigned_agent = ?,
                commission_status = ?,
                evidence_ref = COALESCE(NULLIF(?, ''), evidence_ref),
                notes = ?
            WHERE id = ?
            """,
            (
                severity,
                now,
                issue_url.strip(),
                dispatch_task_id.strip(),
                notified_at,
                owner.strip(),
                next_assigned,
                next_commission,
                evidence_ref.strip(),
                merged_notes,
                action_id,
            ),
        )
    conn.commit()
    row = conn.execute("SELECT * FROM action_items WHERE id = ?", (action_id,)).fetchone()
    assert row is not None
    return row_to_action_item(row)


def update_action_item(
    conn: sqlite3.Connection,
    action_id: int,
    *,
    status: str | None = None,
    severity: str | None = None,
    issue_url: str | None = None,
    dispatch_task_id: str | None = None,
    notified_at: str | None = None,
    owner: str | None = None,
    assigned_agent: str | None = None,
    commission_status: str | None = None,
    evidence_ref: str | None = None,
    notes: str | None = None,
    append_notes: bool = False,
) -> dict[str, Any]:
    existing = conn.execute(
        "SELECT * FROM action_items WHERE id = ?", (action_id,)
    ).fetchone()
    if existing is None:
        raise LedgerError(f"Unknown action_item id {action_id}", exit_code=1)
    next_status = existing["status"]
    if status is not None:
        validate_choice("status", status, VALID_ACTION_STATUSES)
        if status in ("resolved", "transferred"):
            raise LedgerError(
                "Use 'action close' to transition an action item to resolved or transferred",
                exit_code=2,
            )
        next_status = status
    next_severity = validate_choice("severity", severity, VALID_SEVERITIES) if severity else existing["severity"]
    next_assigned = assigned_agent.strip() if assigned_agent is not None else existing["assigned_agent"]
    if commission_status is not None:
        next_commission = validate_choice("commission_status", commission_status, VALID_COMMISSION_STATUSES)
    elif assigned_agent is not None and assigned_agent.strip() and existing["commission_status"] == "unassigned":
        next_commission = "assigned"
    else:
        next_commission = existing["commission_status"]
    next_notes = existing["notes"]
    if notes is not None:
        if append_notes and next_notes:
            next_notes = f"{next_notes}\n{notes}"
        else:
            next_notes = notes
    conn.execute(
        """
        UPDATE action_items SET
            status = ?,
            severity = ?,
            issue_url = ?,
            dispatch_task_id = ?,
            notified_at = ?,
            owner = ?,
            assigned_agent = ?,
            commission_status = ?,
            evidence_ref = ?,
            notes = ?
        WHERE id = ?
        """,
        (
            next_status,
            next_severity,
            issue_url.strip() if issue_url is not None else existing["issue_url"],
            dispatch_task_id.strip() if dispatch_task_id is not None else existing["dispatch_task_id"],
            notified_at if notified_at is not None else existing["notified_at"],
            owner.strip() if owner is not None else existing["owner"],
            next_assigned,
            next_commission,
            evidence_ref.strip() if evidence_ref is not None else existing["evidence_ref"],
            next_notes,
            action_id,
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM action_items WHERE id = ?", (action_id,)).fetchone()
    assert row is not None
    return row_to_action_item(row)


def close_action_item(
    conn: sqlite3.Connection,
    action_id: int,
    *,
    disposition: str = "resolved",
    transferred_to: str = "",
    notes: str = "",
) -> dict[str, Any]:
    if disposition not in ("resolved", "transferred"):
        raise LedgerError(
            "disposition must be 'resolved' or 'transferred'", exit_code=2
        )
    existing = conn.execute(
        "SELECT * FROM action_items WHERE id = ?", (action_id,)
    ).fetchone()
    if existing is None:
        raise LedgerError(f"Unknown action_item id {action_id}", exit_code=1)
    if disposition == "transferred":
        if not transferred_to.strip():
            raise LedgerError(
                "Closing an action item as 'transferred' requires a non-empty --transferred-to reference",
                exit_code=2,
            )
    else:
        chk = conn.execute(
            "SELECT last_status, last_run_at FROM checks WHERE check_id = ?",
            (existing["check_id"],),
        ).fetchone()
        if (
            chk is None
            or chk["last_status"] != "pass"
            or not chk["last_run_at"]
            or parse_iso_utc(chk["last_run_at"]) < parse_iso_utc(existing["last_seen_at"])
        ):
            raise LedgerError(
                f"Cannot resolve action_item #{action_id} before check {existing['check_id']!r} "
                "records a verified 'pass' run at or after last_seen_at",
                exit_code=2,
            )
    now = utc_now()
    merged_notes = existing["notes"]
    if notes.strip():
        merged_notes = f"{merged_notes}\n{notes.strip()}".strip() if merged_notes else notes.strip()
    next_commission = "fixed" if disposition == "resolved" else existing["commission_status"]
    conn.execute(
        """
        UPDATE action_items SET
            status = ?,
            commission_status = ?,
            resolved_at = ?,
            transferred_to = ?,
            notes = ?
        WHERE id = ?
        """,
        (disposition, next_commission, now, transferred_to.strip(), merged_notes, action_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM action_items WHERE id = ?", (action_id,)).fetchone()
    assert row is not None
    return row_to_action_item(row)


def list_action_items(
    conn: sqlite3.Connection,
    *,
    status: str = "open",
    check_id: str | None = None,
    unassigned_only: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status == "open":
        clauses.append("status IN ('open', 'dispatched', 'mitigated')")
    elif status != "all":
        validate_choice("status", status, VALID_ACTION_STATUSES)
        clauses.append("status = ?")
        params.append(status)
    if check_id is not None:
        clauses.append("check_id = ?")
        params.append(validate_check_id(check_id))
    if unassigned_only:
        clauses.append("(commission_status = 'unassigned' OR assigned_agent = '')")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM action_items {where} ORDER BY last_seen_at DESC, id DESC",
        params,
    ).fetchall()
    return [row_to_action_item(r) for r in rows]


def record_check_run(
    conn: sqlite3.Connection,
    *,
    check_id: str,
    status: str,
    duration_ms: int = 0,
    summary: str = "",
    evidence_ref: str = "",
    sweep_id: int | None = None,
    symptom_key: str | None = None,
    severity: str = "medium",
    owner: str = "",
    assigned_agent: str = "",
    commission_status: str | None = None,
    issue_url: str = "",
    dispatch_task_id: str = "",
    notes: str = "",
    run_at: str | None = None,
) -> dict[str, Any]:
    cid = validate_check_id(check_id)
    validate_choice("status", status, VALID_CHECK_STATUSES)
    chk_row = conn.execute("SELECT * FROM checks WHERE check_id = ?", (cid,)).fetchone()
    if chk_row is None:
        raise LedgerError(f"Unknown check_id {cid!r}; run 'checks sync' first", exit_code=1)
    if status == "fail" and (symptom_key is None or not symptom_key.strip()):
        raise LedgerError(
            "Failed check runs require --symptom-key so an action_items row is opened or updated "
            "(failures may never be dismissed as pre-existing)",
            exit_code=2,
        )
    ts_dt = parse_iso_utc(run_at) if run_at else parse_iso_utc(utc_now())
    ts_iso = ts_dt.isoformat()

    action_item: dict[str, Any] | None = None
    action_item_id: int | None = None
    if status == "fail":
        assert symptom_key is not None
        action_item = open_or_update_action_item(
            conn,
            check_id=cid,
            symptom_key=symptom_key,
            severity=severity,
            issue_url=issue_url,
            dispatch_task_id=dispatch_task_id,
            owner=owner,
            assigned_agent=assigned_agent,
            commission_status=commission_status,
            evidence_ref=evidence_ref,
            notes=notes or summary,
            seen_at=ts_iso,
        )
        action_item_id = action_item["id"]

    cur = conn.execute(
        """
        INSERT INTO check_runs (
            sweep_id, check_id, run_at, status, duration_ms, summary, evidence_ref, action_item_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            sweep_id,
            cid,
            ts_iso,
            status,
            max(0, int(duration_ms)),
            summary.strip(),
            evidence_ref.strip(),
            action_item_id,
        ),
    )
    run_id = cur.lastrowid

    rolling_rate = _compute_rolling_failure_rate(conn, cid)
    open_count_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt FROM action_items
        WHERE check_id = ? AND status IN ('open', 'dispatched', 'mitigated')
        """,
        (cid,),
    ).fetchone()
    has_open = bool(open_count_row and open_count_row["cnt"] > 0)

    next_interval, next_passes, next_failures, next_hold = compute_next_interval(
        base_interval_s=int(chk_row["base_interval_s"]),
        current_interval_s=int(chk_row["current_interval_s"]),
        min_interval_s=int(chk_row["min_interval_s"]),
        max_interval_s=int(chk_row["max_interval_s"]),
        consecutive_passes=int(chk_row["consecutive_passes"]),
        consecutive_failures=int(chk_row["consecutive_failures"]),
        recovery_hold_remaining=int(chk_row["recovery_hold_remaining"]),
        status=status,
        rolling_failure_rate=rolling_rate,
        has_open_action_item=has_open,
    )
    next_due_iso = (ts_dt + timedelta(seconds=next_interval)).isoformat()
    last_failed = ts_iso if status == "fail" else chk_row["last_failed_at"]
    last_evidence = evidence_ref.strip() or summary.strip() or chk_row["last_evidence"]

    conn.execute(
        """
        UPDATE checks SET
            current_interval_s = ?,
            consecutive_passes = ?,
            consecutive_failures = ?,
            recovery_hold_remaining = ?,
            rolling_failure_rate = ?,
            last_status = ?,
            last_run_at = ?,
            last_failed_at = ?,
            next_due_at = ?,
            last_evidence = ?,
            updated_at = ?
        WHERE check_id = ?
        """,
        (
            next_interval,
            next_passes,
            next_failures,
            next_hold,
            rolling_rate,
            status,
            ts_iso,
            last_failed,
            next_due_iso,
            last_evidence,
            utc_now(),
            cid,
        ),
    )
    conn.commit()
    run_row = conn.execute("SELECT * FROM check_runs WHERE id = ?", (run_id,)).fetchone()
    updated_chk = conn.execute("SELECT * FROM checks WHERE check_id = ?", (cid,)).fetchone()
    assert run_row is not None and updated_chk is not None
    return {
        "run": row_to_check_run(run_row),
        "check": row_to_check(updated_chk),
        "action_item": action_item,
    }


def record_sweep(
    conn: sqlite3.Connection,
    *,
    host: str,
    checks_due: int,
    checks_run: int,
    checks_passed: int,
    checks_failed: int,
    checks_unknown: int = 0,
    coverage_gaps_count: int = 0,
    summary: str = "",
    at: str | None = None,
) -> dict[str, Any]:
    clean_host = sanitize_host(host)
    ts_iso = parse_iso_utc(at).isoformat() if at else utc_now()
    open_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM action_items WHERE status IN ('open', 'dispatched', 'mitigated')"
    ).fetchone()
    open_actions = int(open_row["cnt"]) if open_row is not None else 0
    prev = latest_sweep(conn, host=clean_host)
    prev_streak = int(prev["healthy_streak"]) if prev is not None else 0
    is_clean = (
        checks_failed == 0
        and checks_unknown == 0
        and coverage_gaps_count == 0
        and open_actions == 0
    )
    healthy_streak = (prev_streak + 1) if is_clean else 0
    cur = conn.execute(
        """
        INSERT INTO sweeps (
            at, host, checks_due, checks_run, checks_passed, checks_failed,
            checks_unknown, open_action_items, healthy_streak, coverage_gaps_count, summary
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ts_iso,
            clean_host,
            max(0, int(checks_due)),
            max(0, int(checks_run)),
            max(0, int(checks_passed)),
            max(0, int(checks_failed)),
            max(0, int(checks_unknown)),
            open_actions,
            healthy_streak,
            max(0, int(coverage_gaps_count)),
            summary.strip(),
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM sweeps WHERE id = ?", (cur.lastrowid,)).fetchone()
    assert row is not None
    return row_to_sweep(row)


def latest_sweep(conn: sqlite3.Connection, host: str | None = None) -> dict[str, Any] | None:
    if host:
        row = conn.execute(
            "SELECT * FROM sweeps WHERE host = ? ORDER BY at DESC, id DESC LIMIT 1",
            (sanitize_host(host),),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM sweeps ORDER BY at DESC, id DESC LIMIT 1"
        ).fetchone()
    return row_to_sweep(row) if row is not None else None


def sweep_history(
    conn: sqlite3.Connection, *, host: str | None = None, limit: int = 20
) -> list[dict[str, Any]]:
    if host:
        rows = conn.execute(
            "SELECT * FROM sweeps WHERE host = ? ORDER BY at DESC, id DESC LIMIT ?",
            (sanitize_host(host), max(1, int(limit))),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM sweeps ORDER BY at DESC, id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [row_to_sweep(r) for r in rows]


def recent_check_runs(
    conn: sqlite3.Connection, *, check_id: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    if check_id:
        rows = conn.execute(
            "SELECT * FROM check_runs WHERE check_id = ? ORDER BY run_at DESC, id DESC LIMIT ?",
            (validate_check_id(check_id), max(1, int(limit))),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM check_runs ORDER BY run_at DESC, id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [row_to_check_run(r) for r in rows]


def count_open_action_items(conn: sqlite3.Connection) -> int:
    placeholders = ",".join("?" for _ in OPEN_ACTION_STATUSES)
    row = conn.execute(
        f"SELECT COUNT(*) AS cnt FROM action_items WHERE status IN ({placeholders})",
        OPEN_ACTION_STATUSES,
    ).fetchone()
    return int(row["cnt"]) if row is not None else 0
