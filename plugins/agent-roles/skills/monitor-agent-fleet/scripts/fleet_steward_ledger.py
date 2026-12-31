#!/usr/bin/env python3
"""Queryable SQLite per-worktree state ledger CLI for ``monitor-agent-fleet``.

Invoke directly with Python (``python <skill-base>/scripts/fleet_steward_ledger.py``)
to avoid shell wrapper quote-stripping on Windows. Every JSON-valued argument
(``--active-prs``, ``--host-coverage``, ``--deltas``, ``--charter-json``) also
accepts ``@<path>`` (read from UTF-8 file) or ``-`` (read from stdin).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from fleet_steward_deps import (
    add_dependency,
    cycle_out_worktree,
    list_dependencies,
    resolve_dependency,
    solve_dependency_graph,
)
from fleet_steward_reports import (
    classify_claims,
    export_ledger,
    import_ledger,
    render_checkpoint,
    render_tracker_summary,
)
from fleet_steward_schema import (
    DEFAULT_CHECKPOINT_MAX_BYTES,
    DEFAULT_DB_PATH,
    DEFAULT_GUIDANCE_MAX_AGE_S,
    DEFAULT_TRACKER_MAX_BYTES,
    SCHEMA_VERSION,
    VALID_CHARTER_KINDS,
    VALID_CHARTER_MODES,
    VALID_CHARTER_POSTURES,
    VALID_DELIVERY_STAGES,
    VALID_DEP_KINDS,
    VALID_DEP_STATUSES,
    VALID_DISPOSITIONS,
    VALID_GRANT_KINDS,
    VALID_GRANT_STATUSES,
    VALID_ROOT_SOURCES,
    VALID_STEER_STATUSES,
    VALID_THREAD_KINDS,
    VALID_THREAD_STATUSES,
    VALID_TRIAGE_STATUSES,
    LedgerError,
    open_ledger,
    parse_json_arg,
    resolve_db_path,
    resolve_worktree_row,
    row_to_worktree,
)
from fleet_steward_store import (
    add_grant_hold,
    build_decision_packet,
    format_decision_packet_md,
    get_charter,
    latest_sweep,
    list_grants_holds,
    list_steers,
    list_threads,
    list_worktrees,
    record_steer,
    record_sweep,
    set_charter,
    sweep_history,
    update_grant_status,
    update_steer,
    upsert_thread,
    upsert_worktree,
)
from fleet_steward_sync import (
    check_guidance_freshness,
    record_guidance_refresh,
    sync_fleet_state,
)
from fleet_steward_tick import render_tick_digest


def _emit(data: Any, as_json: bool, text_fallback: str | None = None) -> None:
    if as_json or text_fallback is None:
        print(json.dumps(data, indent=2, sort_keys=True))
    else:
        print(text_fallback)


def _read_json_source(path_arg: str) -> Any:
    try:
        raw = sys.stdin.read() if path_arg == "-" else Path(path_arg).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise LedgerError(f"Failed to read JSON input ({path_arg}): {exc}", exit_code=2) from exc
    raw = raw.removeprefix("\ufeff")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LedgerError(f"Invalid JSON input ({path_arg}): {exc}", exit_code=2) from exc


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--db",
        default=argparse.SUPPRESS,
        help=f"Path to SQLite ledger file (default: $FLEET_STEWARD_LEDGER_DB or {DEFAULT_DB_PATH})",
    )
    common.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON output",
    )

    parser = argparse.ArgumentParser(
        prog="fleet-steward-ledger",
        description="Queryable SQLite per-worktree state ledger for monitor-agent-fleet.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help=f"Path to SQLite ledger file (default: $FLEET_STEWARD_LEDGER_DB or {DEFAULT_DB_PATH})",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", parents=[common], help="Initialize or verify the SQLite ledger schema")

    wt = sub.add_parser("worktree", help="Manage per-worktree records")
    wt_sub = wt.add_subparsers(dest="wt_cmd", required=True)

    wt_up = wt_sub.add_parser("upsert", parents=[common], help="Insert or update a worktree row")
    wt_up.add_argument("worktree_id")
    wt_up.add_argument("--short-id", default=None)
    wt_up.add_argument("--host", default=None)
    wt_up.add_argument("--project", default=None)
    wt_up.add_argument("--charter-kind", default=None, choices=VALID_CHARTER_KINDS)
    wt_up.add_argument("--root-goal", default=None)
    wt_up.add_argument("--root-source", default=None, choices=VALID_ROOT_SOURCES)
    wt_up.add_argument("--effort-ref", default=None)
    wt_up.add_argument("--delivery-bar", default=None)
    wt_up.add_argument("--disposition", default=None, choices=VALID_DISPOSITIONS)
    wt_up.add_argument("--triage-status", default=None, choices=VALID_TRIAGE_STATUSES)
    wt_up.add_argument("--wait-class", default=None)
    wt_up.add_argument("--blocker", default=None)
    wt_up.add_argument("--active-prs", default=None, help="JSON array, @file, or '-'")
    wt_up.add_argument("--last-delta-at", default=None)
    wt_up.add_argument("--last-rampup-cursor", default=None)
    wt_up.add_argument("--brief", default=None)

    wt_get = wt_sub.add_parser("get", parents=[common], help="O(1) lookup by worktree ID or short ID")
    wt_get.add_argument("ref")

    wt_list = wt_sub.add_parser("list", parents=[common], help="List tracked worktrees")
    wt_list.add_argument("--host", default=None)
    wt_list.add_argument("--disposition", default=None, choices=VALID_DISPOSITIONS)
    wt_list.add_argument("--triage-status", default=None, choices=VALID_TRIAGE_STATUSES)
    wt_list.add_argument("--charter-kind", default=None, choices=VALID_CHARTER_KINDS)
    wt_list.add_argument("--include-finalized", action="store_true")

    wt_pkt = wt_sub.add_parser("packet", parents=[common], help="Render standalone Operator Decision Packet")
    wt_pkt.add_argument("ref")

    wt_co = wt_sub.add_parser(
        "cycle-out",
        parents=[common],
        help="Record graceful non-FINAL exit: return to dormant queue or attach explicit dependency edge(s)",
    )
    wt_co.add_argument("ref")
    wt_co.add_argument("--brief", default=None)
    wt_co.add_argument(
        "--dep",
        action="append",
        default=[],
        help="Repeatable '<kind>:<ref>' dependency edge (kinds: worktree, pr, time, promotion, operator, external)",
    )
    wt_co.add_argument("--dep-desc", default="", help="Optional description attached to recorded --dep edge(s)")

    gr = sub.add_parser("grant", help="Manage verbatim grants, holds, and exclusions")
    gr_sub = gr.add_subparsers(dest="gr_cmd", required=True)
    gr_add = gr_sub.add_parser("add", parents=[common], help="Add or update a grant/hold record")
    gr_add.add_argument("id")
    gr_add.add_argument("--target", required=True)
    gr_add.add_argument("--kind", required=True, choices=VALID_GRANT_KINDS)
    gr_add.add_argument("--verbatim", required=True)
    gr_add.add_argument("--origin", required=True)
    gr_add.add_argument("--status", default="active", choices=VALID_GRANT_STATUSES)
    gr_add.add_argument("--superseded-by", default=None)

    gr_list = gr_sub.add_parser("list", parents=[common], help="List grants and holds")
    gr_list.add_argument("--status", default="active", choices=(*VALID_GRANT_STATUSES, "all"))
    gr_list.add_argument("--target", default=None)
    gr_list.add_argument("--kind", default=None, choices=VALID_GRANT_KINDS)

    gr_stat = gr_sub.add_parser("set-status", parents=[common], help="Transition grant/hold status")
    gr_stat.add_argument("id")
    gr_stat.add_argument("--status", required=True, choices=VALID_GRANT_STATUSES)
    gr_stat.add_argument("--superseded-by", default=None)

    th = sub.add_parser("thread", help="Manage steward threads")
    th_sub = th.add_subparsers(dest="th_cmd", required=True)
    th_up = th_sub.add_parser("upsert", parents=[common], help="Insert or update a thread")
    th_up.add_argument("id")
    th_up.add_argument("--kind", default=None, choices=VALID_THREAD_KINDS)
    th_up.add_argument("--origin", default=None)
    th_up.add_argument("--owner", default=None)
    th_up.add_argument("--status", default=None, choices=VALID_THREAD_STATUSES)
    th_up.add_argument("--next-check", default=None)
    th_up.add_argument("--exit-criterion", default=None)
    th_up.add_argument("--notes", default=None)
    th_up.add_argument(
        "--append-notes",
        action="store_true",
        help="Append --notes to existing notes instead of replacing",
    )

    th_list = th_sub.add_parser("list", parents=[common], help="List threads")
    th_list.add_argument("--status", default=None, choices=VALID_THREAD_STATUSES)
    th_list.add_argument("--include-closed", action="store_true")

    th_close = th_sub.add_parser("close", parents=[common], help="Close a thread")
    th_close.add_argument("id")
    th_close.add_argument("--notes", default=None)

    st = sub.add_parser("steer", help="Track deduplicated outbound steers")
    st_sub = st.add_subparsers(dest="st_cmd", required=True)
    st_rec = st_sub.add_parser("record", parents=[common], help="Persist a pending steer")
    st_rec.add_argument("worktree_id")
    st_rec.add_argument("--issue-key", required=True)
    st_rec.add_argument("--msg-id", default="")
    st_rec.add_argument("--delivery-stage", default="pending", choices=VALID_DELIVERY_STAGES)
    st_rec.add_argument("--summary", default="")
    st_rec.add_argument("--revisit-at", default=None)
    st_rec.add_argument("--allow-duplicate", action="store_true")

    st_up = st_sub.add_parser("update", parents=[common], help="Update steer delivery or adoption state")
    st_up.add_argument("id", type=int)
    st_up.add_argument("--msg-id", default=None)
    st_up.add_argument("--delivery-stage", default=None, choices=VALID_DELIVERY_STAGES)
    st_up.add_argument("--adopted-at", default=None)
    st_up.add_argument("--status", default=None, choices=VALID_STEER_STATUSES)
    st_up.add_argument("--summary", default=None)
    st_up.add_argument("--revisit-at", default=None)

    st_list = st_sub.add_parser("list", parents=[common], help="List steers")
    st_list.add_argument("--worktree", default=None)
    st_list.add_argument("--status", default="open", choices=(*VALID_STEER_STATUSES, "all"))

    sw = sub.add_parser("sweep", help="Record and query G5a/G5b sweep observations")
    sw_sub = sw.add_subparsers(dest="sw_cmd", required=True)
    sw_rec = sw_sub.add_parser("record", parents=[common], help="Record a completed sweep")
    sw_rec.add_argument("--host-coverage", required=True, help="JSON object, @file, or '-'")
    sw_rec.add_argument("--deltas", default="[]", help="JSON array, @file, or '-'")
    sw_rec.add_argument("--waste-count", type=int, default=0)
    sw_rec.add_argument("--cadence", default=None)
    sw_sub.add_parser("latest", parents=[common], help="Show the most recent sweep")
    sw_hist = sw_sub.add_parser("history", parents=[common], help="Show recent sweeps")
    sw_hist.add_argument("--limit", type=int, default=10)

    ch = sub.add_parser("charter", help="Manage the consolidated canonical steward charter")
    ch_sub = ch.add_subparsers(dest="ch_cmd", required=True)
    ch_set = ch_sub.add_parser("set", parents=[common], help="Set or update the canonical charter")
    ch_set.add_argument("owner_worktree_id")
    ch_set.add_argument("--mode", required=True, choices=VALID_CHARTER_MODES)
    ch_set.add_argument("--posture", default=None, choices=VALID_CHARTER_POSTURES)
    ch_set.add_argument("--wake-handle", default=None)
    ch_set.add_argument("--cadence-confidence", default=None)
    ch_set.add_argument("--cadence-active", default=None)
    ch_set.add_argument("--cadence-parked", default=None)
    ch_set.add_argument("--charter-json", default=None, help="JSON object, @file, or '-'")
    ch_get = ch_sub.add_parser("get", parents=[common], help="Read the canonical charter record")
    ch_get.add_argument("--owner", default=None)

    cp = sub.add_parser("checkpoint", help="Render compact (<2 KB) rollover checkpoint")
    cp_sub = cp.add_subparsers(dest="cp_cmd", required=True)
    cp_ren = cp_sub.add_parser("render", parents=[common], help="Render bounded rollover checkpoint")
    cp_ren.add_argument("--max-bytes", type=int, default=DEFAULT_CHECKPOINT_MAX_BYTES)
    cp_ren.add_argument("--next-action", default="")

    tr = sub.add_parser("tracker", help="Render bounded (<15 KB) rolling tracker summary")
    tr_sub = tr.add_subparsers(dest="tr_cmd", required=True)
    tr_ren = tr_sub.add_parser("render", parents=[common], help="Render byte-capped rolling summary")
    tr_ren.add_argument("--title", default="Fleet Steward Rolling Summary")
    tr_ren.add_argument("--issue", default="")
    tr_ren.add_argument("--max-bytes", type=int, default=DEFAULT_TRACKER_MAX_BYTES)
    tr_ren.add_argument("--include-finalized", action="store_true")

    tk = sub.add_parser("tick", help="Cheap above-the-fold tick digest and full on-demand audit")
    tk_sub = tk.add_subparsers(dest="tk_cmd", required=True)
    tk_dig = tk_sub.add_parser(
        "digest",
        parents=[common],
        help="Emit byte-bounded attention + change-from-last-time + below-the-fold summary (or --full audit)",
    )
    tk_dig.add_argument("--since-sweep", type=int, default=None, help="Compare deltas against an explicit sweep ID")
    tk_dig.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_CHECKPOINT_MAX_BYTES,
        help="Max UTF-8 bytes for rendered Markdown content only (text mode adds a trailing newline; --json adds metadata and escaping)",
    )
    tk_dig.add_argument("--full", action="store_true", help="Assemble the complete un-truncated audit picture on demand")

    cl = sub.add_parser("claims", help="Read-only outbound claim sweep planner")
    cl_sub = cl.add_subparsers(dest="cl_cmd", required=True)
    cl_plan = cl_sub.add_parser("plan", parents=[common], help="Classify claims from JSON file or stdin")
    cl_plan.add_argument("--input", default="-", help="Path to claims JSON or '-' for stdin")
    cl_plan.add_argument("--current-session", default=None)
    cl_plan.add_argument("--known-finalized", default="")
    cl_plan.add_argument("--known-merged-prs", default="")

    dp = sub.add_parser("dep", help="Manage and solve the worktree dependency graph")
    dp_sub = dp.add_subparsers(dest="dp_cmd", required=True)
    dp_add = dp_sub.add_parser("add", parents=[common], help="Add a directed dependency edge for a worktree")
    dp_add.add_argument("worktree")
    dp_add.add_argument("--kind", required=True, choices=VALID_DEP_KINDS)
    dp_add.add_argument("--ref", required=True)
    dp_add.add_argument("--description", default="")
    dp_res = dp_sub.add_parser("resolve", parents=[common], help="Mark matching open dependency edge(s) satisfied or waived")
    dp_res.add_argument("--id", type=int, default=None)
    dp_res.add_argument("--worktree", default=None)
    dp_res.add_argument("--kind", default=None, choices=VALID_DEP_KINDS)
    dp_res.add_argument("--ref", default=None)
    dp_res.add_argument("--status", default="satisfied", choices=("satisfied", "waived"))
    dp_res.add_argument("--note", default="")
    dp_list = dp_sub.add_parser("list", parents=[common], help="List worktree dependency edges")
    dp_list.add_argument("--worktree", default=None)
    dp_list.add_argument("--kind", default=None, choices=VALID_DEP_KINDS)
    dp_list.add_argument("--status", default="open", choices=(*VALID_DEP_STATUSES, "all"))
    dp_sol = dp_sub.add_parser("solve", parents=[common], help="Solve dependency graph, auto-unblock satisfied waits, and rank ready queue")
    dp_sol.add_argument("--apply", action="store_true", help="Persist auto-satisfied edges and move unblocked worktrees back to dormant queue")
    dp_sol.add_argument("--now", default=None, help="Override UTC ISO-8601 evaluation time")

    sy = sub.add_parser("sync", parents=[common], help="Reconcile live fleet status cache JSON (bridge/worktrees/pr-status) into the ledger")
    sy.add_argument("--bridge-fleet", default=None, help="Path or '-' for `agent-bridge list --fleet --json` or `/api/v1/fleet-snapshot` JSON")
    sy.add_argument("--worktrees-fleet", default=None, help="Path or '-' for `agent-worktrees fleet --json` or `list --passive --json` JSON")
    sy.add_argument("--pr-status", default=None, help="Path or '-' for `agent-pull-requests status --json` / `gh pr view --json` enrichment")
    sy.add_argument("--project", default="", help="Fallback project name for rows omitting project/repo")

    gd = sub.add_parser("guidance", help="Track and enforce <=4h steward guidance & plugin freshness")
    gd_sub = gd.add_subparsers(dest="gd_cmd", required=True)
    gd_rec = gd_sub.add_parser("record", parents=[common], help="Record worktree pull-forward and instruction re-read")
    gd_rec.add_argument("--worktree-head", default="")
    gd_rec.add_argument("--behind", type=int, default=0)
    gd_rec.add_argument("--plugin-ref", default="")
    gd_rec.add_argument("--plugin-drift", action="store_true")
    gd_rec.add_argument("--re-read", action="append", default=[], help="Repeatable path of instruction/skill file re-read")
    gd_rec.add_argument("--note", default="")
    gd_chk = gd_sub.add_parser("check", parents=[common], help="Check <=4h guidance freshness and optional live worktree/plugin drift")
    gd_chk.add_argument("--max-age-hours", type=float, default=DEFAULT_GUIDANCE_MAX_AGE_S / 3600.0)
    gd_chk.add_argument("--worktree-dir", default=None)
    gd_chk.add_argument("--installed-plugin-dir", default=None)
    gd_chk.add_argument("--promoted-plugin-dir", default=None)

    sub.add_parser("export", parents=[common], help="Export entire ledger as JSON")
    imp = sub.add_parser("import", parents=[common], help="Atomically upsert records from JSON")
    imp.add_argument("input", nargs="?", default="-")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path = resolve_db_path(args.db)

    try:
        if args.command == "claims" and args.cl_cmd == "plan":
            payload = _read_json_source(args.input)
            finalized = {x.strip() for x in args.known_finalized.split(",") if x.strip()}
            merged = {x.strip() for x in args.known_merged_prs.split(",") if x.strip()}
            plan = classify_claims(
                payload,
                current_session_id=args.current_session,
                known_finalized=finalized,
                known_merged_prs=merged,
            )
            c = plan["counts"]
            summary_md = "\n".join(
                [
                    "### Outbound Claim Sweep Plan (Read-Only)",
                    (
                        f"- Outbound total: {c['total']} (inbound: {c['inbound']}) | "
                        f"Already released: {c['already_released']} | Safe to sweep: {c['safe_to_sweep']} | "
                        f"Needs verification: {c['needs_verification']} | Keep live: {c['keep_live']}"
                    ),
                    *[f"- {step}" for step in plan["recommended_workflow"]],
                ]
            )
            _emit(plan, args.as_json, summary_md)
            return 0

        conn = open_ledger(
            db_path,
            must_exist=(args.command == "tick" and args.tk_cmd == "digest"),
        )
        try:
            if args.command == "init":
                _emit(
                    {"status": "ok", "db": str(db_path), "schema_version": SCHEMA_VERSION},
                    args.as_json,
                    f"Initialized fleet-steward ledger at {db_path} (schema v{SCHEMA_VERSION})",
                )
                return 0
            if args.command == "worktree":
                if args.wt_cmd == "upsert":
                    prs = parse_json_arg("--active-prs", args.active_prs, list) if args.active_prs is not None else None
                    _emit(
                        upsert_worktree(
                            conn,
                            args.worktree_id,
                            short_id=args.short_id,
                            host=args.host,
                            project=args.project,
                            charter_kind=args.charter_kind,
                            root_goal=args.root_goal,
                            root_source=args.root_source,
                            effort_ref=args.effort_ref,
                            delivery_bar=args.delivery_bar,
                            disposition=args.disposition,
                            triage_status=args.triage_status,
                            wait_class=args.wait_class,
                            blocker=args.blocker,
                            active_prs=prs,
                            last_delta_at=args.last_delta_at,
                            last_rampup_cursor=args.last_rampup_cursor,
                            brief=args.brief,
                        ),
                        args.as_json,
                    )
                elif args.wt_cmd == "get":
                    _emit(row_to_worktree(resolve_worktree_row(conn, args.ref)), args.as_json)
                elif args.wt_cmd == "list":
                    _emit(
                        list_worktrees(
                            conn,
                            host=args.host,
                            disposition=args.disposition,
                            triage_status=args.triage_status,
                            charter_kind=args.charter_kind,
                            include_finalized=args.include_finalized,
                        ),
                        args.as_json,
                    )
                elif args.wt_cmd == "packet":
                    pkt = build_decision_packet(conn, args.ref)
                    _emit(pkt, args.as_json, format_decision_packet_md(pkt))
                elif args.wt_cmd == "cycle-out":
                    res = cycle_out_worktree(
                        conn,
                        args.ref,
                        brief=args.brief,
                        deps=args.dep,
                        dep_desc=args.dep_desc,
                    )
                    _emit(res, args.as_json)
                return 0
            if args.command == "grant":
                if args.gr_cmd == "add":
                    _emit(
                        add_grant_hold(
                            conn,
                            grant_id=args.id,
                            target_or_class=args.target,
                            kind=args.kind,
                            verbatim_text=args.verbatim,
                            origin_ref=args.origin,
                            status=args.status,
                            superseded_by=args.superseded_by,
                        ),
                        args.as_json,
                    )
                elif args.gr_cmd == "list":
                    _emit(
                        list_grants_holds(conn, status=args.status, target_or_class=args.target, kind=args.kind),
                        args.as_json,
                    )
                elif args.gr_cmd == "set-status":
                    _emit(
                        update_grant_status(conn, args.id, status=args.status, superseded_by=args.superseded_by),
                        args.as_json,
                    )
                return 0
            if args.command == "thread":
                if args.th_cmd == "upsert":
                    _emit(
                        upsert_thread(
                            conn,
                            args.id,
                            kind=args.kind,
                            origin=args.origin,
                            owner=args.owner,
                            status=args.status,
                            next_check=args.next_check,
                            exit_criterion=args.exit_criterion,
                            notes=args.notes,
                            append_notes=args.append_notes,
                        ),
                        args.as_json,
                    )
                elif args.th_cmd == "list":
                    _emit(list_threads(conn, status=args.status, include_closed=args.include_closed), args.as_json)
                elif args.th_cmd == "close":
                    _emit(upsert_thread(conn, args.id, status="closed", notes=args.notes), args.as_json)
                return 0
            if args.command == "steer":
                if args.st_cmd == "record":
                    _emit(
                        record_steer(
                            conn,
                            worktree_id=args.worktree_id,
                            issue_key=args.issue_key,
                            msg_id=args.msg_id,
                            delivery_stage=args.delivery_stage,
                            summary=args.summary,
                            revisit_at=args.revisit_at,
                            allow_duplicate=args.allow_duplicate,
                        ),
                        args.as_json,
                    )
                elif args.st_cmd == "update":
                    _emit(
                        update_steer(
                            conn,
                            args.id,
                            msg_id=args.msg_id,
                            delivery_stage=args.delivery_stage,
                            adopted_at=args.adopted_at,
                            status=args.status,
                            summary=args.summary,
                            revisit_at=args.revisit_at,
                        ),
                        args.as_json,
                    )
                elif args.st_cmd == "list":
                    _emit(list_steers(conn, worktree_id=args.worktree, status=args.status), args.as_json)
                return 0
            if args.command == "sweep":
                if args.sw_cmd == "record":
                    cov = parse_json_arg("--host-coverage", args.host_coverage, dict)
                    deltas = parse_json_arg("--deltas", args.deltas, list)
                    _emit(
                        record_sweep(
                            conn,
                            host_coverage=cov,
                            deltas=deltas,
                            waste_count=args.waste_count,
                            cadence=args.cadence,
                        ),
                        args.as_json,
                    )
                elif args.sw_cmd == "latest":
                    latest_res = latest_sweep(conn)
                    if latest_res is None:
                        raise LedgerError("No sweeps recorded yet", exit_code=1)
                    _emit(latest_res, args.as_json)
                elif args.sw_cmd == "history":
                    _emit(sweep_history(conn, limit=args.limit), args.as_json)
                return 0
            if args.command == "charter":
                if args.ch_cmd == "set":
                    cdata = (
                        parse_json_arg("--charter-json", args.charter_json, dict)
                        if args.charter_json is not None
                        else None
                    )
                    _emit(
                        set_charter(
                            conn,
                            owner_worktree_id=args.owner_worktree_id,
                            mode=args.mode,
                            posture=args.posture,
                            wake_handle=args.wake_handle,
                            cadence_confidence=args.cadence_confidence,
                            cadence_active=args.cadence_active,
                            cadence_parked=args.cadence_parked,
                            charter_data=cdata,
                        ),
                        args.as_json,
                    )
                elif args.ch_cmd == "get":
                    _emit(get_charter(conn, owner_worktree_id=args.owner), args.as_json)
                return 0
            if args.command == "checkpoint" and args.cp_cmd == "render":
                text = render_checkpoint(conn, db_path, max_bytes=args.max_bytes, next_action=args.next_action)
                _emit({"bytes": len(text.encode("utf-8")), "markdown": text}, args.as_json, text)
                return 0
            if args.command == "tracker" and args.tr_cmd == "render":
                text = render_tracker_summary(
                    conn,
                    title=args.title,
                    issue_ref=args.issue,
                    max_bytes=args.max_bytes,
                    include_finalized=args.include_finalized,
                )
                _emit({"bytes": len(text.encode("utf-8")), "markdown": text}, args.as_json, text)
                return 0
            if args.command == "tick" and args.tk_cmd == "digest":
                result = render_tick_digest(
                    conn,
                    since_sweep_id=args.since_sweep,
                    max_bytes=args.max_bytes,
                    full=args.full,
                )
                _emit(result, args.as_json, result["markdown"])
                return 0
            if args.command == "dep":
                if args.dp_cmd == "add":
                    _emit(
                        add_dependency(
                            conn,
                            args.worktree,
                            dep_kind=args.kind,
                            dep_ref=args.ref,
                            description=args.description,
                        ),
                        args.as_json,
                    )
                elif args.dp_cmd == "resolve":
                    _emit(
                        resolve_dependency(
                            conn,
                            dep_id=args.id,
                            worktree_ref=args.worktree,
                            dep_kind=args.kind,
                            dep_ref=args.ref,
                            status=args.status,
                            note=args.note,
                        ),
                        args.as_json,
                    )
                elif args.dp_cmd == "list":
                    _emit(
                        list_dependencies(
                            conn,
                            worktree_ref=args.worktree,
                            dep_kind=args.kind,
                            status=args.status,
                        ),
                        args.as_json,
                    )
                elif args.dp_cmd == "solve":
                    _emit(
                        solve_dependency_graph(conn, now_iso=args.now, apply=args.apply),
                        args.as_json,
                    )
                return 0
            if args.command == "sync":
                stdin_flags = [
                    name
                    for name, val in (
                        ("--bridge-fleet", args.bridge_fleet),
                        ("--worktrees-fleet", args.worktrees_fleet),
                        ("--pr-status", args.pr_status),
                    )
                    if val == "-"
                ]
                if len(stdin_flags) > 1:
                    raise LedgerError(
                        f"At most one sync input may read from '-' (got {', '.join(stdin_flags)})",
                        exit_code=2,
                    )
                b_payload = _read_json_source(args.bridge_fleet) if args.bridge_fleet else None
                w_payload = _read_json_source(args.worktrees_fleet) if args.worktrees_fleet else None
                pr_payload = _read_json_source(args.pr_status) if args.pr_status else None
                _emit(
                    sync_fleet_state(
                        conn,
                        bridge_payload=b_payload,
                        worktrees_payload=w_payload,
                        pr_status_payload=pr_payload,
                        default_project=args.project,
                    ),
                    args.as_json,
                )
                return 0
            if args.command == "guidance":
                if args.gd_cmd == "record":
                    _emit(
                        record_guidance_refresh(
                            conn,
                            worktree_head=args.worktree_head,
                            upstream_behind=args.behind,
                            plugin_ref=args.plugin_ref,
                            plugin_drift=args.plugin_drift,
                            re_read_files=args.re_read,
                            note=args.note,
                        ),
                        args.as_json,
                    )
                elif args.gd_cmd == "check":
                    max_s = max(60, int(args.max_age_hours * 3600))
                    res = check_guidance_freshness(
                        conn,
                        max_age_s=max_s,
                        worktree_dir=args.worktree_dir,
                        installed_plugin_dir=args.installed_plugin_dir,
                        promoted_plugin_dir=args.promoted_plugin_dir,
                    )
                    _emit(res, args.as_json)
                    return 0 if res["fresh"] else 1
                return 0
            if args.command == "export":
                _emit(export_ledger(conn), args.as_json)
                return 0
            if args.command == "import":
                payload = _read_json_source(args.input)
                if not isinstance(payload, dict):
                    raise LedgerError("Import payload must be a JSON object", exit_code=2)
                _emit(import_ledger(conn, payload), args.as_json)
                return 0
        finally:
            conn.close()
    except LedgerError as exc:
        if getattr(args, "as_json", False):
            print(json.dumps({"error": str(exc), "exit_code": exc.exit_code}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
