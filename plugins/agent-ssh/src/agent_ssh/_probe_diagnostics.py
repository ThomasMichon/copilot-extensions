"""Sanitized stderr extraction and retryability classification for SSH probes."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

STDERR_TAIL_BYTES = 8192
_MAX_DIAGNOSTIC_CHARS = 200

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_CRED_VALUE_RE = r"""(?:"(?:\\.|[^"\\])*(?:"|$)|'(?:\\.|[^'\\])*(?:'|$)|[^\s,;'\"]+)"""
_QUOTED_VALUE_RE = r"""(?:"(?:\\.|[^"\\])*(?:"|$)|'(?:\\.|[^'\\])*(?:'|$))"""
_AUTH_JSON_RE = re.compile(
    rf"""(?i)(?<!\w)(["']?(?:proxy-)?authorization["']?\s*:\s*){_QUOTED_VALUE_RE}"""
)
_AUTH_HEADER_RE = re.compile(
    rf"(?i)(?<!\w)((?:proxy-)?authorization\s*:\s*(?:bearer|basic)\s+|bearer\s+){_CRED_VALUE_RE}"
)
_AUTH_GENERIC_RE = re.compile(
    r"(?i)(?<!\w)((?:proxy-)?authorization\s*:[ \t]*)"
    r"(?![ \t]*(?:\[REDACTED\]|(?:bearer|basic)\s+\[REDACTED\]))[^\r\n]+"
)
_SECRET_KV_RE = re.compile(
    r"""(?i)(?<!\w)(["']?(?:[A-Za-z0-9_-]*[_-])?"""
    r"""(?:token|password|passwd|secret|api[_-]?key|access[_-]?key|credential|private[_-]?key)["']?)"""
    rf"""\s*([=:])\s*{_CRED_VALUE_RE}"""
)
_URL_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/\s@'\"\\]+)@")
_PEM_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"
)
_TOKEN_PREFIX_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b")
_HOME_PATH_RE = re.compile(
    r"(?i)(?:"
    r"[A-Za-z]:[\\/]Users[\\/][^\\/\r\n'\"`:;]+(?=[\\/])"
    r"|[A-Za-z]:[\\/]Users[\\/][^\\/\s:;'\"]+"
    r"|/(?:Users|home)/[^\\/\r\n'\"`:;]+(?=/)"
    r"|/(?:Users|home)/[^\\/\s:;'\"]+"
    r")"
)
_GENERIC_PROXY_EOF_RE = re.compile(
    r"(?i)^(?:"
    r"connection closed by (?:unknown|remote) port \d+"
    r"|disconnected from .+ port \d+"
    r"|kex_exchange_identification:\s*connection closed by remote host"
    r"|ssh_exchange_identification:\s*connection closed by remote host"
    r"|banner exchange:\s*connection to unknown port \d+.*"
    r")$"
)
_NOISE_PREFIX_RE = re.compile(r"(?i)^(?:warning:\s*permanently added\b|debug\d+:)")
_NON_RETRYABLE_RE = re.compile(
    r"(?i)(?:"
    r"permission denied"
    r"|too many authentication failures"
    r"|no more authentication methods to try"
    r"|host key verification failed"
    r"|remote host identification has changed"
    r"|bad configuration option"
    r"|bad owner or permissions on"
    r"|bad port\b"
    r"|invalid (?:user|hostname|port)\b"
    r"|garbage at end of line"
    r"|missing argument"
    r"|unterminated quote"
    r"|can't open user config file"
    r"|no such identity"
    r"|permissions .+ are too open"
    r")"
)


@dataclass(frozen=True)
class ProbeResult:
    """Outcome of an SSH reachability probe with sanitized failure detail."""

    reachable: bool
    reason: str = ""
    attempts: int = 1
    timed_out: bool = False
    returncode: int | None = None
    retryable: bool = True


class StderrTailCapture:
    """Bounded stderr tail that records whether leading bytes were dropped."""

    def __init__(self, limit: int = STDERR_TAIL_BYTES) -> None:
        self._limit = limit
        self._buf = bytearray()
        self.truncated = False

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._buf.extend(chunk)
        if len(self._buf) > self._limit:
            del self._buf[: -self._limit]
            self.truncated = True

    def data(self) -> bytes:
        return bytes(self._buf)

    def complete_data(self) -> bytes:
        """Return captured bytes, or empty bytes when truncation makes redaction ambiguous."""
        if self.truncated:
            return b""
        return bytes(self._buf)


