"""Optional, content-free `worktrees.lifecycle.v1` records for finite CLI runs.

One instrumented invocation (create a worktree, take a lease, publish or land
a PR) offers exactly one closed record through the shared consumer-telemetry
command route, after its product work has returned.  Without the local
admission file `<install dir>/consumer-telemetry.json` the run is unchanged:
nothing is read beyond that one path, and no receiver starts.

Records carry only fixed enums and bounded integers.  Names, paths,
repositories, PR numbers, URLs, command lines and error text are never
offered (consumer-telemetry-command, `worktrees.lifecycle.v1`).
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import failure_telemetry

SOURCE = "agent-worktrees"
SOURCE_SCHEMA = "worktrees.lifecycle.v1"
SOURCE_SCHEMA_V2 = "worktrees.lifecycle.v2"
SCHEMA_OPT_IN_ENV = "AGENT_WORKTREES_TELEMETRY_SCHEMA"
HOOK_SOURCE_SCHEMA = "hook.lifecycle.v1"
# Shared with scripts/hook_telemetry.py, which writes the journal.
HOOK_JOURNAL_DIRECTORY = "consumer-telemetry-hooks"

# First verb token -> (kind, stage-or-action).  Only mutating lifecycle verbs
# are observed; read-only verbs never pay for a policy lookup.
_VERBS: dict[str, tuple[str, str]] = {
    "create": ("stage", "worktree_create"),
    "bind-session": ("stage", "session_bind"),
    "lease": ("stage", "lease"),
    "embody": ("stage", "worktree_resume"),
    "update": ("stage", "worktree_update"),
    "reconcile-plugins": ("stage", "marketplace_reconcile"),
    "create-pr": ("pr", "create"),
    "pr-create": ("pr", "create"),
    "push-changes": ("pr", "push"),
    "pr-publication-labels": ("pr", "label"),
    "pr-merge": ("pr", "merge"),
    "finalize": ("pr", "merge"),
}
_UPDATE_READONLY_FLAGS: frozenset[str] = frozenset({
    "--dry-run", "--inventory", "--check", "--request-status",
    "--recovery-status", "--auth-report",
})
_RECONCILE_READONLY_FLAGS: frozenset[str] = frozenset({
    "--dry-run", "--inventory", "--check", "--peek", "--check-update",
})


def active_source_schema() -> str:
    """Return ``worktrees.lifecycle.v2`` only when explicitly opted in; else v1."""
    if os.environ.get(SCHEMA_OPT_IN_ENV, "").strip() == SOURCE_SCHEMA_V2:
        return SOURCE_SCHEMA_V2
    return SOURCE_SCHEMA
# `worktree <verb>` and `pr <verb>` aliases that reach the flat verbs' handlers.
_WORKTREE_NAMESPACE = {
    "create": "create",
    "push": "push-changes",
    "push-changes": "push-changes",
    "create-pr": "create-pr",
    "finalize": "finalize",
}
_PR_NAMESPACE = {"create": "create-pr", "merge": "pr-merge"}
# Only these lease subcommands mutate; inspect/status/list stay unobserved.
_MUTATING_LEASE = frozenset({"acquire", "borrow", "renew", "release"})
_HELP = frozenset({"-h", "--help"})
# Every long option of the parsers whose modes change the observed record.
# argparse accepts any unambiguous prefix of these, so a token is resolved
# against the verb's complete option set (pinned to the parsers by a test).
_CREATE_PR_OPTIONS = frozenset({
    "--help", "--title", "--publication-origin", "--publication-label", "--branch",
    "--topic", "--repo", "--from-branch", "--new", "--source-workspace",
    "--expected-head", "--body", "--body-file", "--no-open", "--draft", "--hold",
    "--no-attribution", "--confirm-fork", "--dry-run", "--json", "--config",
})
_LONG_OPTIONS: dict[str, frozenset[str]] = {
    "create-pr": _CREATE_PR_OPTIONS,
    "pr-create": _CREATE_PR_OPTIONS,
    "push-changes": frozenset({
        "--help", "--publication-origin", "--publication-label", "--rewrite-pr",
        "--break-glass-reason", "--confirm-break-glass", "--title", "--title-only",
        "--dry-run", "--allow-unsquashed", "--json", "--config",
    }),
    "pr-merge": frozenset({
        "--help", "--all", "--dry-run", "--loop", "--interval", "--max-passes",
        "--host", "--token", "--now", "--json", "--config",
    }),
    "finalize": frozenset({
        "--help", "--worktree-id", "--dry-run", "--retain-checkout",
        "--recover-retired-owner", "--abandon", "--handoff-to", "--force-open-pr",
        "--explain-landing", "--json", "--config", "--dispatch-task-id",
        "--dispatch-reservation-key", "--dispatch-native-id",
    }),
}
# Read-only/preview modes publish or land nothing, so they are never recorded.
_PREVIEW_FLAGS: dict[str, frozenset[str]] = {
    "create-pr": frozenset({"--dry-run"}),
    "pr-create": frozenset({"--dry-run"}),
    "push-changes": frozenset({"--dry-run", "--title-only"}),
    "pr-merge": frozenset({"--dry-run"}),
    "finalize": frozenset({"--dry-run", "--explain-landing"}),
}


def _options(verb: str, rest: list[str]) -> set[str]:
    """Long options in ``rest`` as the verb's parser resolves them."""
    known = _LONG_OPTIONS.get(verb)
    if not known:
        return set()
    resolved: set[str] = set()
    for token in rest:
        if token == "--":
            break
        if not token.startswith("--"):
            continue
        name = token.split("=", 1)[0]
        if name in known:
            resolved.add(name)
            continue
        matches = [option for option in known if option.startswith(name)]
        if len(matches) == 1:
            resolved.add(matches[0])
    return resolved


