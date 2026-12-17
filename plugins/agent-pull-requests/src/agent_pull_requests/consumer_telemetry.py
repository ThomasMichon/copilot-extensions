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

import json
import os
import stat
import sys
import time
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import Any

SOURCE = "agent-pull-requests"
SOURCE_SCHEMA = "pull_requests.lifecycle.v1"
SOURCE_SCHEMA_V2 = "pull_requests.lifecycle.v2"
SCHEMA_OPT_IN_ENV = "AGENT_PULL_REQUESTS_TELEMETRY_SCHEMA"
PEER_TELEMETRY_OWNED_ENV = "AGENT_WORKTREES_INTERNAL_PR_TELEMETRY_OWNED"

_UNSET = object()
_validated_state_root: ContextVar[Any] = ContextVar("apr_telemetry_state_root", default=_UNSET)
_instrumented_run: ContextVar[bool] = ContextVar("apr_telemetry_instrumented", default=False)
_admitted_owner_cache: ContextVar[Any] = ContextVar("apr_telemetry_owner", default=_UNSET)
_recorded_failure_reason: ContextVar[str | None] = ContextVar("apr_telemetry_failure_reason", default=None)

#: Legacy v1 closed failure-reason enum matching ``stage_projection.PR_REASONS``.
LEGACY_V1_FAILURE_REASONS: frozenset[str] = frozenset({
    "interrupted",
    "other",
    "auth_failed",
    "provider_rejected",
    "conflict",
    "checks_pending",
    "review_required",
    "gate_refused",
    "nothing_to_publish",
    "unavailable",
})

#: Mapping from expanded v2 failure reasons to legacy v1 receiver-compatible reasons.
_V2_TO_V1_REASON: dict[str, str] = {
    "master_credential_unavailable": "unavailable",
    "master_inventory_incomplete": "unavailable",
    "master_pr_facts_unavailable": "unavailable",
    "snapshot_unavailable": "unavailable",
    "master_timeout": "unavailable",
    "master_identity_mismatch": "unavailable",
    "provider_error": "other",
    "usage_error": "other",
}

#: Expanded v2 closed failure-reason enum matching ``stage_projection.PR_REASONS_V2``.
FAILURE_REASONS: frozenset[str] = LEGACY_V1_FAILURE_REASONS | frozenset(_V2_TO_V1_REASON)


def active_source_schema() -> str:
    """Return ``pull_requests.lifecycle.v2`` only when explicitly opted in; else v1."""
    if os.environ.get(SCHEMA_OPT_IN_ENV, "").strip() == SOURCE_SCHEMA_V2:
        return SOURCE_SCHEMA_V2
    return SOURCE_SCHEMA

_SUBSTRING_REASON_RULES: tuple[tuple[str, str], ...] = (
    ("master_credential_unavailable", "master_credential_unavailable"),
    ("master_inventory_incomplete", "master_inventory_incomplete"),
    ("master_pr_facts_unavailable", "master_pr_facts_unavailable"),
    ("snapshot_unavailable", "snapshot_unavailable"),
    ("master_pr_observation_error", "snapshot_unavailable"),
    ("master_timeout", "master_timeout"),
    ("master_identity_mismatch", "master_identity_mismatch"),
    ("master_unreachable", "unavailable"),
    ("master_http_error", "unavailable"),
    ("master_response_invalid", "unavailable"),
    ("master_response_too_large", "unavailable"),
    ("master_pr_not_found", "unavailable"),
    ("master_target_unconfigured", "unavailable"),
    ("master_target_ambiguous", "unavailable"),
    ("provider_rejected", "provider_rejected"),
    ("provider_error", "provider_error"),
    ("auth_failed", "auth_failed"),
    ("unrecognized arguments", "usage_error"),
    ("invalid choice", "usage_error"),
    ("following arguments are required", "usage_error"),
    ("checks_pending", "checks_pending"),
    ("review_required", "review_required"),
    ("gate_refused", "gate_refused"),
    ("nothing_to_publish", "nothing_to_publish"),
)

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


def _versioned_slot(environment: Path) -> Path | None:
    """Return ``<root>/versions/<version>`` when running inside a versioned venv."""
    slot = environment.parent if environment.name == ".venv" else environment
    if slot.parent.name != "versions" or slot.parent.parent == slot.parent:
        return None
    return slot