def combine_probe_stderr(broker_stderr: bytes, ssh_stderr: bytes) -> bytes:
    """Prepend brokered proxy stderr before outer SSH stderr when both exist."""
    if broker_stderr and ssh_stderr:
        return broker_stderr.rstrip(b"\r\n") + b"\n" + ssh_stderr
    return broker_stderr or ssh_stderr


def _clean_line(raw: str) -> str:
    text = _ANSI_RE.sub("", raw)
    text = _CONTROL_RE.sub(" ", text)
    return " ".join(text.split())


def _redact_full_text(text: str) -> str:
    stripped = _ANSI_RE.sub("", text)
    redacted = _PEM_KEY_RE.sub("[REDACTED]", stripped)
    redacted = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", redacted)
    redacted = _AUTH_JSON_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _AUTH_GENERIC_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _SECRET_KV_RE.sub(r"\1\2[REDACTED]", redacted)
    redacted = _TOKEN_PREFIX_RE.sub("[REDACTED]", redacted)
    return _HOME_PATH_RE.sub("~", redacted)


def _truncate_diagnostic(line: str) -> str:
    if len(line) > _MAX_DIAGNOSTIC_CHARS:
        return line[: _MAX_DIAGNOSTIC_CHARS - 3].rstrip() + "..."
    return line


def _pick_diagnostic_line(lines: Sequence[str]) -> str:
    cleaned = [line for raw in lines if (line := _clean_line(raw))]
    if not cleaned:
        return ""
    selected_idx = len(cleaned) - 1
    for idx in range(len(cleaned) - 1, -1, -1):
        if not _NOISE_PREFIX_RE.match(cleaned[idx]):
            selected_idx = idx
            break
    selected = cleaned[selected_idx]
    if _GENERIC_PROXY_EOF_RE.match(selected):
        for idx in range(selected_idx - 1, -1, -1):
            candidate = cleaned[idx]
            if not _NOISE_PREFIX_RE.match(candidate) and not _GENERIC_PROXY_EOF_RE.match(
                candidate
            ):
                return candidate
    return selected


def _decode_and_prepare_stderr(raw: bytes | str | None, *, truncated: bool = False) -> str:
    if truncated:
        # Tail truncation can split off an opening key or multiline quote;
        # withhold the ambiguous truncated capture completely.
        return ""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    elif isinstance(raw, str):
        text = raw
    else:
        text = ""
    return _redact_full_text(text)


def sanitize_probe_error(
    raw: bytes | str | None,
    *,
    timed_out: bool = False,
    returncode: int | None = None,
    timeout: int | None = None,
    truncated: bool = False,
) -> str:
    """Extract a bounded, single-line, redacted reason from SSH or proxy stderr."""
    prepared = _decode_and_prepare_stderr(raw, truncated=truncated)
    line = _pick_diagnostic_line(prepared.splitlines())
    redacted = _truncate_diagnostic(line) if line else ""
    if timed_out:
        prefix = f"timed out after {timeout}s" if timeout is not None else "timed out"
        if redacted:
            return _truncate_diagnostic(f"{prefix} ({redacted})")
        return prefix
    if redacted:
        return redacted
    if returncode is not None and returncode != 0:
        return f"ssh exited with code {returncode}"
    return ""


def build_failure_result(
    raw: bytes | str | None,
    *,
    timed_out: bool = False,
    returncode: int | None = None,
    timeout: int | None = None,
    truncated: bool = False,
) -> ProbeResult:
    """Construct a failed ``ProbeResult`` with multiline permanent-error detection."""
    prepared = _decode_and_prepare_stderr(raw, truncated=truncated)
    has_permanent = bool(prepared and _NON_RETRYABLE_RE.search(prepared))
    reason = sanitize_probe_error(
        raw,
        timed_out=timed_out,
        returncode=returncode,
        timeout=timeout,
        truncated=truncated,
    )
    return ProbeResult(
        reachable=False,
        reason=reason,
        timed_out=timed_out,
        returncode=returncode,
        retryable=not has_permanent,
    )


def is_retryable_failure(result: ProbeResult) -> bool:
    """Return True when a failed probe may succeed on a bounded retry."""
    if result.reachable or not result.retryable:
        return False
    if result.timed_out:
        return True
    if result.reason and _NON_RETRYABLE_RE.search(result.reason):
        return False
    return True
