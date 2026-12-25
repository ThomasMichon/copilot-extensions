"""CLI subcommands for programmatic session and daily fleet analytics."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from agent_logger.analytics import analyze_session
from agent_logger.analytics_daily import compile_daily_analytics
from agent_logger.analytics_eval_cli import register_analytics_eval
from agent_logger.analytics_outcomes import OutcomeIndex, load_session_outcomes
from agent_logger.analytics_pricing import RateCard, load_rate_card
from agent_logger.analytics_report import build_report, render_markdown_report
from agent_logger.analytics_runner import run_configured_analytics
from agent_logger.analytics_schedule import (
    analytics_task_name_for_root,
    desired_analytics_task_action,
    reconcile_analytics_scheduled_task,
)
from agent_logger.config import load_config
from agent_logger.scheduling import analytics_scheduled_task
from agent_logger.segmenter.collate import resolve_session_dir


def _load_optional_rate_card(path_str: str | None) -> RateCard | None:
    if not path_str:
        return None
    return load_rate_card(Path(path_str).expanduser())


def _load_optional_outcomes(path_str: str | None) -> OutcomeIndex | None:
    if not path_str:
        return None
    return load_session_outcomes(Path(path_str).expanduser())


def _load_optional_eval_summary(path_str: str | None) -> dict[str, Any] | None:
    if not path_str:
        return None
    resolved = Path(path_str).expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"eval summary file not found: {resolved}")
    data = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"eval summary must be a JSON object: {resolved}")
    return data


def _cmd_analytics_session(args: argparse.Namespace) -> int:
    try:
        target = Path(args.session)
        if not target.exists():
            target = resolve_session_dir(args.session)
        rate_card = _load_optional_rate_card(args.rate_card)
        doc = analyze_session(
            target,
            machine=args.machine,
            rate_card=rate_card,
            tz_name=args.tz,
        )
    except (OSError, ValueError) as exc:
        print(f"agent-logger analytics session: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=True))
    return 0


def _cmd_analytics_daily(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(include_repo=False)
        corpus = Path(args.corpus).expanduser() if args.corpus else None
        state_root = Path(args.state_root).expanduser() if args.state_root else None
        if corpus is None and state_root is None:
            corpus = cfg.sync_path

        if args.out:
            out_dir = Path(args.out).expanduser()
        elif corpus is not None:
            out_dir = corpus.resolve().parent / "analytics"
        else:
            out_dir = cfg.home / "analytics"

        rate_card = _load_optional_rate_card(args.rate_card)
        summary = compile_daily_analytics(
            out_dir=out_dir,
            corpus_root=corpus,
            state_root=state_root,
            machine=args.machine,
            since=args.since,
            until=args.until,
            rate_card=rate_card,
            tz_name=args.tz,
            use_cache=not args.no_cache,
        )
    except (OSError, ValueError) as exc:
        print(f"agent-logger analytics daily: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=True))
    return 0


def _cmd_analytics_report(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(include_repo=False)
        analytics_dir = (
            Path(args.analytics_dir).expanduser()
            if args.analytics_dir
            else (cfg.sync_path.resolve().parent / "analytics")
        )
        rate_card = _load_optional_rate_card(args.rate_card)
        outcomes_index = _load_optional_outcomes(args.outcomes)
        eval_summary = _load_optional_eval_summary(args.eval_summary)
        report = build_report(
            analytics_dir,
            since=args.since,
            until=args.until,
            machine=args.machine,
            repository=args.repo,
            compare_cutoff=args.compare_cutoff,
            rate_card=rate_card,
            outcomes_index=outcomes_index,
            eval_summary=eval_summary,
            top=args.top,
            min_turns=args.min_turns,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"agent-logger analytics report: {exc}", file=sys.stderr)
        return 2

    if args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True))
    else:
        print(render_markdown_report(report), end="")
    return 0


def _cmd_analytics_run(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(include_repo=False)
        result = run_configured_analytics(
            cfg,
            force_host=bool(args.force_host),
            skip_trigger=bool(args.skip_trigger),
            dry_run=bool(args.dry_run),
        )
    except (OSError, ValueError) as exc:
        print(f"agent-logger analytics run: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True))
    ok_statuses = {"ok", "dry_run", "skipped_disabled", "skipped_wrong_host", "skipped_busy"}
    return 0 if result.get("status") in ok_statuses else 1


def _cmd_analytics_schedule(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(include_repo=False)
        policy = analytics_scheduled_task(cfg.home)
        sched = cfg.analytics_schedule
        task_name = analytics_task_name_for_root(cfg.home)
        execute, arguments = desired_analytics_task_action(cfg.home)
        if args.reconcile or args.dry_run:
            if sys.platform != "win32":
                print(
                    "agent-logger analytics schedule reconciliation is only supported on Windows",
                    file=sys.stderr,
                )
                return 2
            outcome = reconcile_analytics_scheduled_task(
                cfg.home, dry_run=bool(args.dry_run)
            )
        else:
            outcome = "status-only"
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"agent-logger analytics schedule: {exc}", file=sys.stderr)
        return 2

    print(
        json.dumps(
            {
                "home": str(cfg.home),
                "task_name": task_name,
                "policy": policy,
                "dry_run": bool(args.dry_run),
                "schedule": sched,
                "desired_action": {"execute": execute, "arguments": arguments},
                "outcome": outcome,
            },
            indent=2,
            sort_keys=True,
            ensure_ascii=True,
        )
    )
    return 0


def register_analytics(subparsers: argparse._SubParsersAction[Any]) -> None:
    """Register ``agent-logger analytics {session,daily,report,run,schedule}``."""
    p_analytics = subparsers.add_parser(
        "analytics",
        help="programmatic per-session and daily fleet token/cost/guidance analytics",
    )
    a_sub = p_analytics.add_subparsers(dest="analytics_command", required=True)

    p_sess = a_sub.add_parser(
        "session",
        help="extract structured token, guidance, tool, and subagent analytics for one session",
    )
    p_sess.add_argument(
        "session",
        help='Session UUID, "current", or path to a live session directory or archive',
    )
    p_sess.add_argument("--machine", help="machine label override")
    p_sess.add_argument("--rate-card", help="JSON/YAML model rate card for USD calculation")
    p_sess.add_argument(
        "--tz", default="UTC", help="IANA timezone for daily bucketing (default UTC)"
    )
    p_sess.add_argument("--json", action="store_true", help="output JSON (default)")
    p_sess.set_defaults(func=_cmd_analytics_session)

    p_daily = a_sub.add_parser(
        "daily",
        help="compile daily per-machine and fleet analytics datasets + rollups",
    )
    src_group = p_daily.add_mutually_exclusive_group()
    src_group.add_argument(
        "--corpus",
        help="multi-machine synced corpus root (e.g. OneDrive/NAS sessions root)",
    )
    src_group.add_argument(
        "--state-root",
        help="single local Copilot state directory (e.g. ~/.copilot/session-state)",
    )
    p_daily.add_argument(
        "--out",
        help="output analytics directory (default: sibling analytics/ next to corpus)",
    )
    p_daily.add_argument("--machine", help="filter to one machine (or label for --state-root)")
    p_daily.add_argument("--since", help="inclusive start day YYYY-MM-DD")
    p_daily.add_argument("--until", help="inclusive end day YYYY-MM-DD")
    p_daily.add_argument("--rate-card", help="JSON/YAML model rate card for USD calculation")
    p_daily.add_argument(
        "--tz", default="UTC", help="IANA timezone for daily bucketing (default UTC)"
    )
    p_daily.add_argument(
        "--no-cache", action="store_true", help="ignore incremental extraction cache"
    )
    p_daily.add_argument("--json", action="store_true", help="output JSON summary (default)")
    p_daily.set_defaults(func=_cmd_analytics_daily)

    p_rep = a_sub.add_parser(
        "report",
        help="render Markdown or JSON report from compiled daily analytics datasets",
    )
    p_rep.add_argument(
        "--analytics-dir",
        help="compiled analytics directory (containing rollups/sessions-index.json)",
    )
    p_rep.add_argument("--since", help="inclusive start day YYYY-MM-DD")
    p_rep.add_argument("--until", help="inclusive end day YYYY-MM-DD")
    p_rep.add_argument("--machine", help="filter to one machine")
    p_rep.add_argument("--repo", help="filter to sessions whose repository contains this text")
    p_rep.add_argument(
        "--compare-cutoff",
        help="ISO-8601 UTC timestamp for before-vs-after guidance/spend impact comparison",
    )
    p_rep.add_argument(
        "--rate-card",
        help="JSON/YAML model rate card to price/re-price compiled datasets on the fly",
    )
    p_rep.add_argument(
        "--outcomes",
        help="optional agent-logger.session-outcomes v1 JSON/JSONL file for outcome metrics",
    )
    p_rep.add_argument(
        "--eval-summary",
        help="optional Stage-2 eval-synthesis summary JSON to include rubric findings",
    )
    p_rep.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="output format (default: markdown)",
    )
    p_rep.add_argument("--top", type=int, default=10, help="max rows per top-N table (default 10)")
    p_rep.add_argument(
        "--min-turns",
        type=int,
        default=0,
        help="exclude sessions with fewer than N assistant turns (default 0)",
    )
    p_rep.set_defaults(func=_cmd_analytics_report)

    p_run = a_sub.add_parser(
        "run",
        help="run configured single-writer JSON compile, latest.json, and post-compile trigger",
    )
    p_run.add_argument(
        "--force-host",
        action="store_true",
        help="run even when current machine does not match analytics.writer_host",
    )
    p_run.add_argument(
        "--skip-trigger",
        action="store_true",
        help="compile JSON datasets and latest.json without invoking analytics.on_complete",
    )
    p_run.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="preview resolved paths and expanded trigger command without writing or executing",
    )
    p_run.add_argument("--json", action="store_true", help="output JSON summary (default)")
    p_run.set_defaults(func=_cmd_analytics_run)

    p_sched = a_sub.add_parser(
        "schedule",
        help="inspect or reconcile the headless Windows Scheduled Task for analytics run",
    )
    p_sched.add_argument(
        "--reconcile",
        action="store_true",
        help="reconcile the Windows Scheduled Task per installation-local config",
    )
    p_sched.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="preview proposed Windows Scheduled Task changes without writing launcher or task",
    )
    p_sched.add_argument("--json", action="store_true", help="output JSON summary (default)")
    p_sched.set_defaults(func=_cmd_analytics_schedule)

    register_analytics_eval(a_sub)
