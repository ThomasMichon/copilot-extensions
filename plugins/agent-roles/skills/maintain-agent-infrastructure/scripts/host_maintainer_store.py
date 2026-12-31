"""SQLite store operations for charter, grants, layered checks, and sweeps."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from typing import Any

from host_maintainer_actions import (
    close_action_item,
    compute_next_interval,
    count_open_action_items,
    list_action_items,
    open_or_update_action_item,
    recent_check_runs,
    record_check_run,
    update_action_item,
)
from host_maintainer_schema import (
    MIN_INTERVAL_FLOOR_S,
    VALID_CHECK_MODES,
    VALID_GRANT_KINDS,
    VALID_GRANT_STATUSES,
    VALID_LAYERS,
    VALID_OS_GATES,
    VALID_TIERS,
    LedgerError,
    parse_iso_utc,
    row_to_charter,
    row_to_check,
    row_to_grant,
    row_to_sweep,
    sanitize_host,
    utc_now,
    validate_check_id,
    validate_choice,
    write_tx,
)

__all__ = [
    "add_grant_hold",
    "close_action_item",
    "compute_next_interval",
    "count_open_action_items",
    "get_charter",
    "latest_sweep",
    "list_action_items",
    "list_checks",
    "list_grants_holds",
    "open_or_update_action_item",
    "recent_check_runs",
    "record_check_run",
    "record_sweep",
    "set_charter",
    "sweep_history",
    "sync_checks",
    "update_action_item",
    "update_grant_status",
]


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
    with write_tx(conn):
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
    with write_tx(conn):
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
    with write_tx(conn):
        existing = conn.execute(
            "SELECT * FROM grants_holds WHERE id = ?", (grant_id.strip(),)
        ).fetchone()
        if existing is None:
            raise LedgerError(f"Unknown grant/hold id {grant_id!r}", exit_code=1)
        conn.execute(
            "UPDATE grants_holds SET status = ?, superseded_by = ?, updated_at = ? WHERE id = ?",
            (
                status,
                superseded_by if superseded_by is not None else existing["superseded_by"],
                utc_now(),
                grant_id.strip(),
            ),
        )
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


def _require_disabled_reason(cid: str, raw: dict[str, Any]) -> str:
    reason = str(raw.get("not_applicable_reason", "")).strip()
    if not reason:
        raise LedgerError(
            f"Disabled or not_applicable check {cid!r} requires a non-empty not_applicable_reason",
            exit_code=2,
        )
    return reason


def sync_checks(
    conn: sqlite3.Connection,
    layer_payloads: list[tuple[str, Any]],
) -> dict[str, Any]:
    """Merge declarative checklist layers in order (base -> harness -> knowledge) by check_id."""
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
                enabled_flag = bool(raw.get("enabled", True))
                reason = "" if enabled_flag else _require_disabled_reason(cid, raw)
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
                    "enabled": 1 if enabled_flag else 0,
                    "not_applicable_reason": reason,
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
                    spec["enabled"] = 0
                    spec["not_applicable_reason"] = _require_disabled_reason(cid, raw)
                elif "enabled" in raw:
                    if raw["enabled"]:
                        spec["enabled"] = 1
                        spec["not_applicable_reason"] = ""
                    else:
                        spec["enabled"] = 0
                        spec["not_applicable_reason"] = _require_disabled_reason(cid, raw)

    now = utc_now()
    created = 0
    updated = 0
    with write_tx(conn):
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
                prev_interval = int(existing["current_interval_s"])
                clamped_current = max(
                    spec["min_interval_s"],
                    min(spec["max_interval_s"], prev_interval),
                )
                next_due = existing["next_due_at"]
                if clamped_current != prev_interval and existing["last_run_at"]:
                    next_due = (
                        parse_iso_utc(existing["last_run_at"]) + timedelta(seconds=clamped_current)
                    ).isoformat()
                conn.execute(
                    """
                    UPDATE checks SET
                        layer = ?, name = ?, description = ?, plugin_gate = ?, os_gate = ?,
                        mode = ?, tier = ?, base_interval_s = ?, current_interval_s = ?,
                        min_interval_s = ?, max_interval_s = ?, enabled = ?,
                        not_applicable_reason = ?, next_due_at = ?, updated_at = ?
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
                        next_due,
                        now,
                        cid,
                    ),
                )
                updated += 1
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
    due_i = max(0, int(checks_due))
    run_i = max(0, int(checks_run))
    pass_i = max(0, int(checks_passed))
    fail_i = max(0, int(checks_failed))
    unk_i = max(0, int(checks_unknown))
    gaps_i = max(0, int(coverage_gaps_count))
    with write_tx(conn):
        open_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM action_items WHERE status IN ('open', 'dispatched', 'mitigated')"
        ).fetchone()
        open_actions = int(open_row["cnt"]) if open_row is not None else 0
        prev = latest_sweep(conn, host=clean_host)
        prev_streak = int(prev["healthy_streak"]) if prev is not None else 0
        is_clean = (
            run_i >= due_i
            and pass_i >= due_i
            and fail_i == 0
            and unk_i == 0
            and gaps_i == 0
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
                due_i,
                run_i,
                pass_i,
                fail_i,
                unk_i,
                open_actions,
                healthy_streak,
                gaps_i,
                summary.strip(),
            ),
        )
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