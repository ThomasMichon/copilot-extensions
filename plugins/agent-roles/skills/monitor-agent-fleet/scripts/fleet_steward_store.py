"""SQLite CRUD, decision-packet, bounded renderers, and claim-sweep classifier."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fleet_steward_schema import (
    DISPOSITION_PRIORITY,
    VALID_CHARTER_KINDS,
    VALID_CHARTER_MODES,
    VALID_CHARTER_POSTURES,
    VALID_DELIVERY_STAGES,
    VALID_DISPOSITIONS,
    VALID_GRANT_KINDS,
    VALID_GRANT_STATUSES,
    VALID_HOST_COVERAGE_STATUSES,
    VALID_ROOT_SOURCES,
    VALID_STEER_STATUSES,
    VALID_THREAD_KINDS,
    VALID_THREAD_STATUSES,
    VALID_TRIAGE_STATUSES,
    LedgerError,
    canonicalize_worktree_ref,
    derive_short_id,
    get_active_charter_row,
    resolve_worktree_row,
    row_to_worktree,
    utc_now,
    validate_choice,
)


def upsert_worktree(
    conn: sqlite3.Connection,
    worktree_id: str,
    *,
    short_id: str | None = None,
    host: str | None = None,
    project: str | None = None,
    charter_kind: str | None = None,
    root_goal: str | None = None,
    root_source: str | None = None,
    effort_ref: str | None = None,
    delivery_bar: str | None = None,
    disposition: str | None = None,
    triage_status: str | None = None,
    wait_class: str | None = None,
    blocker: str | None = None,
    active_prs: list[dict[str, Any]] | None = None,
    last_delta_at: str | None = None,
    last_rampup_cursor: str | None = None,
    brief: str | None = None,
    updated_at: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    if charter_kind is not None:
        validate_choice("charter_kind", charter_kind, VALID_CHARTER_KINDS)
    if root_source is not None:
        validate_choice("root_source", root_source, VALID_ROOT_SOURCES)
    if disposition is not None:
        validate_choice("disposition", disposition, VALID_DISPOSITIONS)
    if triage_status is not None:
        validate_choice("triage_status", triage_status, VALID_TRIAGE_STATUSES)

    now = updated_at or utc_now()
    manage_tx = commit and not conn.in_transaction
    if manage_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT * FROM worktrees WHERE worktree_id = ?", (worktree_id,)
        ).fetchone()

        if existing is None:
            if not host:
                raise LedgerError(
                    f"--host is required when inserting a new worktree ({worktree_id!r})",
                    exit_code=2,
                )
            sid = (short_id or derive_short_id(worktree_id)).lower()
            conn.execute(
                """
                INSERT INTO worktrees (
                    worktree_id, short_id, host, project, charter_kind,
                    root_goal, root_source, effort_ref, delivery_bar,
                    disposition, triage_status, wait_class, blocker, active_prs_json,
                    last_delta_at, last_rampup_cursor, brief, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    worktree_id,
                    sid,
                    host,
                    project or "",
                    charter_kind or "unknown",
                    root_goal or "",
                    root_source or "missing",
                    effort_ref or "",
                    delivery_bar or "",
                    disposition or "unknown",
                    triage_status or "unreviewed",
                    wait_class or "",
                    blocker or "",
                    json.dumps(active_prs if active_prs is not None else [], sort_keys=True),
                    last_delta_at,
                    last_rampup_cursor,
                    brief or "",
                    now,
                ),
            )
            # Atomically reconcile any pre-registration steers/grants stored under
            # this worktree's short_id in the same transaction before committing.
            sid_matches = conn.execute(
                "SELECT COUNT(*) FROM worktrees WHERE lower(short_id) = lower(?)", (sid,)
            ).fetchone()[0]
            if sid_matches == 1 and sid.lower() != worktree_id.lower():
                conn.execute(
                    "UPDATE steers SET worktree_id = ? WHERE lower(worktree_id) = lower(?)",
                    (worktree_id, sid),
                )
                conn.execute(
                    "UPDATE grants_holds SET target_or_class = ? WHERE lower(target_or_class) = lower(?)",
                    (worktree_id, sid),
                )
        else:
            updates: dict[str, Any] = {"updated_at": now}
            field_values: list[tuple[str, Any]] = [
                ("short_id", short_id.lower() if short_id is not None else None),
                ("host", host),
                ("project", project),
                ("charter_kind", charter_kind),
                ("root_goal", root_goal),
                ("root_source", root_source),
                ("effort_ref", effort_ref),
                ("delivery_bar", delivery_bar),
                ("disposition", disposition),
                ("triage_status", triage_status),
                ("wait_class", wait_class),
                ("blocker", blocker),
                (
                    "active_prs_json",
                    json.dumps(active_prs, sort_keys=True) if active_prs is not None else None,
                ),
                ("last_delta_at", last_delta_at),
                ("last_rampup_cursor", last_rampup_cursor),
                ("brief", brief),
            ]
            for col, val in field_values:
                if val is not None:
                    updates[col] = val
            set_clause = ", ".join(f"{col} = ?" for col in updates)
            conn.execute(
                f"UPDATE worktrees SET {set_clause} WHERE worktree_id = ?",
                [*updates.values(), worktree_id],
            )

        if manage_tx or commit:
            conn.commit()
    except Exception:
        if manage_tx and conn.in_transaction:
            conn.rollback()
        raise
    row = conn.execute(
        "SELECT * FROM worktrees WHERE worktree_id = ?", (worktree_id,)
    ).fetchone()
    assert row is not None
    return row_to_worktree(row)


