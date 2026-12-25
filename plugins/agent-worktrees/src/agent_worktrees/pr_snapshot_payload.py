"""Versioned one-shot snapshot boundary for the shared PR observation owner."""

from __future__ import annotations

from dataclasses import asdict
import re

from .pr_contract import Baseline
from .pr_snapshot import PRSnapshot


def snapshot_payload(snapshot: PRSnapshot, repo: str, number: int, provider: str, api_base: str) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema": "agent-worktrees.pr-snapshot", "version": 1,
        "provider": provider, "api_base": api_base, "repo": repo, "pr": number,
        "endpoint": snapshot.endpoint,
        "pr_state": snapshot.pr_state, "merged": snapshot.merged,
        "head_sha": snapshot.head_sha, "base_ref": snapshot.base_ref,
        "base_sha": (
            snapshot.base_sha if isinstance(snapshot.base_sha, str)
            and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", snapshot.base_sha) else ""
        ),
        "mergeable": snapshot.mergeable, "checks_state": snapshot.checks_state,
        "checks_complete": snapshot.checks_complete,
        "check_failures": [asdict(failure) for failure in snapshot.check_failures],
        "title": snapshot.title, "draft": snapshot.draft, "author": snapshot.author,
        "reviews": [asdict(review) for review in snapshot.reviews],
        "reviews_complete": snapshot.reviews_complete,
        "updated_at": snapshot.updated_at,
        "cursor": Baseline.from_snapshot(snapshot).to_cursor(),
        "observation": snapshot.observation.to_dict() if snapshot.observation is not None else None,
    }
    if snapshot.commit_shas:
        payload["commit_shas"] = list(snapshot.commit_shas)
    if snapshot.check_failures_omitted:
        payload["check_failures_omitted"] = snapshot.check_failures_omitted
    if snapshot.superseded_check_failures or snapshot.superseded_check_failures_omitted:
        payload["superseded_check_failures"] = [
            asdict(failure) for failure in snapshot.superseded_check_failures
        ]
        payload["superseded_check_failures_omitted"] = snapshot.superseded_check_failures_omitted
    return payload
