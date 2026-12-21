"""Interpret a Gitea response even if curl failed after receiving it."""

from __future__ import annotations

from email.utils import parsedate_to_datetime
import json
import subprocess

from .base import ProviderError
from .diagnostics import stderr_tail
from .gitea_pagination import CountedResponse, counted_response


def _http_status(raw_status: str) -> int | None:
    text = raw_status.strip()
    if len(text) != 3 or not text.isascii() or not text.isdecimal():
        return None
    status = int(text)
    return status or None


def parse_response(proc: subprocess.CompletedProcess[str], *, counted: bool) -> tuple[int, str] | None:
    body, separator, raw_status = proc.stdout.rpartition("\n")
    status = _http_status(raw_status) if separator else None
    if status is None:
        return None
    response = counted_response(status, body) if counted else (status, body)
    if proc.returncode:
        if not 200 <= status < 300:
            return None
        if isinstance(response, CountedResponse) and response.total_count is None:
            return None
        if status != 204:
            try:
                json.loads(response[1])
            except (ValueError, RecursionError):
                return None
    return response


def parse_dated_response(proc: subprocess.CompletedProcess[str]) -> tuple[int, str, str] | None:
    """Recover a complete HTTP 200 JSON + Date response even after a curl teardown error."""
    parts = proc.stdout.rsplit("\n", 2)
    if len(parts) != 3:
        return None
    body, date_header, raw_status = parts
    status = _http_status(raw_status)
    if status != 200:
        return None
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            return None
        parsedate_to_datetime(date_header.strip())
    except (ValueError, TypeError, RecursionError):
        return None
    return status, date_header, body


def transport_failure(proc: subprocess.CompletedProcess[str], token: str) -> ProviderError:
    stderr = stderr_tail(proc.stderr, token)
    message = (
        f"curl failed talking to Gitea (exit code {proc.returncode})"
        if proc.returncode else "curl did not receive an HTTP status from Gitea (exit code 0)"
    )
    return ProviderError(
        message + (f": {stderr}" if stderr else "."),
        transient=True, error_kind="transport_failure",
        details={"exit_code": proc.returncode, "stderr": stderr},
    )
