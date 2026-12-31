"""Stage-0 programmatic cohort selector and bounded evaluation packet builder.

Selects reproducible stratified + anomaly evaluation cohorts from compiled
``agent-logger`` analytics (schema ``v3``) and optional ``session-outcomes`` v1
joins, then builds bounded, redacted per-session evaluation packets combining
``--profile analysis`` digests, ``00-analytics.json`` summaries, ``v3``
behavioral signals, and external outcomes for Stage-1 low-cost LLM extraction.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from agent_logger import sessions
from agent_logger.analytics_aggregate import aggregate_model_maps
from agent_logger.analytics_daily import _discover_sources, _slugify_machine
from agent_logger.analytics_outcomes import (
    OutcomeIndex,
    primary_model_for_session,
    resolve_session_outcome,
)
from agent_logger.analytics_pricing import RateCard, parse_iso_timestamp
from agent_logger.segmenter.digest import build_session_digest
from agent_logger.segmenter.turn_stream import _redact_analysis_text, _redact_value

EVAL_COHORT_SCHEMA = "agent-logger.eval-cohort"
EVAL_COHORT_VERSION = 1
EVAL_PACKET_SCHEMA = "agent-logger.eval-packet"
EVAL_PACKET_VERSION = 1

DEFAULT_PACKET_MAX_CHARS = 32_000
DEFAULT_MAX_TOOL_OUTPUT = 400


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _session_usage_totals(
    session_doc: dict[str, Any], *, rate_card: RateCard | None = None
) -> dict[str, Any]:
    usage = session_doc.get("usage") or {}
    if rate_card is not None:
        act_ms = float((session_doc.get("turns") or {}).get("active_duration_ms") or 0.0)
        _, totals = aggregate_model_maps(
            [usage.get("by_model") or {}],
            rate_card=rate_card,
            active_duration_ms=act_ms,
        )
        return totals
    totals_raw = usage.get("totals")
    if isinstance(totals_raw, dict):
        return totals_raw
    return {}


def classify_anomalies(
    session_doc: dict[str, Any], *, outcome: dict[str, Any] | None = None
) -> list[str]:
    """Deterministically tag behavioral, health, and outcome anomalies."""
    flags: list[str] = []
    health = session_doc.get("health") or {}
    if health.get("likely_stuck"):
        flags.append("likely_stuck")
    retry_streak = health.get("max_identical_tool_retry_streak")
    if retry_streak is None:
        retry_streak = health.get("max_retry_streak")
    if int(retry_streak or 0) >= 3:
        flags.append("high_retry_streak")

    beh = session_doc.get("behavior")
    if isinstance(beh, dict):
        ms = beh.get("model_switches") or {}
        if int(ms.get("switch_count") or 0) > 0:
            flags.append("model_switch")

        hi = beh.get("human_interruptions") or {}
        if (
            int(hi.get("ask_user_count") or 0) >= 2
            or int(hi.get("ask_user_in_autopilot_count") or 0) >= 1
        ):
            flags.append("high_ask_user")
        if int(hi.get("operator_denial_count") or 0) >= 1:
            flags.append("operator_denials")

        fr = beh.get("friction") or {}
        if (
            int(fr.get("refusal_pretag_count") or 0) >= 1
            or int(fr.get("false_blocker_pretag_count") or 0) >= 1
            or int(fr.get("content_filter_triggered_count") or 0) >= 1
        ):
            flags.append("refusal_or_filter")

        co = beh.get("code_output") or {}
        if co.get("zero_code_change_high_spend"):
            flags.append("zero_code_high_spend")

        oc = beh.get("operator_cadence") or {}
        if (
            int(oc.get("short_interval_correction_bursts") or 0) >= 1
            or int(oc.get("followup_steer_count") or 0) >= 4
        ):
            flags.append("correction_burst")

        do = beh.get("dangling_obligations") or {}
        if (
            int(do.get("uncancelled_schedule_count") or 0) > 0
            or int(do.get("orphaned_subagent_count") or 0) > 0
            or int(do.get("unstopped_async_shells") or 0) > 0
            or bool(do.get("unfinished_autopilot"))
        ):
            flags.append("dangling_obligations")

    if isinstance(outcome, dict) and outcome.get("outcome_status") == "linked":
        wt = outcome.get("worktree")
        disp = outcome.get("dispatch_task")
        prs = outcome.get("pull_requests") or []
        has_merged_pr = any(str(p.get("state") or "") == "merged" for p in prs)
        has_closed_pr = any(str(p.get("state") or "") == "closed" for p in prs)
        disp_state = str(disp.get("terminal_state") or "") if isinstance(disp, dict) else ""
        if (
            (isinstance(wt, dict) and wt.get("abandoned"))
            or disp_state in {"failed", "abandoned", "stalled"}
            or (has_closed_pr and not has_merged_pr)
        ):
            flags.append("unmerged_or_abandoned")

    return flags


def _time_bucket(started_at: str | None, cutoff_dt: Any | None) -> str:
    if cutoff_dt is None:
        return "all"
    sdt = parse_iso_timestamp(started_at)
    if sdt is None:
        return "unknown"
    return "before" if sdt < cutoff_dt else "after"


def _deterministic_rank_hash(seed: int, session_id: str) -> str:
    return hashlib.sha256(f"{seed}:{session_id}".encode()).hexdigest()


def select_eval_cohort(
    analytics_dir: Path,
    *,
    target_size: int = 30,
    anomaly_share: float = 0.4,
    compare_cutoff: str | None = None,
    since: str | None = None,
    until: str | None = None,
    machine: str | None = None,
    repository: str | None = None,
    min_turns: int = 2,
    outcomes_index: OutcomeIndex | None = None,
    rate_card: RateCard | None = None,
    seed: int = 42,
) -> dict[str, Any]:
    """Select a deterministic stratified + anomaly cohort from ``sessions-index.json``."""
    if target_size <= 0:
        raise ValueError("target_size must be positive")
    if not (0.0 <= anomaly_share <= 1.0):
        raise ValueError("anomaly_share must be between 0.0 and 1.0")

    root = analytics_dir.expanduser().resolve()
    idx_path = root / "rollups" / "sessions-index.json"
    if not idx_path.is_file():
        raise FileNotFoundError(
            f"compiled analytics index not found: {idx_path} "
            "(run 'agent-logger analytics daily' first)"
        )

    cutoff_dt = None
    if compare_cutoff:
        cutoff_dt = parse_iso_timestamp(compare_cutoff)
        if cutoff_dt is None:
            raise ValueError(f"invalid --compare-cutoff ISO timestamp: {compare_cutoff!r}")

    index_data = json.loads(idx_path.read_text(encoding="utf-8"))
    raw_sessions = index_data.get("sessions") or []

    candidates_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for doc in raw_sessions:
        if not isinstance(doc, dict):
            continue
        sid = str(doc.get("session_id") or "").strip()
        if not sid:
            continue
        mach = str(doc.get("machine") or "unknown").strip() or "unknown"
        if machine and mach != machine:
            continue
        if repository:
            repo_val = str(doc.get("repository") or "").lower()
            if repository.lower() not in repo_val:
                continue
        days = sorted((doc.get("by_day") or {}).keys())
        if not days:
            started_str = str(doc.get("started_at") or "").strip()
            if len(started_str) >= 10 and started_str[4:5] == "-" and started_str[7:8] == "-":
                days = [started_str[:10]]
        if since and (not days or all(d < since for d in days)):
            continue
        if until and (not days or all(d > until for d in days)):
            continue
        turns = int((doc.get("turns") or {}).get("assistant_turns") or 0)
        if turns < min_turns:
            continue

        outcome = resolve_session_outcome(doc, outcomes_index)
        totals = _session_usage_totals(doc, rate_card=rate_card)
        raw_prov = doc.get("provenance")
        prov: dict[str, Any] = raw_prov if isinstance(raw_prov, dict) else {}
        primary = primary_model_for_session(doc)
        tbucket = _time_bucket(doc.get("started_at"), cutoff_dt)
        venue = str(prov.get("venue_kind") or "local")
        anomalies = classify_anomalies(doc, outcome=outcome)

        cand_cost = (
            None if totals.get("unpriced_models") else totals.get("cost_usd")
        )
        cand = {
            "session_id": sid,
            "machine": mach,
            "repository": doc.get("repository"),
            "started_at": doc.get("started_at"),
            "primary_model": primary,
            "time_bucket": tbucket,
            "venue_kind": venue,
            "turns": turns,
            "total_tokens": int(totals.get("total_tokens") or 0),
            "cost_usd": cand_cost,
            "outcome_status": outcome.get("outcome_status", "unlinked"),
            "anomaly_flags": anomalies,
        }
        key = (mach, sid)
        prev = candidates_by_key.get(key)
        if prev is None or cand["total_tokens"] > prev["total_tokens"]:
            candidates_by_key[key] = cand

    candidates = list(candidates_by_key.values())

    # 1. Anomaly slice: prioritize multi-anomaly, high-token sessions while
    # capping per-model concentration when multiple models have anomalies.
    anomaly_target = min(target_size, round(target_size * anomaly_share))
    anomaly_pool = [c for c in candidates if c["anomaly_flags"]]
    anomaly_pool.sort(
        key=lambda c: (
            -len(c["anomaly_flags"]),
            -c["total_tokens"],
            _deterministic_rank_hash(seed, f"{c['machine']}:{c['session_id']}"),
        )
    )
    selected: list[dict[str, Any]] = []
    selected_keys: set[tuple[str, str]] = set()
    selected_by_model: Counter[str] = Counter()
    anomaly_models = {c["primary_model"] for c in anomaly_pool}
    per_model_cap = (
        max(1, (anomaly_target + len(anomaly_models) - 1) // len(anomaly_models))
        if len(anomaly_models) > 1 and anomaly_target > 0
        else anomaly_target
    )

    # First pass respects per-model cap; second pass backfills remaining slots.
    for enforce_cap in (True, False):
        for cand in anomaly_pool:
            if len(selected) >= anomaly_target:
                break
            ckey = (cand["machine"], cand["session_id"])
            if ckey in selected_keys:
                continue
            if enforce_cap and selected_by_model[cand["primary_model"]] >= per_model_cap:
                continue
            entry = {**cand, "cohort_role": "anomaly"}
            selected.append(entry)
            selected_keys.add(ckey)
            selected_by_model[cand["primary_model"]] += 1

    # 2. Stratified baseline slice: allocate across models first (accounting for
    # already-selected anomalies), then round-robin within each model's
    # (time_bucket, venue_kind) strata so models with more strata never gain
    # disproportionate weight.
    remaining_slots = target_size - len(selected)
    if remaining_slots > 0:
        model_strata: dict[str, dict[tuple[str, str], list[dict[str, Any]]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for cand in candidates:
            ckey = (cand["machine"], cand["session_id"])
            if ckey in selected_keys:
                continue
            model_strata[cand["primary_model"]][(cand["time_bucket"], cand["venue_kind"])].append(
                cand
            )
        for strata_map in model_strata.values():
            for bucket in strata_map.values():
                bucket.sort(
                    key=lambda c: _deterministic_rank_hash(
                        seed, f"{c['machine']}:{c['session_id']}"
                    )
                )

        model_strata_keys: dict[str, list[tuple[str, str]]] = {
            m: sorted(smap.keys()) for m, smap in model_strata.items()
        }
        model_next_stratum: dict[str, int] = {m: 0 for m in model_strata}
        stratum_cursors: dict[tuple[str, tuple[str, str]], int] = {}

        def _pop_for_model(mname: str) -> dict[str, Any] | None:
            skeys = model_strata_keys[mname]
            if not skeys:
                return None
            start_idx = model_next_stratum[mname]
            for offset in range(len(skeys)):
                sidx = (start_idx + offset) % len(skeys)
                sk = skeys[sidx]
                bucket = model_strata[mname][sk]
                cur = stratum_cursors.get((mname, sk), 0)
                if cur < len(bucket):
                    stratum_cursors[(mname, sk)] = cur + 1
                    model_next_stratum[mname] = (sidx + 1) % len(skeys)
                    return bucket[cur]
            return None

        active_models = sorted(model_strata.keys())
        while len(selected) < target_size and active_models:
            # Always offer the next slot to the model with the fewest selected sessions so far.
            active_models.sort(key=lambda m: (selected_by_model[m], m))
            chosen_model = active_models[0]
            cand_opt = _pop_for_model(chosen_model)
            if cand_opt is None:
                active_models.remove(chosen_model)
                continue
            ckey = (cand_opt["machine"], cand_opt["session_id"])
            selected.append({**cand_opt, "cohort_role": "stratified"})
            selected_keys.add(ckey)
            selected_by_model[chosen_model] += 1

    strata_counts: Counter[str] = Counter()
    role_counts: Counter[str] = Counter()
    flag_counts: Counter[str] = Counter()
    model_counts: Counter[str] = Counter()
    for item in selected:
        strata_counts[f"{item['primary_model']}|{item['time_bucket']}|{item['venue_kind']}"] += 1
        role_counts[item["cohort_role"]] += 1
        model_counts[item["primary_model"]] += 1
        for flag in item["anomaly_flags"]:
            flag_counts[flag] += 1

    return {
        "schema": EVAL_COHORT_SCHEMA,
        "version": EVAL_COHORT_VERSION,
        "analytics_dir": str(root),
        "filters": {
            "since": since,
            "until": until,
            "machine": machine,
            "repository": repository,
            "compare_cutoff": compare_cutoff,
            "min_turns": min_turns,
            "target_size": target_size,
            "anomaly_share": anomaly_share,
            "seed": seed,
        },
        "candidate_count": len(candidates),
        "selected_count": len(selected),
        "role_counts": dict(sorted(role_counts.items())),
        "model_counts": dict(sorted(model_counts.items())),
        "strata_counts": dict(sorted(strata_counts.items())),
        "anomaly_flag_counts": dict(sorted(flag_counts.items())),
        "selected": selected,
    }


def index_corpus_sessions(
    *,
    corpus_root: Path | None = None,
    state_root: Path | None = None,
    target_ids: set[str] | None = None,
) -> dict[tuple[str | None, str], sessions.SessionRef]:
    """Build a read-only lookup map from ``(machine, session_id)`` to ``SessionRef``.

    Reuses ``analytics_daily._discover_sources`` for full parity across live
    directories, ``.tar.gz``/``.zip`` (including wrapped archives), CodeSpaces,
    and container-rescued logs.
    """
    if corpus_root is None and state_root is None:
        raise ValueError("either corpus_root or state_root must be provided")

    by_key: dict[tuple[str | None, str], sessions.SessionRef] = {}
    sources_per_sid: dict[str, set[str]] = defaultdict(set)
    discovered, _errors = _discover_sources(
        corpus_root=corpus_root,
        state_root=state_root,
        machine=None,
        include_session_ids=target_ids,
    )
    for machine_label, _layout, _venue, refs in discovered:
        for ref in refs:
            sources_per_sid[ref.id].add(machine_label)
            existing = by_key.get((machine_label, ref.id))
            if existing is None or (existing.is_archive and not ref.is_archive):
                by_key[(machine_label, ref.id)] = ref

    # Only populate unambiguous source-less fallback when a session_id exists in one source.
    for sid, machines in sources_per_sid.items():
        if len(machines) == 1:
            only_machine = next(iter(machines))
            by_key[(None, sid)] = by_key[(only_machine, sid)]
    return by_key


def _resolve_materialized_session_root(materialized: Path, session_id: str) -> Path:
    """Handle legacy archives with a leading ``<session_id>/`` wrapper directory."""
    if (materialized / sessions.EVENTS_MEMBER).is_file():
        return materialized
    nested = materialized / session_id
    if nested.is_dir() and (nested / sessions.EVENTS_MEMBER).is_file():
        return nested
    return materialized


def _assemble_bounded_digest_markdown(
    digest_dir: Path, files: list[str], *, max_chars: int
) -> tuple[str, bool]:
    """Read ``00-context.md`` + ``NN-turns.md`` segments up to *max_chars*."""
    chunks: list[str] = []
    remaining = max_chars
    truncated = False

    ordered = [f for f in files if f == "00-context.md"] + sorted(
        f for f in files if f.endswith("-turns.md")
    )
    for fname in ordered:
        if remaining <= 0:
            truncated = True
            break
        fpath = digest_dir / fname
        if not fpath.is_file():
            continue
        text = _redact_analysis_text(fpath.read_text(encoding="utf-8", errors="replace"))
        if len(text) <= remaining:
            chunks.append(text)
            remaining -= len(text) + 2
        else:
            suffix = f"\n\n... [packet digest truncated at {max_chars} chars]"
            chunks.append(text[:remaining] + suffix)
            remaining = 0
            truncated = True
            break

    return "\n\n".join(chunks), truncated


def _compact_digest_analytics(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    return {
        "summary": raw.get("summary") or {},
        "failed_tools": list((raw.get("failed_tools") or [])[:20]),
        "retry_streaks": list((raw.get("retry_streaks") or [])[:10]),
        "compactions": list((raw.get("compactions") or [])[:10]),
    }


def _compact_session_analytics(
    doc: dict[str, Any], *, rate_card: RateCard | None = None
) -> dict[str, Any]:
    usage = doc.get("usage") or {}
    totals = _session_usage_totals(doc, rate_card=rate_card)
    return {
        "schema_version": doc.get("schema_version"),
        "machine": doc.get("machine"),
        "repository": doc.get("repository"),
        "started_at": doc.get("started_at"),
        "ended_at": doc.get("ended_at"),
        "turns": doc.get("turns") or {},
        "usage_totals": totals,
        "by_model": usage.get("by_model") or {},
        "health": doc.get("health") or {},
        "guidance": {
            k: v
            for k, v in (doc.get("guidance") or {}).items()
            if k in {
                "first_turn_input_tokens",
                "tool_token_count",
                "available_tool_count",
                "total_guidance_ingested_tokens_est",
                "skill_invocation_count",
            }
        },
        "behavior": doc.get("behavior"),
        "provenance": doc.get("provenance"),
    }


def compute_packet_sha256(packet: dict[str, Any]) -> str:
    """Compute a stable SHA-256 over the packet's semantic content."""
    clone = {k: v for k, v in packet.items() if k != "packet_sha256"}
    canonical = json.dumps(clone, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_eval_packets(
    cohort: dict[str, Any],
    *,
    analytics_dir: Path,
    out_dir: Path,
    corpus_root: Path | None = None,
    state_root: Path | None = None,
    outcomes_index: OutcomeIndex | None = None,
    rate_card: RateCard | None = None,
    max_packet_chars: int = DEFAULT_PACKET_MAX_CHARS,
    max_tool_output: int = DEFAULT_MAX_TOOL_OUTPUT,
) -> dict[str, Any]:
    """Build bounded, redacted Stage-0 evaluation packets for every cohort session."""
    if max_packet_chars < 1_000:
        raise ValueError("max_packet_chars must be at least 1000")

    root = analytics_dir.expanduser().resolve()
    idx_path = root / "rollups" / "sessions-index.json"
    if not idx_path.is_file():
        raise FileNotFoundError(f"compiled analytics index not found: {idx_path}")

    index_data = json.loads(idx_path.read_text(encoding="utf-8"))
    by_machine_sid: dict[tuple[str, str], dict[str, Any]] = {}
    sids_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sdoc in index_data.get("sessions") or []:
        if isinstance(sdoc, dict) and sdoc.get("session_id"):
            sid_s = str(sdoc["session_id"])
            mach_s = str(sdoc.get("machine") or "unknown").strip() or "unknown"
            by_machine_sid[(mach_s, sid_s)] = sdoc
            sids_by_id[sid_s].append(sdoc)

    selected = list(cohort.get("selected") or [])
    sid_counts = Counter(
        str(item.get("session_id") or "").strip() for item in selected if item.get("session_id")
    )
    target_ids = {str(item["session_id"]) for item in selected if item.get("session_id")}
    source_map = index_corpus_sessions(
        corpus_root=corpus_root, state_root=state_root, target_ids=target_ids
    )

    out_root = out_dir.expanduser().resolve()
    packets_dir = out_root / "packets"
    packets_dir.mkdir(parents=True, exist_ok=True)

    built: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for item in selected:
        sid = str(item.get("session_id") or "").strip()
        machine = str(item.get("machine") or "").strip() or None
        if not sid:
            continue
        if "/" in sid or "\\" in sid or ".." in sid or sid in {".", ".."}:
            skipped.append({"session_id": sid, "machine": machine, "reason": "invalid_session_id"})
            continue
        if machine:
            sdoc = by_machine_sid.get((machine, sid))
        else:
            sdoc = sids_by_id[sid][0] if len(sids_by_id.get(sid) or []) == 1 else None
        if sdoc is None:
            skipped.append({
                "session_id": sid,
                "machine": machine,
                "reason": "missing_analytics_index_entry",
            })
            continue

        if machine:
            ref = source_map.get((machine, sid))
            if ref is None and state_root is not None and corpus_root is None:
                ref = source_map.get((None, sid))
        else:
            ref = source_map.get((None, sid))
        if ref is None:
            skipped.append({
                "session_id": sid,
                "machine": machine,
                "reason": "session_source_not_found",
            })
            continue

        try:
            with sessions.materialize(ref) as mat_dir:
                sess_root = _resolve_materialized_session_root(mat_dir, sid)
                with tempfile.TemporaryDirectory(prefix=f"eval-digest-{sid[:8]}-") as dtmp:
                    digest = build_session_digest(
                        sess_root,
                        Path(dtmp),
                        profile="analysis",
                        max_tool_output=max_tool_output,
                        segment_size=max_packet_chars,
                    )
                    transcript_md, truncated = _assemble_bounded_digest_markdown(
                        Path(dtmp), digest.files, max_chars=max_packet_chars
                    )
                    digest_summary = _compact_digest_analytics(digest.analytics)
        except Exception as exc:
            skipped.append({
                "session_id": sid,
                "machine": machine,
                "reason": f"digest_error: {type(exc).__name__}",
            })
            continue

        outcome = resolve_session_outcome(sdoc, outcomes_index)
        eff_machine = str(sdoc.get("machine") or machine or "unknown")
        packet: dict[str, Any] = {
            "schema": EVAL_PACKET_SCHEMA,
            "version": EVAL_PACKET_VERSION,
            "session_id": sid,
            "machine": eff_machine,
            "repository": sdoc.get("repository"),
            "primary_model": item.get("primary_model") or primary_model_for_session(sdoc),
            "time_bucket": item.get("time_bucket", "all"),
            "venue_kind": item.get("venue_kind", "local"),
            "cohort_role": item.get("cohort_role", "stratified"),
            "anomaly_flags": list(item.get("anomaly_flags") or []),
            "started_at": sdoc.get("started_at"),
            "analytics_summary": _compact_session_analytics(sdoc, rate_card=rate_card),
            "digest_analytics_summary": digest_summary,
            "outcome": outcome,
            "transcript_truncated": truncated,
            "transcript_chars": len(transcript_md),
            "transcript_markdown": transcript_md,
        }
        packet = _redact_value(packet)
        packet_sha = compute_packet_sha256(packet)
        packet["packet_sha256"] = packet_sha

        fname = (
            f"{_slugify_machine(eff_machine)}__{sid}.json"
            if sid_counts[sid] > 1
            else f"{sid}.json"
        )
        packet_path = packets_dir / fname
        _atomic_write_json(packet_path, packet)
        built.append({
            "session_id": sid,
            "machine": eff_machine,
            "packet_file": f"packets/{fname}",
            "packet_sha256": packet_sha,
            "primary_model": packet["primary_model"],
            "time_bucket": packet["time_bucket"],
            "cohort_role": packet["cohort_role"],
            "transcript_chars": len(transcript_md),
            "transcript_truncated": truncated,
        })

    manifest = {
        "schema": "agent-logger.eval-packets-manifest",
        "version": EVAL_PACKET_VERSION,
        "out_dir": str(out_root),
        "selected_count": len(selected),
        "built_count": len(built),
        "skipped_count": len(skipped),
        "max_packet_chars": max_packet_chars,
        "packets": built,
        "skipped": skipped,
    }
    _atomic_write_json(out_root / "packets-manifest.json", manifest)
    return manifest
