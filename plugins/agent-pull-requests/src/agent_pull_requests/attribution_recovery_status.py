"""Observe native results only when the provider independently binds the body edit."""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .attribution_recovery_proof import mapping
from .attribution_status_http import read_json
from .protocol_base import ResolvedToken
from .protocol_gitea import GiteaProtocolDriver
from .repo_config import ResolvedRepoConfig

STATUS_PREFIX = "attribution-recovery:"


@dataclass(frozen=True)
class EditSubject:
    repo_id: int
    number: int
    pr_id: int
    head: str
    branch: str
    workflow: str
    context: str
    edit: str
    previous_digest: str
    body_digest: str
    revision: int


@dataclass(frozen=True)
class NativeStatus:
    state: str
    status_id: int
    run_id: int
    target: str


def _integer(value: object, expected: int) -> bool:
    return type(value) is int and value == expected


def _get(
    driver: GiteaProtocolDriver, config: ResolvedRepoConfig, token: ResolvedToken, path: str, deadline: float,
) -> dict[str, Any]:
    return read_json(driver._api(config, path), driver._headers(token), deadline)


def _status(data: dict[str, Any], subject: EditSubject, config: ResolvedRepoConfig) -> NativeStatus | None:
    rows = data.get("statuses")
    if (
        data.get("sha") != subject.head or not _integer(mapping(data.get("repository")).get("id"), subject.repo_id)
        or not isinstance(rows, list)
    ):
        return None
    selected = [mapping(row) for row in rows if mapping(row).get("context") == subject.context]
    if len(selected) != 1:
        return None
    row = selected[0]
    creator = mapping(row.get("creator"))
    target, status_id, state = row.get("target_url"), row.get("id"), row.get("status")
    if (
        row.get("description") != f"{STATUS_PREFIX}{subject.edit}:{subject.previous_digest}"
        or not _integer(creator.get("id"), -2) or creator.get("login") != "gitea-actions"
        or not isinstance(target, str) or type(status_id) is not int or status_id < 1
        or state not in ("success", "failure", "error")
    ):
        return None
    site, link = urlsplit(config.api_base), urlsplit(target)
    run_path = f"{site.path.rstrip('/')}/{config.repo}/actions/runs/"
    suffix = link.path.removeprefix(run_path)
    if (
        link.scheme != site.scheme or link.netloc.casefold() != site.netloc.casefold()
        or link.query or link.fragment or not link.path.startswith(run_path)
        or re.fullmatch(r"[1-9][0-9]{0,17}", suffix) is None
    ):
        return None
    return NativeStatus("success" if state == "success" else "failure", status_id, int(suffix), target)


def _run_number(run: dict[str, Any], status: NativeStatus, subject: EditSubject) -> int | None:
    prs = run.get("pull_requests")
    if (
        not _integer(run.get("id"), status.run_id) or run.get("html_url") != status.target
        or run.get("event") != "pull_request" or run.get("head_sha") != subject.head
        or not _integer(mapping(run.get("repository")).get("id"), subject.repo_id)
        or not _integer(run.get("run_attempt"), 1)
        or run.get("path") not in (
            f"{subject.workflow}@refs/pull/{subject.number}/head", f"{subject.workflow}@refs/heads/{subject.branch}",
        )
        or not isinstance(prs, list) or len(prs) != 1
        or not _integer(mapping(prs[0]).get("id"), subject.pr_id)
        or not _integer(mapping(prs[0]).get("number"), subject.number)
        or mapping(mapping(prs[0]).get("head")).get("sha") != subject.head
        or run.get("status") != "completed" or run.get("conclusion") != status.state
    ):
        return None
    run_number = run.get("run_number")
    return run_number if type(run_number) is int and run_number > 0 else None


def _still_current(current: dict[str, Any], subject: EditSubject) -> bool:
    body, head = current.get("body"), mapping(current.get("head"))
    return (
        _integer(current.get("id"), subject.pr_id) and _integer(current.get("number"), subject.number)
        and _integer(current.get("content_version"), subject.revision)
        and isinstance(body, str) and hashlib.sha256(body.encode()).hexdigest() == subject.body_digest
        and head.get("sha") == subject.head and head.get("ref") == subject.branch
        and _integer(mapping(head.get("repo")).get("id"), subject.repo_id)
    )


def observe_edit_status(
    driver: GiteaProtocolDriver, config: ResolvedRepoConfig, token: ResolvedToken,
    *, subject: EditSubject, timeout: int,
) -> dict[str, object]:
    result: dict[str, object] = {"head": subject.head, "context": subject.context, "edit": subject.edit}
    deadline = time.monotonic() + timeout
    path = driver._repo_path(config.repo)
    combined = f"{path}/commits/{subject.head}/status?limit=100"
    while time.monotonic() < deadline:
        try:
            status = _status(_get(driver, config, token, combined, deadline), subject, config)
            if status is not None:
                run = _get(driver, config, token, f"{path}/actions/runs/{status.run_id}", deadline)
                run_number = _run_number(run, status, subject)
                if run_number is not None:
                    current = _get(driver, config, token, f"{path}/pulls/{subject.number}", deadline)
                    latest = _status(_get(driver, config, token, combined, deadline), subject, config)
                    if _still_current(current, subject) and latest == status and time.monotonic() < deadline:
                        # Custom descriptions and URLs are supplied by the publisher.
                        # Gitea exposes a shared Actions creator, not the task that wrote them.
                        return {
                            **result, "state": "unverified",
                            "reason": "a matching status and run were observed, but Gitea does not authenticate their publishing-job link",
                        }
        except (TypeError, ValueError):
            pass
        time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
    return {
        **result, "state": "unverified",
        "reason": "no required status with native body-edit and publishing-run evidence before the deadline",
    }
