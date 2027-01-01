"""Bridge compatibility exports and its unchanged legacy-resolve retry policy."""

from __future__ import annotations

import re
from collections.abc import Mapping

from agent_procutil.diagnostics import (
    _INPUT_LIMIT,
    _normalized_text as _normalized_text,
    _safe_text as _safe_text,
    structured_resolver_error as structured_resolver_error,
)

_UNKNOWN_OPTION = re.compile(
    r"(?:unrecognized arguments|no such option):[^\r\n]*--bridge\b",
    re.IGNORECASE,
)
_STDERR_WITH_STRUCTURED_ERROR_LIMIT = 400
_STDERR_ONLY_LIMIT = 800
_ELLIPSIS = " ... "
_OVERSIZED_STDERR_NOTICE = "resolver stderr exceeded diagnostic size limit (omitted)"


def _clip_head_tail(text: str, limit: int) -> str:
    """Keep both leading context and trailing error within ``limit`` chars."""
    if len(text) <= limit:
        return text
    if limit <= len(_ELLIPSIS) + 2:
        return text[:limit]
    available = limit - len(_ELLIPSIS)
    head = max(1, available // 3)
    tail = available - head
    return f"{text[:head]}{_ELLIPSIS}{text[-tail:]}"


def _bounded_stderr_detail(
    stderr: str, limit: int, environment: Mapping[str, str] | None = None,
) -> str:
    """Sanitize complete bounded stderr before clipping head and tail.

    Sanitizes line-by-line so an unquoted assignment (e.g. ``TOKEN=...``)
    cannot swallow subsequent diagnostic lines after newline flattening, and
    never samples raw slices of oversized stderr before redaction.
    """
    if not stderr:
        return ""
    if len(stderr) > _INPUT_LIMIT:
        return _OVERSIZED_STDERR_NOTICE[:limit]
    lines = [
        cleaned
        for line in stderr.splitlines()
        if (cleaned := _safe_text(line, _INPUT_LIMIT, environment))
    ]
    sanitized = " ".join(lines)
    if not sanitized:
        return ""
    return _clip_head_tail(sanitized, limit)


def resolver_failure_detail(
    stdout: str, stderr: str, *, environment: Mapping[str, str] | None = None,
) -> str:
    """Prefer a structured error and append a head/tail-bounded stderr hint."""
    error = structured_resolver_error(stdout, environment=environment)
    limit = _STDERR_WITH_STRUCTURED_ERROR_LIMIT if error else _STDERR_ONLY_LIMIT
    diagnostics = _bounded_stderr_detail(stderr, limit, environment)
    if error:
        return error + (f"; stderr: {diagnostics}" if diagnostics else "")
    if diagnostics:
        return diagnostics
    # Do not echo opaque stdout: a launch-plan-shaped error response can carry
    # an environment dictionary. Missing diagnostics is preferable to a leak.
    return "resolver returned no structured error or stderr diagnostics"


def can_retry_legacy_resolve(
    *,
    exit_code: int,
    stdout: str,
    stderr: str,
    caller_owner_ref: str | None,
    caller_worktree: str | None,
) -> bool:
    """Only bridge-only, ownerless argparse skew may fall back to legacy flags."""
    return (
        not caller_owner_ref
        and not caller_worktree
        and exit_code == 2
        and structured_resolver_error(stdout) is None
        and _UNKNOWN_OPTION.search(stderr[:_INPUT_LIMIT]) is not None
    )
