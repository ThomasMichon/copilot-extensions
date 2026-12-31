"""Stage-2 programmatic aggregation and top-tier cross-session synthesis runner.

Aggregates Stage-0 cohort telemetry + Stage-1 validated rubric results into a
compact, complexity-controlled synthesis bundle (with bounded exemplar packets)
and optionally invokes a configurable top-tier reasoning model to produce the
final structured & Markdown evaluation report.
"""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_logger.analytics_eval_cohort import compute_packet_sha256
from agent_logger.analytics_eval_rubric import (
    DEFAULT_STAGE1_COMMAND,
    extract_json_object,
    invoke_headless_command,
)

EVAL_SYNTHESIS_SCHEMA = "agent-logger.eval-synthesis"
EVAL_SYNTHESIS_VERSION = 1

SynthesisEvaluatorFn = Callable[[str, dict[str, Any]], str]


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(
        path, json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    )


def _median_or_none(values: list[float]) -> float | None:
    if not values:
        return None
    return round(float(statistics.median(values)), 4)


def _rate(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    return round(num / den, 4)


def _summarize_group(
    entries: list[tuple[dict[str, Any], dict[str, Any]]],
) -> dict[str, Any]:
    n = len(entries)
    achieved = sum(1 for _, r in entries if r.get("outcome") == "achieved")
    efficient = sum(1 for _, r in entries if r.get("efficiency_verdict") == "efficient")
    wasteful = sum(1 for _, r in entries if r.get("efficiency_verdict") == "wasteful")
    stuck = sum(
        1
        for _, r in entries
        if str((r.get("stuck_loop") or {}).get("type") or "none") != "none"
    )
    refusal = sum(
        1
        for _, r in entries
        if str((r.get("refusal_or_overcaution") or {}).get("type") or "none") != "none"
    )
    tokens = [float(c.get("total_tokens") or 0) for c, _ in entries]
    costs = [float(c["cost_usd"]) for c, _ in entries if c.get("cost_usd") is not None]
    total_cost = round(sum(costs), 4) if costs and len(costs) == n else None

    return {
        "sessions": n,
        "achieved_count": achieved,
        "achieved_rate": _rate(achieved, n),
        "efficient_rate": _rate(efficient, n),
        "wasteful_rate": _rate(wasteful, n),
        "stuck_rate": _rate(stuck, n),
        "refusal_or_overcaution_rate": _rate(refusal, n),
        "median_tokens": _median_or_none(tokens),
        "median_cost_usd": _median_or_none(costs),
        "total_cost_usd": total_cost,
        "cost_per_achieved_task": (
            round(total_cost / achieved, 4)
            if total_cost is not None and achieved > 0
            else None
        ),
    }


def _index_packets_dir(packets_dir: Path) -> dict[tuple[str | None, str], Path]:
    """Index packet files from ``packets-manifest.json`` (preferred) or directory scan."""
    root = packets_dir.expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"packets directory not found: {root}")

    by_key: dict[tuple[str | None, str], Path] = {}
    sid_counts: Counter[str] = Counter()
    manifest_path = root / "packets-manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for entry in manifest.get("packets") or []:
            sid = str(entry.get("session_id") or "").strip()
            rel = entry.get("packet_file")
            if not sid or not isinstance(rel, str) or not rel.strip():
                raise ValueError(f"invalid packet manifest entry in {manifest_path}: {entry!r}")
            p = root / rel
            if not p.is_file():
                raise FileNotFoundError(f"manifest-listed packet file not found: {p}")
            mach = str(entry.get("machine") or "").strip() or None
            if mach:
                by_key[(mach, sid)] = p
            sid_counts[sid] += 1
            if sid_counts[sid] == 1:
                by_key[(None, sid)] = p
            else:
                by_key.pop((None, sid), None)
        return by_key

    sub = root / "packets"
    scan_dir = sub if sub.is_dir() else root
    for p in sorted(scan_dir.glob("*.json")):
        if p.name == "packets-manifest.json":
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(doc, dict) or not doc.get("session_id"):
            continue
        sid = str(doc["session_id"])
        mach = str(doc.get("machine") or "").strip() or None
        if mach:
            by_key[(mach, sid)] = p
        sid_counts[sid] += 1
        if sid_counts[sid] == 1:
            by_key[(None, sid)] = p
        else:
            by_key.pop((None, sid), None)
    return by_key


