"""Actionable argparse migration hints for legacy positional & ``watch`` CLI forms."""

from __future__ import annotations

import argparse
import re
import shlex
import sys
from collections.abc import Collection, Sequence
from typing import NoReturn

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_PR_NUMBER_VERBS = frozenset({
    "status", "wait", "checks", "merge", "diff", "file", "threads", "cursor",
    "comment", "review", "ready", "nudge", "abandon",
})
_PR_TARGET_VERBS = _PR_NUMBER_VERBS | frozenset({"list"})
_GLOBAL_VALUE_OPTIONS = frozenset({"-p", "--project"})
_VALUE_OPTIONS = frozenset({
    "-p", "--project", "--repo", "--number", "--timeout", "--interval", "--until", "--since",
    "--format", "--state", "--limit", "--claimant-dir", "--worktrees-command",
    "--master-config", "--protocol", "--perspective", "--api-base", "--method", "--body",
    "--body-file", "--comment", "--comment-file", "--title", "--head", "--base",
    "--expected-head", "--expected-remote-head", "--expected-branch", "--expected-candidate",
    "--expected-thread", "--operation-id", "--event", "--thread", "--config", "--workspace",
    "--reviewer", "--work-item", "--publication-origin", "--publication-label", "--key",
    "--reason", "--subscriber-id", "--registration-id", "--author", "--filter", "--scope",
    "--ttl", "--idle-ttl", "--max-staleness", "--cwd", "--dir", "--target", "--provider",
    "--path", "--ref", "--start-line", "--end-line", "--max-bytes",
})


def _split_global_options(tokens: Sequence[str]) -> tuple[list[str], list[str]]:
    """Split leading global CLI options (e.g. ``-p``/``--project``) from the subcommand argv."""
    out = list(tokens)
    prefix: list[str] = []
    idx = 0
    while idx < len(out) and out[idx].startswith("-") and out[idx] != "--":
        tok = out[idx]
        opt_name, has_eq, _ = tok.partition("=")
        prefix.append(tok)
        if not has_eq and opt_name in _GLOBAL_VALUE_OPTIONS and idx + 1 < len(out):
            prefix.append(out[idx + 1])
            idx += 2
            continue
        idx += 1
    return prefix, out[idx:]


def _format_cmd_prefix(global_prefix: Sequence[str]) -> str:
    if not global_prefix:
        return "agent-pull-requests"
    return "agent-pull-requests " + " ".join(shlex.quote(tok) for tok in global_prefix)


def _extract_positionals(
    tokens: Sequence[str], value_options: Collection[str],
) -> tuple[list[tuple[int, str]], set[str]]:
    """Return ``(positionals_with_indices, seen_option_names)`` respecting option arity."""
    positionals: list[tuple[int, str]] = []
    seen_options: set[str] = set()
    idx = 0
    after_double_dash = False
    while idx < len(tokens):
        tok = tokens[idx]
        if after_double_dash:
            positionals.append((idx, tok))
            idx += 1
            continue
        if tok == "--":
            after_double_dash = True
            idx += 1
            continue
        if tok.startswith("-") and tok != "-":
            opt_name, has_eq, _ = tok.partition("=")
            seen_options.add(opt_name)
            if not has_eq and opt_name in value_options and idx + 1 < len(tokens):
                idx += 2
                continue
            idx += 1
            continue
        positionals.append((idx, tok))
        idx += 1
    return positionals, seen_options


def _format_extra_options(tokens: Sequence[str], drop_indices: Collection[int]) -> str:
    """Return safely quoted remaining flags/option-value pairs after dropping migrated indices."""
    drop_set = set(drop_indices)
    kept = [shlex.quote(tok) for idx, tok in enumerate(tokens) if idx not in drop_set]
    return (" " + " ".join(kept)) if kept else ""


def _resolve_subparser(
    parser: argparse.ArgumentParser | None, verb: str,
) -> argparse.ArgumentParser | None:
    if parser is None:
        return None
    lookup = "wait" if verb == "watch" else verb
    for act in getattr(parser, "_actions", ()):
        choices = getattr(act, "choices", None)
        if isinstance(choices, dict) and lookup in choices:
            sub = choices[lookup]
            if isinstance(sub, argparse.ArgumentParser):
                return sub
    return parser