def list_worktrees(
    conn: sqlite3.Connection,
    *,
    host: str | None = None,
    disposition: str | None = None,
    triage_status: str | None = None,
    charter_kind: str | None = None,
    include_finalized: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if host:
        clauses.append("host = ?")
        params.append(host)
    if disposition:
        validate_choice("disposition", disposition, VALID_DISPOSITIONS)
        clauses.append("disposition = ?")
        params.append(disposition)
    elif not include_finalized:
        clauses.append("disposition != 'finalized'")
    if triage_status:
        validate_choice("triage_status", triage_status, VALID_TRIAGE_STATUSES)
        clauses.append("triage_status = ?")
        params.append(triage_status)
    if charter_kind:
        validate_choice("charter_kind", charter_kind, VALID_CHARTER_KINDS)
        clauses.append("charter_kind = ?")
        params.append(charter_kind)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM worktrees {where} ORDER BY worktree_id ASC", params
    ).fetchall()
    items = [row_to_worktree(r) for r in rows]
    items.sort(
        key=lambda item: (
            DISPOSITION_PRIORITY.get(item["disposition"], 99),
            item["host"],
            item["short_id"],
            item["worktree_id"],
        )
    )
    return items


def build_decision_packet(conn: sqlite3.Connection, ref: str) -> dict[str, Any]:
    wt = row_to_worktree(resolve_worktree_row(conn, ref))
    wid = wt["worktree_id"]
    sid = wt["short_id"]

    sid_count = conn.execute(
        "SELECT COUNT(*) FROM worktrees WHERE lower(short_id) = lower(?)", (sid,)
    ).fetchone()[0]
    match_short = sid_count == 1

    # Always include holds targeting the canonical ID, 'fleet', or an unresolved
    # matching short ID (marking short-ID hits on collision as ambiguous rather
    # than silently dropping an active hold).
    grants = []
    for r in conn.execute(
        """
        SELECT * FROM grants_holds
        WHERE status = 'active'
          AND (lower(target_or_class) IN (lower(?), lower(?), 'fleet'))
        ORDER BY kind ASC, id ASC
        """,
        (wid, sid),
    ).fetchall():
        item = dict(r)
        if not match_short and item["target_or_class"].lower() == sid.lower() and sid.lower() != wid.lower():
            item["ambiguous_short_id_match"] = True
        grants.append(item)

    if match_short:
        open_steers = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM steers
                WHERE status = 'open'
                  AND (worktree_id = ? OR lower(worktree_id) = lower(?))
                ORDER BY id ASC
                """,
                (wid, sid),
            ).fetchall()
        ]
    else:
        open_steers = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM steers WHERE status = 'open' AND worktree_id = ? ORDER BY id ASC",
                (wid,),
            ).fetchall()
        ]
    return {
        "machine": wt["host"],
        "worktree_id": wid,
        "short_id": sid,
        "project": wt["project"],
        "charter_kind": wt["charter_kind"],
        "what_it_is_doing": {
            "root_goal": wt["root_goal"] or "(unset)",
            "root_source": wt["root_source"],
            "effort_ref": wt["effort_ref"] or "(none)",
            "delivery_bar": wt["delivery_bar"] or "(unspecified)",
            "brief": wt["brief"] or "(no brief recorded)",
        },
        "decision_context": {
            "disposition": wt["disposition"],
            "wait_class": wt["wait_class"] or "(none)",
            "blocker": wt["blocker"] or "none",
            "last_delta_at": wt["last_delta_at"],
            "last_rampup_cursor": wt["last_rampup_cursor"],
            "active_grants_holds": grants,
            "open_steers": open_steers,
        },
        "active_prs": wt["active_prs"],
        "updated_at": wt["updated_at"],
    }


def format_decision_packet_md(packet: dict[str, Any]) -> str:
    doing = packet["what_it_is_doing"]
    ctx = packet["decision_context"]
    prs = packet["active_prs"]
    if prs:
        pr_lines = []
        for pr in prs:
            repo = pr.get("repo", "")
            num = pr.get("number", "?")
            title = pr.get("title", "")
            extras = ", ".join(
                str(pr.get(k, "")) for k in ("state", "checks", "review") if pr.get(k)
            )
            prefix = f"{repo}#{num}" if repo else f"#{num}"
            pr_lines.append(f"- `{prefix}` {title} ({extras})".strip())
        pr_block = "\n".join(pr_lines)
    else:
        pr_block = "- none recorded"

    holds = [g for g in ctx["active_grants_holds"] if g["kind"] == "hold"]
    hold_line = (
        ", ".join(f"`{h['id']}` ({h['target_or_class']})" for h in holds)
        if holds
        else "none"
    )
    steer_line = (
        ", ".join(
            f"#{s['id']} `{s['issue_key']}` ({s['delivery_stage']})"
            for s in ctx["open_steers"]
        )
        if ctx["open_steers"]
        else "none"
    )
    proj_suffix = f" ({packet['project']})" if packet["project"] else ""
    return "\n".join(
        [
            f"### Operator Packet — `{packet['short_id']}` (`{packet['worktree_id']}`)",
            f"- **Machine:** {packet['machine']}{proj_suffix}",
            f"- **Worktree ID:** `{packet['short_id']}` (`{packet['worktree_id']}`, {packet['charter_kind']})",
            (
                f"- **What it is doing:** {doing['brief']} "
                f"| Root ({doing['root_source']}): {doing['root_goal']} "
                f"| Effort: `{doing['effort_ref']}` | Bar: {doing['delivery_bar']}"
            ),
            (
                f"- **Decision context:** disposition=`{ctx['disposition']}` "
                f"wait=`{ctx['wait_class']}` blocker={ctx['blocker']} "
                f"| Active holds: {hold_line} | Open steers: {steer_line}"
            ),
            "- **Active PRs:**",
            pr_block,
        ]
    )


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
    created_at: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    validate_choice("kind", kind, VALID_GRANT_KINDS)
    validate_choice("status", status, VALID_GRANT_STATUSES)
    # Bind resolvable worktree targets to their canonical worktree_id so later
    # short-ID collisions cannot orphan active holds.
    resolved_target = target_or_class
    if target_or_class.strip().lower() != "fleet":
        try:
            resolved_target = canonicalize_worktree_ref(conn, target_or_class)
        except LedgerError:
            resolved_target = target_or_class
    now = utc_now()
    existing = conn.execute(
        "SELECT * FROM grants_holds WHERE id = ?", (grant_id,)
    ).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO grants_holds (
                id, target_or_class, kind, verbatim_text, origin_ref,
                created_at, updated_at, status, superseded_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                grant_id,
                resolved_target,
                kind,
                verbatim_text,
                origin_ref,
                created_at or now,
                now,
                status,
                superseded_by,
            ),
        )
    else:
        if (
            str(existing["target_or_class"]).lower() != resolved_target.lower()
            or str(existing["kind"]) != kind
            or str(existing["verbatim_text"]) != verbatim_text
            or str(existing["origin_ref"]) != origin_ref
        ):
            raise LedgerError(
                f"Grant/hold {grant_id!r} already exists with different authority fields; "
                "record a new ID and link via --superseded-by rather than overwriting verbatim lineage.",
                exit_code=2,
            )
        conn.execute(
            """
            UPDATE grants_holds
            SET updated_at = ?, status = ?, superseded_by = ?
            WHERE id = ?
            """,
            (
                now,
                status,
                superseded_by if superseded_by is not None else existing["superseded_by"],
                grant_id,
            ),
        )
    if commit:
        conn.commit()
    row = conn.execute("SELECT * FROM grants_holds WHERE id = ?", (grant_id,)).fetchone()
    assert row is not None
    return dict(row)


def update_grant_status(
    conn: sqlite3.Connection,
    grant_id: str,
    *,
    status: str,
    superseded_by: str | None = None,
) -> dict[str, Any]:
    validate_choice("status", status, VALID_GRANT_STATUSES)
    existing = conn.execute(
        "SELECT * FROM grants_holds WHERE id = ?", (grant_id,)
    ).fetchone()
    if existing is None:
        raise LedgerError(f"Grant/hold not found: {grant_id!r}", exit_code=1)
    conn.execute(
        "UPDATE grants_holds SET status = ?, superseded_by = ?, updated_at = ? WHERE id = ?",
        (
            status,
            superseded_by if superseded_by is not None else existing["superseded_by"],
            utc_now(),
            grant_id,
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM grants_holds WHERE id = ?", (grant_id,)).fetchone()
    assert row is not None
    return dict(row)


def list_grants_holds(
    conn: sqlite3.Connection,
    *,
    status: str | None = "active",
    target_or_class: str | None = None,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status and status != "all":
        validate_choice("status", status, VALID_GRANT_STATUSES)
        clauses.append("status = ?")
        params.append(status)
    if target_or_class:
        resolved_target = target_or_class
        if target_or_class.strip().lower() != "fleet":
            try:
                resolved_target = canonicalize_worktree_ref(conn, target_or_class)
            except LedgerError:
                resolved_target = target_or_class
        if resolved_target.lower() != target_or_class.lower():
            clauses.append("lower(target_or_class) IN (lower(?), lower(?))")
            params.extend([target_or_class, resolved_target])
        else:
            clauses.append("lower(target_or_class) = lower(?)")
            params.append(target_or_class)
    if kind:
        validate_choice("kind", kind, VALID_GRANT_KINDS)
        clauses.append("kind = ?")
        params.append(kind)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM grants_holds {where} ORDER BY status ASC, kind ASC, id ASC",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def upsert_thread(
    conn: sqlite3.Connection,
    thread_id: str,
    *,
    kind: str | None = None,
    origin: str | None = None,
    owner: str | None = None,
    status: str | None = None,
    next_check: str | None = None,
    exit_criterion: str | None = None,
    notes: str | None = None,
    append_notes: bool = False,
    commit: bool = True,
) -> dict[str, Any]:
    if kind is not None:
        validate_choice("kind", kind, VALID_THREAD_KINDS)
    if status is not None:
        validate_choice("status", status, VALID_THREAD_STATUSES)
    now = utc_now()
    existing = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
    if existing is None:
        if not (kind and origin and owner):
            raise LedgerError(
                "Inserting a new thread requires --kind, --origin, and --owner",
                exit_code=2,
            )
        conn.execute(
            """
            INSERT INTO threads (
                id, kind, origin, owner, status, next_check,
                exit_criterion, notes, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                thread_id,
                kind,
                origin,
                owner,
                status or "open",
                next_check or "",
                exit_criterion or "",
                notes or "",
                now,
            ),
        )
    else:
        assignments: list[str] = ["updated_at = ?"]
        params: list[Any] = [now]
        for col, val in (
            ("kind", kind),
            ("origin", origin),
            ("owner", owner),
            ("status", status),
            ("next_check", next_check),
            ("exit_criterion", exit_criterion),
        ):
            if val is not None:
                assignments.append(f"{col} = ?")
                params.append(val)
        if notes is not None:
            if append_notes:
                assignments.append(
                    "notes = CASE WHEN notes = '' THEN ? ELSE notes || char(10) || ? END"
                )
                params.extend([notes, notes])
            else:
                assignments.append("notes = ?")
                params.append(notes)
        params.append(thread_id)
        conn.execute(f"UPDATE threads SET {', '.join(assignments)} WHERE id = ?", params)
    if commit:
        conn.commit()
    row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
    assert row is not None
    return dict(row)


