"""Report builder and Markdown renderer over compiled daily analytics datasets."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from agent_logger.analytics_aggregate import (
    aggregate_charters,
    aggregate_guidance,
    aggregate_model_maps,
    aggregate_tools,
    slice_session_for_window,
)
from agent_logger.analytics_behavior import aggregate_behavior
from agent_logger.analytics_daily import DAILY_SCHEMA_VERSION
from agent_logger.analytics_outcomes import OutcomeIndex, aggregate_outcomes
from agent_logger.analytics_pricing import RateCard, parse_iso_timestamp


def _cohort_metrics(
    docs: list[dict[str, Any]], *, rate_card: RateCard | None
) -> dict[str, Any]:
    mmaps = [(d.get("usage") or {}).get("by_model") or {} for d in docs]
    active_ms = sum(
        float((d.get("turns") or {}).get("active_duration_ms") or 0.0) for d in docs
    )
    turns = sum(int((d.get("turns") or {}).get("assistant_turns") or 0) for d in docs)
    compactions = sum(int((d.get("health") or {}).get("compactions") or 0) for d in docs)
    rollovers = sum(int((d.get("health") or {}).get("context_rollovers") or 0) for d in docs)
    ingested = sum(
        int((d.get("guidance") or {}).get("total_guidance_ingested_tokens_est") or 0)
        for d in docs
    )
    by_model, totals = aggregate_model_maps(
        mmaps, rate_card=rate_card, active_duration_ms=active_ms
    )
    guidance = aggregate_guidance(docs)
    n = len(docs)
    calls = totals["calls"]
    return {
        "sessions": n,
        "turns": turns,
        "calls": calls,
        "active_minutes": round(active_ms / 60_000.0, 2),
        "api_minutes": round(totals["api_duration_ms"] / 60_000.0, 2),
        "totals": totals,
        "by_model": by_model,
        "tokens_per_turn": round(totals["total_tokens"] / turns, 1) if turns > 0 else None,
        "uncached_input_per_call": (
            round(totals["uncached_input_tokens"] / calls, 1) if calls > 0 else None
        ),
        "median_first_turn_input_tokens": guidance["median_first_turn_input_tokens"],
        "mean_first_turn_input_tokens": guidance["mean_first_turn_input_tokens"],
        "median_tool_token_count": guidance["median_tool_token_count"],
        "median_available_tool_count": guidance["median_available_tool_count"],
        "median_compaction_system_tokens": guidance["median_compaction_system_tokens"],
        "median_compaction_tool_def_tokens": guidance["median_compaction_tool_def_tokens"],
        "avg_guidance_ingested_tokens_per_session": round(ingested / n, 1) if n > 0 else None,
        "compactions_per_session": round(compactions / n, 3) if n > 0 else None,
        "rollovers_per_session": round(rollovers / n, 3) if n > 0 else None,
    }


def _pct_delta(before: float | None, after: float | None) -> float | None:
    if before is None or after is None or before == 0:
        return None
    return round(((after - before) / before) * 100.0, 2)


def build_report(
    analytics_dir: Path,
    *,
    since: str | None = None,
    until: str | None = None,
    machine: str | None = None,
    repository: str | None = None,
    compare_cutoff: str | None = None,
    rate_card: RateCard | None = None,
    outcomes_index: OutcomeIndex | None = None,
    eval_summary: dict[str, Any] | None = None,
    top: int = 10,
    min_turns: int = 0,
) -> dict[str, Any]:
    """Build a structured analytics report from compiled datasets.

    When ``since`` or ``until`` is supplied, multi-day sessions are projected to
    only their in-range ``by_day`` slices (usage, turns, active duration, and
    daily guidance ingestion) so out-of-range days never inflate totals. When
    ``rate_card`` is omitted, any pre-compiled pricing stored in
    ``rollups/sessions-index.json`` is preserved.
    """
    root = analytics_dir.expanduser().resolve()
    idx_path = root / "rollups" / "sessions-index.json"
    if not idx_path.is_file():
        raise FileNotFoundError(
            f"compiled analytics index not found: {idx_path} "
            "(run 'agent-logger analytics daily' first)"
        )
    index_data = json.loads(idx_path.read_text(encoding="utf-8"))
    raw_sessions = index_data.get("sessions") or []
    index_rate_card = index_data.get("rate_card")

    filtered: list[dict[str, Any]] = []
    filtered_lifetime: list[dict[str, Any]] = []
    window_scoped = bool(since or until)
    for raw_doc in raw_sessions:
        if machine and raw_doc.get("machine") != machine:
            continue
        if repository:
            repo_val = str(raw_doc.get("repository") or "").lower()
            if repository.lower() not in repo_val:
                continue
        doc = (
            slice_session_for_window(raw_doc, since=since, until=until)
            if window_scoped
            else raw_doc
        )
        if doc is None:
            continue
        if min_turns > 0:
            t_n = int((doc.get("turns") or {}).get("assistant_turns") or 0)
            if t_n < min_turns:
                continue
        filtered.append(doc)
        filtered_lifetime.append(raw_doc)

    wall_ms = sum(
        float((d.get("turns") or {}).get("wall_duration_ms") or 0.0) for d in filtered
    )
    active_ms = sum(
        float((d.get("turns") or {}).get("active_duration_ms") or 0.0) for d in filtered
    )
    api_ms = sum(
        float((d.get("turns") or {}).get("api_duration_ms") or 0.0) for d in filtered
    )
    tool_ms = sum(
        float((d.get("turns") or {}).get("tool_duration_ms") or 0.0) for d in filtered
    )
    total_turns = sum(int((d.get("turns") or {}).get("assistant_turns") or 0) for d in filtered)

    mmaps = [(d.get("usage") or {}).get("by_model") or {} for d in filtered]
    by_model, totals = aggregate_model_maps(
        mmaps, rate_card=rate_card, active_duration_ms=active_ms
    )

    by_machine_docs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for d in filtered:
        by_machine_docs[str(d.get("machine") or "unknown")].append(d)
    by_machine: dict[str, dict[str, Any]] = {}
    for mname in sorted(by_machine_docs):
        mdocs = by_machine_docs[mname]
        m_act = sum(
            float((x.get("turns") or {}).get("active_duration_ms") or 0.0) for x in mdocs
        )
        _, mtot = aggregate_model_maps(
            [(x.get("usage") or {}).get("by_model") or {} for x in mdocs],
            rate_card=rate_card,
            active_duration_ms=m_act,
        )
        by_machine[mname] = {
            "sessions": len(mdocs),
            "active_minutes": round(m_act / 60_000.0, 2),
            "totals": mtot,
        }

    by_repo_docs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for d in filtered:
        by_repo_docs[str(d.get("repository") or "unclassified")].append(d)
    by_repo: list[dict[str, Any]] = []
    for rname, rdocs in by_repo_docs.items():
        r_act = sum(
            float((x.get("turns") or {}).get("active_duration_ms") or 0.0) for x in rdocs
        )
        _, rtot = aggregate_model_maps(
            [(x.get("usage") or {}).get("by_model") or {} for x in rdocs],
            rate_card=rate_card,
            active_duration_ms=r_act,
        )
        by_repo.append({
            "repository": rname,
            "sessions": len(rdocs),
            "active_minutes": round(r_act / 60_000.0, 2),
            "totals": rtot,
        })
    by_repo.sort(
        key=lambda r: (
            -(r["totals"]["cost_usd"] if r["totals"]["cost_usd"] is not None else -1.0),
            -r["totals"]["total_nano_aiu"],
            -r["totals"]["total_tokens"],
        )
    )

    guidance = aggregate_guidance(filtered)
    tools = aggregate_tools(filtered)
    charters = aggregate_charters(filtered, rate_card=rate_card)
    behavior = aggregate_behavior(filtered_lifetime, rate_card=rate_card)
    outcomes = (
        aggregate_outcomes(filtered_lifetime, outcomes_index, rate_card=rate_card)
        if outcomes_index is not None
        else None
    )

    storage_counts: Counter[str] = Counter()
    codec_counts: Counter[str] = Counter()
    layout_counts: Counter[str] = Counter()
    venue_counts: Counter[str] = Counter()
    accounting_counts: Counter[str] = Counter()
    broken_journal_chains = 0
    rotated_sessions = 0
    unknown_journal_status = 0
    for d in filtered:
        raw_prov = d.get("provenance")
        prov: dict[str, Any] = raw_prov if isinstance(raw_prov, dict) else {}
        storage_counts[str(prov.get("storage_kind") or d.get("source_kind") or "unknown")] += 1
        codec_val = prov.get("archive_codec")
        if codec_val:
            codec_counts[str(codec_val)] += 1
        layout_counts[str(prov.get("source_layout") or "unknown")] += 1
        venue_counts[str(prov.get("venue_kind") or "unknown")] += 1
        accounting_counts[str(d.get("accounting_source") or "unknown")] += 1
        chain_complete = prov.get("journal_chain_complete")
        if chain_complete is None:
            unknown_journal_status += 1
        elif chain_complete is False:
            broken_journal_chains += 1
        if prov.get("journal_rotated") is True or int(prov.get("journal_segments") or 0) > 1:
            rotated_sessions += 1

    coverage = {
        "by_storage_kind": dict(sorted(storage_counts.items())),
        "by_archive_codec": dict(sorted(codec_counts.items())),
        "by_source_layout": dict(sorted(layout_counts.items())),
        "by_venue_kind": dict(sorted(venue_counts.items())),
        "by_accounting_source": dict(sorted(accounting_counts.items())),
        "rotated_sessions": rotated_sessions,
        "broken_journal_chains": broken_journal_chains,
        "unknown_journal_status": unknown_journal_status,
    }

    comparison: dict[str, Any] | None = None
    if compare_cutoff:
        cutoff_dt = parse_iso_timestamp(compare_cutoff)
        if cutoff_dt is None:
            raise ValueError(f"invalid --compare-cutoff ISO timestamp: {compare_cutoff!r}")
        before_docs: list[dict[str, Any]] = []
        after_docs: list[dict[str, Any]] = []
        for d in filtered:
            sdt = parse_iso_timestamp(d.get("started_at"))
            if sdt is None:
                continue
            if sdt < cutoff_dt:
                before_docs.append(d)
            else:
                after_docs.append(d)
        b_metrics = _cohort_metrics(before_docs, rate_card=rate_card)
        a_metrics = _cohort_metrics(after_docs, rate_card=rate_card)
        comparison = {
            "cutoff": cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "before": b_metrics,
            "after": a_metrics,
            "deltas_pct": {
                "median_first_turn_input_tokens": _pct_delta(
                    b_metrics["median_first_turn_input_tokens"],
                    a_metrics["median_first_turn_input_tokens"],
                ),
                "median_tool_token_count": _pct_delta(
                    b_metrics["median_tool_token_count"],
                    a_metrics["median_tool_token_count"],
                ),
                "median_available_tool_count": _pct_delta(
                    b_metrics["median_available_tool_count"],
                    a_metrics["median_available_tool_count"],
                ),
                "tokens_per_turn": _pct_delta(
                    b_metrics["tokens_per_turn"],
                    a_metrics["tokens_per_turn"],
                ),
                "uncached_input_per_call": _pct_delta(
                    b_metrics["uncached_input_per_call"],
                    a_metrics["uncached_input_per_call"],
                ),
                "aiu_per_api_minute": _pct_delta(
                    b_metrics["totals"]["aiu_per_api_minute"],
                    a_metrics["totals"]["aiu_per_api_minute"],
                ),
                "usd_per_api_minute": _pct_delta(
                    b_metrics["totals"]["usd_per_api_minute"],
                    a_metrics["totals"]["usd_per_api_minute"],
                ),
                "avg_guidance_ingested_tokens_per_session": _pct_delta(
                    b_metrics["avg_guidance_ingested_tokens_per_session"],
                    a_metrics["avg_guidance_ingested_tokens_per_session"],
                ),
            },
        }

    return {
        "schema": "agent-logger.analytics-report",
        "version": DAILY_SCHEMA_VERSION,
        "analytics_dir": str(root),
        "filters": {
            "since": since,
            "until": until,
            "machine": machine,
            "repository": repository,
            "compare_cutoff": compare_cutoff,
            "min_turns": min_turns,
        },
        "window_scoped_metrics": {
            "usage_and_active_time": "window-sliced" if window_scoped else "full-session",
            "guidance_ingestion": "window-sliced" if window_scoped else "full-session",
            "tools_and_subagents": "session-lifetime",
            "behavior": "session-lifetime",
        },
        "rate_card": rate_card.source_label if rate_card else index_rate_card,
        "session_count": len(filtered),
        "turns": total_turns,
        "time_breakdown": {
            "wall_minutes": round(wall_ms / 60_000.0, 2),
            "active_minutes": round(active_ms / 60_000.0, 2),
            "api_minutes": round(api_ms / 60_000.0, 2),
            "tool_minutes": round(tool_ms / 60_000.0, 2),
            "api_share_of_active": (
                round(min(1.0, api_ms / active_ms), 4) if active_ms > 0 else None
            ),
            "tool_share_of_active": (
                round(min(1.0, tool_ms / active_ms), 4) if active_ms > 0 else None
            ),
        },
        "totals": totals,
        "by_model": by_model,
        "by_machine": by_machine,
        "by_repository": by_repo[:top],
        "guidance": {
            **guidance,
            "top_skills": guidance["top_skills"][:top],
            "top_instruction_updates": guidance["top_instruction_updates"][:top],
            "top_guidance_files": guidance["top_guidance_files"][:top],
        },
        "tools": {
            **tools,
            "tools": tools["tools"][:top],
        },
        "top_charters": charters[:top],
        "behavior": behavior,
        "outcomes": outcomes,
        "eval_summary": eval_summary,
        "coverage": coverage,
        "comparison": comparison,
    }


def _fmt_int(value: Any) -> str:
    if value is None:
        return "n/a"
    return f"{round(float(value)):,}"


def _fmt_usd(value: Any) -> str:
    if value is None:
        return "unpriced"
    return f"${float(value):,.4f}" if float(value) < 1.0 else f"${float(value):,.2f}"


def _fmt_pct(value: Any) -> str:
    if value is None:
        return "n/a"
    return f"{float(value) * 100:.1f}%"


def _fmt_delta(value: Any) -> str:
    if value is None:
        return "n/a"
    v = float(value)
    sign = "+" if v > 0 else ""
    return f"{sign}{v:.1f}%"


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render a compiled report dict as concise Markdown tables."""
    lines: list[str] = []
    tot = report["totals"]
    tb = report["time_breakdown"]
    lines.append("# Agent Logger Fleet Usage & Guidance Analytics Report\n")
    lines.append(
        f"- **Sessions:** {report['session_count']:,} | **Turns:** {report['turns']:,} "
        f"| **API Calls:** {_fmt_int(tot['calls'])}"
    )
    lines.append(
        f"- **Tokens:** {_fmt_int(tot['total_tokens'])} "
        f"(uncached input: {_fmt_int(tot['uncached_input_tokens'])}, "
        f"cache read: {_fmt_int(tot['cache_read_tokens'])}, "
        f"cache write: {_fmt_int(tot['cache_write_tokens'])}, "
        f"output: {_fmt_int(tot['output_tokens'])})"
    )
    lines.append(
        f"- **Cache hit ratio:** {_fmt_pct(tot['cache_hit_ratio'])} "
        f"| **Total AIU:** {tot['total_aiu']:,.3f} "
        f"| **Cost:** {_fmt_usd(tot['cost_usd'])} ({tot['cost_source']})"
    )
    lines.append(
        f"- **Time:** active {tb['active_minutes']:,.1f}m | API {tb['api_minutes']:,.1f}m "
        f"| tools {tb['tool_minutes']:,.1f}m"
    )
    lines.append("")

    lines.append("## 1. Model Spend & Burn Rate\n")
    lines.append(
        "| Model | Calls | Total Tokens | Cache Hit | AIU | Cost | $/API-min | Tok/API-min |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    ranked_models = sorted(
        report["by_model"].items(),
        key=lambda kv: (
            -(kv[1]["cost_usd"] if kv[1]["cost_usd"] is not None else -1.0),
            -kv[1]["total_nano_aiu"],
            -kv[1]["total_tokens"],
        ),
    )
    for mname, md in ranked_models:
        lines.append(
            f"| `{mname}` | {_fmt_int(md['calls'])} | {_fmt_int(md['total_tokens'])} "
            f"| {_fmt_pct(md['cache_hit_ratio'])} | {md['total_aiu']:,.3f} "
            f"| {_fmt_usd(md['cost_usd'])} | {_fmt_usd(md['usd_per_api_minute'])} "
            f"| {_fmt_int(md['tokens_per_api_minute'])} |"
        )
    lines.append("")

    if report["by_machine"]:
        lines.append("## 2. Spend by Machine\n")
        lines.append("| Machine | Sessions | Active Min | Total Tokens | AIU | Cost |")
        lines.append("|---|---:|---:|---:|---:|---:|")
        for mname, mdata in report["by_machine"].items():
            mt = mdata["totals"]
            lines.append(
                f"| `{mname}` | {mdata['sessions']:,} | {mdata['active_minutes']:,.1f} "
                f"| {_fmt_int(mt['total_tokens'])} | {mt['total_aiu']:,.3f} "
                f"| {_fmt_usd(mt['cost_usd'])} |"
            )
        lines.append("")

    g = report["guidance"]
    lines.append("## 3. Guidance Footprint & Top Ingested Skills/Docs\n")
    lines.append(
        f"- **Median first-turn prompt tokens:** {_fmt_int(g['median_first_turn_input_tokens'])} "
        f"| **Median tool-definition tokens:** {_fmt_int(g['median_tool_token_count'])} "
        f"| **Median available tools:** {_fmt_int(g['median_available_tool_count'])}"
    )
    if g["top_skills"]:
        lines.append(
            "\n| Skill | Sessions | Invocations | Est. Ingested Tokens | Assoc. Session Tokens |"
        )
        lines.append("|---|---:|---:|---:|---:|")
        for s in g["top_skills"]:
            lines.append(
                f"| `{s['key']}` | {s['sessions']:,} | {s['invocations']:,} "
                f"| {_fmt_int(s['ingested_tokens_est'])} "
                f"| {_fmt_int(s['associated_session_tokens'])} |"
            )
    if g["top_guidance_files"]:
        lines.append("\n| Guidance Doc | Sessions | Reads | Est. Ingested Tokens |")
        lines.append("|---|---:|---:|---:|")
        for gf in g["top_guidance_files"]:
            lines.append(
                f"| `{gf['path']}` | {gf['sessions']:,} | {gf['reads']:,} "
                f"| {_fmt_int(gf['ingested_tokens_est'])} |"
            )
    lines.append("")

    if report["top_charters"]:
        lines.append("## 4. Costliest Charters (Worktrees & Sessions)\n")
        lines.append(
            "| Charter | Repo | Sessions | Turns | Active Min | Total Tokens"
            " | AIU | Cost | Stuck |"
        )
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|")
        for c in report["top_charters"]:
            ct = c["totals"]
            repo_str = ", ".join(c["repositories"][:2]) or "n/a"
            lines.append(
                f"| `{c['charter_id']}` | `{repo_str}` | {c['session_count']} "
                f"| {c['turns']:,} | {c['active_minutes']:,.1f} "
                f"| {_fmt_int(ct['total_tokens'])} | {ct['total_aiu']:,.3f} "
                f"| {_fmt_usd(ct['cost_usd'])} | {c['likely_stuck_sessions']} |"
            )
        lines.append("")

    t = report["tools"]
    if t["tools"]:
        lines.append("## 5. Tool Reliability & Result Volume\n")
        lines.append(
            "| Tool | Calls | Failures | Failure Rate | Median Session p95 (ms) | Result Tokens |"
        )
        lines.append("|---|---:|---:|---:|---:|---:|")
        for row in t["tools"]:
            p95 = f"{row['median_session_p95_ms']:,.0f}" if row["median_session_p95_ms"] else "n/a"
            lines.append(
                f"| `{row['tool']}` | {row['calls']:,} | {row['failures']:,} "
                f"| {_fmt_pct(row['failure_rate'])} | {p95} "
                f"| {_fmt_int(row['total_result_tokens'])} |"
            )
        lines.append("")

    comp = report.get("comparison")
    if comp:
        b = comp["before"]
        a = comp["after"]
        d = comp["deltas_pct"]
        lines.append(f"## 6. Before-vs-After Impact (Cutoff: `{comp['cutoff']}`)\n")
        lines.append("| Metric | Before | After | Delta |")
        lines.append("|---|---:|---:|---:|")
        lines.append(f"| Sessions | {b['sessions']:,} | {a['sessions']:,} | — |")
        lines.append(
            f"| Median first-turn prompt tokens | {_fmt_int(b['median_first_turn_input_tokens'])} "
            f"| {_fmt_int(a['median_first_turn_input_tokens'])} "
            f"| {_fmt_delta(d['median_first_turn_input_tokens'])} |"
        )
        lines.append(
            f"| Median tool-definition tokens | {_fmt_int(b['median_tool_token_count'])} "
            f"| {_fmt_int(a['median_tool_token_count'])} "
            f"| {_fmt_delta(d['median_tool_token_count'])} |"
        )
        lines.append(
            f"| Median available tools | {_fmt_int(b['median_available_tool_count'])} "
            f"| {_fmt_int(a['median_available_tool_count'])} "
            f"| {_fmt_delta(d['median_available_tool_count'])} |"
        )
        lines.append(
            f"| Tokens / turn | {_fmt_int(b['tokens_per_turn'])} "
            f"| {_fmt_int(a['tokens_per_turn'])} "
            f"| {_fmt_delta(d['tokens_per_turn'])} |"
        )
        lines.append(
            f"| Uncached input tokens / call | {_fmt_int(b['uncached_input_per_call'])} "
            f"| {_fmt_int(a['uncached_input_per_call'])} "
            f"| {_fmt_delta(d['uncached_input_per_call'])} |"
        )
        lines.append(
            f"| Avg guidance ingested tok / session "
            f"| {_fmt_int(b['avg_guidance_ingested_tokens_per_session'])} "
            f"| {_fmt_int(a['avg_guidance_ingested_tokens_per_session'])} "
            f"| {_fmt_delta(d['avg_guidance_ingested_tokens_per_session'])} |"
        )
        lines.append(
            f"| $/API-min | {_fmt_usd(b['totals']['usd_per_api_minute'])} "
            f"| {_fmt_usd(a['totals']['usd_per_api_minute'])} "
            f"| {_fmt_delta(d['usd_per_api_minute'])} |"
        )
        lines.append("")

    beh = report.get("behavior")
    if isinstance(beh, dict) and int(beh.get("sessions_with_behavior") or 0) > 0:
        cs = beh.get("cache_stability") or {}
        ms = beh.get("model_switches") or {}
        hi = beh.get("human_interruptions") or {}
        co = beh.get("code_output") or {}
        fr = beh.get("friction") or {}
        oc = beh.get("operator_cadence") or {}
        do = beh.get("dangling_obligations") or {}
        lines.append("## Behavioral Signals (v3)\n")
        lines.append(
            f"- **Cache stability:** {int(cs.get('cache_break_count') or 0):,} breaks "
            f"| est. wasted cache-write tokens: "
            f"{_fmt_int(cs.get('estimated_wasted_cache_write_tokens'))}"
        )
        lines.append(
            f"- **Model switches:** {int(ms.get('switch_count') or 0):,} model switches "
            f"({int(ms.get('sessions_with_switch') or 0):,} sessions), "
            f"{int(ms.get('effort_switch_count') or 0):,} effort switches"
        )
        lines.append(
            f"- **Human interruptions:** {int(hi.get('ask_user_count') or 0):,} `ask_user` "
            f"({int(hi.get('ask_user_in_autopilot_count') or 0):,} in autopilot), "
            f"{int(hi.get('operator_denial_count') or 0):,} denials"
        )
        lines.append(
            f"- **Code output:** {int(co.get('files_modified_count') or 0):,} files "
            f"(+{int(co.get('lines_added') or 0):,}/-{int(co.get('lines_removed') or 0):,}), "
            f"{int(co.get('zero_code_change_high_spend_sessions') or 0):,} "
            f"zero-code high-spend sessions"
        )
        lines.append(
            f"- **Friction:** {int(fr.get('warnings_total') or 0):,} warnings, "
            f"{int(fr.get('errors_total') or 0):,} errors, "
            f"{int(fr.get('sandbox_denial_count') or 0):,} sandbox / "
            f"{int(fr.get('permission_denial_count') or 0):,} permission denials, "
            f"{int(fr.get('shell_nonzero_exits') or 0):,}/{int(fr.get('shell_calls') or 0):,} "
            f"non-zero shells, {int(fr.get('refusal_pretag_count') or 0):,} refusal / "
            f"{int(fr.get('false_blocker_pretag_count') or 0):,} false-blocker pre-tags"
        )
        lines.append(
            f"- **Operator cadence:** {int(oc.get('human_message_count') or 0):,} human prompts "
            f"({int(oc.get('followup_steer_count') or 0):,} follow-ups, "
            f"{int(oc.get('mid_turn_steering_count') or 0):,} mid-turn steers, "
            f"{int(oc.get('short_interval_correction_bursts') or 0):,} correction bursts)"
        )
        lines.append(
            f"- **Dangling obligations:** {int(do.get('uncancelled_schedule_count') or 0):,} "
            f"uncancelled schedules, {int(do.get('failed_subagent_count') or 0):,} failed / "
            f"{int(do.get('orphaned_subagent_count') or 0):,} orphaned subagents, "
            f"{int(do.get('unstopped_async_shells') or 0):,} unstopped async shells, "
            f"{int(do.get('unclosed_tool_calls') or 0):,} unclosed tools, "
            f"{int(do.get('unclosed_turns') or 0):,} unclosed turns "
            f"({int(do.get('ended_mid_turn_sessions') or 0):,} ended mid-turn)"
        )
        lines.append("")

    outcomes = report.get("outcomes")
    if isinstance(outcomes, dict):
        lines.append("## External Outcomes (Joined)\n")
        lines.append(
            f"- **Linked sessions:** {int(outcomes.get('linked_sessions') or 0):,} / "
            f"{int(outcomes.get('total_sessions') or 0):,} "
            f"({_fmt_pct(outcomes.get('link_rate'))}) "
            f"| **Unlinked:** {int(outcomes.get('unlinked_sessions') or 0):,}"
        )
        lines.append(
            f"- **Pull requests:** {int(outcomes.get('unique_prs_merged') or 0):,} merged / "
            f"{int(outcomes.get('unique_prs_total') or 0):,} total "
            f"(merge rate: {_fmt_pct(outcomes.get('pr_merge_rate'))}, "
            f"$/merged PR: {_fmt_usd(outcomes.get('usd_per_merged_pr'))})"
        )
        lines.append(
            f"- **Worktrees:** {int(outcomes.get('worktrees_finalized') or 0):,} finalized / "
            f"{int(outcomes.get('worktrees_linked') or 0):,} linked "
            f"(finalize rate: {_fmt_pct(outcomes.get('worktree_finalize_rate'))}, "
            f"abandoned: {int(outcomes.get('worktrees_abandoned') or 0):,}, "
            f"unsettled claims: {int(outcomes.get('total_unsettled_claims') or 0):,})"
        )
        lines.append("")

    ev = report.get("eval_summary")
    if isinstance(ev, dict):
        raw_agg = ev.get("aggregates")
        agg: dict[str, Any] = raw_agg if isinstance(raw_agg, dict) else {}
        raw_ov = agg.get("overall")
        ov: dict[str, Any] = raw_ov if isinstance(raw_ov, dict) else {}
        lines.append("## Tiered Evaluation Summary\n")
        lines.append(
            f"- **Evaluated sessions:** {int(agg.get('evaluated_sessions') or 0):,} "
            f"| **Achieved:** {_fmt_pct(ov.get('achieved_rate'))} "
            f"| **Efficient:** {_fmt_pct(ov.get('efficient_rate'))} "
            f"| **Stuck:** {_fmt_pct(ov.get('stuck_rate'))} "
            f"| **Refusal/over-caution:** {_fmt_pct(ov.get('refusal_or_overcaution_rate'))}"
        )
        findings = ev.get("synthesis_findings")
        if isinstance(findings, dict) and findings.get("executive_verdict"):
            lines.append(f"- **Verdict:** {findings['executive_verdict']}")
        lines.append("")

    cov = report.get("coverage")
    if isinstance(cov, dict) and report["session_count"] > 0:
        storage_bits = ", ".join(
            f"{k}={v:,}" for k, v in (cov.get("by_storage_kind") or {}).items()
        )
        codec_bits = ", ".join(
            f"{k}={v:,}" for k, v in (cov.get("by_archive_codec") or {}).items()
        )
        layout_bits = ", ".join(
            f"{k}={v:,}" for k, v in (cov.get("by_source_layout") or {}).items()
        )
        venue_bits = ", ".join(
            f"{k}={v:,}" for k, v in (cov.get("by_venue_kind") or {}).items()
        )
        acct_bits = ", ".join(
            f"{k}={v:,}" for k, v in (cov.get("by_accounting_source") or {}).items()
        )
        lines.append("## Corpus Coverage & Provenance\n")
        if storage_bits:
            lines.append(f"- **Storage:** {storage_bits}")
        if codec_bits:
            lines.append(f"- **Archive codecs:** {codec_bits}")
        if layout_bits:
            lines.append(f"- **Source layouts:** {layout_bits}")
        if venue_bits:
            lines.append(f"- **Venues:** {venue_bits}")
        if acct_bits:
            lines.append(f"- **Accounting sources:** {acct_bits}")
        lines.append(
            f"- **Rotated journals:** {int(cov.get('rotated_sessions') or 0):,} "
            f"| **Broken journal chains:** {int(cov.get('broken_journal_chains') or 0):,} "
            f"| **Unknown journal status:** {int(cov.get('unknown_journal_status') or 0):,}"
        )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"
