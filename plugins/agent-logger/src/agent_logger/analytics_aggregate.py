"""Shared usage, guidance, tool, charter, and date-window aggregators."""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from typing import Any

from agent_logger.analytics_pricing import RateCard, UsageBucket


def aggregate_model_maps(
    model_maps: list[dict[str, dict[str, Any]]],
    *,
    rate_card: RateCard | None,
    active_duration_ms: float = 0.0,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Aggregate per-model usage maps, applying *rate_card* or preserving pre-priced costs."""
    buckets: dict[str, UsageBucket] = defaultdict(UsageBucket)
    preserved_cost: dict[str, float] = defaultdict(float)
    preserved_priced_tokens: dict[str, int] = defaultdict(int)
    preserved_all_priced: dict[str, bool] = {}

    for mmap in model_maps:
        for model, mdata in mmap.items():
            u_in = int(mdata.get("uncached_input_tokens") or 0)
            c_r = int(mdata.get("cache_read_tokens") or 0)
            c_w = int(mdata.get("cache_write_tokens") or 0)
            out_t = int(mdata.get("output_tokens") or 0)
            entry_tokens = u_in + c_r + c_w + out_t
            buckets[model].add(
                uncached_input=u_in,
                input_total=int(mdata.get("input_tokens_total") or 0),
                cache_read=c_r,
                cache_write=c_w,
                output=out_t,
                reasoning=int(mdata.get("reasoning_tokens") or 0),
                nano_aiu=int(mdata.get("total_nano_aiu") or 0),
                multiplier=float(mdata.get("request_multiplier") or 0.0),
                duration_ms=float(mdata.get("api_duration_ms") or 0.0),
                calls=int(mdata.get("calls") or 0),
            )
            buckets[model].subagent_calls += int(mdata.get("subagent_calls") or 0)
            cval = mdata.get("cost_usd")
            if isinstance(cval, (int, float)):
                preserved_cost[model] += float(cval)
                preserved_priced_tokens[model] += entry_tokens
                preserved_all_priced.setdefault(model, True)
            else:
                preserved_all_priced[model] = False

    by_model: dict[str, dict[str, Any]] = {}
    grand = UsageBucket()
    priced_cost = 0.0
    priced_tokens = 0
    unpriced_models: list[str] = []
    eff_active = active_duration_ms or None

    for model in sorted(buckets):
        b = buckets[model]
        md = b.to_dict(model, rate_card=rate_card, active_duration_ms=eff_active)
        if rate_card is None and preserved_priced_tokens.get(model, 0) > 0:
            cost_val = round(preserved_cost[model], 6)
            complete_m = preserved_all_priced.get(model, False)
            md["cost_usd"] = cost_val
            md["cost_source"] = "preserved-rate-card" if complete_m else "preserved-partial"
            api_min = b.api_duration_ms / 60_000.0
            eff_ms = active_duration_ms if active_duration_ms > 0 else b.api_duration_ms
            act_min = eff_ms / 60_000.0
            md["usd_per_api_minute"] = round(cost_val / api_min, 6) if api_min > 0 else None
            md["usd_per_active_minute"] = round(cost_val / act_min, 6) if act_min > 0 else None
        by_model[model] = md
        grand.add(
            uncached_input=b.uncached_input_tokens,
            input_total=b.input_tokens_total,
            cache_read=b.cache_read_tokens,
            cache_write=b.cache_write_tokens,
            output=b.output_tokens,
            reasoning=b.reasoning_tokens,
            nano_aiu=b.total_nano_aiu,
            multiplier=b.request_multiplier,
            duration_ms=b.api_duration_ms,
            calls=b.calls,
        )
        grand.subagent_calls += b.subagent_calls
        if md["cost_usd"] is not None:
            priced_cost += md["cost_usd"]
            if rate_card is not None or preserved_all_priced.get(model, False):
                priced_tokens += md["total_tokens"]
            else:
                priced_tokens += preserved_priced_tokens.get(model, 0)
                unpriced_models.append(model)
        else:
            unpriced_models.append(model)

    totals = grand.to_dict(None, active_duration_ms=active_duration_ms or None)
    has_pricing = rate_card is not None or priced_tokens > 0
    if has_pricing and by_model and not unpriced_models:
        totals["cost_usd"] = round(priced_cost, 6)
        totals["cost_source"] = (
            "rate-card-complete" if rate_card is not None else "preserved-complete"
        )
    elif has_pricing and priced_tokens > 0:
        totals["cost_usd"] = round(priced_cost, 6)
        totals["cost_source"] = (
            "rate-card-partial" if rate_card is not None else "preserved-partial"
        )
    else:
        totals["cost_usd"] = None
        totals["cost_source"] = "unpriced"

    api_min = grand.api_duration_ms / 60_000.0
    act_min = active_duration_ms / 60_000.0
    if totals["cost_usd"] is not None:
        totals["usd_per_api_minute"] = (
            round(totals["cost_usd"] / api_min, 6) if api_min > 0 else None
        )
        totals["usd_per_active_minute"] = (
            round(totals["cost_usd"] / act_min, 6)
            if act_min > 0
            else totals["usd_per_api_minute"]
        )
    totals["priced_token_ratio"] = (
        round(priced_tokens / totals["total_tokens"], 4)
        if totals["total_tokens"] > 0 and has_pricing
        else None
    )
    totals["unpriced_models"] = unpriced_models
    totals["currency"] = "USD" if has_pricing else None
    return by_model, totals


def aggregate_guidance(
    session_docs: list[dict[str, Any]],
    *,
    day_guidance_overrides: list[tuple[dict[str, Any], int]] | None = None,
) -> dict[str, Any]:
    """Aggregate session baseline footprints and (optionally day-scoped) ingestion."""
    first_inputs: list[float] = []
    tool_tok_medians: list[float] = []
    avail_tools: list[float] = []
    sys_tokens: list[float] = []
    tdef_tokens: list[float] = []

    for doc in session_docs:
        g = doc.get("guidance") or {}
        if isinstance(g.get("first_turn_input_tokens"), (int, float)):
            first_inputs.append(float(g["first_turn_input_tokens"]))
        ttc = (g.get("tool_token_count") or {}).get("median")
        if isinstance(ttc, (int, float)):
            tool_tok_medians.append(float(ttc))
        atc = (g.get("available_tool_count") or {}).get("median")
        if isinstance(atc, (int, float)):
            avail_tools.append(float(atc))
        if isinstance(g.get("compaction_system_tokens_median"), (int, float)):
            sys_tokens.append(float(g["compaction_system_tokens_median"]))
        if isinstance(g.get("compaction_tool_def_tokens_median"), (int, float)):
            tdef_tokens.append(float(g["compaction_tool_def_tokens_median"]))

    ingestion_pairs: list[tuple[dict[str, Any], int]] = (
        day_guidance_overrides
        if day_guidance_overrides is not None
        else [
            (
                doc.get("guidance") or {},
                int((doc.get("usage") or {}).get("totals", {}).get("total_tokens") or 0),
            )
            for doc in session_docs
        ]
    )

    skills_agg: dict[str, dict[str, Any]] = {}
    inst_agg: dict[str, dict[str, Any]] = {}
    files_agg: dict[str, dict[str, Any]] = {}

    for g_src, assoc_tokens in ingestion_pairs:
        for s in g_src.get("skills_invoked") or []:
            key = f"{s['plugin']}:{s['skill']}" if s.get("plugin") else str(s.get("skill"))
            row = skills_agg.setdefault(
                key,
                {
                    "key": key,
                    "skill": s.get("skill"),
                    "plugin": s.get("plugin"),
                    "sessions": 0,
                    "invocations": 0,
                    "ingested_tokens_est": 0,
                    "associated_session_tokens": 0,
                },
            )
            row["sessions"] += 1
            row["invocations"] += int(s.get("invocations") or 0)
            row["ingested_tokens_est"] += int(s.get("est_tokens") or 0)
            row["associated_session_tokens"] += assoc_tokens

        for iu in g_src.get("instruction_updates") or []:
            name = str(iu.get("name") or "unnamed")
            row = inst_agg.setdefault(
                name,
                {
                    "name": name,
                    "authority": iu.get("authority"),
                    "sessions": 0,
                    "updates": 0,
                    "ingested_tokens_est": 0,
                },
            )
            row["sessions"] += 1
            row["updates"] += int(iu.get("count") or 0)
            row["ingested_tokens_est"] += int(iu.get("est_tokens") or 0)

        for gf in g_src.get("guidance_files_read") or []:
            path = str(gf.get("path") or "unknown")
            row = files_agg.setdefault(
                path,
                {
                    "path": path,
                    "sessions": 0,
                    "reads": 0,
                    "ingested_tokens_est": 0,
                    "associated_session_tokens": 0,
                },
            )
            row["sessions"] += 1
            row["reads"] += int(gf.get("reads") or 0)
            row["ingested_tokens_est"] += int(gf.get("est_tokens") or 0)
            row["associated_session_tokens"] += assoc_tokens

    return {
        "session_count": len(session_docs),
        "ingestion_scope": (
            "day-scoped" if day_guidance_overrides is not None else "window-scoped"
        ),
        "median_first_turn_input_tokens": (
            round(statistics.median(first_inputs), 1) if first_inputs else None
        ),
        "mean_first_turn_input_tokens": (
            round(statistics.mean(first_inputs), 1) if first_inputs else None
        ),
        "median_tool_token_count": (
            round(statistics.median(tool_tok_medians), 1) if tool_tok_medians else None
        ),
        "median_available_tool_count": (
            round(statistics.median(avail_tools), 1) if avail_tools else None
        ),
        "median_compaction_system_tokens": (
            round(statistics.median(sys_tokens), 1) if sys_tokens else None
        ),
        "median_compaction_tool_def_tokens": (
            round(statistics.median(tdef_tokens), 1) if tdef_tokens else None
        ),
        "top_skills": sorted(
            skills_agg.values(),
            key=lambda x: (-x["ingested_tokens_est"], -x["invocations"], x["key"]),
        ),
        "top_instruction_updates": sorted(
            inst_agg.values(),
            key=lambda x: (-x["ingested_tokens_est"], -x["updates"], x["name"]),
        ),
        "top_guidance_files": sorted(
            files_agg.values(),
            key=lambda x: (-x["ingested_tokens_est"], -x["reads"], x["path"]),
        ),
    }


def aggregate_tools(session_docs: list[dict[str, Any]]) -> dict[str, Any]:
    by_tool: dict[str, dict[str, Any]] = {}
    total_calls = total_failures = total_rtok = 0
    total_dur = 0.0

    for doc in session_docs:
        for tname, tdata in ((doc.get("tools") or {}).get("by_tool") or {}).items():
            calls = int(tdata.get("calls") or 0)
            fails = int(tdata.get("failures") or 0)
            dur = float(tdata.get("total_duration_ms") or 0.0)
            rtok = int(tdata.get("total_result_tokens") or 0)
            total_calls += calls
            total_failures += fails
            total_dur += dur
            total_rtok += rtok
            row = by_tool.setdefault(
                tname,
                {
                    "tool": tname,
                    "calls": 0,
                    "failures": 0,
                    "total_duration_ms": 0.0,
                    "total_result_tokens": 0,
                    "max_consecutive_failures": 0,
                    "p95_samples": [],
                    "errors": Counter(),
                },
            )
            row["calls"] += calls
            row["failures"] += fails
            row["total_duration_ms"] += dur
            row["total_result_tokens"] += rtok
            row["max_consecutive_failures"] = max(
                row["max_consecutive_failures"], int(tdata.get("max_consecutive_failures") or 0)
            )
            if isinstance(tdata.get("p95_duration_ms"), (int, float)):
                row["p95_samples"].append(float(tdata["p95_duration_ms"]))
            for err in tdata.get("top_errors") or []:
                if isinstance(err, dict) and err.get("signature"):
                    row["errors"][str(err["signature"])] += int(err.get("count") or 0)

    ranked = []
    for row in by_tool.values():
        c, f, p95s = row["calls"], row["failures"], row["p95_samples"]
        ranked.append({
            "tool": row["tool"],
            "calls": c,
            "failures": f,
            "failure_rate": round(f / c, 4) if c > 0 else 0.0,
            "total_duration_ms": round(row["total_duration_ms"], 2),
            "median_session_p95_ms": round(statistics.median(p95s), 2) if p95s else None,
            "total_result_tokens": row["total_result_tokens"],
            "max_consecutive_failures": row["max_consecutive_failures"],
            "top_errors": [
                {"signature": sig, "count": cnt}
                for sig, cnt in row["errors"].most_common(3)
            ],
        })
    ranked.sort(key=lambda x: (-x["calls"], -x["failures"], x["tool"]))
    return {
        "total_calls": total_calls,
        "total_failures": total_failures,
        "failure_rate": round(total_failures / total_calls, 4) if total_calls > 0 else 0.0,
        "total_duration_ms": round(total_dur, 2),
        "total_result_tokens": total_rtok,
        "tools": ranked,
    }


def aggregate_charters(
    session_docs: list[dict[str, Any]], *, rate_card: RateCard | None
) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for doc in session_docs:
        grouped[str(doc.get("worktree_id") or doc.get("session_id") or "unknown")].append(doc)

    charters: list[dict[str, Any]] = []
    for key, docs in grouped.items():
        mmaps = [(d.get("usage") or {}).get("by_model") or {} for d in docs]
        active_ms = sum(
            float((d.get("turns") or {}).get("active_duration_ms") or 0.0) for d in docs
        )
        api_ms = sum(float((d.get("turns") or {}).get("api_duration_ms") or 0.0) for d in docs)
        wall_ms = sum(float((d.get("turns") or {}).get("wall_duration_ms") or 0.0) for d in docs)
        tool_ms = sum(float((d.get("turns") or {}).get("tool_duration_ms") or 0.0) for d in docs)
        turns_n = sum(int((d.get("turns") or {}).get("assistant_turns") or 0) for d in docs)
        sub_n = sum(int((d.get("subagents") or {}).get("started") or 0) for d in docs)
        stuck_n = sum(1 for d in docs if (d.get("health") or {}).get("likely_stuck"))
        compactions_n = sum(int((d.get("health") or {}).get("compactions") or 0) for d in docs)
        rollovers_n = sum(
            int((d.get("health") or {}).get("context_rollovers") or 0) for d in docs
        )
        by_model, totals = aggregate_model_maps(
            mmaps, rate_card=rate_card, active_duration_ms=active_ms
        )
        starts = [str(d["started_at"]) for d in docs if d.get("started_at")]
        ends = [str(d["ended_at"]) for d in docs if d.get("ended_at")]
        charters.append({
            "charter_id": key,
            "kind": "worktree" if docs[0].get("worktree_id") else "session",
            "session_ids": sorted(str(d.get("session_id")) for d in docs),
            "session_count": len(docs),
            "machines": sorted({str(d.get("machine") or "unknown") for d in docs}),
            "repositories": sorted({str(d["repository"]) for d in docs if d.get("repository")}),
            "started_at": min(starts) if starts else None,
            "ended_at": max(ends) if ends else None,
            "turns": turns_n,
            "active_minutes": round(active_ms / 60_000.0, 2),
            "api_minutes": round(api_ms / 60_000.0, 2),
            "tool_minutes": round(tool_ms / 60_000.0, 2),
            "wall_minutes": round(wall_ms / 60_000.0, 2),
            "subagents_started": sub_n,
            "compactions": compactions_n,
            "context_rollovers": rollovers_n,
            "likely_stuck_sessions": stuck_n,
            "totals": totals,
            "by_model": by_model,
        })

    charters.sort(
        key=lambda c: (
            -(c["totals"]["cost_usd"] if c["totals"]["cost_usd"] is not None else -1.0),
            -c["totals"]["total_nano_aiu"],
            -c["totals"]["total_tokens"],
            c["charter_id"],
        )
    )
    return charters


def slice_session_for_window(
    doc: dict[str, Any], *, since: str | None = None, until: str | None = None
) -> dict[str, Any] | None:
    """Project a session onto only the ``by_day`` slices inside ``[since, until]``."""
    if not since and not until:
        return doc
    by_day = doc.get("by_day") or {}
    matched = {
        day: dslice
        for day, dslice in by_day.items()
        if day != "unknown"
        and (not since or day >= since)
        and (not until or day <= until)
    }
    if not matched:
        return None
    if len(matched) == len([d for d in by_day if d != "unknown"]):
        return doc

    active_ms = sum(float(s.get("active_duration_ms") or 0.0) for s in matched.values())
    turns_n = sum(int(s.get("turns") or 0) for s in matched.values())
    by_model, totals = aggregate_model_maps(
        [s.get("by_model") or {} for s in matched.values()],
        rate_card=None,
        active_duration_ms=active_ms,
    )

    inst_m: dict[str, dict[str, Any]] = {}
    skill_m: dict[str, dict[str, Any]] = {}
    file_m: dict[str, dict[str, Any]] = {}
    for s in matched.values():
        dg = s.get("guidance") or {}
        for iu in dg.get("instruction_updates") or []:
            k = str(iu.get("name") or "unnamed")
            row = inst_m.setdefault(
                k, {**iu, "count": 0, "total_chars": 0, "est_tokens": 0}
            )
            row["count"] += int(iu.get("count") or 0)
            row["total_chars"] += int(iu.get("total_chars") or 0)
            row["est_tokens"] += int(iu.get("est_tokens") or 0)
        for sk in dg.get("skills_invoked") or []:
            plug = sk.get("plugin")
            k = f"{plug}:{sk.get('skill')}" if plug else str(sk.get("skill"))
            row = skill_m.setdefault(
                k, {**sk, "invocations": 0, "total_chars": 0, "est_tokens": 0}
            )
            row["invocations"] += int(sk.get("invocations") or 0)
            row["total_chars"] += int(sk.get("total_chars") or 0)
            row["est_tokens"] += int(sk.get("est_tokens") or 0)
        for gf in dg.get("guidance_files_read") or []:
            k = str(gf.get("path") or "unknown")
            row = file_m.setdefault(k, {"path": k, "reads": 0, "est_tokens": 0})
            row["reads"] += int(gf.get("reads") or 0)
            row["est_tokens"] += int(gf.get("est_tokens") or 0)

    base_guidance = dict(doc.get("guidance") or {})
    base_guidance["instruction_updates"] = list(inst_m.values())
    base_guidance["skills_invoked"] = list(skill_m.values())
    base_guidance["guidance_files_read"] = list(file_m.values())
    base_guidance["total_guidance_ingested_tokens_est"] = (
        sum(x["est_tokens"] for x in inst_m.values())
        + sum(x["est_tokens"] for x in skill_m.values())
        + sum(x["est_tokens"] for x in file_m.values())
    )

    projected = dict(doc)
    projected["by_day"] = matched
    projected["usage"] = {"totals": totals, "by_model": by_model}
    projected["turns"] = {
        **(doc.get("turns") or {}),
        "assistant_turns": turns_n,
        "active_duration_ms": round(active_ms, 2),
        "api_duration_ms": totals["api_duration_ms"],
    }
    projected["guidance"] = base_guidance
    return projected