def list_threads(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    include_closed: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        validate_choice("status", status, VALID_THREAD_STATUSES)
        clauses.append("status = ?")
        params.append(status)
    elif not include_closed:
        clauses.append("status != 'closed'")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM threads {where} ORDER BY status ASC, id ASC", params
    ).fetchall()
    return [dict(r) for r in rows]


def record_steer(
    conn: sqlite3.Connection,
    *,
    worktree_id: str,
    issue_key: str,
    msg_id: str = "",
    sent_at: str | None = None,
    delivery_stage: str = "pending",
    summary: str = "",
    revisit_at: str | None = None,
    allow_duplicate: bool = False,
    commit: bool = True,
) -> dict[str, Any]:
    validate_choice("delivery_stage", delivery_stage, VALID_DELIVERY_STAGES)
    manage_tx = commit and not conn.in_transaction
    if manage_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        canonical_wid = canonicalize_worktree_ref(conn, worktree_id)
        short_cand = derive_short_id(canonical_wid)
        if not allow_duplicate:
            existing = conn.execute(
                """
                SELECT id, msg_id, sent_at, delivery_stage
                FROM steers
                WHERE lower(worktree_id) IN (lower(?), lower(?))
                  AND issue_key = ? AND status = 'open'
                ORDER BY id DESC LIMIT 1
                """,
                (canonical_wid, short_cand, issue_key),
            ).fetchone()
            if existing is not None:
                raise LedgerError(
                    (
                        f"Open steer #{existing['id']} already exists for "
                        f"({canonical_wid}, {issue_key}) [msg_id={existing['msg_id'] or 'none'}, "
                        f"stage={existing['delivery_stage']}, sent_at={existing['sent_at']}]. "
                        "Pass --allow-duplicate only on materially new evidence."
                    ),
                    exit_code=2,
                )
        cur = conn.execute(
            """
            INSERT INTO steers (
                worktree_id, issue_key, msg_id, sent_at, delivery_stage,
                adopted_at, status, summary, revisit_at
            ) VALUES (?, ?, ?, ?, ?, NULL, 'open', ?, ?)
            """,
            (
                canonical_wid,
                issue_key,
                msg_id,
                sent_at or utc_now(),
                delivery_stage,
                summary,
                revisit_at,
            ),
        )
        if manage_tx or commit:
            conn.commit()
    except Exception:
        if manage_tx and conn.in_transaction:
            conn.rollback()
        raise
    row = conn.execute("SELECT * FROM steers WHERE id = ?", (cur.lastrowid,)).fetchone()
    assert row is not None
    return dict(row)


