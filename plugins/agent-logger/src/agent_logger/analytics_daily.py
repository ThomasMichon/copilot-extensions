"""Daily multi-machine token-spend dataset compiler and report renderer.

Compiles a synced multi-machine session corpus (or a single local Copilot
state root) into deterministic, content-free daily JSON datasets:

  <out>/daily/YYYY-MM-DD/<machine_slug>.json   — one machine's daily dataset
  <out>/daily/YYYY-MM-DD/fleet.json            — all machines combined for that day
  <out>/rollups/models.json                    — cross-day model spend & $/min
  <out>/rollups/guidance.json                  — guidance footprint trend & top ingested items
  <out>/rollups/charters.json                  — costliest charters (worktrees/sessions)
  <out>/rollups/tools.json                     — fleet tool reliability & latency
  <out>/rollups/sessions-index.json            — compact per-session index for re-pricing & compare
  <out>/.cache/session-fingerprints.json       — incremental mtime/size extraction cache

All writes are atomic (temporary file + ``os.replace``). Reports can also
re-price compiled datasets on the fly with a new ``--rate-card`` without
re-scanning raw ``events.jsonl`` files, and support ``--compare-cutoff <ISO>``
to measure before-vs-after guidance impact statistically.
"""

from __future__ import annotations

import json
import os
import re
import statistics
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agent_logger import sessions
from agent_logger.analytics import (
    SESSION_ANALYTICS_VERSION,
    RateCard,
    _UsageBucket,
    analyze_session,
    parse_iso_timestamp,
    price_usage_bucket,
    resolve_timezone,
)
from agent_logger.source_roots import iter_archive_sources

DAILY_MACHINE_SCHEMA = "agent-logger.daily-machine-analytics"
DAILY_FLEET_SCHEMA = "agent-logger.daily-fleet-analytics"
DAILY_SCHEMA_VERSION = 1
CACHE_SCHEMA_VERSION = 1

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _slugify_machine(name: str) -> str:
    slug = _SAFE_SLUG_RE.sub("__", name.strip().replace("/", "__").replace("\\", "__"))
    slug = slug.strip("._-") or "unknown"
    return slug


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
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


def _is_older_than_since(ref: sessions.SessionRef, since_cutoff_epoch: float | None) -> bool:
    """Conservatively skip sessions whose file mtimes predate ``since`` by >=2 days.

    Uses ``stat()`` metadata only so cloud-backed corpora (e.g. OneDrive
    Files-On-Demand) do not hydrate old placeholder files just to check dates.
    """
    if since_cutoff_epoch is None:
        return False
    try:
        target = ref.path if ref.is_archive else (ref.path / sessions.EVENTS_MEMBER)
        if target.stat().st_mtime >= since_cutoff_epoch:
            return False
    except OSError:
        return False
    ws_path = (
        ref.store / f"{ref.id}.workspace.yaml"
        if ref.is_archive and ref.store is not None
        else ref.path / "workspace.yaml"
    )
    try:
        if ws_path.stat().st_mtime >= since_cutoff_epoch:
            return False
    except OSError:
        pass
    return True


def _session_fingerprint(ref: sessions.SessionRef) -> str | None:
    try:
        target = ref.path if ref.is_archive else (ref.path / sessions.EVENTS_MEMBER)
        st = target.stat()
        extra = ""
        ws = (
            ref.store / f"{ref.id}.workspace.yaml"
            if ref.is_archive and ref.store is not None
            else ref.path / "workspace.yaml"
        )
        if ws.is_file():
            wst = ws.stat()
            extra = f":{wst.st_size}:{wst.st_mtime_ns}"
        return f"v{SESSION_ANALYTICS_VERSION}:{ref.kind}:{st.st_size}:{st.st_mtime_ns}{extra}"
    except OSError:
        return None


def _load_cache(cache_path: Path, *, tz_name: str) -> dict[str, dict[str, Any]]:
    if not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if (
        not isinstance(data, dict)
        or data.get("version") != CACHE_SCHEMA_VERSION
        or data.get("session_schema_version") != SESSION_ANALYTICS_VERSION
        or data.get("timezone") != tz_name
        or not isinstance(data.get("entries"), dict)
    ):
        return {}
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return {}
    return {str(k): v for k, v in entries.items() if isinstance(v, dict)}


