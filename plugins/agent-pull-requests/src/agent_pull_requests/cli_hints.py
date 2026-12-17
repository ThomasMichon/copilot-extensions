"""Actionable argparse migration hints for legacy positional & ``watch`` CLI forms."""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from typing import NoReturn

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_PR_TARGET_VERBS = frozenset({
    "status", "wait", "checks", "merge", "diff", "threads", "cursor",
    "comment", "review", "ready", "nudge", "abandon", "list",
})


def _strip_global_options(tokens: Sequence[str]) -> list[str]:
    out = list(tokens)
    idx = 0
    while idx < len(out) and out[idx].startswith("-"):
        if out[idx] in ("-p", "--project"):
            idx += 2
            continue
        idx += 1
    return out[idx:]


def _format_extra_options(tokens: Sequence[str], drop_positionals: Sequence[str]) -> str:
    """Return safely quoted remaining flags/options after stripping migrated positionals."""
    import shlex

    remaining = list(drop_positionals)
    kept: list[str] = []
    for tok in tokens:
        if remaining and tok == remaining[0]:
            remaining.pop(0)
            continue
        kept.append(shlex.quote(tok))
    return (" " + " ".join(kept)) if kept else ""


def build_migration_hint(message: str, raw_argv: Sequence[str]) -> str | None:
    """Return a concise migration hint for common legacy CLI mistakes, or None."""
    tokens = _strip_global_options(raw_argv)
    if not tokens:
        return None
    verb = tokens[0]
    tail_tokens = tokens[1:]
    rest = [t for t in tail_tokens if not t.startswith("-")]

    # 1. `watch <number>` or `watch <owner/repo> <number>` -> `wait`
    if verb == "watch" and "invalid choice" in message:
        if len(rest) >= 2 and _REPO_SLUG_RE.fullmatch(rest[0]) and rest[1].isdigit():
            extra = _format_extra_options(tail_tokens, rest[:2])
            return (
                "hint: 'watch' manages daemon subscriptions (subscribe, unsubscribe, status, "
                "health). To wait for PR transitions, use 'wait' instead:\n"
                f"  agent-pull-requests wait --repo {rest[0]} --number {rest[1]}{extra}"
            )
        if rest and rest[0].isdigit():
            extra = _format_extra_options(tail_tokens, rest[:1])
            return (
                "hint: 'watch' manages daemon subscriptions (subscribe, unsubscribe, status, "
                "health). To wait for PR transitions, use 'wait' instead:\n"
                f"  agent-pull-requests wait --number {rest[0]}{extra}"
            )
        return (
            "hint: 'watch' manages daemon subscriptions (subscribe, unsubscribe, status, health). "
            "Use 'agent-pull-requests wait' to block on PR transitions."
        )

    # 2. Legacy positional `<owner/repo> <number>` or `<number>` on PR verbs
    if verb in _PR_TARGET_VERBS and "unrecognized arguments" in message:
        _, _, tail = message.partition("unrecognized arguments:")
        extras = tail.strip().split()
        if len(extras) >= 2 and _REPO_SLUG_RE.fullmatch(extras[0]) and extras[1].isdigit():
            kept = _format_extra_options(tail_tokens, extras[:2])
            return (
                "hint: pass explicit --repo and --number flags instead of positional arguments:\n"
                f"  agent-pull-requests {verb} --repo {extras[0]} --number {extras[1]}{kept}"
            )
        if len(extras) == 1 and extras[0].isdigit():
            kept = _format_extra_options(tail_tokens, extras[:1])
            return (
                "hint: pass --number instead of a positional PR number:\n"
                f"  agent-pull-requests {verb} --number {extras[0]}{kept}"
            )
        if len(extras) == 1 and _REPO_SLUG_RE.fullmatch(extras[0]):
            kept = _format_extra_options(tail_tokens, extras[:1])
            return (
                "hint: pass --repo instead of a positional repository slug:\n"
                f"  agent-pull-requests {verb} --repo {extras[0]}{kept}"
            )
    return None


class MigratingArgumentParser(argparse.ArgumentParser):
    """``ArgumentParser`` that appends migration hints on legacy CLI syntax errors."""

    def error(self, message: str) -> NoReturn:
        from . import consumer_telemetry

        note = getattr(consumer_telemetry, "note_failure_reason", None)
        if callable(note):
            note("usage_error")
        self.print_usage(sys.stderr)
        self.exit(2, self._format_error_with_hint(message))

    def _format_error_with_hint(self, message: str) -> str:
        base = f"{self.prog}: error: {message}\n"
        hint = build_migration_hint(message, sys.argv[1:])
        return f"{base}{hint}\n" if hint else base