def _parser_value_options(
    parser: argparse.ArgumentParser | None, *, verb: str = "",
) -> frozenset[str]:
    target = _resolve_subparser(parser, verb) if verb else parser
    if target is None:
        return _VALUE_OPTIONS
    actions = getattr(target, "_option_string_actions", {})
    takes_value = {opt for opt, act in actions.items() if getattr(act, "nargs", None) != 0}
    zero_arg = {opt for opt, act in actions.items() if getattr(act, "nargs", None) == 0}
    return (_VALUE_OPTIONS - zero_arg) | takes_value


def build_migration_hint(
    message: str,
    raw_argv: Sequence[str],
    *,
    parser: argparse.ArgumentParser | None = None,
) -> str | None:
    """Return a concise migration hint for common legacy CLI mistakes, or None."""
    global_prefix, tokens = _split_global_options(raw_argv)
    if not tokens:
        return None
    cmd_prefix = _format_cmd_prefix(global_prefix)
    verb = tokens[0]
    tail_tokens = tokens[1:]
    value_options = _parser_value_options(parser, verb=verb)
    positionals, seen_options = _extract_positionals(tail_tokens, value_options)

    # 1. `watch <number>` or `watch <owner/repo> <number>` -> `wait`
    if verb == "watch" and "invalid choice" in message:
        if (
            len(positionals) >= 2
            and _REPO_SLUG_RE.fullmatch(positionals[0][1])
            and positionals[1][1].isdigit()
            and "--repo" not in seen_options
            and "--number" not in seen_options
        ):
            repo_arg, num_arg = positionals[0][1], positionals[1][1]
            extra = _format_extra_options(tail_tokens, (positionals[0][0], positionals[1][0]))
            return (
                "hint: 'watch' manages daemon subscriptions (subscribe, unsubscribe, status, "
                "health). To wait for PR transitions, use 'wait' instead:\n"
                f"  {cmd_prefix} wait --repo {repo_arg} --number {num_arg}{extra}"
            )
        if positionals and positionals[0][1].isdigit() and "--number" not in seen_options:
            extra = _format_extra_options(tail_tokens, (positionals[0][0],))
            return (
                "hint: 'watch' manages daemon subscriptions (subscribe, unsubscribe, status, "
                "health). To wait for PR transitions, use 'wait' instead:\n"
                f"  {cmd_prefix} wait --number {positionals[0][1]}{extra}"
            )
        if (
            positionals
            and _REPO_SLUG_RE.fullmatch(positionals[0][1])
            and "--repo" not in seen_options
        ):
            extra = _format_extra_options(tail_tokens, (positionals[0][0],))
            return (
                "hint: 'watch' manages daemon subscriptions (subscribe, unsubscribe, status, "
                "health). To wait for PR transitions, use 'wait' instead:\n"
                f"  {cmd_prefix} wait --repo {positionals[0][1]}{extra}"
            )
        return (
            "hint: 'watch' manages daemon subscriptions (subscribe, unsubscribe, status, health). "
            f"Use '{cmd_prefix} wait' to block on PR transitions."
        )

    # 2. Legacy positional `<owner/repo> <number>` or `<number>` on PR verbs
    if verb in _PR_TARGET_VERBS and "unrecognized arguments" in message:
        if (
            verb in _PR_NUMBER_VERBS
            and len(positionals) >= 2
            and _REPO_SLUG_RE.fullmatch(positionals[0][1])
            and positionals[1][1].isdigit()
            and "--repo" not in seen_options
            and "--number" not in seen_options
        ):
            repo_arg, num_arg = positionals[0][1], positionals[1][1]
            kept = _format_extra_options(tail_tokens, (positionals[0][0], positionals[1][0]))
            return (
                "hint: pass explicit --repo and --number flags instead of positional arguments:\n"
                f"  {cmd_prefix} {verb} --repo {repo_arg} --number {num_arg}{kept}"
            )
        if (
            verb in _PR_NUMBER_VERBS
            and len(positionals) == 1
            and positionals[0][1].isdigit()
            and "--number" not in seen_options
        ):
            kept = _format_extra_options(tail_tokens, (positionals[0][0],))
            return (
                "hint: pass --number instead of a positional PR number:\n"
                f"  {cmd_prefix} {verb} --number {positionals[0][1]}{kept}"
            )
        if (
            len(positionals) == 1
            and _REPO_SLUG_RE.fullmatch(positionals[0][1])
            and "--repo" not in seen_options
        ):
            kept = _format_extra_options(tail_tokens, (positionals[0][0],))
            return (
                "hint: pass --repo instead of a positional repository slug:\n"
                f"  {cmd_prefix} {verb} --repo {positionals[0][1]}{kept}"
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
        hint = build_migration_hint(message, sys.argv[1:], parser=self)
        return f"{base}{hint}\n" if hint else base