def _save_cache(
    cache_path: Path, entries: dict[str, dict[str, Any]], *, tz_name: str
) -> None:
    _atomic_write_json(
        cache_path,
        {
            "version": CACHE_SCHEMA_VERSION,
            "session_schema_version": SESSION_ANALYTICS_VERSION,
            "timezone": tz_name,
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "entries": entries,
        },
    )


def _discover_sources(
    *,
    corpus_root: Path | None,
    state_root: Path | None,
    machine: str | None,
) -> tuple[list[tuple[str, list[sessions.SessionRef]]], list[str]]:
    """Return ``([(source_key, [SessionRef, ...]), ...], errors)``."""
    errors: list[str] = []
    discovered: list[tuple[str, list[sessions.SessionRef]]] = []

    if corpus_root is not None:
        root = corpus_root.expanduser().resolve()

        def _on_error(key: str, exc: OSError | ValueError) -> None:
            errors.append(f"{key}: {exc}")

        for source in iter_archive_sources(root, on_error=_on_error):
            if machine and source.key != machine and _slugify_machine(source.key) != machine:
                continue
            try:
                refs = list(source.iter_sessions())
            except Exception as exc:
                errors.append(f"{source.key}: {exc}")
                continue
            discovered.append((source.key, refs))
        return discovered, errors

    if state_root is not None:
        sroot = state_root.expanduser().resolve()
        label = machine or "local"
        live_dir = sroot / sessions.SESSION_STATE_SUBDIR if (
            sroot / sessions.SESSION_STATE_SUBDIR
        ).is_dir() else sroot
        archived_dir = sroot / "archived" if (sroot / "archived").is_dir() else None
        refs = list(
            sessions.iter_session_refs(
                live_dir,
                *((archived_dir,) if archived_dir is not None else ()),
            )
        )
        discovered.append((label, refs))
        return discovered, errors

    raise ValueError("either corpus_root or state_root must be provided")


def _reprice_model_dict(
    model: str,
    data: dict[str, Any],
    rate_card: RateCard | None,
    *,
    active_duration_ms: float | None = None,
) -> dict[str, Any]:
    out = dict(data)
    cost_usd, cost_source = price_usage_bucket(
        model,
        uncached_input_tokens=int(data.get("uncached_input_tokens") or 0),
        cache_read_tokens=int(data.get("cache_read_tokens") or 0),
        cache_write_tokens=int(data.get("cache_write_tokens") or 0),
        output_tokens=int(data.get("output_tokens") or 0),
        reasoning_tokens=int(data.get("reasoning_tokens") or 0),
        total_nano_aiu=int(data.get("total_nano_aiu") or 0),
        rate_card=rate_card,
    )
    out["cost_usd"] = cost_usd
    out["cost_source"] = cost_source
    api_min = float(data.get("api_duration_ms") or 0.0) / 60_000.0
    act_ms = (
        active_duration_ms
        if active_duration_ms
        else float(data.get("api_duration_ms") or 0.0)
    )
    act_min = act_ms / 60_000.0
    out["usd_per_api_minute"] = (
        round(cost_usd / api_min, 6) if cost_usd is not None and api_min > 0 else None
    )
    out["usd_per_active_minute"] = (
        round(cost_usd / act_min, 6) if cost_usd is not None and act_min > 0 else None
    )
    return out