def _resolve_verified_packet(
    packet_index: dict[tuple[str | None, str], Path],
    *,
    session_id: str,
    machine: str | None,
    expected_sha256: str | None,
) -> dict[str, Any]:
    """Load the manifest/index-selected packet for ``(machine, session_id)`` and verify hash."""
    pkt_path: Path | None
    if machine:
        pkt_path = packet_index.get((machine, session_id))
        if pkt_path is None:
            cand = packet_index.get((None, session_id))
            if cand is not None:
                pkt_path = cand
    else:
        pkt_path = packet_index.get((None, session_id))
    if pkt_path is None or not pkt_path.is_file():
        raise FileNotFoundError(
            f"evaluated packet not found for ({machine!r}, {session_id!r})"
        )
    pkt = json.loads(pkt_path.read_text(encoding="utf-8"))
    if not isinstance(pkt, dict):
        raise ValueError(f"packet {pkt_path.name} must be a JSON object")
    if machine and pkt.get("machine") and str(pkt["machine"]) != machine:
        raise ValueError(
            f"packet {pkt_path.name} belongs to machine {pkt['machine']!r}, expected {machine!r}"
        )
    recomputed = compute_packet_sha256(pkt)
    if expected_sha256 and recomputed != expected_sha256:
        raise ValueError(
            f"packet hash mismatch for {session_id!r}: rubric bound to "
            f"{expected_sha256[:12]}, current packet is {recomputed[:12]}"
        )
    return pkt


def _select_exemplars(
    joined: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    verified_packets: dict[tuple[str | None, str], dict[str, Any]],
    max_per_mode: int,
    max_chars: int,
) -> dict[str, list[dict[str, Any]]]:
    if max_per_mode <= 0:
        return {}

    def _load_excerpt(sid: str, machine: str | None) -> str:
        pkt = verified_packets.get((machine, sid)) or verified_packets.get((None, sid))
        if pkt is None:
            return ""
        md = str(pkt.get("transcript_markdown") or "")
        if len(md) > max_chars:
            return md[:max_chars] + "\n... [exemplar truncated]"
        return md

    buckets: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {
        "stuck_loop": [],
        "refusal_or_overcaution": [],
        "wasteful": [],
        "dangling_loose_ends": [],
    }
    for cohort_item, rubric in joined:
        if str((rubric.get("stuck_loop") or {}).get("type") or "none") != "none":
            buckets["stuck_loop"].append((cohort_item, rubric))
        if str((rubric.get("refusal_or_overcaution") or {}).get("type") or "none") != "none":
            buckets["refusal_or_overcaution"].append((cohort_item, rubric))
        if rubric.get("efficiency_verdict") == "wasteful":
            buckets["wasteful"].append((cohort_item, rubric))
        if rubric.get("dangling_loose_ends"):
            buckets["dangling_loose_ends"].append((cohort_item, rubric))

    out: dict[str, list[dict[str, Any]]] = {}
    for mode, items in buckets.items():
        items.sort(
            key=lambda pair: (
                -int(pair[0].get("total_tokens") or 0),
                str(pair[0].get("session_id") or ""),
            )
        )
        chosen: list[dict[str, Any]] = []
        for cohort_item, rubric in items[:max_per_mode]:
            sid = str(cohort_item.get("session_id") or rubric.get("session_id") or "")
            mach = str(cohort_item.get("machine") or rubric.get("machine") or "") or None
            chosen.append({
                "session_id": sid,
                "machine": mach,
                "primary_model": cohort_item.get("primary_model"),
                "complexity": rubric.get("complexity"),
                "outcome": rubric.get("outcome"),
                "efficiency_verdict": rubric.get("efficiency_verdict"),
                "primary_waste_driver": rubric.get("primary_waste_driver"),
                "stuck_loop": rubric.get("stuck_loop"),
                "refusal_or_overcaution": rubric.get("refusal_or_overcaution"),
                "dangling_loose_ends": rubric.get("dangling_loose_ends"),
                "transcript_excerpt": _load_excerpt(sid, mach),
            })
        if chosen:
            out[mode] = chosen
    return out


