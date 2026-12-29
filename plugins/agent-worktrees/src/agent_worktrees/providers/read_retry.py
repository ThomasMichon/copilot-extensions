"""Classified, deadline-bounded retries for explicitly allowlisted read-only GitHub CLI calls."""

from __future__ import annotations

import math
import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .base import ProviderError, run_cli
from .diagnostics import stderr_tail

_GITHUB_TOKEN_ENV_VARS: tuple[str, ...] = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)
_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+([1-5][0-9]{2})\b", re.IGNORECASE)
_RETRY_AFTER_RE = re.compile(r"\bretry[- ]after\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)\b", re.IGNORECASE)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_VALID_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?$")
_VALID_REPO_ENDPOINT_RE = re.compile(r"^repos/[^/\s?#]+/[^/\s?#]+$")

_RATE_LIMIT_MARKERS = ("rate limit", "secondary rate limit", "abuse detection")
_AUTH_MARKERS = (
    "bad credentials",
    "not logged into",
    "authentication failed",
    "requires authentication",
    "token expired",
    "invalid token",
    "gh auth login",
)
_NOT_FOUND_MARKERS = ("could not resolve to a repository", "not found")
_TIMEOUT_MARKERS = ("timed out", "timeout", "deadline exceeded", "context deadline")
_NETWORK_MARKERS = (
    "error connecting to ",
    "check your internet connection",
    "connection reset",
    "connection refused",
    "temporarily unavailable",
    "no such host",
    "network is unreachable",
    "tls handshake",
    "unexpected eof",
    "eof",
)

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BACKOFF_SECONDS: tuple[float, ...] = (0.25, 0.75)
DEFAULT_MAX_RATE_LIMIT_WAIT_S = 10.0
_MAX_DETAIL_CHARS = 240

CliRunner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class ClassifiedFailure:
    """Single-line classified and redacted failure from a provider CLI call."""

    error_kind: str
    transient: bool
    detail: str
    exit_code: int
    attempts: int = 1
    retry_after_s: float | None = None

    def one_line(self, operation: str) -> str:
        prefix = f"{operation} failed [{self.error_kind}]"
        if self.detail:
            return f"{prefix}: {self.detail}"
        return f"{prefix} (exit {self.exit_code})"

    def to_provider_error(self, operation: str) -> ProviderError:
        details: dict[str, Any] = {
            "exit_code": self.exit_code,
            "stderr": self.detail,
            "attempts": self.attempts,
        }
        if self.retry_after_s is not None:
            details["retry_after_s"] = self.retry_after_s
        return ProviderError(
            self.one_line(operation),
            transient=self.transient,
            error_kind=self.error_kind,
            details=details,
        )


def validate_read_only_gh_metadata_args(
    args: Sequence[str], *, input_text: str | None = None,
) -> None:
    """Allowlist strictly ``gh api --hostname <host> repos/<owner>/<repo>`` with no stdin."""
    if input_text is not None:
        raise ValueError("refusing read-only retry for provider command with stdin payload")
    items = list(args)
    if (
        len(items) != 5
        or items[0] != "gh"
        or items[1] != "api"
        or items[2] != "--hostname"
        or not _VALID_HOST_RE.fullmatch(items[3])
        or not _VALID_REPO_ENDPOINT_RE.fullmatch(items[4])
    ):
        raise ValueError("refusing read-only retry for non-allowlisted provider command")
    _, owner, repo = items[4].split("/")
    invalid = owner in {".", ".."} or repo in {".", ".."}
    if invalid or owner.startswith("-") or repo.startswith("-"):
        raise ValueError("refusing read-only retry for invalid repository metadata target")


def _effective_secrets(
    env: dict[str, str] | None, private: Sequence[str | None],
) -> tuple[str, ...]:
    seen: list[str] = []
    for raw in private:
        if raw and raw not in seen:
            seen.append(raw)
    for mapping in (env, os.environ):
        if not mapping:
            continue
        for key in _GITHUB_TOKEN_ENV_VARS:
            val = mapping.get(key)
            if val and val not in seen:
                seen.append(val)
    return tuple(seen)


def _single_line_redacted(
    stderr: str, stdout: str, secrets: tuple[str, ...],
) -> str:
    raw = stderr.strip() or stdout.strip()
    if not raw:
        return ""
    tail = stderr_tail(raw, *secrets)
    collapsed = " ".join(tail.split())
    if len(collapsed) > _MAX_DETAIL_CHARS:
        return collapsed[-_MAX_DETAIL_CHARS:]
    return collapsed


