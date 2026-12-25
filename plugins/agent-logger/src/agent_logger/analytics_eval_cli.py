"""CLI subcommands for ``agent-logger analytics eval {select,packets,stage1,stage2}``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from agent_logger.analytics_eval_cohort import (
    DEFAULT_MAX_TOOL_OUTPUT,
    DEFAULT_PACKET_MAX_CHARS,
    _atomic_write_json,
    build_eval_packets,
    select_eval_cohort,
)
from agent_logger.analytics_eval_rubric import parse_runner_command, run_stage1_eval
from agent_logger.analytics_eval_synthesis import run_stage2_synthesis
from agent_logger.analytics_outcomes import OutcomeIndex, load_session_outcomes
from agent_logger.analytics_pricing import RateCard, load_rate_card
from agent_logger.config import load_config


def _load_optional_rate_card(path_str: str | None) -> RateCard | None:
    if not path_str:
        return None
    return load_rate_card(Path(path_str).expanduser())


def _load_optional_outcomes(path_str: str | None) -> OutcomeIndex | None:
    if not path_str:
        return None
    return load_session_outcomes(Path(path_str).expanduser())


def _default_analytics_dir(args_dir: str | None) -> Path:
    if args_dir:
        return Path(args_dir).expanduser()
    cfg = load_config(include_repo=False)
    return cfg.sync_path.resolve().parent / "analytics"


def _cmd_eval_select(args: argparse.Namespace) -> int:
    try:
        analytics_dir = _default_analytics_dir(args.analytics_dir)
        rate_card = _load_optional_rate_card(args.rate_card)
        outcomes = _load_optional_outcomes(args.outcomes)
        cohort = select_eval_cohort(
            analytics_dir,
            target_size=args.target_size,
            anomaly_share=args.anomaly_share,
            compare_cutoff=args.compare_cutoff,
            since=args.since,
            until=args.until,
            machine=args.machine,
            repository=args.repo,
            min_turns=args.min_turns,
            outcomes_index=outcomes,
            rate_card=rate_card,
            seed=args.seed,
        )
        if args.out:
            _atomic_write_json(Path(args.out).expanduser(), cohort)
    except (OSError, ValueError) as exc:
        print(f"agent-logger analytics eval select: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(cohort, indent=2, sort_keys=True, ensure_ascii=True))
    return 0


def _cmd_eval_packets(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(include_repo=False)
        cohort_path = Path(args.cohort).expanduser()
        cohort = json.loads(cohort_path.read_text(encoding="utf-8"))
        analytics_dir = _default_analytics_dir(args.analytics_dir)
        corpus = Path(args.corpus).expanduser() if args.corpus else None
        state_root = Path(args.state_root).expanduser() if args.state_root else None
        if corpus is None and state_root is None:
            corpus = cfg.sync_path
        manifest = build_eval_packets(
            cohort,
            analytics_dir=analytics_dir,
            out_dir=Path(args.out_dir).expanduser(),
            corpus_root=corpus,
            state_root=state_root,
            outcomes_index=_load_optional_outcomes(args.outcomes),
            rate_card=_load_optional_rate_card(args.rate_card),
            max_packet_chars=args.max_packet_chars,
            max_tool_output=args.max_tool_output,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"agent-logger analytics eval packets: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=True))
    return 0


def _cmd_eval_stage1(args: argparse.Namespace) -> int:
    try:
        cmd = parse_runner_command(args.runner_cmd)
        summary = run_stage1_eval(
            Path(args.packets_dir).expanduser(),
            out_dir=Path(args.out_dir).expanduser(),
            judge_model=args.model,
            command_template=cmd,
            max_workers=args.max_workers,
            max_retries=args.max_retries,
            timeout_s=args.timeout,
            dry_run=bool(args.dry_run),
            force=bool(args.force),
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"agent-logger analytics eval stage1: {exc}", file=sys.stderr)
        return 2

    compact = {k: v for k, v in summary.items() if k != "results"}
    compact["result_count"] = len(summary.get("results") or [])
    print(json.dumps(compact, indent=2, sort_keys=True, ensure_ascii=True))
    return 0 if int(summary.get("failed") or 0) == 0 else 1


def _cmd_eval_stage2(args: argparse.Namespace) -> int:
    try:
        cohort = json.loads(Path(args.cohort).expanduser().read_text(encoding="utf-8"))
        s1_doc = json.loads(Path(args.stage1_results).expanduser().read_text(encoding="utf-8"))
        stage1_results = (
            s1_doc.get("results") if isinstance(s1_doc, dict) else s1_doc
        ) or []
        report_doc = (
            json.loads(Path(args.analytics_report).expanduser().read_text(encoding="utf-8"))
            if args.analytics_report
            else None
        )
        cmd = parse_runner_command(args.runner_cmd)
        summary = run_stage2_synthesis(
            cohort,
            stage1_results,
            out_dir=Path(args.out_dir).expanduser(),
            synthesis_model=args.model,
            packets_dir=Path(args.packets_dir).expanduser() if args.packets_dir else None,
            analytics_report=report_doc,
            command_template=cmd,
            timeout_s=args.timeout,
            max_exemplars_per_mode=args.max_exemplars,
            max_exemplar_chars=args.max_exemplar_chars,
            dry_run=bool(args.dry_run),
            force=bool(args.force),
        )
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"agent-logger analytics eval stage2: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=True))
    return 0


def register_analytics_eval(analytics_subparsers: argparse._SubParsersAction[Any]) -> None:
    """Register ``agent-logger analytics eval {select,packets,stage1,stage2}``."""
    p_eval = analytics_subparsers.add_parser(
        "eval",
        help="tiered multi-model agentic evaluation pipeline (Stage 0 -> Stage 1 -> Stage 2)",
    )
    e_sub = p_eval.add_subparsers(dest="eval_command", required=True)

    p_sel = e_sub.add_parser(
        "select",
        help="Stage 0a: select stratified + anomaly evaluation cohort from compiled analytics",
    )
    p_sel.add_argument("--analytics-dir", help="compiled analytics directory")
    p_sel.add_argument("--out", help="optional output path for cohort JSON manifest")
    p_sel.add_argument("--target-size", type=int, default=30, help="cohort size (default 30)")
    p_sel.add_argument(
        "--anomaly-share",
        type=float,
        default=0.4,
        help="fraction of cohort reserved for anomaly-flagged sessions (default 0.4)",
    )
    p_sel.add_argument(
        "--compare-cutoff",
        help="ISO-8601 UTC cutoff for before/after stratification",
    )
    p_sel.add_argument("--since", help="inclusive start day YYYY-MM-DD")
    p_sel.add_argument("--until", help="inclusive end day YYYY-MM-DD")
    p_sel.add_argument("--machine", help="filter to one machine")
    p_sel.add_argument("--repo", help="filter by repository substring")
    p_sel.add_argument(
        "--min-turns", type=int, default=2, help="minimum assistant turns (default 2)"
    )
    p_sel.add_argument(
        "--outcomes", help="optional agent-logger.session-outcomes v1 JSON/JSONL file"
    )
    p_sel.add_argument("--rate-card", help="optional USD rate card JSON/YAML")
    p_sel.add_argument(
        "--seed", type=int, default=42, help="deterministic selection seed (default 42)"
    )
    p_sel.add_argument("--json", action="store_true", help="output JSON (default)")
    p_sel.set_defaults(func=_cmd_eval_select)

    p_pkt = e_sub.add_parser(
        "packets",
        help="Stage 0b: assemble bounded, redacted per-session evaluation packets",
    )
    p_pkt.add_argument("--cohort", required=True, help="cohort manifest JSON from 'eval select'")
    p_pkt.add_argument("--analytics-dir", help="compiled analytics directory")
    p_pkt.add_argument("--out-dir", required=True, help="output directory for packets/")
    src_grp = p_pkt.add_mutually_exclusive_group()
    src_grp.add_argument("--corpus", help="synced multi-machine corpus root")
    src_grp.add_argument("--state-root", help="single local Copilot session-state directory")
    p_pkt.add_argument(
        "--outcomes", help="optional agent-logger.session-outcomes v1 JSON/JSONL file"
    )
    p_pkt.add_argument("--rate-card", help="optional USD rate card JSON/YAML")
    p_pkt.add_argument(
        "--max-packet-chars",
        type=int,
        default=DEFAULT_PACKET_MAX_CHARS,
        help=f"max digest chars per packet (default {DEFAULT_PACKET_MAX_CHARS})",
    )
    p_pkt.add_argument(
        "--max-tool-output",
        type=int,
        default=DEFAULT_MAX_TOOL_OUTPUT,
        help=f"max chars per tool result preview (default {DEFAULT_MAX_TOOL_OUTPUT})",
    )
    p_pkt.add_argument("--json", action="store_true", help="output JSON (default)")
    p_pkt.set_defaults(func=_cmd_eval_packets)

    p_s1 = e_sub.add_parser(
        "stage1",
        help="Stage 1: run cached low-cost model rubric extraction over evaluation packets",
    )
    p_s1.add_argument(
        "--packets-dir", required=True, help="directory containing packets-manifest.json"
    )
    p_s1.add_argument("--out-dir", required=True, help="output directory for stage1/")
    p_s1.add_argument("--model", required=True, help="low-cost Stage-1 judge model ID")
    p_s1.add_argument(
        "--runner-cmd",
        help=(
            "headless CLI command template ({model}, optional {prompt}/{prompt_file}, "
            "or prompt on stdin; default uses 'copilot -p <instruction> --model {model} --silent')"
        ),
    )
    p_s1.add_argument("--max-workers", type=int, default=4, help="parallel workers (default 4)")
    p_s1.add_argument(
        "--max-retries", type=int, default=2, help="retries on invalid JSON (default 2)"
    )
    p_s1.add_argument("--timeout", type=float, default=180.0, help="per-session timeout seconds")
    p_s1.add_argument(
        "-n", "--dry-run", action="store_true", help="preview plan without invoking LLM"
    )
    p_s1.add_argument("--force", action="store_true", help="ignore cached Stage-1 rubrics")
    p_s1.add_argument("--json", action="store_true", help="output JSON (default)")
    p_s1.set_defaults(func=_cmd_eval_stage1)

    p_s2 = e_sub.add_parser(
        "stage2",
        help="Stage 2: aggregate Stage-0/Stage-1 rubrics and run top-tier synthesis",
    )
    p_s2.add_argument("--cohort", required=True, help="cohort manifest JSON from 'eval select'")
    p_s2.add_argument("--stage1-results", required=True, help="stage1/results.json path")
    p_s2.add_argument("--out-dir", required=True, help="output directory for stage2/")
    p_s2.add_argument("--packets-dir", help="optional packets dir for bounded exemplar excerpts")
    p_s2.add_argument(
        "--analytics-report",
        help="optional JSON report from 'analytics report --format json'",
    )
    p_s2.add_argument(
        "--model",
        help="top-tier Stage-2 synthesis model ID (omit for programmatic bundle only)",
    )
    p_s2.add_argument(
        "--runner-cmd",
        help=(
            "headless CLI command template ({model}, optional {prompt}/{prompt_file}, "
            "or prompt on stdin; default uses 'copilot -p <instruction> --model {model} --silent')"
        ),
    )
    p_s2.add_argument("--timeout", type=float, default=300.0, help="synthesis timeout seconds")
    p_s2.add_argument(
        "--max-exemplars", type=int, default=3, help="exemplars per failure mode (default 3)"
    )
    p_s2.add_argument(
        "--max-exemplar-chars", type=int, default=4000, help="max chars per exemplar"
    )
    p_s2.add_argument(
        "-n", "--dry-run", action="store_true", help="write bundle & prompt without invoking LLM"
    )
    p_s2.add_argument("--force", action="store_true", help="ignore cached Stage-2 synthesis")
    p_s2.add_argument("--json", action="store_true", help="output JSON (default)")
    p_s2.set_defaults(func=_cmd_eval_stage2)
