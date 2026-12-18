"""PR normalization, head-aware merging, PR-status enrichment, and actionable-PR detection."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fleet_steward_schema import row_to_worktree
from fleet_steward_store import upsert_worktree

_ACTIONABLE_REVIEW_STATES = frozenset({"changes_requested", "request_changes"})
_TERMINAL_PR_STATES = frozenset({"merged", "closed"})
_FAILED_CHECK_CONCLUSIONS = frozenset(
    {"failure", "error", "timed_out", "action_required", "startup_failure"}
)
_PASSING_CHECK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_PENDING_CHECK_STATES = frozenset({"pending", "in_progress", "queued", "expected", "waiting", "requested", ""})
_HEAD_SPECIFIC_PR_FIELDS = ("review_state", "checks_state", "merge_ready")


def normalize_pr_entry(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        num = raw.get("number")
        if num is None:
            return None
        entry: dict[str, Any] = {
            "number": int(num) if str(num).isdigit() else num,
            "repo": str(raw.get("repo") or "").strip(),
        }
        raw_state = raw.get("state")
        if isinstance(raw_state, str) and raw_state.strip():
            entry["state"] = raw_state.strip().lower()
        for key in ("url", "review_state", "checks_state", "merge_ready", "provider", "head_sha"):
            if key in raw and raw.get(key) is not None and raw.get(key) != "":
                entry[key] = raw[key]
        return entry
    if isinstance(raw, str) and "#" in raw:
        repo, num_s = raw.rsplit("#", 1)
        if num_s.strip().isdigit():
            # Bare string PR ref carries no lifecycle state; omit 'state' so it cannot overwrite terminal state.
            return {"repo": repo.strip(), "number": int(num_s.strip())}
    return None


def merge_pr_lists(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge live PR observations without clobbering richer metadata or terminal state."""
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in existing:
        norm = normalize_pr_entry(item)
        if norm is not None:
            by_key[(norm["repo"].lower(), str(norm["number"]))] = dict(norm)
    for item in incoming:
        norm = normalize_pr_entry(item)
        if norm is None:
            continue
        key = (norm["repo"].lower(), str(norm["number"]))
        prev = by_key.get(key, {})
        merged = dict(prev)
        prev_sha = str(prev.get("head_sha") or "").strip()
        new_sha = str(norm.get("head_sha") or "").strip()
        if prev_sha and new_sha and prev_sha != new_sha:
            for stale_k in _HEAD_SPECIFIC_PR_FIELDS:
                merged.pop(stale_k, None)
        for k, v in norm.items():
            if k == "state":
                prev_st = str(prev.get("state") or "").lower()
                if prev_st in _TERMINAL_PR_STATES and str(v).lower() not in _TERMINAL_PR_STATES:
                    continue
            merged[k] = v
        if "state" not in merged:
            merged["state"] = "open"
        by_key[key] = merged
    return [by_key[k] for k in sorted(by_key)]


def _rollup_checks_state(rollup: list[Any]) -> str:
    """Classify a GitHub ``statusCheckRollup`` list into failure, pending, success, or unknown."""
    parsed: list[str] = []
    for c in rollup:
        if not isinstance(c, dict):
            continue
        status = str(c.get("status") or "").strip().lower()
        conclusion = str(c.get("conclusion") or c.get("state") or "").strip().lower()
        if status in ("in_progress", "queued", "pending", "waiting", "requested"):
            parsed.append("pending")
        elif conclusion in _FAILED_CHECK_CONCLUSIONS:
            parsed.append("failure")
        elif conclusion in _PASSING_CHECK_CONCLUSIONS:
            parsed.append("success")
        elif conclusion in _PENDING_CHECK_STATES:
            parsed.append("pending")
        else:
            parsed.append("unknown")
    if not parsed:
        return ""
    if any(s == "failure" for s in parsed):
        return "failure"
    if any(s == "pending" for s in parsed):
        return "pending"
    if all(s == "success" for s in parsed):
        return "success"
    return "unknown"


