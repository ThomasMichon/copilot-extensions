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

import os
import sys
import time
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import Any

SOURCE = "agent-pull-requests"
SOURCE_SCHEMA = "pull_requests.lifecycle.v1"
PEER_TELEMETRY_OWNED_ENV = "AGENT_WORKTREES_INTERNAL_PR_TELEMETRY_OWNED"

_UNSET = object()
_validated_state_root: ContextVar[Any] = ContextVar("apr_telemetry_state_root", default=_UNSET)
_instrumented_run: ContextVar[bool] = ContextVar("apr_telemetry_instrumented", default=False)
_admitted_owner_cache: ContextVar[Any] = ContextVar("apr_telemetry_owner", default=_UNSET)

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


def _os_account_profile() -> Path | None:
    """Resolve the OS account profile without honoring HOME/USERPROFILE env vars."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            import uuid

            win_dll: Any = getattr(ctypes, "WinDLL")
            shell = win_dll("shell32", use_last_error=True)
            ole = win_dll("ole32")
            shell.SHGetKnownFolderPath.argtypes = [
                ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(wintypes.LPWSTR),
            ]
            shell.SHGetKnownFolderPath.restype = ctypes.c_long
            ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
            # FOLDERID_Profile ({5E6C858F-0E22-4760-9AFE-EA3317B67173})
            identifier = ctypes.create_string_buffer(
                uuid.UUID("5e6c858f-0e22-4760-9afe-ea3317b67173").bytes_le,
            )
            result = wintypes.LPWSTR()
            error = shell.SHGetKnownFolderPath(identifier, 0, None, ctypes.byref(result))
            try:
                if error or not result.value:
                    return None
                profile = Path(result.value)
                return profile if profile.is_absolute() else None
            finally:
                ole.CoTaskMemFree(ctypes.cast(result, ctypes.c_void_p))
        except Exception:
            return None
    try:
        import pwd

        get_uid: Any = getattr(os, "getuid")
        get_pwuid: Any = getattr(pwd, "getpwuid")
        value = str(get_pwuid(get_uid()).pw_dir)
        profile = Path(value)
        return profile if value and profile.is_absolute() else None
    except Exception:
        return None


def _versioned_slot(environment: Path) -> Path | None:
    """Return ``<root>/versions/<version>`` when running inside a versioned venv."""
    base = Path(sys.base_prefix).resolve()
    slot = environment.parent if environment.name == ".venv" else environment
    if (
        environment == base
        or slot.parent.name != "versions"
        or slot.parent.parent == slot.parent
        or not (environment / "pyvenv.cfg").is_file()
    ):
        return None
    return slot


def _has_verified_deploy_manifest(root: Path, slot: Path) -> bool:
    from process_telemetry.command_config import read_object

    try:
        manifest = read_object(root / "deploy-manifest.json", 16384)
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
        versions_dir = (root / "versions").resolve()
    except OSError:
        return False
    return resolved_venv == slot or resolved_venv.parent == versions_dir


def _has_verified_application_install(slot: Path) -> bool:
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


def _verify_legacy_slot_root(slot: Path) -> Path | None:
    """Return ``<root>`` only when installer metadata binds ``agent-pull-requests`` to ``slot``."""
    root = slot.parent.parent
    try:
        from process_telemetry.command_config import read_object

        marker = read_object(slot / ".install-complete.json", 16384)
        if type(marker) is not dict or marker.get("version") != slot.name:
            return None
        if _has_verified_deploy_manifest(root, slot) or _has_verified_application_install(slot):
            return root
    except Exception:
        return None
    return None


def install_dir() -> Path | None:
    """Legacy owner-local admission directory for the executing installation.

    When executing inside a versioned venv (``<root>/versions/<version>`` or
    ``<root>/versions/<version>/.venv``), returns ``<root>`` only if installer
    metadata (``.install-complete.json`` plus ``deploy-manifest.json`` or
    source-application ``install-success.json`` + ``application.json``) binds
    ``agent-pull-requests`` to that slot; an unverified versioned slot returns
    ``None`` (skipping telemetry rather than falling back to the default
    profile). Outside a versioned venv, resolves
    ``<os_profile>/.agent-pull-requests`` from the OS account profile (never
    honoring ``HOME`` / ``USERPROFILE``), or ``None`` if unavailable.
    """
    slot = _versioned_slot(Path(sys.prefix).resolve())
    if slot is not None:
        return _verify_legacy_slot_root(slot)
    profile = _os_account_profile()
    return None if profile is None else profile / ".agent-pull-requests"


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
                policy_dir, source=SOURCE, source_schema=SOURCE_SCHEMA,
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
        state_tok = _validated_state_root.set(_UNSET)
        inst_tok = _instrumented_run.set(True)
        owner_tok = _admitted_owner_cache.set(_UNSET)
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
            finally:
                _validated_state_root.reset(state_tok)
                _instrumented_run.reset(inst_tok)
                _admitted_owner_cache.reset(owner_tok)

    return run
