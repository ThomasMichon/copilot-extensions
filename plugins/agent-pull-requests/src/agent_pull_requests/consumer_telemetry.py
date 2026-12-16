"""Optional, content-free ``pull_requests.lifecycle.v1`` records for finite CLI runs.

Each observed ``agent-pull-requests`` invocation (including ``<repo> pull-requests``
front-door invocations) offers exactly one closed record through the shared
consumer-telemetry command route after its product work returns. Without the
owner-local admission file ``~/.agent-pull-requests/consumer-telemetry.json``
the run is unchanged: nothing is read beyond that one path, and no receiver
starts.

Records carry only fixed enums and bounded integers. Repository names, PR
numbers, titles, bodies, URLs, paths, command lines and error text are never
offered (consumer-telemetry-command, ``pull_requests.lifecycle.v1``).
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

SOURCE = "agent-pull-requests"
SOURCE_SCHEMA = "pull_requests.lifecycle.v1"

#: Canonical observed author-side verbs -> closed ``action`` enum value.
_VERBS: dict[str, str] = {
    "create": "create",
    "push": "push",
    "update": "update",
    "merge": "merge",
    "ready": "ready",
    "nudge": "nudge",
    "complete": "complete",
    "comment": "comment",
    "review": "review",
    "abandon": "abandon",
    "status": "status",
    "checks": "checks",
    "list": "list",
    "wait": "wait",
    "cursor": "cursor",
    "diff": "diff",
    "threads": "threads",
    "set": "set",
    "research": "research",
    "bar": "bar",
    "rounds": "rounds",
}

#: Legacy aliases rewritten by ``cli_convergence.MIGRATION_MAP`` -> closed ``action``.
_LEGACY_ALIASES: dict[str, str] = {
    "pr-list": "list",
    "pr-status": "status",
    "pr-checks": "checks",
    "pr-create": "create",
    "create-pr": "create",
    "pr-merge": "merge",
    "pr-complete": "complete",
    "pr-ready": "ready",
    "pr-nudge": "nudge",
    "pr-abandon": "abandon",
    "pr-diff": "diff",
    "pr-comment": "comment",
    "pr-review": "review",
    "pr-update": "update",
    "pr-push": "push",
    "pr-research": "research",
    "set-pr": "set",
    "reply": "comment",
}

_PR_WATCH_SUBVERBS: dict[str, str] = {
    "wait": "wait",
    "cursor": "cursor",
    "diff": "diff",
    "threads": "threads",
    "status": "status",
}

#: Mutating verbs where ``--dry-run`` previews without publishing or mutating.
_DRY_RUN_VERBS = frozenset({
    "create", "push", "update", "merge", "complete",
    "ready", "nudge", "comment", "review",
})

_HELP = frozenset({"-h", "--help"})


def install_dir() -> Path:
    """Legacy owner-local admission directory (never selected by env var, flag, or CWD)."""
    return Path.home() / ".agent-pull-requests"


def _resolve_policy_dir() -> Path | None:
    """Resolve the admission directory for this executing installation.

    Managed installations load policy from their validated installation state
    root; legacy invocations use :func:`install_dir`. If an explicit managed
    installation context fails validation, return ``None`` rather than falling
    back to the legacy directory.
    """
    import os

    from .master_cli import installation_state_root
    from .watch_invocation import WatchInvocation

    try:
        invocation = WatchInvocation.capture(require_selected=False)
    except Exception:
        return None
    if invocation is not None:
        state_root = installation_state_root(invocation)
        if state_root is not None:
            return state_root
    if os.environ.get("COPILOT_EXTENSIONS_CONTEXT"):
        return None
    return install_dir()


def _help_or_version_requested(tokens: list[str]) -> bool:
    for token in tokens:
        if token == "--":
            break
        if token in _HELP or token == "--version":
            return True
        if len(token) >= 3 and "--help".startswith(token):
            return True
    return False


def _dry_run_requested(action: str, tokens: list[str]) -> bool:
    # `create` also declares `--draft`, so `--dr` is ambiguous there while
    # `--dry`..`--dry-run` resolve unambiguously. Other dry-run verbs have no
    # competing `--dr*` option, so `--dr`..`--dry-run` resolve to `--dry-run`.
    min_prefix = 5 if action == "create" else 4
    for token in tokens:
        if token == "--":
            break
        name = token.split("=", 1)[0]
        if name == "--dry-run" or (len(name) >= min_prefix and "--dry-run".startswith(name)):
            return True
    return False


def _skip_project_option(args: list[str], idx: int) -> int | None:
    """If ``args[idx]`` is a valid root ``-p``/``--project`` option form, return
    the next index past its value; otherwise return ``None``."""
    tok = args[idx]
    if tok == "-p":
        return idx + 2
    if tok.startswith("-p") and len(tok) > 2:
        # Both `-pdemo` and `-p=demo` are accepted by argparse as `-p` + value.
        return idx + 1
    if tok.startswith("--"):
        name, sep, _ = tok.partition("=")
        if len(name) >= 3 and "--project".startswith(name):
            return idx + 1 if sep else idx + 2
    return None


def classify(argv: list[str]) -> str | None:
    """Map CLI argv (excluding argv[0]) to a closed ``action`` enum, or None."""
    args = list(argv)
    if args and args[0] == "agent-pull-requests":
        args = args[1:]
    if not args:
        return None
    idx = 0
    while idx < len(args) and args[idx].startswith("-"):
        next_idx = _skip_project_option(args, idx)
        if next_idx is None:
            return None
        idx = next_idx
    if idx >= len(args):
        return None
    head = args[idx]
    rest = args[idx + 1:]
    if _help_or_version_requested(rest):
        return None
    action: str | None
    if head == "pr-watch":
        action = _PR_WATCH_SUBVERBS.get(rest[0], "wait") if rest else "wait"
    else:
        action = _VERBS.get(head) or _LEGACY_ALIASES.get(head)
    if action is None:
        return None
    if action in _DRY_RUN_VERBS and _dry_run_requested(action, rest):
        return None
    return action


def _exit_code(value: Any) -> int:
    if value is None:
        return 0
    if type(value) is int:
        return value
    return 1


def record(
    action: str, *, code: int, interrupted: bool, duration_ms: int,
) -> dict[str, Any]:
    """Build the one closed ``pull_requests.lifecycle.v1`` record for a finished run."""
    if interrupted or code == 130:
        outcome, reason = "failure", "interrupted"
    elif code == 0:
        outcome, reason = "success", "none"
    else:
        outcome, reason = "failure", "other"
    return {
        "kind": "pr",
        "action": action,
        "outcome": outcome,
        "reason": reason,
        "duration_ms": max(0, duration_ms),
    }


def _offer(event: dict[str, Any]) -> None:
    """Admit, offer and close within the contract's bounded shutdown; fail open."""
    owner: Any = None
    try:
        from process_telemetry.finite_owner import FiniteOwner

        policy_dir = _resolve_policy_dir()
        if policy_dir is None:
            return
        candidate = FiniteOwner.from_directory(
            policy_dir, source=SOURCE, source_schema=SOURCE_SCHEMA,
        )
        if candidate.legacy or candidate.refusal is not None:
            return
        owner = candidate.start()
        owner.emit(event)
    except Exception:
        pass
    finally:
        if owner is not None:
            try:
                owner.close()
            except Exception:
                pass


def instrument(main: Callable[[], int]) -> Callable[[], int]:
    """Wrap the console ``main``; unobserved verbs run it directly."""

    def run() -> int:
        action = classify(sys.argv[1:])
        if action is None:
            return main()
        started = time.monotonic()
        code, interrupted = 1, False
        try:
            result = main()
            code = _exit_code(result)
            return result
        except SystemExit as exc:
            code = _exit_code(exc.code)
            raise
        except KeyboardInterrupt:
            interrupted = True
            raise
        finally:
            try:
                _offer(record(
                    action,
                    code=code,
                    interrupted=interrupted,
                    duration_ms=int((time.monotonic() - started) * 1000),
                ))
            except BaseException:
                # Delivery never replaces the command's own result or exception.
                pass

    return run