def update_steer(
    conn: sqlite3.Connection,
    steer_id: int,
    *,
    msg_id: str | None = None,
    delivery_stage: str | None = None,
    adopted_at: str | None = None,
    status: str | None = None,
    summary: str | None = None,
    revisit_at: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    existing = conn.execute("SELECT * FROM steers WHERE id = ?", (steer_id,)).fetchone()
    if existing is None:
        raise LedgerError(f"Steer not found: #{steer_id}", exit_code=1)
    if delivery_stage is not None:
        validate_choice("delivery_stage", delivery_stage, VALID_DELIVERY_STAGES)
    if status is not None:
        validate_choice("status", status, VALID_STEER_STATUSES)

    updates: dict[str, Any] = {}
    if msg_id is not None:
        updates["msg_id"] = msg_id
    if delivery_stage is not None:
        updates["delivery_stage"] = delivery_stage
        if delivery_stage == "adopted" and adopted_at is None and existing["adopted_at"] is None:
            updates["adopted_at"] = utc_now()
        if delivery_stage == "adopted" and status is None:
            updates["status"] = "adopted"
    if adopted_at is not None:
        updates["adopted_at"] = adopted_at
    if status is not None:
        updates["status"] = status
        if status == "adopted" and "adopted_at" not in updates and existing["adopted_at"] is None:
            updates["adopted_at"] = utc_now()
    if summary is not None:
        updates["summary"] = summary
    if revisit_at is not None:
        updates["revisit_at"] = revisit_at

    if updates:
        set_clause = ", ".join(f"{col} = ?" for col in updates)
        conn.execute(
            f"UPDATE steers SET {set_clause} WHERE id = ?",
            [*updates.values(), steer_id],
        )
        if commit:
            conn.commit()
    row = conn.execute("SELECT * FROM steers WHERE id = ?", (steer_id,)).fetchone()
    assert row is not None
    return dict(row)


def list_steers(
    conn: sqlite3.Connection,
    *,
    worktree_id: str | None = None,
    status: str | None = "open",
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if worktree_id:
        canonical = canonicalize_worktree_ref(conn, worktree_id)
        clauses.append("lower(worktree_id) = lower(?)")
        params.append(canonical)
    if status and status != "all":
        validate_choice("status", status, VALID_STEER_STATUSES)
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(f"SELECT * FROM steers {where} ORDER BY id DESC", params).fetchall()
    return [dict(r) for r in rows]


def _row_to_sweep(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["host_coverage"] = json.loads(data.pop("host_coverage_json") or "{}")
    data["deltas"] = json.loads(data.pop("deltas_json") or "[]")
    return data


def record_sweep(
    conn: sqlite3.Connection,
    *,
    host_coverage: dict[str, Any],
    deltas: list[Any],
    waste_count: int,
    cadence: str | None = None,
    at: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    if waste_count < 0:
        raise LedgerError("--waste-count must be >= 0", exit_code=2)

    read_hosts = 0
    debt_hosts = 0
    for host_name, info in host_coverage.items():
        status = info.get("status") if isinstance(info, dict) else str(info)
        validate_choice(
            f"host_coverage[{host_name!r}].status",
            str(status),
            VALID_HOST_COVERAGE_STATUSES,
        )
        if status == "read":
            read_hosts += 1
        elif status in ("gap", "paused"):
            debt_hosts += 1

    charter = get_active_charter_row(conn)
    charter_cfg: dict[str, Any] = {}
    if charter is not None:
        try:
            parsed_cfg = json.loads(charter["charter_json"] or "{}")
            if isinstance(parsed_cfg, dict):
                charter_cfg = parsed_cfg
        except json.JSONDecodeError:
            charter_cfg = {}

    # Default strict all-venue accounting (per assets/CHARTER.md): any unread
    # host (gap or paused) counts as coverage debt and resets healthy_streak.
    # Opt-in G5a/G5b split allows cadence relaxation across reachable hosts while
    # tracking G5b coverage debt separately.
    accounting_mode = str(charter_cfg.get("accounting_mode", "strict")).lower()
    g5a_g5b_enabled = accounting_mode in ("g5a_g5b", "g5a-g5b", "split") or bool(
        charter_cfg.get("g5a_g5b") is True
    )
    req_raw = charter_cfg.get("required_healthy_sweeps", 2)
    required_healthy = req_raw if isinstance(req_raw, int) and req_raw >= 1 else 2

    prev = conn.execute("SELECT healthy_streak FROM sweeps ORDER BY id DESC LIMIT 1").fetchone()
    prev_streak = int(prev["healthy_streak"]) if prev is not None else 0
    if read_hosts > 0 and waste_count == 0 and (g5a_g5b_enabled or debt_hosts == 0):
        healthy_streak = prev_streak + 1
    else:
        healthy_streak = 0

    effective_cadence = cadence
    if not effective_cadence:
        c_conf = charter["cadence_confidence"] if charter else "15m"
        c_act = charter["cadence_active"] if charter else "30m"
        c_park = charter["cadence_parked"] if charter else "2h"
        if healthy_streak < required_healthy:
            effective_cadence = c_conf
        else:
            open_steers = conn.execute(
                "SELECT COUNT(*) FROM steers WHERE status = 'open'"
            ).fetchone()[0]
            active_running = conn.execute(
                "SELECT COUNT(*) FROM worktrees WHERE disposition IN ('running', 'required_wait')"
            ).fetchone()[0]
            effective_cadence = c_act if (open_steers > 0 or active_running > 0) else c_park

    cur = conn.execute(
        """
        INSERT INTO sweeps (
            at, host_coverage_json, deltas_json, healthy_streak,
            coverage_gaps_count, waste_count, cadence
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            at or utc_now(),
            json.dumps(host_coverage, sort_keys=True),
            json.dumps(deltas),
            healthy_streak,
            debt_hosts,
            waste_count,
            effective_cadence,
        ),
    )
    if commit:
        conn.commit()
    row = conn.execute("SELECT * FROM sweeps WHERE id = ?", (cur.lastrowid,)).fetchone()
    assert row is not None
    return _row_to_sweep(row)


def latest_sweep(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM sweeps ORDER BY id DESC LIMIT 1").fetchone()
    return _row_to_sweep(row) if row is not None else None


def sweep_history(conn: sqlite3.Connection, limit: int = 10) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM sweeps ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [_row_to_sweep(r) for r in rows]


def set_charter(
    conn: sqlite3.Connection,
    *,
    owner_worktree_id: str,
    mode: str,
    posture: str | None = None,
    wake_handle: str | None = None,
    cadence_confidence: str | None = None,
    cadence_active: str | None = None,
    cadence_parked: str | None = None,
    charter_data: dict[str, Any] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    validate_choice("mode", mode, VALID_CHARTER_MODES)
    if posture is not None:
        validate_choice("posture", posture, VALID_CHARTER_POSTURES)
    now = utc_now()
    existing = conn.execute(
        "SELECT * FROM charter WHERE owner_worktree_id = ?", (owner_worktree_id,)
    ).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO charter (
                owner_worktree_id, mode, posture, wake_handle,
                cadence_confidence, cadence_active, cadence_parked,
                charter_json, revision, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                owner_worktree_id,
                mode,
                posture or "conservative",
                wake_handle if wake_handle is not None else "",
                cadence_confidence or "15m",
                cadence_active or "30m",
                cadence_parked or "2h",
                json.dumps(charter_data if charter_data is not None else {}, sort_keys=True),
                now,
            ),
        )
    else:
        payload = (
            charter_data
            if charter_data is not None
            else json.loads(existing["charter_json"] or "{}")
        )
        conn.execute(
            """
            UPDATE charter
            SET mode = ?, posture = ?, wake_handle = ?,
                cadence_confidence = ?, cadence_active = ?, cadence_parked = ?,
                charter_json = ?, revision = ?, updated_at = ?
            WHERE owner_worktree_id = ?
            """,
            (
                mode,
                posture if posture is not None else existing["posture"],
                wake_handle if wake_handle is not None else existing["wake_handle"],
                cadence_confidence if cadence_confidence is not None else existing["cadence_confidence"],
                cadence_active if cadence_active is not None else existing["cadence_active"],
                cadence_parked if cadence_parked is not None else existing["cadence_parked"],
                json.dumps(payload, sort_keys=True),
                int(existing["revision"]) + 1,
                now,
                owner_worktree_id,
            ),
        )
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('active_charter_owner', ?)",
        (owner_worktree_id,),
    )
    if commit:
        conn.commit()
    return get_charter(conn, owner_worktree_id)


def get_charter(
    conn: sqlite3.Connection, owner_worktree_id: str | None = None
) -> dict[str, Any]:
    if owner_worktree_id:
        row = conn.execute(
            "SELECT * FROM charter WHERE owner_worktree_id = ?", (owner_worktree_id,)
        ).fetchone()
    else:
        row = get_active_charter_row(conn)
    if row is None:
        raise LedgerError("No charter record stored in ledger", exit_code=1)
    data = dict(row)
    data["charter"] = json.loads(data.pop("charter_json") or "{}")
    return data