def _extract_retry_after(text: str) -> float | None:
    match = _RETRY_AFTER_RE.search(text)
    if match is None:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def classify_github_cli_failure(
    returncode: int,
    stderr: str,
    stdout: str = "",
    *,
    private: Sequence[str | None] = (),
    env: dict[str, str] | None = None,
    attempts: int = 1,
) -> ClassifiedFailure:
    """Classify a failed ``gh`` invocation into a stable error kind and redacted one-line text."""
    secrets = _effective_secrets(env, private)
    detail = _single_line_redacted(stderr, stdout, secrets)
    raw = (stderr or "").strip() or (stdout or "").strip()
    low = raw.lower()
    retry_after = _extract_retry_after(raw)

    if returncode == 124:
        return ClassifiedFailure("timeout", True, detail, returncode, attempts)
    if returncode == 127:
        return ClassifiedFailure("cli_unavailable", False, detail, returncode, attempts)
    if returncode == 4:
        return ClassifiedFailure("authentication", False, detail, returncode, attempts)

    status_match = _HTTP_STATUS_RE.search(raw)
    if status_match is not None:
        status = int(status_match.group(1))
        if status == 429:
            return ClassifiedFailure("rate_limit", True, detail, returncode, attempts, retry_after)
        if status == 403:
            if any(m in low for m in _RATE_LIMIT_MARKERS) or retry_after is not None:
                return ClassifiedFailure(
                    "rate_limit", True, detail, returncode, attempts, retry_after,
                )
            return ClassifiedFailure("forbidden", False, detail, returncode, attempts)
        if status == 401:
            return ClassifiedFailure("authentication", False, detail, returncode, attempts)
        if status == 404:
            return ClassifiedFailure("not_found", False, detail, returncode, attempts)
        if status in (400, 422):
            return ClassifiedFailure("invalid_request", False, detail, returncode, attempts)
        if status == 408:
            return ClassifiedFailure("timeout", True, detail, returncode, attempts)
        if status in (500, 502, 503, 504):
            return ClassifiedFailure("server_error", True, detail, returncode, attempts)
        return ClassifiedFailure("provider_error", False, detail, returncode, attempts)

    prose = _URL_RE.sub("", low)
    if any(m in prose for m in _RATE_LIMIT_MARKERS):
        return ClassifiedFailure("rate_limit", True, detail, returncode, attempts, retry_after)
    if any(m in prose for m in _AUTH_MARKERS):
        return ClassifiedFailure("authentication", False, detail, returncode, attempts)
    if any(m in prose for m in _NOT_FOUND_MARKERS):
        return ClassifiedFailure("not_found", False, detail, returncode, attempts)
    if any(m in prose for m in _TIMEOUT_MARKERS):
        return ClassifiedFailure("timeout", True, detail, returncode, attempts)
    if any(m in prose for m in _NETWORK_MARKERS):
        return ClassifiedFailure("network", True, detail, returncode, attempts)
    return ClassifiedFailure("provider_error", False, detail, returncode, attempts)


def _remaining_budget(op_deadline: float, monotonic: Callable[[], float]) -> float:
    from .. import git_acquisition_budget

    now = monotonic()
    remaining = op_deadline - now
    acq_deadline = git_acquisition_budget._deadline.get()
    if acq_deadline is not None:
        remaining = min(remaining, acq_deadline - now)
    return remaining


def _sanitized_failure_proc(
    operation: str, failure: ClassifiedFailure,
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[operation], returncode=failure.exit_code, stdout="", stderr=failure.detail,
    )


def run_classified_cli(
    args: Sequence[str],
    *,
    operation: str,
    read_only: bool,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: float = 120.0,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_seconds: Sequence[float] = DEFAULT_BACKOFF_SECONDS,
    max_rate_limit_wait_s: float = DEFAULT_MAX_RATE_LIMIT_WAIT_S,
    private: Sequence[str | None] = (),
    runner: CliRunner = run_cli,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[subprocess.CompletedProcess[str], ClassifiedFailure | None]:
    """Run one provider CLI command with classified diagnostics and read-only retries.

    Writes (``read_only=False``) execute at most once and never retry.
    Reads (``read_only=True``) must match the strict read-only metadata allowlist.
    """
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive finite number")
    if type(max_attempts) is not int or max_attempts < 1:
        raise ValueError("max_attempts must be a positive integer")
    if read_only:
        validate_read_only_gh_metadata_args(args, input_text=input_text)
        attempts_cap = max_attempts
    else:
        attempts_cap = 1

    op_deadline = monotonic() + timeout
    argv = list(args)
    last_failure: ClassifiedFailure | None = None

    for attempt in range(1, attempts_cap + 1):
        remaining = _remaining_budget(op_deadline, monotonic)
        if remaining <= 0:
            if last_failure is not None:
                return _sanitized_failure_proc(operation, last_failure), last_failure
            expired = ClassifiedFailure(
                "timeout", True, "operation deadline expired before provider read", 124, 0,
            )
            return _sanitized_failure_proc(operation, expired), expired

        kwargs: dict[str, Any] = {"env": env, "timeout": remaining}
        if input_text is not None:
            kwargs["input_text"] = input_text
        proc = runner(argv, **kwargs)
        if proc.returncode == 0:
            return proc, None

        failure = classify_github_cli_failure(
            proc.returncode,
            proc.stderr or "",
            proc.stdout or "",
            private=private,
            env=env,
            attempts=attempt,
        )
        last_failure = failure

        if not read_only or not failure.transient or attempt >= attempts_cap:
            return _sanitized_failure_proc(operation, failure), failure

        if failure.error_kind == "rate_limit":
            wait_s = failure.retry_after_s
            if wait_s is None or wait_s > max_rate_limit_wait_s:
                return _sanitized_failure_proc(operation, failure), failure
            delay = wait_s
        else:
            idx = min(attempt - 1, len(backoff_seconds) - 1)
            delay = backoff_seconds[idx] if backoff_seconds else 0.0

        after_remaining = _remaining_budget(op_deadline, monotonic)
        if after_remaining <= 0 or delay >= after_remaining:
            return _sanitized_failure_proc(operation, failure), failure

        if delay > 0:
            sleep(delay)

        post_sleep_remaining = _remaining_budget(op_deadline, monotonic)
        if post_sleep_remaining <= 0:
            return _sanitized_failure_proc(operation, failure), failure

    if last_failure is None:  # pragma: no cover - loop runs at least once
        fallback = ClassifiedFailure("provider_error", False, "no provider attempt executed", 1, 0)
        return _sanitized_failure_proc(operation, fallback), fallback
    return _sanitized_failure_proc(operation, last_failure), last_failure


__all__ = [
    "DEFAULT_BACKOFF_SECONDS",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_MAX_RATE_LIMIT_WAIT_S",
    "ClassifiedFailure",
    "classify_github_cli_failure",
    "run_classified_cli",
    "validate_read_only_gh_metadata_args",
]