def _aggregate_model_maps(
    model_maps: list[dict[str, dict[str, Any]]],
    *,
    rate_card: RateCard | None,
    active_duration_ms: float = 0.0,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    buckets: dict[str, _UsageBucket] = defaultdict(_UsageBucket)
    for mmap in model_maps:
        for model, mdata in mmap.items():
            buckets[model].add(
                uncached_input=int(mdata.get("uncached_input_tokens") or 0),
                input_total=int(mdata.get("input_tokens_total") or 0),
                cache_read=int(mdata.get("cache_read_tokens") or 0),
                cache_write=int(mdata.get("cache_write_tokens") or 0),
                output=int(mdata.get("output_tokens") or 0),
                reasoning=int(mdata.get("reasoning_tokens") or 0),
                nano_aiu=int(mdata.get("total_nano_aiu") or 0),
                multiplier=float(mdata.get("request_multiplier") or 0.0),
                duration_ms=float(mdata.get("api_duration_ms") or 0.0),
                calls=int(mdata.get("calls") or 0),
            )
            buckets[model].subagent_calls += int(mdata.get("subagent_calls") or 0)

    by_model: dict[str, dict[str, Any]] = {}
    grand = _UsageBucket()
    priced_cost = 0.0
    priced_tokens = 0
    unpriced_models: list[str] = []

    for model in sorted(buckets):
        b = buckets[model]
        md = b.to_dict(model, rate_card=rate_card)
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
            priced_tokens += md["total_tokens"]
        else:
            unpriced_models.append(model)

    totals = grand.to_dict(None, active_duration_ms=active_duration_ms or None)
    if rate_card is not None and by_model and not unpriced_models:
        totals["cost_usd"] = round(priced_cost, 6)
        totals["cost_source"] = "rate-card-complete"
    elif rate_card is not None and priced_tokens > 0:
        totals["cost_usd"] = round(priced_cost, 6)
        totals["cost_source"] = "rate-card-partial"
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
        if totals["total_tokens"] > 0 and rate_card is not None
        else None
    )
    totals["unpriced_models"] = unpriced_models
    totals["currency"] = rate_card.currency if rate_card is not None else None
    return by_model, totals


