"""Bounded subprocess diagnostics for credential-bearing provider calls."""

from __future__ import annotations

import re

_SECRET_FIELD = re.compile(
    r"(?i)\b([\w-]*(?:token|password|secret|api[_-]?key)\b['\"]?\s*[:=]\s*)[^\r\n]*",
)


def stderr_tail(stderr: str | bytes | None, *private: str | bytes | None) -> str:
    from .._lifecycle_human.redact import redact
    from .token_command import redact_private_paths

    def text(value: str | bytes | None) -> str:
        return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""

    diagnostic = text(stderr)
    for value in private:
        for line in text(value).splitlines():
            if line := line.strip():
                if len(line) < 5:
                    diagnostic = re.sub(rf"(?<!\w){re.escape(line)}(?!\w)", "***", diagnostic)
                else:
                    diagnostic = diagnostic.replace(line, "***")
    # Discard shell xtrace lines, which can include expanded command arguments.
    diagnostic = "\n".join(line for line in diagnostic.splitlines()
                           if not re.match(r"\s*\++\s", line))
    return redact_private_paths(_SECRET_FIELD.sub(r"\1***", redact(diagnostic))).strip()[-400:]
