"""Bridge compatibility exports and its unchanged legacy-resolve retry policy."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

from agent_procutil.diagnostics import (
    _ANSI,
    _INPUT_LIMIT,
    _SECRET_ENV,
    _SECRET_KEY,
    _normalized_text as _normalized_text,
    _safe_text as _safe_text,
    structured_resolver_error as structured_resolver_error,
)

_UNKNOWN_OPTION = re.compile(
    r"(?:unrecognized arguments|no such option):[^\r\n]*--bridge\b",
    re.IGNORECASE,
)
_BEARER_TOKEN = re.compile(r"(?i)\bBearer\s+([^\s,;\"']+)")
_URL_CREDENTIALS = re.compile(r"://([^/\s@]+)@")
_GITHUB_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b")
_MULTILINE_SECRET_ASSIGNMENT = re.compile(
    rf"""(?i)\b{_SECRET_KEY}["']?\s*[:=]\s*("(?:\\[\s\S]|[^"\\])*(?:"|\\?$)|'(?:\\[\s\S]|[^'\\])*(?:'|\\?$)|[^\r\n]+)"""
)
_STDERR_WITH_STRUCTURED_ERROR_LIMIT = 400
_STDERR_ONLY_LIMIT = 800
_ELLIPSIS = " ... "
_OVERSIZED_STDERR_NOTICE = "resolver stderr exceeded diagnostic size limit (omitted)"


def _normalize_multiline(text: str) -> str:
    """Strip ANSI and non-printable controls while preserving line breaks."""
    cleaned = _ANSI.sub("", text[:_INPUT_LIMIT]).replace("\r\n", "\n").replace("\r", "\n")
    lines = [
        " ".join("".join(c for c in line if c.isprintable() or c.isspace()).split())
        for line in cleaned.split("\n")
    ]
    return "\n".join(line for line in lines if line)


def _apply_redaction_spans(text: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return text
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if start >= end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    out: list[str] = []
    cursor = 0
    for start, end in merged:
        out.append(text[cursor:start])
        out.append("[REDACTED]")
        cursor = end
    out.append(text[cursor:])
    return "".join(out)


def _sanitize_multiline(
    text: str, environment: Mapping[str, str] | None = None,
) -> str:
    """Collect structural and env-secret spans before redacting and flattening."""
    multiline = _normalize_multiline(text)
    if not multiline:
        return ""
    spans: list[tuple[int, int]] = []
    for pattern, group in (
        (_BEARER_TOKEN, 1),
        (_URL_CREDENTIALS, 1),
        (_GITHUB_TOKEN, 0),
        (_MULTILINE_SECRET_ASSIGNMENT, 1),
    ):
        spans.extend(match.span(group) for match in pattern.finditer(multiline))
    env_values = {
        _normalized_text(value)
        for source in (os.environ, environment or {})
        for name, value in source.items()
        if value and _SECRET_ENV.fullmatch(name)
    } - {""}
    if env_values:
        env_pattern = re.compile(
            "|".join(
                r"\s+".join(re.escape(part) for part in value.split())
                for value in sorted(env_values, key=len, reverse=True)
            )
        )
        spans.extend(match.span(0) for match in env_pattern.finditer(multiline))
    redacted = _apply_redaction_spans(multiline, spans)
    return " ".join(redacted.split())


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

    Preserves line breaks through structural and environment secret redaction
    so multiline quoted/environment secrets are fully redacted while unquoted
    assignments cannot swallow subsequent diagnostic lines. Never samples raw
    slices of oversized stderr before redaction.
    """
    if not stderr:
        return ""
    if len(stderr) > _INPUT_LIMIT:
        return _OVERSIZED_STDERR_NOTICE[:limit]
    sanitized = _sanitize_multiline(stderr, environment)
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