def _read_manifest_object(path: Path, limit: int = 16384) -> dict[str, Any] | None:
    """Read a bounded regular JSON manifest, allowing a Windows PowerShell 5.1 UTF-8 BOM."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            encoded = stream.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(encoded) > limit:
        return None
    value = json.loads(encoded.decode("utf-8-sig"))
    return value if type(value) is dict else None


def _has_verified_deploy_manifest(root: Path, *, expected_env: Path) -> bool:
    try:
        manifest = _read_manifest_object(root / "deploy-manifest.json", 16384)
    except Exception:
        return False
    if type(manifest) is not dict:
        return False
    source = manifest.get("source")
    venv_raw = manifest.get("venv")
    if (
        manifest.get("service") != SOURCE
        or type(source) is not dict
        or source.get("plugin") != SOURCE
        or type(venv_raw) is not str
        or not venv_raw
    ):
        return False
    venv_path = Path(venv_raw)
    if not venv_path.is_absolute():
        return False
    try:
        resolved_venv = venv_path.resolve()
    except OSError:
        return False
    return resolved_venv == expected_env


def _has_verified_application_install(slot: Path, *, environment: Path) -> bool:
    if environment.name != ".venv" or environment.parent != slot:
        return False
    from process_telemetry.command_config import read_object

    try:
        success = read_object(slot / "install-success.json", 16384)
        if (
            type(success) is not dict
            or success.get("state") != "installed"
            or success.get("version") != slot.name
        ):
            return False
        application = read_object(slot / "application.json", 4 << 20)
    except Exception:
        return False
    return type(application) is dict and application.get("name") == SOURCE


def _verify_legacy_slot_root(slot: Path, *, environment: Path) -> Path | None:
    """Return ``<root>`` only when installer metadata binds ``agent-pull-requests`` to ``slot``."""
    root = slot.parent.parent
    try:
        from process_telemetry.command_config import read_object

        marker = read_object(slot / ".install-complete.json", 16384)
        if type(marker) is not dict or marker.get("version") != slot.name:
            return None
        if (
            _has_verified_deploy_manifest(root, expected_env=environment)
            or _has_verified_application_install(slot, environment=environment)
        ):
            return root
    except Exception:
        return None
    return None


def install_dir() -> Path | None:
    """Legacy owner-local admission directory for a verified executing installation.

    Returns ``<root>`` only when the executing interpreter is bound to a
    verified ``agent-pull-requests`` installation:

    - a versioned slot (``<root>/versions/<version>`` or ``.../.venv``) whose
      ``.install-complete.json`` plus ``deploy-manifest.json`` (matching the
      slot) or source-application ``install-success.json`` + ``application.json``
      binds ``agent-pull-requests`` to that slot, or
    - an unversioned ``<root>/.venv`` whose ``<root>/deploy-manifest.json``
      binds ``agent-pull-requests`` directly to that environment.

    Unbound interpreters (source checkouts, unrelated virtual environments,
    unverified slots) return ``None`` rather than reading an ambient profile
    policy.
    """
    environment = Path(sys.prefix).resolve()
    base = Path(sys.base_prefix).resolve()
    if environment == base:
        return None
    slot = _versioned_slot(environment)
    if slot is not None:
        return _verify_legacy_slot_root(slot, environment=environment)
    if environment.name == ".venv" and environment.parent != environment:
        root = environment.parent
        if _has_verified_deploy_manifest(root, expected_env=environment):
            return root
    return None


def note_validated_invocation(invocation: Any) -> None:
    """Record the already-validated installation state root for an instrumented run.

    Reads ``invocation.installation.state_root`` directly from the existing
    capture without re-validating receipts or calling ``fresh_installation()``,
    and skips all work for uninstrumented commands.
    """
    if not _instrumented_run.get():
        return
    installation = getattr(invocation, "installation", None)
    state_root = getattr(installation, "state_root", None)
    _validated_state_root.set(state_root)
    if _admitted_owner_cache.get() is _UNSET:
        return
    # Never invalidate an owner that already admitted a route for this invocation.


def _resolve_policy_dir() -> Path | None:
    """Resolve the admission directory for this executing installation.

    Managed installations reuse the validated installation state root captured
    before command dispatch. Legacy invocations (no ``COPILOT_EXTENSIONS_CONTEXT``)
    use :func:`install_dir`. If an explicit managed context is set without a
    validated state root, return ``None`` rather than falling back to legacy.
    """
    recorded = _validated_state_root.get()
    if recorded is not _UNSET:
        if recorded is not None:
            return recorded if isinstance(recorded, Path) else Path(str(recorded))
        if os.environ.get("COPILOT_EXTENSIONS_CONTEXT"):
            return None
        return install_dir()
    if os.environ.get("COPILOT_EXTENSIONS_CONTEXT"):
        return None
    return install_dir()


def _resolve_owner() -> Any:
    """Snapshot and cache one ``FiniteOwner`` admission for the whole invocation.

    Caches absent, refused, and disabled results as ``None`` so a mid-command
    config change cannot split Worktrees suppression from Pull Requests delivery.
    Starting the owner snapshots ``.agent-telemetry/config.json`` without
    spawning a receiver subprocess until ``emit()`` runs at exit.
    """
    cached = _admitted_owner_cache.get()
    if cached is not _UNSET:
        return cached
    owner: Any = None
    try:
        from process_telemetry.finite_owner import FiniteOwner

        policy_dir = _resolve_policy_dir()
        if policy_dir is not None:
            candidate = FiniteOwner.from_directory(
                policy_dir, source=SOURCE, source_schema=active_source_schema(),
            )
            if not candidate.legacy and candidate.refusal is None:
                started = candidate.start()
                if started.active:
                    owner = started
                else:
                    started.close()
    except Exception:
        if owner is not None:
            try:
                owner.close()
            except Exception:
                pass
        owner = None
    _admitted_owner_cache.set(owner)
    return owner


def has_admitted_route() -> bool:
    """True iff this invocation has a snapshotted active telemetry route."""
    owner = _resolve_owner()
    return bool(owner is not None and owner.active)


_WORKTREES_PR_EMITTING_VERBS = frozenset({
    "create-pr", "pr-create", "push-changes", "pr-merge", "pr-publication-labels",
})
_WORKTREES_PR_SUBVERBS = frozenset({"create", "merge"})
_WORKTREES_VALUE_FLAGS = frozenset({
    "-p", "--project", "-m", "-X", "--title", "--body", "--body-file", "--repo",
    "--branch", "--topic", "--config", "--since", "--until", "--timeout", "--interval",
    "--reason", "--expected-head", "--operation-id", "--source-workspace",
    "--from-branch", "--publication-origin", "--publication-label", "--host", "--token",
})


def _worktrees_call_emits_pr(argv: Sequence[str] | None) -> bool:
    """True iff delegated Worktrees *argv* can emit a ``worktrees.lifecycle.v1`` PR record."""
    if argv is None:
        return True
    i = 1  # skip executable at argv[0]
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            break
        if tok in _WORKTREES_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        if tok in _WORKTREES_PR_EMITTING_VERBS:
            return True
        if tok == "pr" and i + 1 < len(argv) and argv[i + 1] in _WORKTREES_PR_SUBVERBS:
            return True
        if tok == "worktree" and i + 1 < len(argv) and argv[i + 1] in (
            "push", "push-changes", "create-pr",
        ):
            return True
        i += 1
    return False


def peer_telemetry_env(argv: Sequence[str] | None = None) -> dict[str, str]:
    """Return handoff env vars for delegated Worktrees calls during an instrumented run.

    Only checks telemetry admission for delegated calls that can emit a duplicate
    ``worktrees.lifecycle.v1`` PR record; read/wait delegations (such as
    ``pr-watch wait``) skip admission so no idle writer thread runs during waits.
    """
    if not _instrumented_run.get():
        return {}
    if not _worktrees_call_emits_pr(argv):
        return {}
    if has_admitted_route():
        return {PEER_TELEMETRY_OWNED_ENV: "1"}
    return {}


def _is_help_token(token: str) -> bool:
    if token in _HELP or token == "--version":
        return True
    if len(token) >= 2 and token.startswith("-") and not token.startswith("--") and set(token[1:]) == {"h"}:
        return True
    return len(token) >= 3 and "--help".startswith(token)


def _help_or_version_requested(tokens: list[str], *, allow_passthrough_help: bool = False) -> bool:
    seen_sep = False
    for token in tokens:
        if token == "--":
            if allow_passthrough_help and not seen_sep:
                seen_sep = True
                continue
            break
        if _is_help_token(token):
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
    if _help_or_version_requested(rest, allow_passthrough_help=head in ("bar", "rounds")):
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


def classify_failure_reason(
    code_or_detail: str | None = None,
    *,
    exc: BaseException | None = None,
    exit_code: int | None = None,
) -> str:
    """Map an error code, message, or exception to a closed ``PR_REASONS`` value."""
    candidates: list[str] = []
    if code_or_detail:
        candidates.append(str(code_or_detail))
    if exc is not None:
        exc_code = getattr(exc, "code", None)
        if isinstance(exc_code, str) and exc_code:
            candidates.append(exc_code)
        candidates.append(str(exc))
        if isinstance(exc, TimeoutError):
            return "master_timeout"
        exc_name = type(exc).__name__
        if exc_name == "TimeoutExpired":
            return "master_timeout"
        if exc_name == "ProtocolError":
            return "provider_error"
    for raw in candidates:
        token = raw.strip().lower()
        if not token:
            continue
        first = token.split(":", 1)[0].strip()
        if first in FAILURE_REASONS:
            return first
        for needle, mapped in _SUBSTRING_REASON_RULES:
            if needle in token:
                return mapped
    if isinstance(exc, ValueError):
        return "usage_error"
    if exit_code == 130:
        return "interrupted"
    return "other"


def note_failure_reason(
    code_or_detail: str | None = None,
    *,
    exc: BaseException | None = None,
) -> str:
    """Record a closed failure reason for the active instrumented CLI invocation."""
    reason = classify_failure_reason(code_or_detail, exc=exc)
    current = _recorded_failure_reason.get()
    if current is None or (current == "other" and reason != "other"):
        _recorded_failure_reason.set(reason)
    return reason


def current_failure_reason() -> str | None:
    """Return the closed failure reason recorded for the active invocation, if any."""
    return _recorded_failure_reason.get()


def record(
    action: str,
    *,
    code: int,
    interrupted: bool,
    duration_ms: int,
    failure_reason: str | None = None,
    source_schema: str | None = None,
) -> dict[str, Any]:
    """Build the one closed ``pull_requests.lifecycle.v1``/``v2`` record for a finished run."""
    target_schema = source_schema if source_schema is not None else active_source_schema()
    if interrupted or code == 130:
        outcome, reason = "failure", "interrupted"
    elif code == 0:
        outcome, reason = "success", "none"
    else:
        mapped = failure_reason if failure_reason in FAILURE_REASONS else "other"
        if target_schema != SOURCE_SCHEMA_V2:
            mapped = _V2_TO_V1_REASON.get(mapped, mapped)
            if mapped not in LEGACY_V1_FAILURE_REASONS:
                mapped = "other"
        outcome, reason = "failure", mapped
    return {
        "kind": "pr",
        "action": action,
        "outcome": outcome,
        "reason": reason,
        "duration_ms": max(0, duration_ms),
    }


def _offer(event: dict[str, Any]) -> None:
    """Emit through the invocation's snapshotted owner and close; fail open."""
    owner: Any = None
    try:
        owner = _resolve_owner()
        if owner is None:
            return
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
        caught_exc: BaseException | None = None
        state_tok = _validated_state_root.set(_UNSET)
        inst_tok = _instrumented_run.set(True)
        owner_tok = _admitted_owner_cache.set(_UNSET)
        reason_tok = _recorded_failure_reason.set(None)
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
        except BaseException as exc:
            caught_exc = exc
            raise
        finally:
            try:
                duration_ms = int((time.monotonic() - started) * 1000)
                failure_reason = _recorded_failure_reason.get()
                if failure_reason is None and caught_exc is not None:
                    failure_reason = classify_failure_reason(exc=caught_exc)
                _offer(record(
                    action,
                    code=code,
                    interrupted=interrupted,
                    duration_ms=duration_ms,
                    failure_reason=failure_reason,
                ))
            except BaseException:
                # Delivery never replaces the command's own result or exception.
                pass
            finally:
                _validated_state_root.reset(state_tok)
                _instrumented_run.reset(inst_tok)
                _admitted_owner_cache.reset(owner_tok)
                _recorded_failure_reason.reset(reason_tok)

    return run
