"""Bounded, redacted diagnostics for an unsuccessful source publication."""

from __future__ import annotations

import re
from typing import Protocol


class PushFailure(Protocol):
    """Transport result whose exit status is unknown before Git execution."""

    stdout: str
    stderr: str
    returncode: int | None
    timeout_streams: tuple[str, str] | None


_LIMIT = 4096
_ANSI = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|"
    r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"
)
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_ASSIGNMENTS = re.compile(r"""([\w.-]+)(["']?[ \t]*[:=])?""")
_VALUE_START = re.compile(r"\S|$")
_SENSITIVE_KEYS = (
    "authorization", "cookie", "password", "passwd", "token", "secret",
    "api-key", "api_key", "apikey", "credential", "extraheader", "signature",
)
_URL = re.compile(r"""([a-zA-Z][a-zA-Z0-9+.-]*)(://[^\s<>"]+)?""")
_CREDENTIAL = re.compile(
    r"(?i)\b(?:bearer|basic)\s+\S+|"
    r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]+|"
    r"\beyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|"
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
)


def _unclosed_quote(text: str, start: int) -> bool:
    quote = ""
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
        elif char in ("'", '"'):
            quote = char
        elif char.isspace() or char in ",;}":
            break
    return bool(quote)


def _sensitive(line: str) -> tuple[bool, bool]:
    sensitive = False
    for token in _ASSIGNMENTS.finditer(line):
        if token.group(2):
            key = token.group(1).lower()
            if key == "sig" or any(name in key for name in _SENSITIVE_KEYS):
                sensitive = True
                value = _VALUE_START.search(line, token.end())
                if value is None or value.group() in ("", "{", "[", "|", ">"):
                    return True, True
                start = value.start()
                before = line[token.start() - 1] if token.start() else ""
                if before in ("'", '"') and not token.group(2).startswith(before):
                    start = token.start() - 1
                if _unclosed_quote(line, start):
                    return True, True
    return sensitive, False


def _stream(text: str) -> tuple[str, bool]:
    text = _CONTROLS.sub("", _ANSI.sub("", text.replace("\r\n", "\n").replace("\r", "\n")))
    lines = []
    folded = private_key = suppress_rest = False
    for line in text.splitlines():
        payload = line.removeprefix("remote: ")
        if "-----BEGIN " in line and "PRIVATE KEY-----" in line:
            private_key = True
        sensitive, multiline = _sensitive(payload)
        # An unfinished secret value has no trustworthy line boundary.
        suppress_rest = suppress_rest or multiline
        sensitive = private_key or suppress_rest or sensitive
        continuation = folded and bool(payload[:1].isspace())
        lines.append("[REDACTED]" if sensitive or continuation else line)
        folded = sensitive or continuation
        if "-----END " in line and "PRIVATE KEY-----" in line:
            private_key = False
    urls = _URL.sub(
        lambda match: "[REDACTED URL]" if match.group(2) else match.group(), "\n".join(lines),
    )
    safe = _CREDENTIAL.sub("[REDACTED]", urls).strip()
    truncated = len(safe) > _LIMIT
    if truncated:
        marker = "\n[... truncated ...]\n"
        half = (_LIMIT - len(marker)) // 2
        safe = safe[:half] + marker + safe[-half:]
    return safe, truncated


def source_push_failure(pushed: PushFailure) -> dict[str, object]:
    """Keep both streams, redacting before truncation and legacy error rendering."""
    timeout_streams = pushed.timeout_streams
    timed_out = timeout_streams is not None
    raw_stdout, raw_stderr = timeout_streams if timeout_streams is not None else (pushed.stdout, pushed.stderr)
    stdout, stdout_truncated = _stream(raw_stdout)
    stderr, stderr_truncated = _stream(raw_stderr)
    detail = "\n".join(
        f"git ({name}): {value}" for name, value in (("stdout", stdout), ("stderr", stderr)) if value
    )
    error = detail or "Source push failed"
    if timed_out:
        error = "Source push timed out; publication outcome remains unknown.\n" + error
    return {
        "error": error,
        "diagnostics": {
            "schema": "agent-worktrees.source-push-diagnostics", "version": 1,
            "stage": "push", "returncode": pushed.returncode,
            "timed_out": timed_out,
            "stdout": stdout, "stderr": stderr,
            "stdout_truncated": stdout_truncated, "stderr_truncated": stderr_truncated,
        },
    }