def _verb_index(args: list[str]) -> int | None:
    """Index of the first token after project options, or None on another option."""
    i = 0
    while i < len(args):
        token = args[i]
        if token in ("-p", "--project"):
            i += 2
            continue
        if token.startswith("--project="):
            i += 1
            continue
        return None if token.startswith("-") else i
    return None


def _without_project_option(args: list[str]) -> list[str]:
    from .invocation_project import _extract_project_flag

    remaining: list[str] = _extract_project_flag(args)[0]
    return remaining


def _help_requested(rest: list[str]) -> bool:
    """True when any parser on the path would print usage (or reject) instead of running.

    argparse resolves any unambiguous prefix of ``--help``; an ambiguous one is a
    usage error. Neither mutates, so neither is observed, on every instrumented
    verb and subparser without consulting its option table.
    """
    for token in rest:
        if token == "--":
            break
        if token in _HELP:
            return True
        if len(token) >= 3 and "--help".startswith(token):
            return True
    return False


_LEASE_GLOBALS = ("--origin", "--pretty")


def _lease_global(token: str) -> str | None:
    """The lease-global option ``token`` resolves to (argparse prefix rules)."""
    name = token.split("=", 1)[0]
    if len(name) < 3 or not name.startswith("--"):
        return None
    matches = [option for option in _LEASE_GLOBALS if option.startswith(name)]
    return matches[0] if len(matches) == 1 else None


def _lease_subcommand(rest: list[str]) -> str | None:
    """The lease subcommand after the lease-global options, if any."""
    i = 0
    while i < len(rest):
        token = rest[i]
        option = _lease_global(token)
        if option == "--origin" and "=" not in token:
            i += 2
            continue
        if option is not None:
            i += 1
            continue
        return token
    return None


