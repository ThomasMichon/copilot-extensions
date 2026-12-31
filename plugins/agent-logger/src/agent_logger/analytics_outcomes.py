"""Pluggable external outcome join contract (``agent-logger.session-outcomes`` v1).

Loads forge-neutral outcome records produced by external adapters (PR merge/CI
state, worktree finalize/claim state, dispatch task terminal state) and
computes outcome-normalized efficiency metrics without embedding forge clients
in ``agent-logger``.

Unmatched sessions stay explicitly ``outcome_status: "unlinked"`` — never
defaulted to success or failure.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_logger.analytics_aggregate import aggregate_model_maps
from agent_logger.analytics_pricing import RateCard

SESSION_OUTCOMES_SCHEMA = "agent-logger.session-outcomes"
SESSION_OUTCOMES_VERSION = 1

_VALID_PR_STATES = frozenset({"merged", "open", "closed", "draft", "unknown"})


@dataclass(frozen=True)
class OutcomeIndex:
    """Indexed ``agent-logger.session-outcomes`` v1 lookup tables."""

    by_session_id: dict[str, dict[str, Any]]
    by_worktree_id: dict[str, dict[str, Any]]
    by_repo_branch: dict[tuple[str, str], dict[str, Any]] | None = None
    by_branch: dict[str, dict[str, Any]] | None = None
    source_label: str | None = None
    record_count: int = 0


def _normalize_pr_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    ref = str(raw.get("ref") or raw.get("url") or "").strip()
    if not ref:
        return None
    state = str(raw.get("state") or raw.get("status") or "unknown").strip().lower()
    if state == "completed":
        state = "merged"
    elif state == "abandoned":
        state = "closed"
    if state not in _VALID_PR_STATES:
        state = "unknown"

    def _opt_int(val: Any) -> int | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            iv = int(val)
        except (TypeError, ValueError):
            return None
        return iv if iv >= 0 else None

    return {
        "ref": ref,
        "provider": str(raw.get("provider") or "unknown").strip().lower() or "unknown",
        "state": state,
        "review_rounds": _opt_int(raw.get("review_rounds")),
        "ci_failures": _opt_int(raw.get("ci_failures")),
        "time_to_merge_s": _opt_int(raw.get("time_to_merge_s")),
    }


def _strict_bool(raw: dict[str, Any], key: str) -> bool:
    val = raw.get(key)
    if val is None:
        return False
    if not isinstance(val, bool):
        raise ValueError(f"worktree field {key!r} must be a JSON boolean, got {val!r}")
    return val


def _normalize_worktree_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    unsettled = raw.get("unsettled_claims")
    try:
        unsettled_int = max(0, int(unsettled)) if unsettled is not None else 0
    except (TypeError, ValueError):
        unsettled_int = 0
    return {
        "finalized": _strict_bool(raw, "finalized"),
        "unsettled_claims": unsettled_int,
        "abandoned": _strict_bool(raw, "abandoned"),
    }


def _normalize_dispatch_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    terminal = str(raw.get("terminal_state") or "unknown").strip().lower() or "unknown"
    try:
        retries = max(0, int(raw.get("claim_retries") or 0))
    except (TypeError, ValueError):
        retries = 0
    try:
        steers = max(0, int(raw.get("steer_count") or 0))
    except (TypeError, ValueError):
        steers = 0
    return {
        "terminal_state": terminal,
        "claim_retries": retries,
        "steer_count": steers,
    }


def _normalize_record(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    sid = str(raw.get("session_id") or "").strip() or None
    wt_id = str(raw.get("worktree_id") or "").strip() or None
    branch = str(raw.get("branch") or "").strip() or None
    repo = str(raw.get("repository") or raw.get("repo") or "").strip() or None
    if sid is None and wt_id is None and branch is None:
        return None
    era = str(raw.get("era") or "").strip() or None

    raw_prs = raw.get("pull_requests")
    prs: list[dict[str, Any]] = []
    if isinstance(raw_prs, list):
        seen_refs: set[str] = set()
        for item in raw_prs:
            norm = _normalize_pr_entry(item)
            if norm is not None and norm["ref"] not in seen_refs:
                seen_refs.add(norm["ref"])
                prs.append(norm)

    wt = _normalize_worktree_entry(raw.get("worktree"))
    dispatch = _normalize_dispatch_entry(raw.get("dispatch_task"))
    has_evidence = bool(prs or wt is not None or dispatch is not None)
    status = "linked" if has_evidence else "unlinked"

    out: dict[str, Any] = {
        "session_id": sid,
        "worktree_id": wt_id,
        "branch": branch,
        "repository": repo,
        "outcome_status": status,
        "pull_requests": prs,
        "worktree": wt,
        "dispatch_task": dispatch,
    }
    if era is not None:
        out["era"] = era
    return out


def _unlinked_record(session_doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "session_id": str(session_doc.get("session_id") or "").strip() or None,
        "worktree_id": str(session_doc.get("worktree_id") or "").strip() or None,
        "branch": str(session_doc.get("branch") or "").strip() or None,
        "outcome_status": "unlinked",
        "pull_requests": [],
        "worktree": None,
        "dispatch_task": None,
    }


def load_session_outcomes(path: Path) -> OutcomeIndex:
    """Load an ``agent-logger.session-outcomes`` v1 JSON or JSONL file."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"outcomes file not found: {resolved}")

    text = resolved.read_text(encoding="utf-8").strip()
    raw_records: list[Any] = []
    if not text:
        return OutcomeIndex(by_session_id={}, by_worktree_id={}, source_label=resolved.name)

    if text.startswith("{"):
        try:
            doc = json.loads(text)
        except json.JSONDecodeError:
            # Fall back to JSONL parsing when multiple JSON objects exist per line.
            for lineno, line in enumerate(text.splitlines(), 1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    raw_records.append(json.loads(stripped))
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"invalid JSONL on line {lineno} of {resolved}: {exc}"
                    ) from exc
        else:
            if not isinstance(doc, dict):
                raise ValueError(f"outcomes root must be a JSON object: {resolved}")
            if "records" in doc:
                schema = doc.get("schema")
                if schema is not None and schema != SESSION_OUTCOMES_SCHEMA:
                    raise ValueError(
                        f"unsupported outcomes schema {schema!r}; "
                        f"expected {SESSION_OUTCOMES_SCHEMA!r}"
                    )
                version = doc.get("version")
                if version is not None and version != SESSION_OUTCOMES_VERSION:
                    raise ValueError(
                        f"unsupported outcomes version {version!r}; "
                        f"expected {SESSION_OUTCOMES_VERSION}"
                    )
                recs = doc.get("records")
                if not isinstance(recs, list):
                    raise ValueError(f"outcomes 'records' must be a list: {resolved}")
                raw_records = recs
            else:
                raw_records = [doc]
    elif text.startswith("["):
        parsed = json.loads(text)
        if not isinstance(parsed, list):
            raise ValueError(f"outcomes JSON array expected: {resolved}")
        raw_records = parsed
    else:
        raise ValueError(f"unrecognized outcomes format in {resolved}")

    by_sid: dict[str, dict[str, Any]] = {}
    wt_candidates: dict[str, list[dict[str, Any]]] = defaultdict(list)
    repo_branch_candidates: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    branch_candidates: dict[str, list[dict[str, Any]]] = defaultdict(list)
    count = 0
    for item in raw_records:
        rec = _normalize_record(item)
        if rec is None:
            continue
        count += 1
        sid = rec.get("session_id")
        if isinstance(sid, str) and sid:
            by_sid[sid] = rec
        wt_id = rec.get("worktree_id")
        if isinstance(wt_id, str) and wt_id:
            wt_candidates[wt_id].append(rec)
        branch = rec.get("branch")
        if isinstance(branch, str) and branch and not sid and not wt_id:
            repo = rec.get("repository")
            if isinstance(repo, str) and repo:
                repo_branch_candidates[(repo.lower(), branch)].append(rec)
            else:
                branch_candidates[branch].append(rec)

    # Only index session-less records into worktree_id / branch fallbacks when unambiguous.
    by_wt: dict[str, dict[str, Any]] = {}
    for wt_id, items in wt_candidates.items():
        sessionless = [x for x in items if not x.get("session_id")]
        if len(sessionless) == 1:
            by_wt[wt_id] = sessionless[0]

    by_repo_branch: dict[tuple[str, str], dict[str, Any]] = {
        key: items[0] for key, items in repo_branch_candidates.items() if len(items) == 1
    }
    by_branch: dict[str, dict[str, Any]] = {
        key: items[0] for key, items in branch_candidates.items() if len(items) == 1
    }

    return OutcomeIndex(
        by_session_id=by_sid,
        by_worktree_id=by_wt,
        by_repo_branch=by_repo_branch,
        by_branch=by_branch,
        source_label=resolved.name,
        record_count=count,
    )


