"""Bounded renderers, claim-sweep classifier, and import/export for the Fleet Steward ledger."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from fleet_steward_schema import (
    DEFAULT_CHECKPOINT_MAX_BYTES,
    DEFAULT_TRACKER_MAX_BYTES,
    SCHEMA_VERSION,
    VALID_DELIVERY_STAGES,
    VALID_DEP_KINDS,
    VALID_DEP_STATUSES,
    VALID_HOST_COVERAGE_STATUSES,
    VALID_STEER_STATUSES,
    LedgerError,
    canonicalize_worktree_ref,
    derive_short_id,
    get_active_charter_row,
    utc_now,
    validate_choice,
)
from fleet_steward_store import (
    _row_to_sweep,
    add_grant_hold,
    latest_sweep,
    list_grants_holds,
    list_steers,
    list_threads,
    list_worktrees,
    record_steer,
    record_sweep,
    set_charter,
    update_steer,
    upsert_thread,
    upsert_worktree,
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
    final_lines = header_lines + kept + ([footer_template.format(omitted=omitted)] if omitted > 0 else [])
    result = "\n".join(final_lines)
    if len(result.encode("utf-8")) > max_bytes:
        return _truncate_utf8(result, max_bytes, "\n...(truncated)")
    return result


def render_checkpoint(
    conn: sqlite3.Connection,
    db_path: Path,
    *,
    max_bytes: int = DEFAULT_CHECKPOINT_MAX_BYTES,
    next_action: str = "",
) -> str:
    if max_bytes < 128:
        raise LedgerError("--max-bytes must be >= 128", exit_code=2)
    charter_row = get_active_charter_row(conn)
    sweep = latest_sweep(conn)
    worktrees = list_worktrees(conn, include_finalized=False)
    open_threads = list_threads(conn, include_closed=False)
    open_steers = list_steers(conn, status="open")
    active_holds = list_grants_holds(conn, status="active", kind="hold")

    header: list[str] = ["# Fleet Steward Checkpoint", f"- Ledger: `{db_path}`"]
    if charter_row is not None:
        header.append(
            f"- Charter: `{charter_row['owner_worktree_id']}` rev={charter_row['revision']} "
            f"mode=`{charter_row['mode']}` posture=`{charter_row['posture']}` "
            f"wake=`{charter_row['wake_handle'] or 'none'}`"
        )
    else:
        header.append("- Charter: unset")
    if sweep is not None:
        header.append(
            f"- Last sweep: #{sweep['id']} at {sweep['at']} | "
            f"G5a streak={sweep['healthy_streak']} | G5b gaps={sweep['coverage_gaps_count']} | "
            f"waste={sweep['waste_count']} | cadence=`{sweep['cadence']}`"
        )
    else:
        header.append("- Last sweep: none recorded")
    header.append(
        f"- Counts: active_worktrees={len(worktrees)}, open_threads={len(open_threads)}, "
        f"open_steers={len(open_steers)}, active_holds={len(active_holds)}"
    )
    if next_action:
        header.append(f"- Next action: {next_action}")

    items: list[str] = []
    for wt in worktrees:
        if wt["disposition"] in ("waste", "required_wait") or wt["blocker"]:
            blk = wt["blocker"] or wt["wait_class"] or wt["disposition"]
            items.append(f"- ALERT `{wt['short_id']}` ({wt['host']}): {wt['disposition']} — {blk}")
    for st in open_steers:
        items.append(
            f"- STEER #{st['id']} `{st['worktree_id']}` [{st['issue_key']}] "
            f"stage={st['delivery_stage']} revisit={st['revisit_at'] or 'next-sweep'}"
        )
    for th in open_threads:
        items.append(
            f"- THREAD `{th['id']}` ({th['status']}, owner={th['owner']}): "
            f"next={th['next_check'] or 'due'}"
        )
    for hl in active_holds:
        items.append(f"- HOLD `{hl['id']}` ({hl['target_or_class']}): {hl['origin_ref']}")

    return _fit_lines_budget(
        header, items, "- (+{omitted} more items in ledger; query with fleet_steward_ledger)", max_bytes
    )


def _md_cell(value: str, max_len: int = 80) -> str:
    cleaned = " ".join(value.replace("|", "/").split())
    return cleaned if len(cleaned) <= max_len else cleaned[: max_len - 3] + "..."


def render_tracker_summary(
    conn: sqlite3.Connection,
    *,
    title: str = "Fleet Steward Rolling Summary",
    issue_ref: str = "",
    max_bytes: int = DEFAULT_TRACKER_MAX_BYTES,
    include_finalized: bool = False,
) -> str:
    """Render a strictly byte-capped (<15 KiB default) Markdown rolling summary."""
    if max_bytes < 512:
        raise LedgerError("--max-bytes must be >= 512", exit_code=2)
    sweep = latest_sweep(conn)
    charter_row = get_active_charter_row(conn)
    worktrees = list_worktrees(conn, include_finalized=include_finalized)
    open_threads = list_threads(conn, include_closed=False)
    open_steers = list_steers(conn, status="open")
    active_holds = list_grants_holds(conn, status="active", kind="hold")

    heading = f"## {title} ({issue_ref})" if issue_ref else f"## {title}"
    header: list[str] = [
        heading,
        f"_Generated {utc_now()} | Cap: {max_bytes} bytes (rolling current state only)._",
    ]
    if charter_row:
        header.append(
            f"- **Steward:** `{charter_row['owner_worktree_id']}` "
            f"(charter rev {charter_row['revision']}, `{charter_row['mode']}`, `{charter_row['posture']}`)"
        )
    if sweep:
        cov_parts = [
            f"`{host}`={info.get('status') if isinstance(info, dict) else info}"
            for host, info in sorted(sweep["host_coverage"].items())
        ]
        header.append(
            f"- **Latest sweep #{sweep['id']}** ({sweep['at']}): "
            f"G5a streak={sweep['healthy_streak']}, G5b gaps={sweep['coverage_gaps_count']}, "
            f"waste={sweep['waste_count']}, cadence=`{sweep['cadence']}` "
            f"| Coverage: {', '.join(cov_parts) or 'none'}"
        )
    header.extend(["", "| Worktree | Host | Kind | Disposition | Blocker / Brief | Active PRs |", "|---|---|---|---|---|---|"])

    body_lines: list[str] = []
    for wt in worktrees:
        prs = wt["active_prs"]
        pr_str = ", ".join(f"{p.get('repo', '')}#{p.get('number', '?')}({p.get('state', '?')})" for p in prs[:4])
        if len(prs) > 4:
            pr_str += f" +{len(prs) - 4}"
        summary_text = wt["blocker"] or wt["brief"] or wt["root_goal"] or "-"
        body_lines.append(
            f"| `{wt['short_id']}` | {_md_cell(wt['host'], 24)} | {wt['charter_kind']} | "
            f"`{wt['disposition']}` | {_md_cell(summary_text, 90)} | {_md_cell(pr_str or '-', 45)} |"
        )
    if open_threads:
        body_lines.extend(["", "### Open Threads"])
        for th in open_threads:
            body_lines.append(
                f"- `{th['id']}` [{th['status']}] owner=`{th['owner']}` "
                f"next={_md_cell(th['next_check'] or 'due', 40)} "
                f"exit={_md_cell(th['exit_criterion'] or '-', 70)}"
            )
    if active_holds:
        body_lines.extend(["", "### Active Holds"])
        for hl in active_holds:
            body_lines.append(
                f"- `{hl['id']}` (`{hl['target_or_class']}`): "
                f"{_md_cell(hl['verbatim_text'], 110)} ({hl['origin_ref']})"
            )
    if open_steers:
        body_lines.extend(["", "### Open Steers"])
        for st in open_steers:
            body_lines.append(
                f"- #{st['id']} `{st['worktree_id']}` `{st['issue_key']}` "
                f"stage=`{st['delivery_stage']}` msg=`{st['msg_id'] or '-'}` "
                f"revisit={st['revisit_at'] or 'next-sweep'}"
            )
    footer_tpl = (
        f"> Truncated {{omitted}} lower-priority lines to enforce the "
        f"{max_bytes}-byte rolling summary cap; query full state via `fleet_steward_ledger`."
    )
    return _fit_lines_budget(header, body_lines, footer_tpl, max_bytes)


def _extract_claim_lists(payload: Any) -> tuple[list[Any], int]:
    """Return ``(outbound_claims, inbound_count)`` from supported claims JSON shapes."""
    if isinstance(payload, list):
        return payload, 0
    if isinstance(payload, dict):
        if isinstance(payload.get("outbound"), list):
            inbound = payload.get("inbound")
            if isinstance(inbound, list):
                inbound_count = len(inbound)
            elif isinstance(inbound, dict):
                assigned = inbound.get("assigned")
                owned = inbound.get("owned")
                inbound_count = (len(assigned) if isinstance(assigned, list) else 0) + (
                    len(owned) if isinstance(owned, list) else 0
                )
            else:
                inbound_count = 0
            return payload["outbound"], inbound_count
        if isinstance(payload.get("resources"), list):
            return payload["resources"], 0
        if isinstance(payload.get("claims"), list):
            return payload["claims"], 0
        if isinstance(payload.get("facts"), dict):
            claims_fact = payload["facts"].get("claims")
            if not isinstance(claims_fact, dict):
                raise LedgerError("Malformed bundle claims payload: facts.claims must be an object", exit_code=2)
            claims_value = claims_fact.get("value")
            if not isinstance(claims_value, dict):
                raise LedgerError("Malformed bundle claims payload: facts.claims.value must be an object", exit_code=2)
            resources = claims_value.get("resources")
            if not isinstance(resources, list):
                raise LedgerError("Malformed bundle claims payload: facts.claims.value.resources must be a list", exit_code=2)
            return resources, 0
        raise LedgerError(
            "Unrecognized claims JSON shape; expected list, {outbound: [...]}, {resources: [...]}, or {claims: [...]}",
            exit_code=2,
        )
    raise LedgerError("Claims payload must be a JSON object or list", exit_code=2)


def classify_claims(
    payload: Any,
    *,
    current_session_id: str | None = None,
    known_finalized: set[str] | None = None,
    known_merged_prs: set[str] | None = None,
) -> dict[str, Any]:
    """Conservatively classify outbound claims without mutating anything.

    Accepts ``agent-worktrees claims show --json`` (``{outbound, inbound}``),
    flat lists, ``{resources: [...]}``, ``{claims: [...]}``, or
    ``worktree-status-bundle --json`` payloads.
    """
    finalized_set = {x.lower() for x in (known_finalized or set())}
    merged_set = {x.lower() for x in (known_merged_prs or set())}
    raw_claims, inbound_count = _extract_claim_lists(payload)

    safe_to_sweep: list[dict[str, Any]] = []
    needs_verification: list[dict[str, Any]] = []
    keep_live: list[dict[str, Any]] = []
    already_released = 0

    for entry in raw_claims:
        if not isinstance(entry, dict):
            continue
        state = str(entry.get("state", "unknown")).lower()
        kind = str(entry.get("kind", "unknown")).lower()
        ref = str(entry.get("ref", ""))
        note = str(entry.get("note", ""))
        if state == "released":
            already_released += 1
            continue
        item: dict[str, Any] = {
            "kind": kind,
            "ref": ref,
            "state": state,
            "created_at": entry.get("created_at"),
            "note": note,
        }
        if state in ("closed", "merged", "finalized", "retired"):
            item["reason"] = f"claim state is already terminal ({state})"
            safe_to_sweep.append(item)
            continue
        if kind == "pr":
            pr_state = str(entry.get("pr_state", "")).lower()
            if entry.get("merged") is True or pr_state in ("merged", "closed") or ref.lower() in merged_set:
                item["reason"] = "PR confirmed merged/closed"
                safe_to_sweep.append(item)
            else:
                item["reason"] = "PR claim lacks confirmed terminal state; verify via `pr-status` before sweep"
                needs_verification.append(item)
            continue
        if kind == "worktree":
            child_state = str(entry.get("child_state", "")).lower()
            short_ref = derive_short_id(ref.split("#")[0].split("/")[-1])
            exact_final = (
                entry.get("retired") is True
                or child_state in ("finalized", "retired")
                or ref.lower() in finalized_set
            )
            short_match = short_ref in finalized_set
            if exact_final:
                item["reason"] = "child worktree confirmed finalized/retired"
                safe_to_sweep.append(item)
            elif short_match:
                item["reason"] = (
                    "worktree matched only by 4-char short ID; verify exact full "
                    "host/repo/worktree ref before sweeping to avoid cross-host collision"
                )
                needs_verification.append(item)
            elif state == "at-rest":
                item["reason"] = "worktree claim is at-rest; confirm finalized via `claims sweep` dry-run"
                needs_verification.append(item)
            else:
                item["reason"] = "active child worktree obligation"
                keep_live.append(item)
            continue
        if kind == "session":
            if current_session_id and current_session_id in ref:
                item["reason"] = "matches current live head session"
                keep_live.append(item)
            else:
                item["reason"] = f"session claim ({state}); verify whether session is still live"
                needs_verification.append(item)
            continue
        if state == "active":
            item["reason"] = f"active {kind} obligation"
            keep_live.append(item)
        else:
            item["reason"] = f"unverified {kind} claim in state {state!r}"
            needs_verification.append(item)

    return {
        "counts": {
            "total": len(raw_claims),
            "inbound": inbound_count,
            "already_released": already_released,
            "safe_to_sweep": len(safe_to_sweep),
            "needs_verification": len(needs_verification),
            "keep_live": len(keep_live),
        },
        "safe_to_sweep": safe_to_sweep,
        "needs_verification": needs_verification,
        "keep_live": keep_live,
        "recommended_workflow": [
            "1. Review `claims show` and the `needs_verification` items above.",
            "2. Run dry-run: `claims sweep` (never force-release live or unverified obligations).",
            "3. Only after verifying every candidate is terminal, run `claims sweep --apply`.",
        ],
    }


def export_ledger(conn: sqlite3.Connection) -> dict[str, Any]:
    charters = []
    for row in conn.execute("SELECT * FROM charter ORDER BY owner_worktree_id ASC").fetchall():
        item = dict(row)
        item["charter"] = json.loads(item.pop("charter_json") or "{}")
        charters.append(item)
    active = get_active_charter_row(conn)
    return {
        "schema_version": SCHEMA_VERSION,
        "exported_at": utc_now(),
        "active_charter_owner": str(active["owner_worktree_id"]) if active is not None else None,
        "charters": charters,
        "worktrees": list_worktrees(conn, include_finalized=True),
        "worktree_dependencies": [
            dict(r)
            for r in conn.execute("SELECT * FROM worktree_dependencies ORDER BY id ASC").fetchall()
        ],
        "grants_holds": list_grants_holds(conn, status="all"),
        "threads": list_threads(conn, include_closed=True),
        "steers": [dict(r) for r in conn.execute("SELECT * FROM steers ORDER BY id ASC").fetchall()],
        "sweeps": [_row_to_sweep(r) for r in conn.execute("SELECT * FROM sweeps ORDER BY id ASC").fetchall()],
    }


def import_ledger(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, int]:
    """Atomically upsert records from an export/migration JSON payload."""
    counts = {
        "charters": 0,
        "worktrees": 0,
        "worktree_dependencies": 0,
        "grants_holds": 0,
        "threads": 0,
        "steers": 0,
        "sweeps": 0,
    }
    conn.execute("SAVEPOINT fleet_steward_import")
    try:
        for ch in payload.get("charters", []):
            set_charter(
                conn,
                owner_worktree_id=ch["owner_worktree_id"],
                mode=ch["mode"],
                posture=ch.get("posture"),
                wake_handle=ch.get("wake_handle"),
                cadence_confidence=ch.get("cadence_confidence"),
                cadence_active=ch.get("cadence_active"),
                cadence_parked=ch.get("cadence_parked"),
                charter_data=ch.get("charter", {}),
                commit=False,
            )
            counts["charters"] += 1
        active_owner = payload.get("active_charter_owner")
        if isinstance(active_owner, str) and active_owner:
            exists = conn.execute(
                "SELECT 1 FROM charter WHERE owner_worktree_id = ?", (active_owner,)
            ).fetchone()
            if exists is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('active_charter_owner', ?)",
                    (active_owner,),
                )
        for wt in payload.get("worktrees", []):
            upsert_worktree(
                conn,
                wt["worktree_id"],
                short_id=wt.get("short_id"),
                host=wt.get("host"),
                project=wt.get("project"),
                charter_kind=wt.get("charter_kind"),
                root_goal=wt.get("root_goal"),
                root_source=wt.get("root_source"),
                effort_ref=wt.get("effort_ref"),
                delivery_bar=wt.get("delivery_bar"),
                disposition=wt.get("disposition"),
                triage_status=wt.get("triage_status"),
                wait_class=wt.get("wait_class"),
                blocker=wt.get("blocker"),
                active_prs=wt.get("active_prs"),
                last_delta_at=wt.get("last_delta_at"),
                last_rampup_cursor=wt.get("last_rampup_cursor"),
                brief=wt.get("brief"),
                updated_at=wt.get("updated_at"),
                commit=False,
            )
            counts["worktrees"] += 1
        for dep in payload.get("worktree_dependencies", []):
            dkind = validate_choice("dep_kind", str(dep["dep_kind"]), VALID_DEP_KINDS)
            dstatus = validate_choice("status", str(dep.get("status", "open")), VALID_DEP_STATUSES)
            dwid = canonicalize_worktree_ref(conn, str(dep["worktree_id"]))
            dref = str(dep["dep_ref"]).strip()
            if dkind == "worktree":
                dref = canonicalize_worktree_ref(conn, dref)
            conn.execute(
                """
                INSERT INTO worktree_dependencies (
                    worktree_id, dep_kind, dep_ref, description, status,
                    created_at, resolved_at, resolution_note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(worktree_id, dep_kind, dep_ref) DO UPDATE SET
                    description = excluded.description,
                    status = excluded.status,
                    created_at = excluded.created_at,
                    resolved_at = excluded.resolved_at,
                    resolution_note = excluded.resolution_note
                """,
                (
                    dwid,
                    dkind,
                    dref,
                    str(dep.get("description") or ""),
                    dstatus,
                    str(dep.get("created_at") or utc_now()),
                    dep.get("resolved_at"),
                    str(dep.get("resolution_note") or ""),
                ),
            )
            counts["worktree_dependencies"] += 1
        for gh in payload.get("grants_holds", []):
            add_grant_hold(
                conn,
                grant_id=gh["id"],
                target_or_class=gh["target_or_class"],
                kind=gh["kind"],
                verbatim_text=gh["verbatim_text"],
                origin_ref=gh["origin_ref"],
                status=gh.get("status", "active"),
                superseded_by=gh.get("superseded_by"),
                created_at=gh.get("created_at"),
                commit=False,
            )
            counts["grants_holds"] += 1
        for th in payload.get("threads", []):
            upsert_thread(
                conn,
                th["id"],
                kind=th.get("kind"),
                origin=th.get("origin"),
                owner=th.get("owner"),
                status=th.get("status"),
                next_check=th.get("next_check"),
                exit_criterion=th.get("exit_criterion"),
                notes=th.get("notes"),
                commit=False,
            )
            counts["threads"] += 1
        for st in payload.get("steers", []):
            delivery_stage = validate_choice("delivery_stage", st.get("delivery_stage", "pending"), VALID_DELIVERY_STAGES)
            status = validate_choice("status", st.get("status", "open"), VALID_STEER_STATUSES)
            wid = canonicalize_worktree_ref(conn, st["worktree_id"])
            if "id" in st and st["id"] is not None:
                conn.execute(
                    """
                    INSERT INTO steers (
                        id, worktree_id, issue_key, msg_id, sent_at, delivery_stage,
                        adopted_at, status, summary, revisit_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        worktree_id = excluded.worktree_id, issue_key = excluded.issue_key,
                        msg_id = excluded.msg_id, sent_at = excluded.sent_at,
                        delivery_stage = excluded.delivery_stage, adopted_at = excluded.adopted_at,
                        status = excluded.status, summary = excluded.summary, revisit_at = excluded.revisit_at
                    """,
                    (
                        int(st["id"]), wid, st["issue_key"], st.get("msg_id", ""),
                        st.get("sent_at") or utc_now(), delivery_stage, st.get("adopted_at"),
                        status, st.get("summary", ""), st.get("revisit_at"),
                    ),
                )
            else:
                rec = record_steer(
                    conn, worktree_id=wid, issue_key=st["issue_key"], msg_id=st.get("msg_id", ""),
                    sent_at=st.get("sent_at"), delivery_stage=delivery_stage, summary=st.get("summary", ""),
                    revisit_at=st.get("revisit_at"), allow_duplicate=True, commit=False,
                )
                if status != "open":
                    update_steer(conn, int(rec["id"]), status=status, adopted_at=st.get("adopted_at"), commit=False)
            counts["steers"] += 1
        for sw in payload.get("sweeps", []):
            cov = sw.get("host_coverage", {})
            if not isinstance(cov, dict):
                raise LedgerError("Sweep host_coverage must be a JSON object", exit_code=2)
            for host_name, info in cov.items():
                st_val = info.get("status") if isinstance(info, dict) else str(info)
                validate_choice(f"host_coverage[{host_name!r}].status", str(st_val), VALID_HOST_COVERAGE_STATUSES)
            deltas = sw.get("deltas", [])
            if not isinstance(deltas, list):
                raise LedgerError("Sweep deltas must be a JSON array", exit_code=2)
            waste_count = int(sw.get("waste_count", 0))
            if waste_count < 0:
                raise LedgerError("Sweep waste_count must be >= 0", exit_code=2)
            if "id" in sw and sw["id"] is not None:
                gap_count = int(
                    sw.get(
                        "coverage_gaps_count",
                        sum(
                            1
                            for info in cov.values()
                            if (info.get("status") if isinstance(info, dict) else str(info)) in ("gap", "paused")
                        ),
                    )
                )
                conn.execute(
                    """
                    INSERT INTO sweeps (
                        id, at, host_coverage_json, deltas_json, healthy_streak,
                        coverage_gaps_count, waste_count, cadence
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        at = excluded.at, host_coverage_json = excluded.host_coverage_json,
                        deltas_json = excluded.deltas_json, healthy_streak = excluded.healthy_streak,
                        coverage_gaps_count = excluded.coverage_gaps_count,
                        waste_count = excluded.waste_count, cadence = excluded.cadence
                    """,
                    (
                        int(sw["id"]), sw.get("at") or utc_now(), json.dumps(cov, sort_keys=True),
                        json.dumps(deltas), int(sw.get("healthy_streak", 0)), gap_count,
                        waste_count, sw.get("cadence") or "15m",
                    ),
                )
            else:
                record_sweep(
                    conn, host_coverage=cov, deltas=deltas, waste_count=waste_count,
                    cadence=sw.get("cadence"), at=sw.get("at"), commit=False,
                )
            counts["sweeps"] += 1
        conn.execute("RELEASE SAVEPOINT fleet_steward_import")
        conn.commit()
    except LedgerError:
        conn.execute("ROLLBACK TO SAVEPOINT fleet_steward_import")
        conn.execute("RELEASE SAVEPOINT fleet_steward_import")
        raise
    except (KeyError, TypeError, ValueError, sqlite3.Error) as exc:
        conn.execute("ROLLBACK TO SAVEPOINT fleet_steward_import")
        conn.execute("RELEASE SAVEPOINT fleet_steward_import")
        raise LedgerError(f"Import failed and was rolled back: {exc}", exit_code=2) from exc
    return counts