def _aggregate_guidance(session_docs: list[dict[str, Any]]) -> dict[str, Any]:
    first_inputs: list[float] = []
    tool_tok_medians: list[float] = []
    avail_tools: list[float] = []
    sys_tokens: list[float] = []
    tdef_tokens: list[float] = []

    skills_agg: dict[str, dict[str, Any]] = {}
    inst_agg: dict[str, dict[str, Any]] = {}
    files_agg: dict[str, dict[str, Any]] = {}

    for doc in session_docs:
        g = doc.get("guidance") or {}
        sess_tokens = int((doc.get("usage") or {}).get("totals", {}).get("total_tokens") or 0)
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

        for s in g.get("skills_invoked") or []:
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
            row["associated_session_tokens"] += sess_tokens

        for iu in g.get("instruction_updates") or []:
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

        for gf in g.get("guidance_files_read") or []:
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
            row["associated_session_tokens"] += sess_tokens

    return {
        "session_count": len(session_docs),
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


def _aggregate_tools(session_docs: list[dict[str, Any]]) -> dict[str, Any]:
    by_tool: dict[str, dict[str, Any]] = {}
    total_calls = 0
    total_failures = 0
    total_dur = 0.0
    total_rtok = 0

    for doc in session_docs:
        tblock = doc.get("tools") or {}
        for tname, tdata in (tblock.get("by_tool") or {}).items():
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
                row["max_consecutive_failures"],
                int(tdata.get("max_consecutive_failures") or 0),
            )
            if isinstance(tdata.get("p95_duration_ms"), (int, float)):
                row["p95_samples"].append(float(tdata["p95_duration_ms"]))
            for err in tdata.get("top_errors") or []:
                if isinstance(err, dict) and err.get("signature"):
                    row["errors"][str(err["signature"])] += int(err.get("count") or 0)

    ranked = []
    for row in by_tool.values():
        c = row["calls"]
        f = row["failures"]
        p95s = row["p95_samples"]
        ranked.append({
            "tool": row["tool"],
            "calls": c,
            "failures": f,
            "failure_rate": round(f / c, 4) if c > 0 else 0.0,
            "total_duration_ms": round(row["total_duration_ms"], 2),
            "median_session_p95_ms": (
                round(statistics.median(p95s), 2) if p95s else None
            ),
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


def _aggregate_charters(
    session_docs: list[dict[str, Any]],
    *,
    rate_card: RateCard | None,
) -> list[dict[str, Any]]:
    """Group sessions by charter key (worktree_id when present, else session_id)."""
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for doc in session_docs:
        key = doc.get("worktree_id") or doc.get("session_id") or "unknown"
        grouped[str(key)].append(doc)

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
        rollovers_n = sum(int((d.get("health") or {}).get("context_rollovers") or 0) for d in docs)
        by_model, totals = _aggregate_model_maps(
            mmaps, rate_card=rate_card, active_duration_ms=active_ms
        )
        machines = sorted({str(d.get("machine") or "unknown") for d in docs})
        repos = sorted({str(d["repository"]) for d in docs if d.get("repository")})
        summaries = [str(d["summary"]) for d in docs if d.get("summary")]
        starts = [str(d["started_at"]) for d in docs if d.get("started_at")]
        ends = [str(d["ended_at"]) for d in docs if d.get("ended_at")]
        charters.append({
            "charter_id": key,
            "kind": "worktree" if docs[0].get("worktree_id") else "session",
            "session_ids": sorted(str(d.get("session_id")) for d in docs),
            "session_count": len(docs),
            "machines": machines,
            "repositories": repos,
            "summary": summaries[-1] if summaries else None,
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


def _compact_session_summary(doc: dict[str, Any]) -> dict[str, Any]:
    """Keep compact per-session fields in sessions-index.json for fast reports."""
    return {
        "session_id": doc["session_id"],
        "machine": doc["machine"],
        "repository": doc.get("repository"),
        "branch": doc.get("branch"),
        "worktree_id": doc.get("worktree_id"),
        "summary": doc.get("summary"),
        "started_at": doc.get("started_at"),
        "ended_at": doc.get("ended_at"),
        "start_day": doc.get("start_day"),
        "accounting_source": doc.get("accounting_source"),
        "turns": doc.get("turns"),
        "usage": doc.get("usage"),
        "by_day": doc.get("by_day"),
        "guidance": doc.get("guidance"),
        "tools": doc.get("tools"),
        "subagents": doc.get("subagents"),
        "health": doc.get("health"),
    }


# ---------------------------------------------------------------------------
# Compiler entrypoint
# ---------------------------------------------------------------------------


def compile_daily_analytics(
    *,
    out_dir: Path,
    corpus_root: Path | None = None,
    state_root: Path | None = None,
    machine: str | None = None,
    since: str | None = None,
    until: str | None = None,
    rate_card: RateCard | None = None,
    tz_name: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Compile daily per-machine and fleet JSON datasets plus rollups."""
    effective_tz = tz_name or "UTC"
    resolve_timezone(effective_tz)  # validate eagerly
    out = out_dir.expanduser().resolve()
    cache_path = out / ".cache" / "session-fingerprints.json"
    cache_entries = _load_cache(cache_path, tz_name=effective_tz) if use_cache else {}
    next_cache: dict[str, dict[str, Any]] = dict(cache_entries)

    sources, errors = _discover_sources(
        corpus_root=corpus_root,
        state_root=state_root,
        machine=machine,
    )

    session_docs: list[dict[str, Any]] = []
    cache_hits = 0
    cache_misses = 0
    skipped_pre_since = 0

    since_cutoff_epoch: float | None = None
    if since:
        sdt = parse_iso_timestamp(f"{since}T00:00:00Z")
        if sdt is not None:
            since_cutoff_epoch = (sdt - timedelta(days=2)).timestamp()

    for source_key, refs in sources:
        for ref in refs:
            cache_key = f"{source_key}::{ref.id}::{since or 'all'}"
            fp = _session_fingerprint(ref)
            cached = cache_entries.get(cache_key) if fp and use_cache else None
            if (
                isinstance(cached, dict)
                and cached.get("fingerprint") == fp
                and isinstance(cached.get("doc"), dict)
            ):
                doc = cached["doc"]
                cache_hits += 1
            elif _is_older_than_since(ref, since_cutoff_epoch):
                skipped_pre_since += 1
                continue
            else:
                try:
                    # Cache unpriced base doc; apply rate_card during aggregation.
                    doc = analyze_session(
                        ref,
                        machine=source_key,
                        rate_card=None,
                        tz_name=effective_tz,
                        since_cutoff_epoch=since_cutoff_epoch,
                    )
                    cache_misses += 1
                    if fp:
                        next_cache[cache_key] = {"fingerprint": fp, "doc": doc}
                except Exception as exc:
                    errors.append(f"{source_key}/{ref.id}: {exc}")
                    continue
            session_docs.append(doc)

    if use_cache:
        _save_cache(cache_path, next_cache, tz_name=effective_tz)

    # Bucket per-day, per-machine slices
    # day -> machine -> list[(doc, day_slice)]
    day_machine_slices: dict[str, dict[str, list[tuple[dict[str, Any], dict[str, Any]]]]] = (
        defaultdict(lambda: defaultdict(list))
    )
    filtered_sessions: list[dict[str, Any]] = []

    for doc in session_docs:
        by_day = doc.get("by_day") or {}
        matched_any_day = False
        for day, dslice in by_day.items():
            if day == "unknown":
                continue
            if since and day < since:
                continue
            if until and day > until:
                continue
            matched_any_day = True
            day_machine_slices[day][doc["machine"]].append((doc, dslice))
        if matched_any_day or (
            not since and not until and not by_day
        ):
            filtered_sessions.append(doc)

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    days_written: list[str] = []
    daily_guidance_trend: list[dict[str, Any]] = []

    for day in sorted(day_machine_slices):
        days_written.append(day)
        day_dir = out / "daily" / day
        fleet_model_maps: list[dict[str, dict[str, Any]]] = []
        fleet_sessions_for_day: list[dict[str, Any]] = []
        fleet_machine_summaries: dict[str, dict[str, Any]] = {}
        fleet_turns = 0
        fleet_tool_calls = 0
        fleet_tool_failures = 0
        fleet_active_ms = 0.0

        for mname in sorted(day_machine_slices[day]):
            pairs = day_machine_slices[day][mname]
            m_model_maps = [dslice.get("by_model") or {} for _, dslice in pairs]
            m_turns = sum(int(dslice.get("turns") or 0) for _, dslice in pairs)
            m_tools = sum(int(dslice.get("tool_calls") or 0) for _, dslice in pairs)
            m_fails = sum(int(dslice.get("tool_failures") or 0) for _, dslice in pairs)
            m_active_ms = sum(
                float(dslice.get("active_duration_ms") or 0.0) for _, dslice in pairs
            )
            m_docs = [doc for doc, _ in pairs]

            by_model, totals = _aggregate_model_maps(
                m_model_maps, rate_card=rate_card, active_duration_ms=m_active_ms
            )
            guidance = _aggregate_guidance(m_docs)

            session_rows = []
            for doc, dslice in pairs:
                sm_by_model, sm_totals = _aggregate_model_maps(
                    [dslice.get("by_model") or {}],
                    rate_card=rate_card,
                    active_duration_ms=float(dslice.get("active_duration_ms") or 0.0),
                )
                session_rows.append({
                    "session_id": doc["session_id"],
                    "repository": doc.get("repository"),
                    "worktree_id": doc.get("worktree_id"),
                    "summary": doc.get("summary"),
                    "started_at": doc.get("started_at"),
                    "turns": int(dslice.get("turns") or 0),
                    "tool_calls": int(dslice.get("tool_calls") or 0),
                    "tool_failures": int(dslice.get("tool_failures") or 0),
                    "active_duration_ms": float(dslice.get("active_duration_ms") or 0.0),
                    "totals": sm_totals,
                    "by_model": sm_by_model,
                    "likely_stuck": bool((doc.get("health") or {}).get("likely_stuck")),
                })

            machine_payload = {
                "schema": DAILY_MACHINE_SCHEMA,
                "version": DAILY_SCHEMA_VERSION,
                "day": day,
                "machine": mname,
                "timezone": effective_tz,
                "generated_at": generated_at,
                "rate_card": rate_card.source_label if rate_card else None,
                "session_count": len(pairs),
                "turns": m_turns,
                "tool_calls": m_tools,
                "tool_failures": m_fails,
                "active_duration_ms": round(m_active_ms, 2),
                "totals": totals,
                "by_model": by_model,
                "guidance": guidance,
                "sessions": session_rows,
            }
            _atomic_write_json(day_dir / f"{_slugify_machine(mname)}.json", machine_payload)

            fleet_model_maps.extend(m_model_maps)
            fleet_sessions_for_day.extend(m_docs)
            fleet_turns += m_turns
            fleet_tool_calls += m_tools
            fleet_tool_failures += m_fails
            fleet_active_ms += m_active_ms
            fleet_machine_summaries[mname] = {
                "session_count": len(pairs),
                "turns": m_turns,
                "tool_calls": m_tools,
                "tool_failures": m_fails,
                "active_duration_ms": round(m_active_ms, 2),
                "totals": totals,
            }

        fleet_by_model, fleet_totals = _aggregate_model_maps(
            fleet_model_maps, rate_card=rate_card, active_duration_ms=fleet_active_ms
        )
        fleet_guidance = _aggregate_guidance(fleet_sessions_for_day)
        fleet_payload = {
            "schema": DAILY_FLEET_SCHEMA,
            "version": DAILY_SCHEMA_VERSION,
            "day": day,
            "timezone": effective_tz,
            "generated_at": generated_at,
            "rate_card": rate_card.source_label if rate_card else None,
            "machine_count": len(fleet_machine_summaries),
            "session_count": len(fleet_sessions_for_day),
            "turns": fleet_turns,
            "tool_calls": fleet_tool_calls,
            "tool_failures": fleet_tool_failures,
            "active_duration_ms": round(fleet_active_ms, 2),
            "totals": fleet_totals,
            "by_model": fleet_by_model,
            "by_machine": fleet_machine_summaries,
            "guidance": fleet_guidance,
        }
        _atomic_write_json(day_dir / "fleet.json", fleet_payload)
        daily_guidance_trend.append({
            "day": day,
            "sessions": len(fleet_sessions_for_day),
            "total_tokens": fleet_totals["total_tokens"],
            "cost_usd": fleet_totals["cost_usd"],
            "median_first_turn_input_tokens": fleet_guidance["median_first_turn_input_tokens"],
            "median_tool_token_count": fleet_guidance["median_tool_token_count"],
            "median_available_tool_count": fleet_guidance["median_available_tool_count"],
        })

    # Write cross-day rollups
    rollups_dir = out / "rollups"
    all_model_maps = [(d.get("usage") or {}).get("by_model") or {} for d in filtered_sessions]
    all_active_ms = sum(
        float((d.get("turns") or {}).get("active_duration_ms") or 0.0) for d in filtered_sessions
    )
    rollup_by_model, rollup_totals = _aggregate_model_maps(
        all_model_maps, rate_card=rate_card, active_duration_ms=all_active_ms
    )
    rollup_guidance = _aggregate_guidance(filtered_sessions)
    rollup_guidance["daily_trend"] = daily_guidance_trend
    rollup_tools = _aggregate_tools(filtered_sessions)
    rollup_charters = _aggregate_charters(filtered_sessions, rate_card=rate_card)

    _atomic_write_json(
        rollups_dir / "models.json",
        {
            "generated_at": generated_at,
            "timezone": effective_tz,
            "since": since,
            "until": until,
            "totals": rollup_totals,
            "by_model": rollup_by_model,
        },
    )
    _atomic_write_json(
        rollups_dir / "guidance.json",
        {"generated_at": generated_at, "since": since, "until": until, **rollup_guidance},
    )
    _atomic_write_json(
        rollups_dir / "tools.json",
        {"generated_at": generated_at, "since": since, "until": until, **rollup_tools},
    )
    _atomic_write_json(
        rollups_dir / "charters.json",
        {
            "generated_at": generated_at,
            "since": since,
            "until": until,
            "charter_count": len(rollup_charters),
            "charters": rollup_charters,
        },
    )
    _atomic_write_json(
        rollups_dir / "sessions-index.json",
        {
            "schema": "agent-logger.sessions-analytics-index",
            "version": DAILY_SCHEMA_VERSION,
            "generated_at": generated_at,
            "timezone": effective_tz,
            "session_count": len(filtered_sessions),
            "sessions": [_compact_session_summary(d) for d in filtered_sessions],
        },
    )

    return {
        "out_dir": str(out),
        "timezone": effective_tz,
        "since": since,
        "until": until,
        "sources_scanned": len(sources),
        "sessions_scanned": len(session_docs),
        "sessions_included": len(filtered_sessions),
        "sessions_skipped_pre_since": skipped_pre_since,
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "days_written": days_written,
        "totals": rollup_totals,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Report builder (with on-the-fly re-pricing & before-vs-after comparison)
# ---------------------------------------------------------------------------


def _cohort_metrics(
    docs: list[dict[str, Any]], *, rate_card: RateCard | None
) -> dict[str, Any]:
    mmaps = [(d.get("usage") or {}).get("by_model") or {} for d in docs]
    active_ms = sum(float((d.get("turns") or {}).get("active_duration_ms") or 0.0) for d in docs)
    turns = sum(int((d.get("turns") or {}).get("assistant_turns") or 0) for d in docs)
    compactions = sum(int((d.get("health") or {}).get("compactions") or 0) for d in docs)
    rollovers = sum(int((d.get("health") or {}).get("context_rollovers") or 0) for d in docs)
    ingested = sum(
        int((d.get("guidance") or {}).get("total_guidance_ingested_tokens_est") or 0)
        for d in docs
    )
    by_model, totals = _aggregate_model_maps(
        mmaps, rate_card=rate_card, active_duration_ms=active_ms
    )
    guidance = _aggregate_guidance(docs)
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
    top: int = 10,
    min_turns: int = 0,
) -> dict[str, Any]:
    """Build a structured analytics report from compiled datasets."""
    root = analytics_dir.expanduser().resolve()
    idx_path = root / "rollups" / "sessions-index.json"
    if not idx_path.is_file():
        raise FileNotFoundError(
            f"compiled analytics index not found: {idx_path} "
            "(run 'agent-logger analytics daily' first)"
        )
    index_data = json.loads(idx_path.read_text(encoding="utf-8"))
    raw_sessions = index_data.get("sessions") or []

    filtered: list[dict[str, Any]] = []
    for doc in raw_sessions:
        if machine and doc.get("machine") != machine:
            continue
        if min_turns > 0:
            t_n = int((doc.get("turns") or {}).get("assistant_turns") or 0)
            if t_n < min_turns:
                continue
        if repository:
            repo_val = str(doc.get("repository") or "").lower()
            if repository.lower() not in repo_val:
                continue
        if since or until:
            by_day = doc.get("by_day") or {}
            days = [d for d in by_day if d != "unknown"]
            if not any(
                (not since or d >= since) and (not until or d <= until) for d in days
            ):
                continue
        filtered.append(doc)

    # Aggregate time breakdown
    wall_ms = sum(float((d.get("turns") or {}).get("wall_duration_ms") or 0.0) for d in filtered)
    active_ms = sum(
        float((d.get("turns") or {}).get("active_duration_ms") or 0.0) for d in filtered
    )
    api_ms = sum(float((d.get("turns") or {}).get("api_duration_ms") or 0.0) for d in filtered)
    tool_ms = sum(float((d.get("turns") or {}).get("tool_duration_ms") or 0.0) for d in filtered)
    total_turns = sum(int((d.get("turns") or {}).get("assistant_turns") or 0) for d in filtered)

    mmaps = [(d.get("usage") or {}).get("by_model") or {} for d in filtered]
    by_model, totals = _aggregate_model_maps(
        mmaps, rate_card=rate_card, active_duration_ms=active_ms
    )

    # Per-machine breakdown
    by_machine_docs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for d in filtered:
        by_machine_docs[str(d.get("machine") or "unknown")].append(d)
    by_machine: dict[str, dict[str, Any]] = {}
    for mname in sorted(by_machine_docs):
        mdocs = by_machine_docs[mname]
        m_act = sum(float((x.get("turns") or {}).get("active_duration_ms") or 0.0) for x in mdocs)
        _, mtot = _aggregate_model_maps(
            [(x.get("usage") or {}).get("by_model") or {} for x in mdocs],
            rate_card=rate_card,
            active_duration_ms=m_act,
        )
        by_machine[mname] = {
            "sessions": len(mdocs),
            "active_minutes": round(m_act / 60_000.0, 2),
            "totals": mtot,
        }

    # Per-repository breakdown
    by_repo_docs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for d in filtered:
        by_repo_docs[str(d.get("repository") or "unclassified")].append(d)
    by_repo: list[dict[str, Any]] = []
    for rname, rdocs in by_repo_docs.items():
        r_act = sum(float((x.get("turns") or {}).get("active_duration_ms") or 0.0) for x in rdocs)
        _, rtot = _aggregate_model_maps(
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

    guidance = _aggregate_guidance(filtered)
    tools = _aggregate_tools(filtered)
    charters = _aggregate_charters(filtered, rate_card=rate_card)

    # Optional before-vs-after guidance impact comparison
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
        "rate_card": rate_card.source_label if rate_card else None,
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

    # 1. Models & $/min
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

    # 2. Machines & Repositories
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

    # 3. Guidance Footprint & Ingestion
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

    # 4. Top Charters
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

    # 5. Tool Reliability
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

    # 6. Before vs After Comparison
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

    return "\n".join(lines).rstrip() + "\n"