def classify(argv: list[str]) -> tuple[str, str] | None:
    """Map an invocation to its observed kind and stage/action, or None."""
    args = list(argv)
    if args and args[0] == "agent-worktrees":
        args = args[1:]
    # Mirror the CLI, which lifts the first project option from any position.
    args = _without_project_option(args)
    index = _verb_index(args)
    if index is None:
        return None
    verb = args[index]
    if verb == "worktrees":
        # The command-surface router folds `worktrees <verb>` onto the flat verb.
        return classify(args[:index] + args[index + 1:])
    alias: dict[str, str] | None = None
    if verb == "worktree":
        alias = _WORKTREE_NAMESPACE
    elif verb == "pr":
        alias = _PR_NAMESPACE
    if alias is not None:
        args = args[:index] + args[index + 1:]
        index = _verb_index(args)
        if index is None or args[index] not in alias:
            return None
        verb = alias[args[index]]
    rest = args[index + 1:]
    observed = _VERBS.get(verb)
    if observed is None or _help_requested(rest) or "help" in rest[:1]:
        return None
    if verb == "lease" and _lease_subcommand(rest) not in _MUTATING_LEASE:
        return None
    options = _options(verb, rest)
    # An abbreviated --help prints usage and exits 0 like the full spelling.
    if "--help" in options or options & _PREVIEW_FLAGS.get(verb, frozenset()):
        return None
    if verb == "embody":
        for token in rest:
            if token == "--":
                break
            flag = token.split("=", 1)[0]
            if len(flag) >= 4 and "--dry-run".startswith(flag):
                return None
    elif verb == "update":
        for token in rest:
            if token == "--":
                break
            if token.split("=", 1)[0] in _UPDATE_READONLY_FLAGS:
                return None
    elif verb == "reconcile-plugins":
        has_apply = False
        for token in rest:
            if token == "--":
                break
            flag = token.split("=", 1)[0]
            if flag in _RECONCILE_READONLY_FLAGS:
                return None
            if flag == "--apply":
                has_apply = True
        if not has_apply:
            return None
    if verb == "finalize" and "--abandon" in options:
        return ("pr", "abandon")
    return observed


def _exit_code(value: Any) -> int:
    if value is None:
        return 0
    if type(value) is int:
        return value
    return 1


def _label_result(action: str) -> str | None:
    """Closed label result from this run's publication-label outcome, if any."""
    module = sys.modules.get("agent_worktrees.pr_publication_labels")
    if module is None:
        return None
    try:
        result = module.last_result.get()
    except (AttributeError, LookupError):
        return None
    if type(result) is not dict:
        return None
    if result.get("skipped"):
        return "not_requested"
    if result.get("ok") is True:
        if result.get("added"):
            return "repaired" if action == "label" else "applied"
        return "already_present"
    error = result.get("error")
    if type(error) is str and "does not support publication labels" in error:
        return "unsupported"
    return "failed"


def record(
    kind: str, name: str, *, code: int, interrupted: bool, duration_ms: int,
    failure_reason: str | None = None,
) -> dict[str, Any]:
    """Build the one closed record for a finished invocation."""
    if interrupted or code == 130:
        outcome, reason = "failure", "interrupted"
    elif code == 0:
        outcome, reason = "success", "none"
    elif kind == "stage" and name == "lease" and code == 3:
        # The lease verb's documented conflict exit (held, custody or lost lease).
        outcome, reason = "failure", "lease_conflict"
    elif kind == "stage" and failure_reason in failure_telemetry.V2_FAILURE_REASONS:
        outcome, reason = "failure", failure_reason
    elif kind == "stage" and name == "worktree_update":
        outcome, reason = "failure", "update_failed"
    else:
        outcome, reason = "failure", "other"
    event: dict[str, Any] = {"kind": kind, "outcome": outcome, "reason": reason,
                             "duration_ms": max(0, duration_ms)}
    if kind == "stage":
        event["stage"] = name
        event["attempt"] = 1
        return event
    event["action"] = name
    label = _label_result(name)
    if label is not None:
        event["label_result"] = label
        if name == "label" and reason == "other":
            event["reason"] = "unavailable" if label == "unsupported" else (
                "provider_rejected" if label == "failed" else "other")
    return event