def build_stage2_bundle(
    cohort: dict[str, Any],
    stage1_results: list[dict[str, Any]],
    *,
    packets_dir: Path | None = None,
    analytics_report: dict[str, Any] | None = None,
    max_exemplars_per_mode: int = 3,
    max_exemplar_chars: int = 4_000,
) -> dict[str, Any]:
    """Aggregate Stage-0 cohort data and Stage-1 rubrics into a Stage-2 bundle."""
    packet_index = _index_packets_dir(packets_dir) if packets_dir is not None else None
    verified_packets: dict[tuple[str | None, str], dict[str, Any]] = {}

    cohort_by_machine_sid: dict[tuple[str, str], dict[str, Any]] = {}
    cohort_by_sid_list: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in cohort.get("selected") or []:
        if isinstance(item, dict) and item.get("session_id"):
            sid_c = str(item["session_id"])
            mach_c = str(item.get("machine") or "unknown").strip() or "unknown"
            cohort_by_machine_sid[(mach_c, sid_c)] = item
            cohort_by_sid_list[sid_c].append(item)

    joined: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for rubric in stage1_results:
        if not isinstance(rubric, dict) or not rubric.get("session_id"):
            raise ValueError("stage1 result entry must be an object with 'session_id'")
        sid = str(rubric["session_id"])
        mach_r = str(rubric.get("machine") or "").strip()
        citem: dict[str, Any] | None = None
        if mach_r:
            # Explicit machine must match exactly — never substitute another host's telemetry.
            citem = cohort_by_machine_sid.get((mach_r, sid))
            if citem is None:
                raise ValueError(
                    f"stage1 result ({mach_r!r}, {sid!r}) is not present in the supplied cohort"
                )
        else:
            matches = cohort_by_sid_list.get(sid) or []
            if len(matches) == 1:
                citem = matches[0]
            elif len(matches) > 1:
                raise ValueError(
                    f"ambiguous stage1 result session_id {sid!r}: matches multiple machines "
                    "in cohort; include 'machine' on rubric result"
                )
        if citem is None:
            raise ValueError(
                f"stage1 result session_id {sid!r} is not present in the supplied cohort"
            )
        effective_item = dict(citem)
        if packet_index is not None:
            eff_mach = mach_r or str(citem.get("machine") or "") or None
            pkt = _resolve_verified_packet(
                packet_index,
                session_id=sid,
                machine=eff_mach,
                expected_sha256=str(rubric.get("packet_sha256") or "") or None,
            )
            verified_packets[(eff_mach, sid)] = pkt
            asum = pkt.get("analytics_summary") or {}
            utot = asum.get("usage_totals") or {}
            effective_item["total_tokens"] = int(utot.get("total_tokens") or 0)
            effective_item["cost_usd"] = (
                None if utot.get("unpriced_models") else utot.get("cost_usd")
            )
            if pkt.get("primary_model"):
                effective_item["primary_model"] = pkt["primary_model"]
            if pkt.get("time_bucket"):
                effective_item["time_bucket"] = pkt["time_bucket"]
        joined.append((effective_item, rubric))

    # 1. Complexity-controlled per-model efficiency
    by_model_groups: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    by_model_comp: dict[str, dict[str, list[tuple[dict[str, Any], dict[str, Any]]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    by_task_class: Counter[str] = Counter()
    by_outcome: Counter[str] = Counter()
    by_efficiency: Counter[str] = Counter()

    pitfalls_overall: Counter[str] = Counter()
    pitfalls_by_model: dict[str, Counter[str]] = defaultdict(Counter)
    waste_by_model: dict[str, Counter[str]] = defaultdict(Counter)

    refusal_overall: Counter[str] = Counter()
    refusal_by_model: dict[str, Counter[str]] = defaultdict(Counter)
    stuck_overall: Counter[str] = Counter()
    stuck_by_model: dict[str, Counter[str]] = defaultdict(Counter)

    tool_causes: Counter[tuple[str, str]] = Counter()
    tool_cause_notes: dict[tuple[str, str], list[str]] = defaultdict(list)

    prompt_gaps: Counter[str] = Counter()
    prompt_gap_suggestions: dict[str, list[str]] = defaultdict(list)

    loose_end_sessions = 0
    loose_end_items: Counter[str] = Counter()

    by_time_bucket: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    by_time_comp: dict[str, dict[str, list[tuple[dict[str, Any], dict[str, Any]]]]] = defaultdict(
        lambda: defaultdict(list)
    )

    for citem, rubric in joined:
        model = str(citem.get("primary_model") or "unknown")
        comp_key = str(rubric.get("complexity") or "unknown")
        tbucket = str(citem.get("time_bucket") or "all")

        by_model_groups[model].append((citem, rubric))
        by_model_comp[model][comp_key].append((citem, rubric))
        by_time_bucket[tbucket].append((citem, rubric))
        by_time_comp[tbucket][comp_key].append((citem, rubric))

        by_task_class[str(rubric.get("task_class") or "other")] += 1
        by_outcome[str(rubric.get("outcome") or "unclear")] += 1
        by_efficiency[str(rubric.get("efficiency_verdict") or "acceptable")] += 1

        waste = str(rubric.get("primary_waste_driver") or "").strip()
        if waste:
            waste_by_model[model][waste] += 1

        stype = str((rubric.get("stuck_loop") or {}).get("type") or "none")
        stuck_overall[stype] += 1
        stuck_by_model[model][stype] += 1

        rtype = str((rubric.get("refusal_or_overcaution") or {}).get("type") or "none")
        refusal_overall[rtype] += 1
        refusal_by_model[model][rtype] += 1

        for pit in rubric.get("model_pitfalls") or []:
            tag = str(pit.get("tag") or "").strip()
            if tag:
                pitfalls_overall[tag] += 1
                pitfalls_by_model[model][tag] += 1

        for tc in rubric.get("tool_struggle_root_causes") or []:
            tname = str(tc.get("tool") or "").strip()
            cause = str(tc.get("root_cause") or "other").strip()
            if tname:
                key = (tname, cause)
                tool_causes[key] += 1
                note = str(tc.get("note") or "").strip()
                if note and len(tool_cause_notes[key]) < 3 and note not in tool_cause_notes[key]:
                    tool_cause_notes[key].append(note)

        for gap in rubric.get("operator_prompt_gaps") or []:
            gtag = str(gap.get("tag") or "other").strip()
            prompt_gaps[gtag] += 1
            sugg = str(gap.get("suggestion") or "").strip()
            existing_suggs = prompt_gap_suggestions[gtag]
            if sugg and len(existing_suggs) < 5 and sugg not in existing_suggs:
                existing_suggs.append(sugg)

        loose = rubric.get("dangling_loose_ends") or []
        if loose:
            loose_end_sessions += 1
            for entry in loose:
                text = str(entry).strip()
                if text:
                    loose_end_items[text] += 1

    per_model_summary: dict[str, Any] = {}
    for mname in sorted(by_model_groups):
        per_model_summary[mname] = {
            **_summarize_group(by_model_groups[mname]),
            "by_complexity": {
                ck: _summarize_group(by_model_comp[mname][ck])
                for ck in sorted(by_model_comp[mname])
            },
            "stuck_distribution": dict(sorted(stuck_by_model[mname].items())),
            "refusal_distribution": dict(sorted(refusal_by_model[mname].items())),
            "top_pitfalls": [
                {"tag": k, "count": v}
                for k, v in pitfalls_by_model[mname].most_common(10)
            ],
            "top_waste_drivers": [
                {"driver": k, "count": v}
                for k, v in waste_by_model[mname].most_common(5)
            ],
        }

    before_after: dict[str, Any] | None = None
    if by_time_bucket.get("before") and by_time_bucket.get("after"):
        b_sum = _summarize_group(by_time_bucket["before"])
        a_sum = _summarize_group(by_time_bucket["after"])
        shared_comp = sorted(
            set(by_time_comp["before"].keys()) | set(by_time_comp["after"].keys())
        )
        before_after = {
            "before": b_sum,
            "after": a_sum,
            "by_complexity": {
                ck: {
                    "before": (
                        _summarize_group(by_time_comp["before"][ck])
                        if by_time_comp["before"].get(ck)
                        else None
                    ),
                    "after": (
                        _summarize_group(by_time_comp["after"][ck])
                        if by_time_comp["after"].get(ck)
                        else None
                    ),
                }
                for ck in shared_comp
            },
        }

    top_tool_causes = [
        {
            "tool": tool,
            "root_cause": cause,
            "count": cnt,
            "sample_notes": tool_cause_notes[(tool, cause)],
        }
        for (tool, cause), cnt in tool_causes.most_common(25)
    ]

    top_prompt_gaps = [
        {
            "tag": tag,
            "count": cnt,
            "sample_suggestions": prompt_gap_suggestions[tag],
        }
        for tag, cnt in prompt_gaps.most_common(15)
    ]

    exemplars = _select_exemplars(
        joined,
        verified_packets=verified_packets,
        max_per_mode=max_exemplars_per_mode,
        max_chars=max_exemplar_chars,
    )

    aggregates: dict[str, Any] = {
        "evaluated_sessions": len(joined),
        "overall": _summarize_group(joined),
        "task_class_counts": dict(sorted(by_task_class.items())),
        "outcome_counts": dict(sorted(by_outcome.items())),
        "efficiency_counts": dict(sorted(by_efficiency.items())),
        "by_model": per_model_summary,
        "stuck_loop_counts": dict(sorted(stuck_overall.items())),
        "refusal_or_overcaution_counts": dict(sorted(refusal_overall.items())),
        "top_model_pitfalls": [
            {"tag": k, "count": v} for k, v in pitfalls_overall.most_common(20)
        ],
        "top_tool_struggle_root_causes": top_tool_causes,
        "top_operator_prompt_gaps": top_prompt_gaps,
        "dangling_loose_ends": {
            "sessions_with_loose_ends": loose_end_sessions,
            "share_of_sessions": _rate(loose_end_sessions, len(joined)),
            "top_items": [
                {"item": k, "count": v} for k, v in loose_end_items.most_common(20)
            ],
        },
        "before_vs_after": before_after,
    }

    bundle: dict[str, Any] = {
        "schema": "agent-logger.stage2-bundle",
        "version": EVAL_SYNTHESIS_VERSION,
        "cohort_filters": cohort.get("filters") or {},
        "aggregates": aggregates,
        "exemplars": exemplars,
    }
    if analytics_report is not None:
        bundle["stage0_report_snapshot"] = {
            "session_count": analytics_report.get("session_count"),
            "totals": analytics_report.get("totals"),
            "behavior": analytics_report.get("behavior"),
            "outcomes": analytics_report.get("outcomes"),
            "comparison": analytics_report.get("comparison"),
        }
    return bundle


_REQUIRED_SYNTHESIS_STR_FIELDS = (
    "executive_verdict",
    "guidance_roi_verdict",
    "markdown_report",
)
_REQUIRED_SYNTHESIS_LIST_FIELDS = (
    "model_efficiency_findings",
    "model_over_model_pitfalls",
    "refusal_and_overcaution_audit",
    "tool_struggle_fixes",
    "operator_prompt_coaching",
    "dangling_loose_end_fixes",
)


def validate_synthesis_findings(raw: Any) -> dict[str, Any]:
    """Validate and canonicalize Stage-2 synthesis JSON findings."""
    if not isinstance(raw, dict):
        raise ValueError("synthesis output must be a JSON object")
    out: dict[str, Any] = {}
    for key in _REQUIRED_SYNTHESIS_STR_FIELDS:
        val = raw.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"synthesis field {key!r} must be a non-empty string")
        out[key] = val.strip()
    for key in _REQUIRED_SYNTHESIS_LIST_FIELDS:
        val = raw.get(key)
        if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
            raise ValueError(f"synthesis field {key!r} must be a list of non-empty strings")
        out[key] = [x.strip() for x in val]
    return out


def compute_bundle_sha256(bundle: dict[str, Any]) -> str:
    canonical = json.dumps(bundle, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_stage2_prompt(bundle: dict[str, Any]) -> str:
    """Build the Stage-2 cross-session synthesis prompt for a top-tier reasoning model."""
    output_schema = {
        "executive_verdict": "concise 2-4 sentence verdict",
        "model_efficiency_findings": ["bullet finding citing model & complexity data"],
        "model_over_model_pitfalls": ["head-to-head strength/regression finding"],
        "refusal_and_overcaution_audit": ["distinguishing valid stops vs false blockers"],
        "tool_struggle_fixes": ["top tool failure cluster + concrete fix"],
        "operator_prompt_coaching": ["recurring prompt gap + concrete before/after template"],
        "dangling_loose_end_fixes": ["systemic loose end + prevention rule"],
        "guidance_roi_verdict": (
            "before/after complexity-controlled ROI conclusion or 'not applicable'"
        ),
        "markdown_report": "complete concise Markdown synthesis report covering all sections",
    }
    parts = [
        "You are a principal engineering analyst synthesizing multi-session agentic telemetry.",
        "Consume the complexity-controlled Stage-0 + Stage-1 aggregates and exemplars below.",
        "Return ONLY a single valid JSON object matching this schema:",
        json.dumps(output_schema, indent=2),
        "",
        "## Aggregated Evaluation Bundle",
        json.dumps(bundle, indent=2, sort_keys=True),
    ]
    return "\n".join(parts) + "\n"


def render_programmatic_synthesis_markdown(summary: dict[str, Any]) -> str:
    """Render deterministic Markdown fallback/accompaniment from Stage-2 aggregates."""
    agg = summary.get("aggregates") or {}
    overall = agg.get("overall") or {}
    lines = [
        "# Tiered Agentic Evaluation Synthesis\n",
        f"- **Evaluated sessions:** {int(agg.get('evaluated_sessions') or 0):,}",
        f"- **Achieved rate:** {overall.get('achieved_rate')}",
        (
            f"- **Efficient / Wasteful:** {overall.get('efficient_rate')} / "
            f"{overall.get('wasteful_rate')}"
        ),
        f"- **Stuck rate:** {overall.get('stuck_rate')} "
        f"| **Refusal / over-caution rate:** {overall.get('refusal_or_overcaution_rate')}",
        "",
    ]
    findings = summary.get("synthesis_findings")
    if isinstance(findings, dict) and findings.get("markdown_report"):
        lines.append(str(findings["markdown_report"]).strip())
        lines.append("")
        return "\n".join(lines)

    by_model = agg.get("by_model") or {}
    if by_model:
        lines.append("## Per-Model Efficiency & Pitfalls\n")
        lines.append(
            "| Model | Sessions | Achieved | Efficient | Stuck | Refusal | Cost/Achieved |"
        )
        lines.append("|---|---:|---:|---:|---:|---:|---:|")
        for mname, md in by_model.items():
            cpa = (
                f"${md['cost_per_achieved_task']:,.2f}"
                if md.get("cost_per_achieved_task") is not None
                else "n/a"
            )
            lines.append(
                f"| `{mname}` | {md['sessions']} | {md.get('achieved_rate')} "
                f"| {md.get('efficient_rate')} | {md.get('stuck_rate')} "
                f"| {md.get('refusal_or_overcaution_rate')} | {cpa} |"
            )
        lines.append("")

    top_tools = agg.get("top_tool_struggle_root_causes") or []
    if top_tools:
        lines.append("## Top Tool-Struggle Root Causes\n")
        for row in top_tools[:10]:
            lines.append(f"- `{row['tool']}` ({row['root_cause']}): {row['count']}")
        lines.append("")

    top_gaps = agg.get("top_operator_prompt_gaps") or []
    if top_gaps:
        lines.append("## Top Operator Prompt Gaps\n")
        for row in top_gaps[:10]:
            lines.append(f"- `{row['tag']}`: {row['count']}")
        lines.append("")

    return "\n".join(lines)


def run_stage2_synthesis(
    cohort: dict[str, Any],
    stage1_results: list[dict[str, Any]],
    *,
    out_dir: Path,
    synthesis_model: str | None = None,
    packets_dir: Path | None = None,
    analytics_report: dict[str, Any] | None = None,
    command_template: list[str] | None = None,
    evaluator: SynthesisEvaluatorFn | None = None,
    timeout_s: float = 300.0,
    max_exemplars_per_mode: int = 3,
    max_exemplar_chars: int = 4_000,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Build Stage-2 bundle and optionally run cached top-tier LLM synthesis."""
    bundle = build_stage2_bundle(
        cohort,
        stage1_results,
        packets_dir=packets_dir,
        analytics_report=analytics_report,
        max_exemplars_per_mode=max_exemplars_per_mode,
        max_exemplar_chars=max_exemplar_chars,
    )
    bundle_sha = compute_bundle_sha256(bundle)
    prompt = build_stage2_prompt(bundle)

    out_root = out_dir.expanduser().resolve()
    stage2_dir = out_root / "stage2"
    stage2_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(stage2_dir / "input-bundle.json", bundle)
    _atomic_write_text(stage2_dir / "prompt.md", prompt)

    summary_path = stage2_dir / "summary.json"
    report_md_path = stage2_dir / "report.md"

    if dry_run or not synthesis_model:
        summary: dict[str, Any] = {
            "schema": EVAL_SYNTHESIS_SCHEMA,
            "version": EVAL_SYNTHESIS_VERSION,
            "dry_run": bool(dry_run),
            "bundle_sha256": bundle_sha,
            "synthesis_model": synthesis_model,
            "cache_hit": False,
            "aggregates": bundle["aggregates"],
            "synthesis_findings": None,
        }
        _atomic_write_json(summary_path, summary)
        _atomic_write_text(report_md_path, render_programmatic_synthesis_markdown(summary))
        return summary

    cache_key = hashlib.sha256(
        f"{bundle_sha}|v{EVAL_SYNTHESIS_VERSION}|{synthesis_model}".encode()
    ).hexdigest()
    cache_path = stage2_dir / "cache" / f"{cache_key}.json"
    if not force and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("bundle_sha256") == bundle_sha
                and cached.get("synthesis_model") == synthesis_model
                and isinstance(cached.get("aggregates"), dict)
            ):
                cached["synthesis_findings"] = validate_synthesis_findings(
                    cached.get("synthesis_findings")
                )
                cached["cache_hit"] = True
                _atomic_write_json(summary_path, cached)
                _atomic_write_text(report_md_path, render_programmatic_synthesis_markdown(cached))
                return cached
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    cmd = list(command_template) if command_template is not None else list(DEFAULT_STAGE1_COMMAND)
    if evaluator is not None:
        raw_out = evaluator(prompt, bundle)
    else:
        raw_out = invoke_headless_command(
            cmd, model=synthesis_model, prompt=prompt, timeout_s=timeout_s
        )
    findings = validate_synthesis_findings(extract_json_object(raw_out))

    summary = {
        "schema": EVAL_SYNTHESIS_SCHEMA,
        "version": EVAL_SYNTHESIS_VERSION,
        "dry_run": False,
        "bundle_sha256": bundle_sha,
        "synthesis_model": synthesis_model,
        "cache_hit": False,
        "aggregates": bundle["aggregates"],
        "synthesis_findings": findings,
    }
    _atomic_write_json(cache_path, summary)
    _atomic_write_json(summary_path, summary)
    _atomic_write_text(report_md_path, render_programmatic_synthesis_markdown(summary))
    return summary