def extract_pr_status_enrichment(payload: Any) -> dict[tuple[str, str], dict[str, Any]]:
    """Parse ``agent-pull-requests status --json`` / ``pr-status --json`` / ``gh pr view --json``."""
    entries: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        if isinstance(payload.get("prs"), list):
            entries = [x for x in payload["prs"] if isinstance(x, dict)]
            # `pr-status --all --json` also carries the active PR's top-level `live` evidence.
            if payload.get("pr") is not None or payload.get("number") is not None:
                entries.append(payload)
        elif isinstance(payload.get("items"), list):
            entries = [x for x in payload["items"] if isinstance(x, dict)]
        else:
            entries = [payload]
    elif isinstance(payload, list):
        entries = [x for x in payload if isinstance(x, dict)]

    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in entries:
        num = item.get("pr") if item.get("pr") is not None else item.get("number")
        if num is None:
            continue
        repo = str(item.get("repo") or "").strip()
        raw_live = item.get("live")
        live_block: dict[str, Any] = raw_live if isinstance(raw_live, dict) else {}
        pr_state = str(
            item.get("pr_state") or live_block.get("pr_state") or item.get("state") or live_block.get("state") or "open"
        ).strip().lower()
        if item.get("merged") is True or live_block.get("merged") is True or item.get("mergedAt"):
            pr_state = "merged"

        head_sha = str(
            item.get("head_sha") or item.get("headRefOid") or live_block.get("head_sha") or ""
        ).strip()

        review_observed = False
        review_state = ""
        if "review_state" in item:
            review_observed = True
            review_state = str(item.get("review_state") or "").strip().lower()
        elif "verdict" in live_block:
            review_observed = True
            v_str = str(live_block.get("verdict") or "").strip().lower()
            review_state = "changes_requested" if v_str == "request_changes" else v_str
        elif isinstance(item.get("reviewDecision"), str) and item["reviewDecision"].strip():
            review_observed = True
            review_state = item["reviewDecision"].strip().lower()
        elif isinstance(item.get("reviews"), list):
            review_observed = True
            latest_by_reviewer: dict[str, str] = {}
            for idx, rv in enumerate(item["reviews"]):
                if not isinstance(rv, dict) or rv.get("dismissed") or rv.get("stale"):
                    continue
                st = str(rv.get("state") or "").strip().lower()
                if st not in ("changes_requested", "request_changes", "approved"):
                    continue
                norm_st = "changes_requested" if st == "request_changes" else st
                raw_author = rv.get("author") or rv.get("user")
                reviewer = (
                    str(raw_author.get("login") or "").strip().lower()
                    if isinstance(raw_author, dict)
                    else str(raw_author or f"anon:{idx}").strip().lower()
                )
                latest_by_reviewer[reviewer] = norm_st
            if any(v == "changes_requested" for v in latest_by_reviewer.values()):
                review_state = "changes_requested"
            elif any(v == "approved" for v in latest_by_reviewer.values()):
                review_state = "approved"
        elif "reviewDecision" in item:
            review_observed = True
            review_state = ""

        checks_observed = False
        checks_state = ""
        if "checks_state" in item:
            checks_observed = True
            checks_state = str(item.get("checks_state") or "").strip().lower()
        elif "checks_state" in live_block:
            checks_observed = True
            checks_state = str(live_block.get("checks_state") or "").strip().lower()
        rollup = item.get("statusCheckRollup")
        if isinstance(rollup, list) and rollup and not checks_observed:
            checks_observed = True
            checks_state = _rollup_checks_state(rollup)

        raw_merge = item.get("merge")
        merge_info: dict[str, Any] = raw_merge if isinstance(raw_merge, dict) else {}
        merge_ready_observed = False
        merge_ready_val = False
        if "merge_ready" in item and isinstance(item["merge_ready"], bool):
            merge_ready_observed = True
            merge_ready_val = item["merge_ready"]
        elif "ready_for_direct_merge" in merge_info and isinstance(merge_info["ready_for_direct_merge"], bool):
            merge_ready_observed = True
            merge_ready_val = merge_info["ready_for_direct_merge"]
        elif checks_observed and checks_state != "success":
            # Invalidate stale cached merge_ready when fresh check evidence is not passing.
            merge_ready_observed = True
            merge_ready_val = False

        enriched: dict[str, Any] = {
            "repo": repo,
            "number": int(num) if str(num).isdigit() else num,
            "state": pr_state,
        }
        if head_sha:
            enriched["head_sha"] = head_sha
        if review_observed:
            enriched["review_state"] = review_state
        if checks_observed:
            enriched["checks_state"] = checks_state
        if merge_ready_observed:
            enriched["merge_ready"] = merge_ready_val
        by_key[(repo.lower(), str(enriched["number"]))] = enriched
    return by_key