def resolve_session_outcome(
    session_doc: dict[str, Any], index: OutcomeIndex | None
) -> dict[str, Any]:
    """Resolve one session's external outcome, defaulting strictly to ``unlinked``."""
    if index is None:
        return _unlinked_record(session_doc)
    sid = str(session_doc.get("session_id") or "").strip()
    if sid and sid in index.by_session_id:
        return index.by_session_id[sid]
    wt_id = str(session_doc.get("worktree_id") or "").strip()
    if wt_id and wt_id in index.by_worktree_id:
        return index.by_worktree_id[wt_id]
    branch = str(session_doc.get("branch") or "").strip()
    if branch:
        repo = str(session_doc.get("repository") or "").strip().lower()
        if repo and index.by_repo_branch and (repo, branch) in index.by_repo_branch:
            return index.by_repo_branch[(repo, branch)]
        if index.by_branch and branch in index.by_branch:
            return index.by_branch[branch]
    return _unlinked_record(session_doc)


def _reconcile_worktree(prev: dict[str, Any], nxt: dict[str, Any]) -> dict[str, Any]:
    """Deterministically reconcile two worktree snapshots independent of visit order.

    Precedence: ``finalized`` > ``abandoned`` > active/open. On equal lifecycle
    rank, keep ``min(unsettled_claims)`` when finalized and ``max`` otherwise.
    """

    def _rank(w: dict[str, Any]) -> int:
        if w.get("finalized"):
            return 2
        if w.get("abandoned"):
            return 1
        return 0

    r_prev, r_nxt = _rank(prev), _rank(nxt)
    if r_nxt > r_prev:
        return dict(nxt)
    if r_prev > r_nxt:
        return dict(prev)
    c_prev = int(prev.get("unsettled_claims") or 0)
    c_nxt = int(nxt.get("unsettled_claims") or 0)
    merged_claims = min(c_prev, c_nxt) if r_prev == 2 else max(c_prev, c_nxt)
    return {
        "finalized": bool(prev.get("finalized") or nxt.get("finalized")),
        "abandoned": bool(prev.get("abandoned") or nxt.get("abandoned")),
        "unsettled_claims": merged_claims,
    }


