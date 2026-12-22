"""Observed check evidence from Gitea's combined commit status endpoint."""

from __future__ import annotations

import json
from typing import Protocol
from urllib.parse import SplitResult, unquote, urlsplit, urlunsplit

from ..pr_checks import MAX_FAILURES, MAX_TEXT_CHARS, CheckFailure, ChecksReport, diagnostic_text
from .base import ProviderError
from .gitea_pagination import CountedResponse
from .observation_credentials import ObservationCredentialError, ObservationCredentials

_FAILED = ("failure", "error")
_PENDING = ("pending", "warning")


class _StatusReader(Protocol):
    def _api(self, api_base: str, path: str) -> str: ...

    def _curl(
        self, method: str, url: str, token: str | ObservationCredentials,
    ) -> tuple[int, str]: ...


def _safe_parts(value: object) -> SplitResult | None:
    if not isinstance(value, str) or len(value) > MAX_TEXT_CHARS or "\\" in value:
        return None
    if any(not char.isprintable() or char.isspace() for char in value):
        return None
    try:
        parts = urlsplit(value)
        if parts.username is None and parts.password is None:
            return parts
    except ValueError:
        pass
    return None


def _http(parts: SplitResult | None) -> bool:
    return parts is not None and parts.scheme in ("http", "https") and bool(parts.hostname)


def _url(value: object, api_base: str) -> str:
    parts = _safe_parts(value)
    if not isinstance(value, str) or parts is None:
        return ""
    if _http(parts):
        return value
    if not value.startswith("/") or value.startswith("//") or parts.netloc:
        return ""
    path = unquote(parts.path)
    if path.startswith("//") or "\\" in path or ".." in path.split("/") or not path.isprintable():
        return ""
    origin = _safe_parts(api_base)
    if origin is None or not _http(origin):
        return ""
    resolved = urlunsplit((origin.scheme, origin.netloc, parts.path, parts.query, parts.fragment))
    parsed = _safe_parts(resolved)
    return resolved if parsed is not None and _http(parsed) and parsed.netloc == origin.netloc else ""


def combined_status_report(
    data: object,
    *,
    api_base: str = "",
    header_total: int | None = None,
    require_header_total: bool = False,
) -> ChecksReport:
    if not isinstance(data, dict) or not isinstance(statuses := data.get("statuses"), list):
        return ChecksReport()
    total = data.get("total_count", len(statuses))
    complete = type(total) is int and total == len(statuses)
    if header_total is not None:
        complete = complete and type(header_total) is int and header_total == len(statuses)
    elif require_header_total and statuses:
        complete = False

    raw = str(data.get("state", "")).strip().lower()
    if "state" in data and raw not in (*_FAILED, *_PENDING, "success", ""):
        complete = False
    if not statuses:
        if raw in _FAILED:
            return ChecksReport(
                "failure",
                (CheckFailure(
                    "combined commit status", raw, "commit-status",
                    description="Provider aggregate failed without an identified failing status.",
                ),),
                False,
                0,
            )
        return ChecksReport(state="none", complete=True) if complete else ChecksReport()

    pending = raw in _PENDING
    failures: list[CheckFailure] = []
    count = 0
    seen: set[str] = set()
    for status in statuses:
        if not isinstance(status, dict):
            complete = False
            continue
        has_status = "status" in status
        has_state = "state" in status
        s_status = str(status.get("status", "")).strip().lower() if has_status else ""
        s_state = str(status.get("state", "")).strip().lower() if has_state else ""
        if has_status and has_state and s_status != s_state:
            complete = False
            state = ""
        else:
            state = s_status if has_status else s_state
        valid = state in (*_FAILED, *_PENDING, "success")
        complete = complete and valid
        context = status.get("context")
        if isinstance(context, str) and context:
            key = context.casefold()
            if key in seen:
                continue
            seen.add(key)
        pending = pending or state in _PENDING
        if state in _FAILED:
            count += 1
            if len(failures) < MAX_FAILURES:
                failures.append(CheckFailure(
                    diagnostic_text(context) or "(unnamed commit status)",
                    state, "commit-status", _url(status.get("target_url"), api_base),
                    diagnostic_text(status.get("description")),
                ))
    if raw in _FAILED and not count:
        count = 1
        failures.append(CheckFailure(
            "combined commit status", raw, "commit-status",
            description="Provider aggregate failed without an identified failing status.",
        ))
    state = "failure" if count else "pending" if pending else "success" if complete else ""
    return ChecksReport(state, tuple(failures), complete, count - len(failures))


def read_combined_status(
    owner: _StatusReader, repo: str, sha: str, api_base: str, token: str | ObservationCredentials,
) -> ChecksReport:
    if not sha:
        return ChecksReport()
    try:
        response = owner._curl("GET", owner._api(api_base, f"/repos/{repo}/commits/{sha}/status"), token)
        status, body = response
        if status != 200:
            return ChecksReport()
        if isinstance(response, CountedResponse):
            header_total: int | None = response.total_count
            require_header = True
        else:
            header_total, require_header = None, False
        return combined_status_report(
            json.loads(body),
            api_base=api_base,
            header_total=header_total,
            require_header_total=require_header,
        )
    except ObservationCredentialError:
        raise
    except (ProviderError, OSError, json.JSONDecodeError):
        return ChecksReport()


def read_combined_status_state(
    owner: _StatusReader, repo: str, sha: str, api_base: str, token: str | ObservationCredentials,
) -> str:
    """Legacy aggregate rollup helper preserving aggregate-only Gitea payloads."""
    if not sha:
        return ""
    try:
        status, body = owner._curl("GET", owner._api(api_base, f"/repos/{repo}/commits/{sha}/status"), token)
        if status != 200:
            return ""
        data = json.loads(body)
    except ObservationCredentialError:
        raise
    except (ProviderError, OSError, json.JSONDecodeError):
        return ""
    report = combined_status_report(data, api_base=api_base)
    if report.state:
        return report.state
    if not isinstance(data, dict) or not isinstance(statuses := data.get("statuses"), list) or not statuses:
        return ""
    raw = str(data.get("state", "")).strip().lower()
    return "failure" if raw in _FAILED else "pending" if raw in _PENDING else "success" if raw == "success" else ""
