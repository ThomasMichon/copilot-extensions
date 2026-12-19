"""Scope container provider calls to the requesting project's local checkout."""

import asyncio
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from subprocess import SubprocessError

from .session_start_models import StartSessionRequest
from .spawn_target import REQUEST_OVERRIDES_KEY, SpawnTarget


_repository: ContextVar[str | None] = ContextVar("container_fleet_repository", default=None)
_qualified: ContextVar[tuple[str, ...] | None] = ContextVar("container_fleet_command", default=None)
_qualified_fingerprints: dict[tuple[str, ...], tuple[tuple[str, int, int], ...]] = {}
_FLEET_ROOT = "container_fleet_repository"
_HELP_TIMEOUT_SECONDS = 20


def _command_fingerprint(command: list[str]) -> tuple[tuple[str, int, int], ...]:
    """Stat fingerprint for executable/script files in *command* so edits or rollbacks re-verify."""
    entries: list[tuple[str, int, int]] = []
    for part in command:
        candidate = Path(part)
        try:
            st = candidate.stat()
        except OSError:
            continue
        if candidate.is_file():
            entries.append((part, st.st_mtime_ns, st.st_size))
    return tuple(entries)


def is_container_target(agent: str) -> bool:
    return agent.rsplit("@", 1)[-1].startswith("container:")


async def provider_arguments(command: list[str], namespace: str, argv: list[str]) -> list[str]:
    root = _repository.get()
    if namespace == "container" and root and argv[0] in {
        "namespace-resolve", "namespace-target-repo", "namespace-ensure-ready",
    }:
        from .provider_process import run_captured

        identity = tuple(command)
        fingerprint = _command_fingerprint(command)
        cached = (
            bool(fingerprint)
            and _qualified_fingerprints.get(identity) == fingerprint
        )
        if not cached and _qualified.get() != identity:
            _qualified.set(None)
            try:
                help_result = await asyncio.to_thread(
                    run_captured, [*command, "--help"], timeout=_HELP_TIMEOUT_SECONDS,
                )
            except (OSError, SubprocessError) as exc:
                raise RuntimeError("Cannot verify fleet repository support from the selected Containers runtime") from exc
            if help_result.returncode or not re.search(r"(?m)^\s+--fleet-repository(?:[ =]|$)", help_result.stdout):
                _qualified_fingerprints.pop(identity, None)
                raise RuntimeError("Update the selected Containers runtime before using a repository-scoped fleet")
            _qualified.set(identity)
            if fingerprint:
                _qualified_fingerprints[identity] = fingerprint
        return ["--fleet-repository", root, *argv]
    return argv


def check_provider_arguments(arguments: list[str], returncode: int, stderr: str) -> None:
    # A stable shim can roll back behind the same argv. The scoped option
    # stays mandatory: argparse rejects it before dispatching any operation.
    if arguments[:1] == ["--fleet-repository"] and returncode == 2:
        _qualified.set(None)
        _qualified_fingerprints.clear()
        raise RuntimeError(stderr.strip() or "Containers exited with status 2")


def retain_fleet_context(agent: str, target: SpawnTarget) -> SpawnTarget:
    if not is_container_target(agent):
        return target
    venue = target.venue or {}
    return replace(target, venue={**venue, REQUEST_OVERRIDES_KEY: {
        **venue.get(REQUEST_OVERRIDES_KEY, {}), _FLEET_ROOT: _repository.get(),
    }})


@contextmanager
def restore_fleet_context(agent: str, target: SpawnTarget) -> Iterator[None]:
    overrides = (target.venue or {}).get(REQUEST_OVERRIDES_KEY, {})
    root = overrides.get(_FLEET_ROOT) if is_container_target(agent) else None
    if root is not None:
        if not isinstance(root, str) or not Path(root).is_absolute() or not (Path(root) / ".git").exists():
            raise RuntimeError("Retained container fleet checkout is unavailable")
    elif is_container_target(agent) and "--fleet-repository" in (target.spawn_command or []):
        raise RuntimeError("Scoped container target lacks its retained fleet checkout; recreate the session")
    with _fleet_scope(root):
        yield


@asynccontextmanager
async def container_fleet_context(agent: str, request: StartSessionRequest) -> AsyncIterator[None]:
    root = None
    if is_container_target(agent):
        from .caller_project import _OWNER_REF
        from .venue_plugins import resolve_controller_cwd
        from .provider_process import run_captured
        from .session_lifecycle_cli import _agent_worktrees_environment, _agent_worktrees_launch_prefix

        owner = _OWNER_REF.fullmatch(request.caller_owner_ref) if request.caller_owner_ref else None
        if request.caller_owner_ref and (not owner or owner["worktree"] != "@anchor"):
            root = await resolve_controller_cwd(request, caller_session_id=request.caller_session_id)
        else:
            project = owner["project"] if owner else request.sender_repo
            if project:
                # The receiving owner chooses the path. Neither caller affinity nor
                # the workspace inside the container identifies a host checkout.
                if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]*", project):
                    raise ValueError("Invalid container fleet project")
                prefix = _agent_worktrees_launch_prefix()
                if not prefix:
                    raise RuntimeError("Cannot establish the container fleet repository")
                result = await asyncio.to_thread(
                    run_captured, [*prefix, "--project", project, "get", "repo-dir"],
                    timeout=8, env=_agent_worktrees_environment(),
                )
                path = Path(result.stdout.strip())
                if result.returncode or not path.is_absolute() or not (path / ".git").exists():
                    raise RuntimeError("Cannot establish the container fleet repository")
                root = str(path)
    with _fleet_scope(root):
        yield


@contextmanager
def _fleet_scope(root: str | None) -> Iterator[None]:
    token = _repository.set(root)
    qualified = _qualified.set(None)
    try:
        yield
    finally:
        _qualified.reset(qualified)
        _repository.reset(token)