def _command_payload(event: dict[str, Any], schema: str) -> dict[str, Any] | None:
    """Adapt an event for the selected command schema without breaking v1 receivers."""
    if schema == SOURCE_SCHEMA_V2:
        return event
    if event.get("kind") == "stage":
        if event.get("stage") not in failure_telemetry.V1_STAGES:
            return None
        reason = event.get("reason")
        if reason not in ("none", "force_claimed") and reason not in failure_telemetry.V1_FAILURE_REASONS:
            return {**event, "reason": "other"}
    return event


def _admitted(root: Path, source_schema: str) -> Any:
    from process_telemetry.finite_owner import FiniteOwner

    owner = FiniteOwner.from_directory(root, source=SOURCE, source_schema=source_schema)
    return None if owner.legacy or owner.refusal is not None else owner


def _hook_records_pending(directory: Path) -> bool:
    try:
        return (directory / "pending.jsonl").stat().st_size > 0
    except OSError:
        return False


def _close_together(owners: list[Any]) -> None:
    """Close every route concurrently so the command keeps one shutdown budget."""
    if not owners:
        return
    import threading

    others = [threading.Thread(target=owner.close, daemon=True) for owner in owners[1:]]
    for thread in others:
        thread.start()
    owners[0].close()
    for thread in others:
        thread.join()


def _offer(event: dict[str, Any], *, suppress_lifecycle: bool = False) -> None:
    """Admit, offer and close within the contract's bounded shutdown; fail open.

    Pending sessionStart hook records ride along on their own admitted
    `hook.lifecycle.v1` route: hooks never launch a receiver, so the command
    drains the journal they wrote.  Admission is checked before draining, so a
    refused route leaves the records pending; drained records that cannot be
    offered are lost, never duplicated.  Both routes close concurrently, so
    hook delivery never extends the command's two-second shutdown budget.
    """
    owners: list[Any] = []
    try:
        from .config import install_dir

        root = install_dir()
        if not suppress_lifecycle and event.get("outcome") != "success":
            failure_telemetry.emit_retained_event(
                event, config_path=root / failure_telemetry.CONFIG_FILENAME,
            )
        schema = active_source_schema()
        wire_event = None if suppress_lifecycle else _command_payload(event, schema)
        lifecycle = None if wire_event is None else _admitted(root, schema)
        journal = root / HOOK_JOURNAL_DIRECTORY
        hooks = _admitted(root, HOOK_SOURCE_SCHEMA) if _hook_records_pending(journal) else None
        if lifecycle is not None and wire_event is not None:
            owners.append(lifecycle.start())
            lifecycle.emit(wire_event)
        if hooks is not None:
            from process_telemetry import hook_journal

            owners.append(hooks.start())
            if hooks.active:
                for record in hook_journal.drain(journal):
                    hooks.emit(record)
    except Exception:
        pass
    finally:
        try:
            _close_together(owners)
        except Exception:
            pass


def instrument(main: Callable[[], Any]) -> Callable[[], Any]:
    """Wrap the console `main`; unobserved verbs run it directly."""

    def run() -> Any:
        observed = classify(sys.argv[1:])
        if observed is None:
            return main()
        kind, name = observed
        suppress_pr = kind == "pr" and os.environ.get(
            "AGENT_WORKTREES_INTERNAL_PR_TELEMETRY_OWNED", "",
        ).strip().lower() in ("1", "true", "yes")
        labels = sys.modules.get("agent_worktrees.pr_publication_labels")
        if labels is not None:
            # Only this invocation's own label outcome may be reported.
            labels.last_result.set(None)
        reason_token = failure_telemetry.reset_failure_reason()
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
                _offer(
                    record(
                        kind, name, code=code, interrupted=interrupted,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        failure_reason=failure_telemetry.current_failure_reason(),
                    ),
                    suppress_lifecycle=suppress_pr,
                )
            except BaseException:
                # Delivery never replaces the command's own result or exception,
                # including an interrupt or cancellation raised while offering.
                pass
            finally:
                failure_telemetry.restore_failure_reason(reason_token)

    return run