def primary_model_for_session(session_doc: dict[str, Any]) -> str:
    """Identify the primary root model for a session analytics document."""
    by_model = (session_doc.get("usage") or {}).get("by_model") or {}
    if not isinstance(by_model, dict) or not by_model:
        return "unknown"
    best_model = "unknown"
    best_key = (-1, -1, -1, "")
    for mname, mdata in by_model.items():
        if not isinstance(mdata, dict):
            continue
        calls = int(mdata.get("calls") or 0)
        sub_calls = int(mdata.get("subagent_calls") or 0)
        root_calls = max(0, calls - sub_calls)
        tokens = int(mdata.get("total_tokens") or 0)
        key = (1 if root_calls > 0 else 0, root_calls, tokens, str(mname))
        if key > best_key:
            best_key = key
            best_model = str(mname)
    return best_model


def aggregate_outcomes(
    session_docs: list[dict[str, Any]],
    index: OutcomeIndex,
    *,
    rate_card: RateCard | None = None,
) -> dict[str, Any]:
    """Aggregate external PR, worktree, and dispatch outcomes across *session_docs*."""
    total_sessions = len(session_docs)
    linked_sessions = 0
    unlinked_sessions = 0
    sessions_with_prs = 0

    pr_states_global: dict[str, str] = {}
    seen_wt_global: dict[str, dict[str, Any]] = {}

    dispatch_linked = 0
    dispatch_states: Counter[str] = Counter()
    era_counts: Counter[str] = Counter()

    all_mmaps: list[dict[str, Any]] = []
    linked_mmaps: list[dict[str, Any]] = []
    model_docs: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(list)

    for doc in session_docs:
        out = resolve_session_outcome(doc, index)
        mmaps = (doc.get("usage") or {}).get("by_model") or {}
        all_mmaps.append(mmaps)
        era = out.get("era")
        if isinstance(era, str) and era:
            era_counts[era] += 1

        primary = primary_model_for_session(doc)
        model_docs[primary].append((doc, out))

        if out.get("outcome_status") == "linked":
            linked_sessions += 1
            linked_mmaps.append(mmaps)
        else:
            unlinked_sessions += 1
            continue

        prs = out.get("pull_requests") or []
        if prs:
            sessions_with_prs += 1
            for pr in prs:
                ref = str(pr.get("ref") or "")
                state = str(pr.get("state") or "unknown")
                if not ref:
                    continue
                prev = pr_states_global.get(ref)
                # Prefer merged > closed > open > draft > unknown if duplicated across sessions.
                rank = {"merged": 4, "closed": 3, "open": 2, "draft": 1, "unknown": 0}
                if prev is None or rank.get(state, 0) > rank.get(prev, 0):
                    pr_states_global[ref] = state

        wt = out.get("worktree")
        if isinstance(wt, dict):
            wt_key = (
                str(out.get("worktree_id") or doc.get("worktree_id") or "").strip()
                or f"session:{doc.get('session_id') or ''}"
            )
            if wt_key not in seen_wt_global:
                seen_wt_global[wt_key] = dict(wt)
            else:
                seen_wt_global[wt_key] = _reconcile_worktree(seen_wt_global[wt_key], wt)

        disp = out.get("dispatch_task")
        if isinstance(disp, dict):
            dispatch_linked += 1
            dispatch_states[str(disp.get("terminal_state") or "unknown")] += 1

    wt_linked = len(seen_wt_global)
    wt_finalized = sum(1 for w in seen_wt_global.values() if w.get("finalized"))
    wt_abandoned = sum(1 for w in seen_wt_global.values() if w.get("abandoned"))
    unsettled_claims_total = sum(
        int(w.get("unsettled_claims") or 0) for w in seen_wt_global.values()
    )

    pr_state_counts = Counter(pr_states_global.values())
    prs_total = len(pr_states_global)
    prs_merged = pr_state_counts.get("merged", 0)
    prs_open = pr_state_counts.get("open", 0) + pr_state_counts.get("draft", 0)
    prs_closed = pr_state_counts.get("closed", 0)

    _, all_totals = aggregate_model_maps(all_mmaps, rate_card=rate_card)
    _, linked_totals = aggregate_model_maps(linked_mmaps, rate_card=rate_card)
    all_cost = (
        None if all_totals.get("unpriced_models") else all_totals.get("cost_usd")
    )
    linked_cost = (
        None if linked_totals.get("unpriced_models") else linked_totals.get("cost_usd")
    )

    by_model: dict[str, dict[str, Any]] = {}
    for mname in sorted(model_docs):
        entries = model_docs[mname]
        m_all_maps = [(d.get("usage") or {}).get("by_model") or {} for d, _ in entries]
        _, m_totals = aggregate_model_maps(m_all_maps, rate_card=rate_card)
        m_linked = sum(1 for _, o in entries if o.get("outcome_status") == "linked")
        m_prs: dict[str, str] = {}
        m_seen_wt: dict[str, dict[str, Any]] = {}
        for d, o in entries:
            for pr in o.get("pull_requests") or []:
                ref = str(pr.get("ref") or "")
                st = str(pr.get("state") or "unknown")
                if ref:
                    rank = {"merged": 4, "closed": 3, "open": 2, "draft": 1, "unknown": 0}
                    if ref not in m_prs or rank.get(st, 0) > rank.get(m_prs[ref], 0):
                        m_prs[ref] = st
            wt = o.get("worktree")
            if isinstance(wt, dict):
                wt_key = (
                    str(o.get("worktree_id") or d.get("worktree_id") or "").strip()
                    or f"session:{d.get('session_id') or ''}"
                )
                if wt_key not in m_seen_wt:
                    m_seen_wt[wt_key] = seen_wt_global.get(wt_key, dict(wt))
                else:
                    m_seen_wt[wt_key] = _reconcile_worktree(m_seen_wt[wt_key], wt)
        m_wt_cnt = len(m_seen_wt)
        m_wt_fin = sum(1 for w in m_seen_wt.values() if w.get("finalized"))
        m_wt_abn = sum(1 for w in m_seen_wt.values() if w.get("abandoned"))
        m_merged = sum(1 for st in m_prs.values() if st == "merged")
        m_cost = None if m_totals.get("unpriced_models") else m_totals.get("cost_usd")
        by_model[mname] = {
            "sessions": len(entries),
            "linked_sessions": m_linked,
            "unique_prs_total": len(m_prs),
            "unique_prs_merged": m_merged,
            "pr_merge_rate": round(m_merged / len(m_prs), 4) if m_prs else None,
            "cost_usd": m_cost,
            "usd_per_merged_pr": (
                round(float(m_cost) / m_merged, 4)
                if m_cost is not None and m_merged > 0
                else None
            ),
            "worktrees_linked": m_wt_cnt,
            "worktrees_finalized": m_wt_fin,
            "worktrees_abandoned": m_wt_abn,
            "worktree_finalize_rate": (
                round(m_wt_fin / m_wt_cnt, 4) if m_wt_cnt > 0 else None
            ),
        }

    return {
        "schema": SESSION_OUTCOMES_SCHEMA,
        "version": SESSION_OUTCOMES_VERSION,
        "source": index.source_label,
        "total_sessions": total_sessions,
        "linked_sessions": linked_sessions,
        "unlinked_sessions": unlinked_sessions,
        "link_rate": (
            round(linked_sessions / total_sessions, 4) if total_sessions > 0 else None
        ),
        "sessions_with_prs": sessions_with_prs,
        "unique_prs_total": prs_total,
        "unique_prs_merged": prs_merged,
        "unique_prs_open": prs_open,
        "unique_prs_closed": prs_closed,
        "pr_merge_rate": round(prs_merged / prs_total, 4) if prs_total > 0 else None,
        "cost_usd_all_sessions": all_cost,
        "cost_usd_linked_sessions": linked_cost,
        "usd_per_merged_pr": (
            round(float(all_cost) / prs_merged, 4)
            if all_cost is not None and prs_merged > 0
            else None
        ),
        "linked_usd_per_merged_pr": (
            round(float(linked_cost) / prs_merged, 4)
            if linked_cost is not None and prs_merged > 0
            else None
        ),
        "worktrees_linked": wt_linked,
        "worktrees_finalized": wt_finalized,
        "worktrees_abandoned": wt_abandoned,
        "worktree_finalize_rate": (
            round(wt_finalized / wt_linked, 4) if wt_linked > 0 else None
        ),
        "total_unsettled_claims": unsettled_claims_total,
        "dispatch_tasks_linked": dispatch_linked,
        "dispatch_by_terminal_state": dict(sorted(dispatch_states.items())),
        "era_counts": dict(sorted(era_counts.items())),
        "by_model": by_model,
    }
