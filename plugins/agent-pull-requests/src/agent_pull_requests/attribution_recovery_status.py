"""Observe an edit-correlated provider status without replaying a description write."""

from __future__ import annotations

import time
import hashlib
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from .attribution_recovery_proof import mapping
from .protocol_base import ResolvedToken, http_json_request
from .protocol_gitea import GiteaProtocolDriver
from .repo_config import ResolvedRepoConfig

STATUS_PREFIX = "attribution-recovery:"


def _get(
    driver: GiteaProtocolDriver, config: ResolvedRepoConfig, token: ResolvedToken, path: str, deadline: float,
) -> dict[str, Any]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return {}
    try:
        status, body, _ = http_json_request(
            "GET", driver._api(config, path), headers=driver._headers(token),
            timeout=min(5.0, remaining), max_bytes=1_048_576,
        )
        return mapping(body) if status == 200 else {}
    except (OSError, RuntimeError, ValueError):
        return {}


def _correlated_status(
    driver: GiteaProtocolDriver, config: ResolvedRepoConfig, token: ResolvedToken,
    *, repo_id: int, number: int, pr_id: int, head: str, branch: str,
    workflow: str, context: str, edit: str, deadline: float,
) -> dict[str, object] | None:
    path = driver._repo_path(config.repo)
    combined = _get(driver, config, token, f"{path}/commits/{head}/status?limit=100", deadline)
    statuses = combined.get("statuses")
    if combined.get("sha") != head or mapping(combined.get("repository")).get("id") != repo_id:
        return None
    selected = [row for row in statuses if mapping(row).get("context") == context] if isinstance(statuses, list) else []
    if len(selected) != 1:
        return None
    row = mapping(selected[0])
    creator = mapping(row.get("creator"))
    target, status_id, state = row.get("target_url"), row.get("id"), row.get("status")
    if (
        row.get("description") != STATUS_PREFIX + edit
        or creator.get("id") != -2 or creator.get("login") != "gitea-actions"
        or not isinstance(target, str) or type(status_id) is not int or status_id < 1
        or state not in ("success", "failure", "error")
    ):
        return None
    site, link = urlsplit(config.api_base), urlsplit(target)
    run_base = f"{site.path.rstrip('/')}/{config.repo}/actions/runs/"
    suffix = link.path.removeprefix(run_base)
    if (
        link.scheme != site.scheme or link.netloc.casefold() != site.netloc.casefold()
        or link.query or link.fragment or not link.path.startswith(run_base)
        or not suffix.isascii() or not suffix.isdecimal() or len(suffix) > 16
    ):
        return None
    query = urlencode({"head_sha": head, "event": "pull_request", "limit": 30})
    runs = _get(
        driver, config, token, f"{path}/actions/workflows/{quote(workflow, safe='')}/runs?{query}", deadline,
    ).get("workflow_runs")
    matches = [
        mapping(item) for item in runs
        if mapping(item).get("html_url") == target and mapping(item).get("run_number") == int(suffix)
    ] if isinstance(runs, list) else []
    if len(matches) != 1:
        return None
    run = matches[0]
    prs = run.get("pull_requests")
    if (
        run.get("event") != "pull_request" or run.get("head_sha") != head
        or run.get("repository_id") != repo_id or run.get("run_attempt") != 1
        or run.get("path") not in (f"{workflow}@refs/pull/{number}/head", f"{workflow}@refs/heads/{branch}")
        or not isinstance(prs, list) or len(prs) != 1
        or mapping(prs[0]).get("id") != pr_id or mapping(prs[0]).get("number") != number
        or mapping(mapping(prs[0]).get("head")).get("sha") != head
        or run.get("status") != "completed"
    ):
        return None
    expected = "success" if state == "success" else "failure"
    if run.get("conclusion") != expected:
        return None
    latest = _get(driver, config, token, f"{path}/commits/{head}/status?limit=100", deadline)
    latest_rows = latest.get("statuses")
    if latest.get("sha") != head or mapping(latest.get("repository")).get("id") != repo_id or not isinstance(latest_rows, list):
        return None
    if [entry for entry in latest_rows if mapping(entry).get("context") == context] != [row]:
        return None
    return {"state": expected, "status_id": status_id, "run_number": int(suffix)}


def observe_edit_status(
    driver: GiteaProtocolDriver, config: ResolvedRepoConfig, token: ResolvedToken,
    *, repo_id: int, number: int, pr_id: int, head: str, branch: str,
    workflow: str, context: str, edit: str, body_digest: str, revision: int, timeout: int,
) -> dict[str, object]:
    subject: dict[str, object] = {"head": head, "context": context, "edit": edit}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            observed = _correlated_status(
                driver, config, token, repo_id=repo_id, number=number, pr_id=pr_id, head=head, branch=branch,
                workflow=workflow, context=context, edit=edit, deadline=deadline,
            )
        except ValueError:
            observed = None
        if observed is not None:
            current = _get(driver, config, token, f"{driver._repo_path(config.repo)}/pulls/{number}", deadline)
            body = current.get("body")
            native_head = mapping(current.get("head"))
            if (
                current.get("id") == pr_id and current.get("number") == number
                and current.get("content_version") == revision and isinstance(body, str)
                and hashlib.sha256(body.encode()).hexdigest() == body_digest
                and native_head.get("sha") == head and native_head.get("ref") == branch
                and mapping(native_head.get("repo")).get("id") == repo_id
            ):
                return {**subject, **observed}
        time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
    return {**subject, "state": "unverified", "reason": "no edit-correlated required status before the deadline"}
