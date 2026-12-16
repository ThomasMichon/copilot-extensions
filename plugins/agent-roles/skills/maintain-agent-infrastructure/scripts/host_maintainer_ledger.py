#!/usr/bin/env python3
"""Queryable cross-worktree SQLite state ledger CLI for ``maintain-agent-infrastructure``.

Invoke directly with Python (``python <skill-base>/scripts/host_maintainer_ledger.py``)
to avoid shell wrapper quote-stripping on Windows. Every JSON-valued argument
(``--layer``, ``import``) accepts inline JSON, ``@<path>``, or ``-`` (stdin).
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

from host_maintainer_reports import (  # noqa: E402
    export_ledger,
    import_ledger,
    render_checkpoint,
    render_ledger_md,
    render_rolling_summary,
)
from host_maintainer_schema import (  # noqa: E402
    DEFAULT_CHECKPOINT_MAX_BYTES,
    DEFAULT_DB_DIR,
    DEFAULT_LEDGER_MAX_BYTES,
    DEFAULT_SUMMARY_MAX_BYTES,
    SCHEMA_VERSION,
    VALID_ACTION_STATUSES,
    VALID_CHECK_STATUSES,
    VALID_COMMISSION_STATUSES,
    VALID_GRANT_KINDS,
    VALID_GRANT_STATUSES,
    VALID_LAYERS,
    VALID_OS_GATES,
    VALID_SEVERITIES,
    VALID_TIERS,
    LedgerError,
    open_ledger,
    parse_json_arg,
    resolve_db_path,
)
from host_maintainer_store import (  # noqa: E402
    add_grant_hold,
    close_action_item,
    get_charter,
    latest_sweep,
    list_action_items,
    list_checks,
    list_grants_holds,
    open_or_update_action_item,
    record_check_run,
    record_sweep,
    set_charter,
    sweep_history,
    sync_checks,
    update_action_item,
    update_grant_status,
)


def _emit(data: Any, as_json: bool, text_fallback: str | None = None) -> None:
    if as_json or text_fallback is None:
        print(json.dumps(data, indent=2, sort_keys=True))
    else:
        print(text_fallback)


def _parse_layer_spec(spec: str) -> tuple[str, Any]:
    if ":" not in spec:
        raise LedgerError(
            f"Invalid --layer {spec!r}; expected '<layer>:<json|@path|->' where layer is one of {', '.join(VALID_LAYERS)}",
            exit_code=2,
        )
    layer, raw = spec.split(":", 1)
    parsed = parse_json_arg(f"--layer({layer})", raw, (dict, list))
    return (layer.strip(), parsed)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--db",
        default=argparse.SUPPRESS,
        help=f"SQLite ledger path (default: $HOST_MAINTAINER_LEDGER_DB or {DEFAULT_DB_DIR}/<host>.sqlite3)",
    )
    common.add_argument(
        "--host",
        default=argparse.SUPPRESS,
        help="Canonical host name used to resolve default DB path when --db is omitted",
    )
    common.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON output",
    )

    parser = argparse.ArgumentParser(
        prog="host-maintainer-ledger",
        description="Cross-worktree SQLite state ledger for maintain-agent-infrastructure.",
    )
    parser.add_argument("--db", default=None)
    parser.add_argument("--host", default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", parents=[common], help="Initialize or verify the SQLite ledger schema")

    ch = sub.add_parser("charter", help="Manage host maintainer charter metadata")
    ch_sub = ch.add_subparsers(dest="ch_cmd", required=True)
    ch_set = ch_sub.add_parser("set", parents=[common], help="Set or update charter row")
    ch_set.add_argument("--owner-worktree-id", required=True)
    ch_set.add_argument("--layers", default="base", help="Comma-separated active layers")
    ch_set.add_argument("--base-cadence", default="1h")
    ch_set.add_argument("--wake-handle", default="")
    ch_set.add_argument("--charter-ref", default="")
    ch_sub.add_parser("get", parents=[common], help="Read active charter row")

    gr = sub.add_parser("grant", help="Manage verbatim operator grants, holds, and exclusions")
    gr_sub = gr.add_subparsers(dest="gr_cmd", required=True)
    gr_add = gr_sub.add_parser("add", parents=[common], help="Add or update a grant/hold")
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

    gr_stat = gr_sub.add_parser("set-status", parents=[common], help="Update grant/hold status")
    gr_stat.add_argument("id")
    gr_stat.add_argument("--status", required=True, choices=VALID_GRANT_STATUSES)
    gr_stat.add_argument("--superseded-by", default=None)

    ck = sub.add_parser("checks", help="Manage composable 3-layer checks and runs")
    ck_sub = ck.add_subparsers(dest="ck_cmd", required=True)

    ck_sync = ck_sub.add_parser("sync", parents=[common], help="Sync composable checklist layers")
    ck_sync.add_argument(
        "--layer",
        action="append",
        required=True,
        dest="layer_specs",
        help="Layer specification '<base|harness|knowledge>:<json|@path|->' (repeatable)",
    )

    ck_list = ck_sub.add_parser("list", parents=[common], help="List configured checks")
    ck_list.add_argument("--layer", default=None, choices=VALID_LAYERS)
    ck_list.add_argument("--tier", type=int, default=None, choices=VALID_TIERS)
    ck_list.add_argument("--os", dest="current_os", default=None, choices=VALID_OS_GATES)
    ck_list.add_argument("--plugins", default=None, help="Comma-separated enabled plugin names")
    ck_list.add_argument("--include-disabled", action="store_true")

    ck_due = ck_sub.add_parser("due", parents=[common], help="List checks currently due to run")
    ck_due.add_argument("--layer", default=None, choices=VALID_LAYERS)
    ck_due.add_argument("--tier", type=int, default=None, choices=VALID_TIERS)
    ck_due.add_argument("--now", default=None, help="Override evaluation timestamp (ISO-8601 UTC)")
    ck_due.add_argument("--os", dest="current_os", default=None, choices=VALID_OS_GATES)
    ck_due.add_argument("--plugins", default=None, help="Comma-separated enabled plugin names")

    ck_rec = ck_sub.add_parser("record", parents=[common], help="Record a check run and adapt interval")
    ck_rec.add_argument("check_id")
    ck_rec.add_argument("--status", required=True, choices=VALID_CHECK_STATUSES)
    ck_rec.add_argument("--duration-ms", type=int, default=0)
    ck_rec.add_argument("--summary", default="")
    ck_rec.add_argument("--evidence-ref", default="")
    ck_rec.add_argument("--sweep-id", type=int, default=None)
    ck_rec.add_argument("--symptom-key", default=None)
    ck_rec.add_argument("--severity", default="medium", choices=VALID_SEVERITIES)
    ck_rec.add_argument("--owner", default="")
    ck_rec.add_argument("--assigned-agent", default="")
    ck_rec.add_argument("--commission-status", default=None, choices=VALID_COMMISSION_STATUSES)
    ck_rec.add_argument("--issue-url", default="")
    ck_rec.add_argument("--dispatch-task-id", default="")
    ck_rec.add_argument("--notes", default="")
    ck_rec.add_argument("--run-at", default=None)

    ac = sub.add_parser("action", help="Manage tracked failure action items")
    ac_sub = ac.add_subparsers(dest="ac_cmd", required=True)

    ac_open = ac_sub.add_parser("open", parents=[common], help="Open or update an action item")
    ac_open.add_argument("check_id")
    ac_open.add_argument("--symptom-key", required=True)
    ac_open.add_argument("--severity", default="medium", choices=VALID_SEVERITIES)
    ac_open.add_argument("--issue-url", default="")
    ac_open.add_argument("--dispatch-task-id", default="")
    ac_open.add_argument("--notified-at", default=None)
    ac_open.add_argument("--owner", default="")
    ac_open.add_argument("--assigned-agent", default="")
    ac_open.add_argument("--commission-status", default=None, choices=VALID_COMMISSION_STATUSES)
    ac_open.add_argument("--evidence-ref", default="")
    ac_open.add_argument("--notes", default="")

    ac_up = ac_sub.add_parser("update", parents=[common], help="Update an existing action item")
    ac_up.add_argument("id", type=int)
    ac_up.add_argument("--status", default=None, choices=VALID_ACTION_STATUSES)
    ac_up.add_argument("--severity", default=None, choices=VALID_SEVERITIES)
    ac_up.add_argument("--issue-url", default=None)
    ac_up.add_argument("--dispatch-task-id", default=None)
    ac_up.add_argument("--notified-at", default=None)
    ac_up.add_argument("--owner", default=None)
    ac_up.add_argument("--assigned-agent", default=None)
    ac_up.add_argument("--commission-status", default=None, choices=VALID_COMMISSION_STATUSES)
    ac_up.add_argument("--evidence-ref", default=None)
    ac_up.add_argument("--notes", default=None)
    ac_up.add_argument("--append-notes", action="store_true")

    ac_close = ac_sub.add_parser("close", parents=[common], help="Resolve or transfer an action item")
    ac_close.add_argument("id", type=int)
    ac_close.add_argument("--disposition", default="resolved", choices=("resolved", "transferred"))
    ac_close.add_argument("--transferred-to", default="")
    ac_close.add_argument("--notes", default="")

    ac_list = ac_sub.add_parser("list", parents=[common], help="List action items")
    ac_list.add_argument("--status", default="open", choices=(*VALID_ACTION_STATUSES, "all"))
    ac_list.add_argument("--check-id", default=None)
    ac_list.add_argument("--unassigned-only", action="store_true")

    sw = sub.add_parser("sweep", help="Record and query maintenance sweeps")
    sw_sub = sw.add_subparsers(dest="sw_cmd", required=True)
    sw_rec = sw_sub.add_parser("record", parents=[common], help="Record a completed sweep")
    sw_rec.add_argument("--checks-due", type=int, required=True)
    sw_rec.add_argument("--checks-run", type=int, required=True)
    sw_rec.add_argument("--checks-passed", type=int, required=True)
    sw_rec.add_argument("--checks-failed", type=int, required=True)
    sw_rec.add_argument("--checks-unknown", type=int, default=0)
    sw_rec.add_argument("--coverage-gaps-count", type=int, default=0)
    sw_rec.add_argument("--summary", default="")
    sw_rec.add_argument("--at", default=None)
    sw_sub.add_parser("latest", parents=[common], help="Read latest sweep")
    sw_hist = sw_sub.add_parser("history", parents=[common], help="List recent sweeps")
    sw_hist.add_argument("--limit", type=int, default=20)

    rd = sub.add_parser("render", help="Render bounded Markdown views from SQLite")
    rd_sub = rd.add_subparsers(dest="rd_cmd", required=True)

    rd_cp = rd_sub.add_parser("checkpoint", parents=[common], help="Render <2 KiB checkpoint.md")
    rd_cp.add_argument("--max-bytes", type=int, default=DEFAULT_CHECKPOINT_MAX_BYTES)
    rd_cp.add_argument("--next-action", default="")
    rd_cp.add_argument("--out", default=None)

    rd_sum = rd_sub.add_parser("summary", parents=[common], help="Render <15 KiB rolling-summary.md")
    rd_sum.add_argument("--title", default="Host Maintainer Rolling Summary")
    rd_sum.add_argument("--max-bytes", type=int, default=DEFAULT_SUMMARY_MAX_BYTES)
    rd_sum.add_argument("--out", default=None)

    rd_led = rd_sub.add_parser("ledger", parents=[common], help="Render newest-first ledger.md")
    rd_led.add_argument("--title", default="Host Maintainer Ledger (Newest First)")
    rd_led.add_argument("--max-bytes", type=int, default=DEFAULT_LEDGER_MAX_BYTES)
    rd_led.add_argument("--limit", type=int, default=50)
    rd_led.add_argument("--out", default=None)

    exp = sub.add_parser("export", parents=[common], help="Export full ledger as JSON")
    exp.add_argument("--out", default=None)

    imp = sub.add_parser("import", parents=[common], help="Import full ledger from JSON")
    imp.add_argument("source", help="Inline JSON, @<path>, or '-' for stdin")

    return parser


def _write_out(path_str: str | None, content: str) -> None:
    if path_str:
        out = Path(path_str).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(content, encoding="utf-8", newline="\n")


def _parse_plugins(raw: str | None) -> set[str] | None:
    if raw is None:
        return None
    return {p.strip() for p in raw.split(",") if p.strip()}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "as_json", False))
    host = getattr(args, "host", None)
    db_path = resolve_db_path(getattr(args, "db", None), host=host)
    conn = open_ledger(db_path)
    try:
        cmd = args.command
        if cmd == "init":
            _emit({"db_path": str(db_path), "schema_version": SCHEMA_VERSION, "status": "ok"}, as_json)
            return 0

        if cmd == "charter":
            if args.ch_cmd == "set":
                layers = [x.strip() for x in args.layers.split(",") if x.strip()]
                res = set_charter(
                    conn,
                    host=host or "",
                    owner_worktree_id=args.owner_worktree_id,
                    layers=layers,
                    base_cadence=args.base_cadence,
                    wake_handle=args.wake_handle,
                    charter_ref=args.charter_ref,
                )
                _emit(res, as_json)
                return 0
            _emit(get_charter(conn, host=host), as_json)
            return 0

        if cmd == "grant":
            if args.gr_cmd == "add":
                res = add_grant_hold(
                    conn,
                    grant_id=args.id,
                    target_or_class=args.target,
                    kind=args.kind,
                    verbatim_text=args.verbatim,
                    origin_ref=args.origin,
                    status=args.status,
                    superseded_by=args.superseded_by,
                )
                _emit(res, as_json)
                return 0
            if args.gr_cmd == "list":
                _emit(
                    list_grants_holds(conn, status=args.status, target=args.target, kind=args.kind),
                    as_json,
                )
                return 0
            res = update_grant_status(
                conn, args.id, status=args.status, superseded_by=args.superseded_by
            )
            _emit(res, as_json)
            return 0

        if cmd == "checks":
            if args.ck_cmd == "sync":
                layers = [_parse_layer_spec(s) for s in args.layer_specs]
                _emit(sync_checks(conn, layers), as_json)
                return 0
            if args.ck_cmd == "list":
                _emit(
                    list_checks(
                        conn,
                        layer=args.layer,
                        tier=args.tier,
                        current_os=args.current_os,
                        enabled_plugins=_parse_plugins(args.plugins),
                        include_disabled=args.include_disabled,
                    ),
                    as_json,
                )
                return 0
            if args.ck_cmd == "due":
                _emit(
                    list_checks(
                        conn,
                        layer=args.layer,
                        tier=args.tier,
                        only_due=True,
                        now=args.now,
                        current_os=args.current_os,
                        enabled_plugins=_parse_plugins(args.plugins),
                    ),
                    as_json,
                )
                return 0
            res = record_check_run(
                conn,
                check_id=args.check_id,
                status=args.status,
                duration_ms=args.duration_ms,
                summary=args.summary,
                evidence_ref=args.evidence_ref,
                sweep_id=args.sweep_id,
                symptom_key=args.symptom_key,
                severity=args.severity,
                owner=args.owner,
                assigned_agent=args.assigned_agent,
                commission_status=args.commission_status,
                issue_url=args.issue_url,
                dispatch_task_id=args.dispatch_task_id,
                notes=args.notes,
                run_at=args.run_at,
            )
            _emit(res, as_json)
            return 0

        if cmd == "action":
            if args.ac_cmd == "open":
                res = open_or_update_action_item(
                    conn,
                    check_id=args.check_id,
                    symptom_key=args.symptom_key,
                    severity=args.severity,
                    issue_url=args.issue_url,
                    dispatch_task_id=args.dispatch_task_id,
                    notified_at=args.notified_at,
                    owner=args.owner,
                    assigned_agent=args.assigned_agent,
                    commission_status=args.commission_status,
                    evidence_ref=args.evidence_ref,
                    notes=args.notes,
                )
                _emit(res, as_json)
                return 0
            if args.ac_cmd == "update":
                res = update_action_item(
                    conn,
                    args.id,
                    status=args.status,
                    severity=args.severity,
                    issue_url=args.issue_url,
                    dispatch_task_id=args.dispatch_task_id,
                    notified_at=args.notified_at,
                    owner=args.owner,
                    assigned_agent=args.assigned_agent,
                    commission_status=args.commission_status,
                    evidence_ref=args.evidence_ref,
                    notes=args.notes,
                    append_notes=args.append_notes,
                )
                _emit(res, as_json)
                return 0
            if args.ac_cmd == "close":
                res = close_action_item(
                    conn,
                    args.id,
                    disposition=args.disposition,
                    transferred_to=args.transferred_to,
                    notes=args.notes,
                )
                _emit(res, as_json)
                return 0
            _emit(
                list_action_items(
                    conn,
                    status=args.status,
                    check_id=args.check_id,
                    unassigned_only=args.unassigned_only,
                ),
                as_json,
            )
            return 0

        if cmd == "sweep":
            if args.sw_cmd == "record":
                ch_row = get_charter(conn, host=host)
                effective_host = host or (ch_row["host"] if ch_row else "")
                res = record_sweep(
                    conn,
                    host=effective_host,
                    checks_due=args.checks_due,
                    checks_run=args.checks_run,
                    checks_passed=args.checks_passed,
                    checks_failed=args.checks_failed,
                    checks_unknown=args.checks_unknown,
                    coverage_gaps_count=args.coverage_gaps_count,
                    summary=args.summary,
                    at=args.at,
                )
                _emit(res, as_json)
                return 0
            if args.sw_cmd == "latest":
                _emit(latest_sweep(conn, host=host), as_json)
                return 0
            _emit(sweep_history(conn, host=host, limit=args.limit), as_json)
            return 0

        if cmd == "render":
            if args.rd_cmd == "checkpoint":
                md = render_checkpoint(
                    conn, db_path, max_bytes=args.max_bytes, next_action=args.next_action
                )
                _write_out(args.out, md)
                _emit({"bytes": len(md.encode("utf-8")), "out": args.out, "markdown": md}, as_json, md)
                return 0
            if args.rd_cmd == "summary":
                md = render_rolling_summary(conn, title=args.title, max_bytes=args.max_bytes)
                _write_out(args.out, md)
                _emit({"bytes": len(md.encode("utf-8")), "out": args.out, "markdown": md}, as_json, md)
                return 0
            md = render_ledger_md(
                conn, title=args.title, max_bytes=args.max_bytes, limit=args.limit
            )
            _write_out(args.out, md)
            _emit({"bytes": len(md.encode("utf-8")), "out": args.out, "markdown": md}, as_json, md)
            return 0

        if cmd == "export":
            data = export_ledger(conn)
            rendered = json.dumps(data, indent=2, sort_keys=True)
            _write_out(args.out, rendered + "\n")
            print(rendered)
            return 0

        if cmd == "import":
            payload = parse_json_arg("source", args.source, dict)
            counts = import_ledger(conn, payload)
            _emit({"status": "ok", "imported": counts}, as_json)
            return 0

        raise LedgerError(f"Unhandled command {cmd!r}", exit_code=2)
    finally:
        conn.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except LedgerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(exc.exit_code)
