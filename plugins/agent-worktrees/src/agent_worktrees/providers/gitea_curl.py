"""Interpret a Gitea response even if curl failed after receiving it."""

from __future__ import annotations

import json
import subprocess

from .base import ProviderError
from .diagnostics import stderr_tail
from .gitea_pagination import CountedResponse, counted_response


def parse_response(proc: subprocess.CompletedProcess[str], *, counted: bool) -> tuple[int, str] | None:
    body, separator, raw_status = proc.stdout.rpartition("\n")
    raw_status = raw_status.strip()
    if not separator or len(raw_status) != 3 or not raw_status.isascii() or not raw_status.isdecimal():
        return None
    status = int(raw_status)
    if not status:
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