def apply_pr_enrichment(
    conn: sqlite3.Connection,
    pr_enrich: dict[tuple[str, str], dict[str, Any]],
    *,
    now: str,
    updated: list[str],
) -> None:
    """Overlay explicit PR-status enrichment onto tracked non-finalized worktrees."""
    if not pr_enrich:
        return
    all_rows = [
        row_to_worktree(r)
        for r in conn.execute("SELECT * FROM worktrees WHERE disposition != 'finalized'").fetchall()
    ]
    repos_by_num: dict[str, set[str]] = {}
    for wt in all_rows:
        for pr in wt.get("active_prs") or []:
            if isinstance(pr, dict) and pr.get("number") is not None:
                repos_by_num.setdefault(str(pr["number"]), set()).add(str(pr.get("repo") or "").strip().lower())
    for wt in all_rows:
        cur_prs = wt.get("active_prs") or []
        if not cur_prs:
            continue
        new_prs: list[dict[str, Any]] = []
        changed = False
        for pr in cur_prs:
            if not isinstance(pr, dict) or pr.get("number") is None:
                new_prs.append(pr)
                continue
            repo_l = str(pr.get("repo") or "").strip().lower()
            num_s = str(pr.get("number"))
            match = pr_enrich.get((repo_l, num_s))
            if match is None and ("", num_s) in pr_enrich and len(repos_by_num.get(num_s, set())) == 1:
                match = {**pr_enrich[("", num_s)], "repo": str(pr.get("repo") or "").strip()}
            elif match is None and not repo_l:
                cands = [v for (rk, nk), v in pr_enrich.items() if nk == num_s]
                if len(cands) == 1:
                    match = cands[0]
            if match is not None:
                base_pr = dict(pr)
                prev_sha = str(base_pr.get("head_sha") or "").strip()
                new_sha = str(match.get("head_sha") or "").strip()
                if prev_sha and new_sha and prev_sha != new_sha:
                    for stale_k in _HEAD_SPECIFIC_PR_FIELDS:
                        base_pr.pop(stale_k, None)
                merged_pr = {**base_pr, **match}
                if merged_pr != pr:
                    changed = True
                new_prs.append(merged_pr)
            else:
                new_prs.append(pr)
        if changed:
            upsert_worktree(
                conn,
                wt["worktree_id"],
                active_prs=new_prs,
                last_delta_at=now,
                updated_at=now,
                commit=False,
            )
            if wt["worktree_id"] not in updated:
                updated.append(wt["worktree_id"])


def detect_pr_actions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Surface open PRs needing immediate author follow-up (changes_requested, failing CI, or merge-ready)."""
    actions: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT worktree_id, short_id, host, disposition, active_prs_json FROM worktrees WHERE disposition != 'finalized'"
    ).fetchall()
    for r in rows:
        try:
            prs = json.loads(r["active_prs_json"] or "[]")
        except json.JSONDecodeError:
            continue
        if not isinstance(prs, list):
            continue
        for pr in prs:
            if not isinstance(pr, dict):
                continue
            state = str(pr.get("state") or "open").strip().lower()
            if state in ("merged", "closed", "draft"):
                continue
            review_state = str(pr.get("review_state") or "").strip().lower()
            checks_state = str(pr.get("checks_state") or "").strip().lower()
            merge_ready = pr.get("merge_ready") is True
            reason = ""
            if review_state in _ACTIONABLE_REVIEW_STATES:
                reason = "changes_requested"
            elif checks_state in ("failure", "error"):
                reason = "checks_failed"
            elif merge_ready:
                reason = "merge_ready"
            if reason:
                repo = str(pr.get("repo") or "").strip()
                num = pr.get("number")
                pr_label = f"{repo}#{num}" if repo else f"#{num}"
                actions.append(
                    {
                        "worktree_id": str(r["worktree_id"]),
                        "short_id": str(r["short_id"]),
                        "host": str(r["host"]),
                        "disposition": str(r["disposition"]),
                        "pr": pr_label,
                        "reason": reason,
                    }
                )
    actions.sort(key=lambda a: (0 if a["reason"] == "changes_requested" else 1, a["short_id"], a["pr"]))
    return actions
