"""Retain an allocated worktree's identity when launch preparation fails."""

from __future__ import annotations

import os
import re
import subprocess
from typing import Any

from agent_procutil.diagnostics import (
    _ANSI,
    _INPUT_LIMIT,
    _SECRET_ENV,
    _SECRET_KEY,
    _normalized_text,
)
from agent_procutil.owned_process import OwnedCleanupError

from .git_errors import GitError

_GIT_SUBCOMMAND = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_GIT_OPTS_WITH_VALUE = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
})
_BEARER_TOKEN = re.compile(r"(?i)\bBearer\s+([^\s,;\"']+)")
_URL_CREDENTIALS = re.compile(r"://([^/\s@]+)@")
_GITHUB_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b")
_MULTILINE_SECRET_ASSIGNMENT = re.compile(
    rf"""(?i)\b{_SECRET_KEY}["']?\s*[:=]\s*("(?:\\[\s\S]|[^"\\])*(?:"|\\?$)|'(?:\\[\s\S]|[^'\\])*(?:'|\\?$)|[^\r\n]+)"""
)
_CAUSE_LIMIT = 300
_VALUE_ERROR_LIMIT = 400
_ELLIPSIS = " ... "


def _clip_head_tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= len(_ELLIPSIS) + 2:
        return text[:limit]
    available = limit - len(_ELLIPSIS)
    head = max(1, available // 3)
    tail = available - head
    return f"{text[:head]}{_ELLIPSIS}{text[-tail:]}"


def _git_subcommand(cmd: list[str]) -> str:
    """Return only a validated git subcommand name, never raw argv."""
    skip_next = False
    for token in cmd[1:]:
        if skip_next:
            skip_next = False
            continue
        if token in _GIT_OPTS_WITH_VALUE:
            skip_next = True
            continue
        if token.startswith("-"):
            continue
        if _GIT_SUBCOMMAND.fullmatch(token):
            return token
        return "command"
    return "command"


def _normalize_multiline(text: str) -> str:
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


def _sanitize_multiline(raw: str) -> str:
    multiline = _normalize_multiline(raw)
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
        for name, value in os.environ.items()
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


def _bounded_diagnostic(raw: str, limit: int) -> str:
    if not raw:
        return ""
    if len(raw) > _INPUT_LIMIT:
        return "details omitted: oversized"
    sanitized = _sanitize_multiline(raw)
    if not sanitized:
        return ""
    return _clip_head_tail(sanitized, limit)


def format_creation_failure(exc: Exception) -> str:
    """Render a credential-safe, bounded failure summary without raw argv."""
    if isinstance(exc, GitError):
        subcmd = _git_subcommand(exc.cmd)
        detail = _bounded_diagnostic(exc.stderr, _CAUSE_LIMIT)
        base = f"git {subcmd} failed (exit {exc.returncode})"
        return f"{base}: {detail}" if detail else base
    if isinstance(exc, subprocess.TimeoutExpired):
        return "subprocess timed out"
    if isinstance(exc, subprocess.CalledProcessError):
        return f"subprocess failed (exit {exc.returncode})"
    if isinstance(exc, subprocess.SubprocessError):
        return f"subprocess failed ({type(exc).__name__})"
    if isinstance(exc, OSError):
        detail = _bounded_diagnostic(exc.strerror or str(exc), _CAUSE_LIMIT)
        return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
    detail = _bounded_diagnostic(str(exc), _VALUE_ERROR_LIMIT)
    return detail or type(exc).__name__


class LaunchSeedStagingFailure(RuntimeError):
    """Creation succeeded, but launch preparation did not produce a confirmed result."""

    def __init__(self, record: Any, seed_id: str, cause: Exception) -> None:
        from .tracking_write import AmbiguousWriteOutcome

        self.worktree = {
            "id": record.worktree_id,
            "path": record.worktree_path,
            "branch": record.branch,
            "repo": record.repo,
        }
        self.seed_id = seed_id
        self.ambiguous = isinstance(cause, AmbiguousWriteOutcome)
        detail = format_creation_failure(cause)
        # Keep worktree ID and recovery instruction ahead of path and cause so
        # downstream error truncation (800 chars) can never hide them.
        bounded_path = _bounded_diagnostic(str(record.worktree_path), 200)
        super().__init__(
            f"Worktree {record.worktree_id} was created, "
            f"but launch preparation did not confirm. "
            f"Do not retry --new; recover this existing --worktree-id {record.worktree_id} "
            f"(path: {bounded_path}). Cause: {detail}"
        )

    def payload(self) -> dict[str, Any]:
        return {
            "error": str(self),
            "created": True,
            "worktree": self.worktree,
            "launch_seed": {
                "seed_id": self.seed_id,
                "status": "unknown" if self.ambiguous else "unconfirmed",
            },
            "recovery": {
                "action": "inspect-and-retry-existing",
                "worktree_id": self.worktree["id"],
                "repeat_new": False,
            },
        }

    def emit(self, *, json_out: bool) -> int:
        from . import output

        if json_out:
            output._json_output(self.payload())
        else:
            output.err(str(self))
        return 3


def handle_new_resolve_error(exc: Exception) -> int:
    """Emit structured JSON errors for ``resolve --new --json`` failures.

    Preserves ``LaunchSeedStagingFailure`` (exit 3 + recovery payload) and
    re-raises ``OwnedCleanupError`` (which subclasses ``SubprocessError``) so
    unconfirmed process/Job cleanup custody is never flattened to exit 1.
    """
    from . import output

    if isinstance(exc, LaunchSeedStagingFailure):
        return exc.emit(json_out=True)
    if isinstance(exc, OwnedCleanupError):
        raise exc
    if isinstance(exc, (GitError, OSError, subprocess.SubprocessError)):
        return output._json_error(
            f"Worktree creation failed: {format_creation_failure(exc)}"
        )
    if isinstance(exc, (ValueError, RuntimeError)):
        return output._json_error(format_creation_failure(exc))
    raise exc
