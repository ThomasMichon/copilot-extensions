"""Provider-state reconciliation helpers for ``agent-pull-requests --key`` mutations."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .cli_idempotency import ReconcileResult

_RECONCILE_CREATE_QUERY = (
    "query($owner: String!, $name: String!, $head: String!) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequests(first: 25, headRefName: $head, states: [OPEN, CLOSED, MERGED], "
    "orderBy: {field: CREATED_AT, direction: DESC}) { "
    "nodes { number url title body isDraft headRefName baseRefName state createdAt } } } }"
)


def _parse_iso_epoch(raw: object) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    with contextlib.suppress(ValueError):
        return datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp()
    return None


def capture_github_create_attempt_meta(
    repo: str,
    head: str,
    base: str | None,
    title: str,
    body: str,
    draft: bool,
) -> dict[str, object]:
    """Snapshot pre-existing PR numbers on ``(repo, head)`` before dispatching create."""
    from . import __main__ as main_mod
    from .github_contract import parse_repo_slug

    preexisting: list[int] = []
    baseline_captured = False
    with contextlib.suppress(Exception):
        if main_mod._run_agent_worktrees_gh is not main_mod._DEFAULT_RUN_AGENT_WORKTREES_GH:
            owner, name = parse_repo_slug(repo)
            gh_args = [
                "api",
                "graphql",
                "-F",
                f"owner={owner}",
                "-F",
                f"name={name}",
                "-F",
                f"head={head}",
                "-f",
                f"query={_RECONCILE_CREATE_QUERY}",
            ]
            payload = main_mod._run_agent_worktrees_gh(repo, gh_args, timeout=15.0)
            data = payload.get("data")
            repo_node = data.get("repository") if isinstance(data, Mapping) else None
            prs = repo_node.get("pullRequests") if isinstance(repo_node, Mapping) else None
            nodes = prs.get("nodes") if isinstance(prs, Mapping) else None
            if isinstance(nodes, list):
                preexisting = [
                    int(n["number"])
                    for n in nodes
                    if isinstance(n, Mapping) and int(n.get("number") or 0) > 0
                ]
                baseline_captured = True
        else:
            from .protocol_drivers import resolve_driver_and_config

            driver, config = resolve_driver_and_config(repo=repo, verb="create")
            pulls = driver.list_pulls(repo, state="all", limit=25, config=config)
            preexisting = [
                int(n["number"])
                for n in pulls
                if isinstance(n, Mapping)
                and str(n.get("headRefName") or n.get("head_branch") or "") == head
                and int(n.get("number") or 0) > 0
            ]
            baseline_captured = True
    return {
        "dispatched_at": time.time(),
        "baseline_captured": baseline_captured,
        "preexisting_numbers": preexisting,
        "title": title,
        "body": body,
        "base": base,
        "draft": bool(draft),
        "head": head,
    }


def reconcile_github_create(
    repo: str,
    head: str,
    base: str | None,
    *,
    worktree_id: str,
    claimant_dir: Path | None,
    journal_claim: Callable[..., str | None],
    raw_key: str,
    attempt_meta: Mapping[str, Any] | None = None,
) -> ReconcileResult:
    from . import __main__ as main_mod
    from .cli_convergence import record_created_pr_artifact
    from .github_contract import parse_repo_slug

    meta = dict(attempt_meta or {})
    baseline_captured = bool(meta.get("baseline_captured", False))
    raw_pre = meta.get("preexisting_numbers")
    preexisting = (
        {int(x) for x in raw_pre if isinstance(x, int)}
        if isinstance(raw_pre, list)
        else set()
    )
    dispatched_at = float(meta.get("dispatched_at") or 0.0)
    expected_title = meta.get("title")
    expected_body = meta.get("body")

    try:
        if main_mod._run_agent_worktrees_gh is not main_mod._DEFAULT_RUN_AGENT_WORKTREES_GH:
            owner, name = parse_repo_slug(repo)
            gh_args = [
                "api",
                "graphql",
                "-F",
                f"owner={owner}",
                "-F",
                f"name={name}",
                "-F",
                f"head={head}",
                "-f",
                f"query={_RECONCILE_CREATE_QUERY}",
            ]
            payload = main_mod._run_agent_worktrees_gh(repo, gh_args, timeout=20.0)
            data = payload.get("data")
            repo_node = data.get("repository") if isinstance(data, Mapping) else None
            prs = repo_node.get("pullRequests") if isinstance(repo_node, Mapping) else None
            nodes = prs.get("nodes") if isinstance(prs, Mapping) else None
            if not isinstance(nodes, list):
                raise RuntimeError("missing pullRequests.nodes in reconciliation response")
        else:
            from .protocol_drivers import resolve_driver_and_config

            driver, config = resolve_driver_and_config(repo=repo, verb="create")
            pulls = driver.list_pulls(repo, state="all", limit=25, config=config)
            nodes = [
                n for n in pulls
                if isinstance(n, Mapping)
                and str(n.get("headRefName") or n.get("head_branch") or "") == head
            ]
    except Exception as exc:
        return (
            "uncertain",
            f"previous GitHub create with --key {raw_key!r} left an unconfirmed "
            f"outcome and reconciliation failed ({exc}); check PR status before retrying",
        )
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        num = int(node.get("number") or 0)
        url = str(node.get("url") or "")
        if num <= 0 or not url:
            continue
        if base is not None and str(node.get("baseRefName") or "") != base:
            continue
        if baseline_captured:
            if num in preexisting:
                continue
        else:
            created_ts = _parse_iso_epoch(node.get("createdAt"))
            if created_ts is None:
                return (
                    "uncertain",
                    f"previous GitHub create with --key {raw_key!r} cannot correlate "
                    f"PR #{num} without createdAt; check PR status before retrying",
                )
            if dispatched_at > 0 and created_ts < (dispatched_at - 2.0):
                continue
            if dispatched_at > 0 and created_ts < dispatched_at:
                return (
                    "uncertain",
                    f"previous GitHub create with --key {raw_key!r} overlaps PR #{num} "
                    "within clock skew without a pre-dispatch baseline; reconcile manually",
                )
        node_title = str(node.get("title") or "")
        node_body = str(node.get("body") or "")
        if (
            (isinstance(expected_title, str) and node_title != expected_title)
            or (isinstance(expected_body, str) and node_body != expected_body)
        ):
            return (
                "uncertain",
                f"post-attempt PR #{num} on {head!r} does not match expected title/body "
                f"for --key {raw_key!r}; reconcile before retrying",
            )
        node_state = str(node.get("state") or "OPEN").upper()
        claim_err: str | None = None
        if node_state == "OPEN":
            claim_note = f"PR #{num} ({repo})"
            claim_err = (
                journal_claim(worktree_id, url, note=claim_note, claimant_dir=claimant_dir)
                if claimant_dir is not None
                else journal_claim(worktree_id, url, note=claim_note)
            )
        record_created_pr_artifact(repo, num, url)
        reconciled: dict[str, Any] = {
            "repo": repo,
            "number": num,
            "url": url,
            "head": str(node.get("headRefName") or head),
            "base": str(node.get("baseRefName") or base or ""),
            "title": node_title,
            "state": node_state.lower(),
            "draft": bool(node.get("isDraft", False)),
            "claimed_by": (worktree_id if claim_err is None else None)
            if node_state == "OPEN"
            else None,
            "created": True,
        }
        return ("applied", reconciled)
    return ("not_applied", None)


def reconcile_github_merge(
    repo: str,
    number: int,
    method: str,
    auto: bool,
    *,
    raw_key: str,
) -> ReconcileResult:
    from . import __main__ as main_mod

    try:
        status = main_mod._github_status(repo, number)
    except Exception as exc:
        return (
            "uncertain",
            f"previous GitHub merge with --key {raw_key!r} left an unconfirmed "
            f"outcome and reconciliation failed ({exc}); check PR status before retrying",
        )
    pr_state = str(status.get("state") or "").lower()
    if bool(status.get("merged")) or pr_state == "merged":
        return (
            "applied",
            {
                "repo": repo,
                "number": number,
                "merged": True,
                "method": method,
                "auto": auto,
                "message": f"reconciled merged PR {repo}#{number}",
            },
        )
    if pr_state == "open" and not auto:
        return ("not_applied", None)
    return (
        "uncertain",
        f"previous GitHub merge with --key {raw_key!r} left PR {repo}#{number} in "
        f"state {pr_state!r}; reconcile before retrying",
    )
