"""Fresh repository hosting admission, separate from discovery and source access."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from repository_policy import AgentHostingError, require_agent_hosting, validate_hosting_result

if TYPE_CHECKING:
    from ssh_manager import CommandResult

    from .agent_registry_namespace import CliNamespaceResolver, NamespaceResolver
    from .agent_registry_resolver import AgentResolver
    from .spawn_target import SpawnTarget
    from .session_manager import Session, SessionManager


@dataclass(frozen=True)
class SessionHostingFence:
    """Read-only stop generation captured before asynchronous policy admission."""

    session: Session
    stop_notices: int
    stop_token: str | None
    recorded: bool

    @classmethod
    def capture(cls, manager: SessionManager, session: Session) -> SessionHostingFence:
        row = manager.db.get_session(session.session_id)
        return cls(
            session, session._stop_notices,
            row["cold_recovery_stop_token"] if row is not None else None,
            row is not None,
        )

    def changed(self, manager: SessionManager) -> bool:
        from .managed_stop_state import TOKEN_FAMILY, manual_resume_admitted

        return (
            manager._sessions.get(self.session.session_id) is not self.session
            or (
                self.session._stop_requested or self.stop_token is not None
                and self.stop_token.startswith(TOKEN_FAMILY)
            ) and not manual_resume_admitted(
                manager, self.session.session_id, self.stop_token,
            )
            or self.capture(manager, self.session) != self
        )

    def require_current(self, manager: SessionManager) -> None:
        if self.changed(manager):
            from .cold_outages import ColdRecoveryStoppedError

            raise ColdRecoveryStoppedError("A stop superseded repository hosting admission")

    def after_authorized_resume(self, manager: SessionManager) -> SessionHostingFence:
        """Accept only consumption of this fence's pre-existing stop token."""
        row = manager.db.get_session(self.session.session_id)
        fence = (
            replace(self, stop_token=None)
            if self.stop_token is not None and row is not None
            and row["cold_recovery_stop_token"] is None else self
        )
        fence.require_current(manager)
        return fence


async def require_session_hosting(
    manager: SessionManager, session: Session, *, operation: str,
    fence: SessionHostingFence | None = None, activate: bool = False,
) -> SessionHostingFence:
    """Admit without absorbing a newer stop into the operation's authority."""
    fence = fence if fence is not None else SessionHostingFence.capture(manager, session)
    if session.target.type != "remote-acp":
        from .provider_hosting import CodeSpaceNotRunning

        target = session.target
        selection = None
        if activate and target.codespace and target.codespace.get("portable_receiving_policy") is None:
            selection = await _resume_codespace_selection(manager, session, fence, allow_missing=True)
            if selection is not None:
                target = _retained_receiving_target(target, selection[1])
        try:
            if target is not session.target:
                fence.require_current(manager)
                await _require_retained_codespace_checkout(target)
                fence.require_current(manager)
            await require_target_hosting(target, operation=operation)
        except CodeSpaceNotRunning:
            if not activate:
                raise
            selection = selection or await _resume_codespace_selection(manager, session, fence)
            assert selection is not None
            provider, candidate = selection
            target = _retained_receiving_target(session.target, candidate)
            await _activate_provider_target(
                provider, candidate, check_current=lambda: fence.require_current(manager),
                retained_target=target,
            )
            fence.require_current(manager)
            await _require_retained_codespace_checkout(target)
            fence.require_current(manager)
            await require_target_hosting(target, operation=operation)
        if target is not session.target:
            fence.require_current(manager)
            session.target = target
    fence.require_current(manager)
    return fence


async def _resume_codespace_selection(
    manager: SessionManager, session: Session, fence: SessionHostingFence, *,
    allow_missing: bool = False,
) -> tuple[CliNamespaceResolver, SpawnTarget] | None:
    from .agent_registry_namespace import CliNamespaceResolver
    from .session_status import SessionStatus

    metadata = session.target.codespace or {}
    name = metadata.get("name")
    owner = manager._resolver
    namespaces = getattr(owner, "_namespace_resolvers", {})
    provider = namespaces.get("codespace")
    if (
        owner is None or session.status != SessionStatus.STOPPED or not isinstance(name, str) or not name
        or not isinstance(provider, CliNamespaceResolver)
    ):
        if allow_missing:
            return None
        raise AgentHostingError("Stopped CodeSpace resume requires its exact namespace owner")
    fence.require_current(manager)
    requested_repo = metadata.get("requested_repo") or metadata.get("repo")
    repo_remote = metadata.get("repo_remote")
    if any(value is not None and (
        not isinstance(value, str) or not value.strip() or "\0" in value
    ) for value in (requested_repo, repo_remote)):
        raise AgentHostingError("Retained CodeSpace repository selection is invalid")
    candidate = await owner._call_resolver(
        provider, name, extra_plugins=[], repo=requested_repo, repo_remote=repo_remote,
    )
    if (candidate.codespace or {}).get("name") != name:
        raise AgentHostingError("CodeSpace resume provider selected another receiving venue")
    fence.require_current(manager)
    return provider, candidate


def _retained_receiving_target(retained: SpawnTarget, candidate: SpawnTarget) -> SpawnTarget:
    metadata = retained.codespace or {}
    negotiated = dict(metadata)
    negotiated.pop("portable_receiving_policy", None)
    candidate_metadata = candidate.codespace or {}
    if "portable_receiving_policy" in candidate_metadata:
        negotiated["portable_receiving_policy"] = candidate_metadata["portable_receiving_policy"]
    return replace(retained, codespace=negotiated)


async def _require_retained_codespace_checkout(target: SpawnTarget) -> None:
    metadata = target.codespace or {}
    if target.explicit_cwd or not target.worktree_id:
        from .session_host.codespace_transport import CodeSpaceTransport, resolve_execution_workspace

        transport = CodeSpaceTransport(metadata["name"], metadata.get("repo") or "")
        try:
            if not await transport.is_running():
                from .provider_hosting import CodeSpaceNotRunning

                raise CodeSpaceNotRunning("Cannot validate the retained checkout without waking the CodeSpace")
            workspace = await resolve_execution_workspace(dict(metadata), transport)
        finally:
            await transport.close()
        if workspace != (target.cwd or metadata.get("workspace_folder")):
            raise AgentHostingError("CodeSpace resume provider changed the retained execution checkout")


def marketplace_id() -> str:
    """Use the receiving installation's scope, never request environment overrides."""
    from . import _peer_launch
    from .install_paths import uses_application_install_dir, uses_legacy_install_dir
    from .session_lifecycle_cli import (
        _agent_bridge_installation_context,
        _agent_bridge_owner_root,
    )

    root = _agent_bridge_owner_root()
    context = _agent_bridge_installation_context()
    if not context:
        if not uses_legacy_install_dir(root) and not uses_application_install_dir(root):
            raise AgentHostingError(
                "Cannot establish repository hosting policy: non-legacy installation "
                "context is unavailable"
            )
        return ""
    try:
        own = _peer_launch.validate_owner("agent-bridge", root, context)
    except (OSError, ValueError, ImportError, _peer_launch.ContextRefused) as exc:
        raise AgentHostingError(
            f"Cannot establish repository hosting policy: invalid installation context: {exc}"
        ) from exc
    selected = own.get("marketplaceId")
    if not isinstance(selected, str) or not selected:
        raise AgentHostingError(
            "Cannot establish repository hosting policy: validated installation context "
            "has no marketplace identity"
        )
    return selected


def require_path_hosting(
    cwd: str | os.PathLike[str] | None, *, operation: str = "launch",
) -> None:
    """Re-read policy at an actual execution path; no permission is cached."""
    if not cwd:
        raise AgentHostingError("Cannot establish hosting policy: no actual execution directory")
    require_agent_hosting(cwd, marketplace_id=marketplace_id(), operation=operation)


def unsupported_receiver(boundary: str, *, operation: str = "launch") -> AgentHostingError:
    """An opaque receiver must not turn inability to check into permission."""
    return AgentHostingError(
        f"Managed agent {operation} refused: {boundary} receiver cannot enforce fresh "
        "repository expose_agent policy at its actual execution directory. "
        "Use an enforcing receiver or an eligible external harness for source-only work; "
        "existing sessions and inspection remain available."
    )


async def require_target_hosting(target: SpawnTarget, *, operation: str = "launch") -> None:
    """Check before preparation, session registration, recovery or retirement."""
    from .privileged_plugins import relay_agent

    if relay_agent(target) is not None:
        from dataclasses import replace

        await require_target_hosting(
            replace(target, type="local", spawn_command=None), operation=operation,
        )
        return
    if target.type == "ssh" and not target.spawn_command:
        await require_ssh_hosting(target, operation=operation)
        return
    if target.type != "local" or target.spawn_command or target.codespace or target.container:
        from .provider_hosting import query_provider_policy

        validate_policy_result(await query_provider_policy(target, operation=operation))
        return
    path = target.cwd
    if target.project and not target.explicit_cwd:
        if target.worktree_id:
            from .acquisition_authority import read_worktree_record, worktree_command

            row = await read_worktree_record(
                target.worktree_id, target.project, command=worktree_command,
            )
            path = row.get("path")
            if not isinstance(path, str) or not path:
                raise AgentHostingError("Cannot establish hosting policy: worktree owner returned no execution path")
        elif not path:
            path = await resolve_project_cwd(target)
    if not path:
        raise AgentHostingError("Cannot establish hosting policy: managed target has no execution directory")
    require_path_hosting(path, operation=operation)


async def resolve_project_cwd(target: SpawnTarget) -> str:
    """Ask the workspace owner without allocation, adoption or launch planning effects."""
    from .acquisition_authority import worktree_command

    if not target.project:
        raise AgentHostingError("Cannot resolve an execution checkout without its project owner")
    result = await worktree_command(
        policy_check_args(None, worktree_id=target.worktree_id), target.project,
    )
    validate_policy_result(result)
    return cast(str, result["repository"])


def policy_check_args(
    cwd: str | None, *, operation: str = "launch", worktree_id: str | None = None,
) -> list[str]:
    """Independent owner query: no project adoption is needed to check policy."""
    selection = (
        ["--path", cwd] if cwd else ["--worktree-id", worktree_id]
        if worktree_id else ["--project-root"]
    )
    return ["agent-policy", "check", *selection, "--operation", operation, "--json"]


def validate_policy_result(payload: Any) -> None:
    """Validate the independent owner's versioned answer, never a truthy fallback."""
    validate_hosting_result(payload)


async def require_ssh_hosting(target: SpawnTarget, *, operation: str = "launch") -> None:
    """Ask the receiver, not a similarly named local checkout, before SSH effects."""
    validate_policy_result(await query_ssh_policy(target, operation=operation))


async def query_ssh_policy(target: SpawnTarget, *, operation: str) -> dict[str, Any]:
    """Read the actual receiving owner without starting an agent channel."""
    if not target.host or not target.project:
        raise unsupported_receiver("SSH without an execution owner", operation=operation)
    host = target.host
    from ssh_manager import SSHProfileResolutionError, SSHProfileSource, get_default_manager

    from .worktree_owner_operation import owner_ssh_command

    command = owner_ssh_command(
        target.project,
        policy_check_args(
            target.cwd if target.explicit_cwd or not target.worktree_id else None,
            operation=operation, worktree_id=target.worktree_id,
        ),
        target.ssh_shell,
    )
    manager = get_default_manager()

    async def read_policy() -> CommandResult:
        await manager.ensure_connected(
            host, SSHProfileSource(host_alias=host, resolve_timeout=30),
            preserve_existing_forwards=True,
        )
        return await manager.exec_command(host, command, timeout=30)

    try:
        result = await asyncio.wait_for(read_policy(), timeout=30)
    except (
        OSError, ConnectionError, TimeoutError, asyncio.TimeoutError,
        SSHProfileResolutionError, subprocess.TimeoutExpired,
    ) as exc:
        raise unsupported_receiver("SSH policy check", operation=operation) from exc
    if result.timed_out or result.exit_code != 0:
        detail = (result.stderr or result.stdout or "receiver check unavailable").strip()
        raise AgentHostingError(f"Repository hosting check on {target.host} refused: {detail}")
    try:
        payload = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise unsupported_receiver("SSH policy check", operation=operation) from exc
    return cast(dict[str, Any], payload)


async def require_owner_hosting(
    owner: str, resolver: Any, cwd: str, *, operation: str = "resume",
) -> None:
    """Check an exact owner workspace without starting or importing its session."""
    from dataclasses import replace

    target = replace(resolver.resolve(owner), cwd=cwd, explicit_cwd=True)
    await require_target_hosting(target, operation=operation)


def require_local_target_hosting(target: SpawnTarget, *, operation: str = "launch") -> None:
    """Synchronous import/retained-plan boundary with an already exact local path."""
    if target.type != "local" or target.spawn_command or not target.cwd:
        raise unsupported_receiver(target.type, operation=operation)
    require_path_hosting(Path(target.cwd), operation=operation)


async def require_namespace_hosting(
    owner: AgentResolver, prefix: str, name: str, *,
    repo: str | None = None, repo_remote: str | None = None,
    activate: bool = False,
) -> SpawnTarget | None:
    """Admit readiness, or return an inspection-only session reference."""
    import inspect

    from .admin_resolver import AdminResolver
    from .agent_registry_namespace import CliNamespaceResolver

    resolver = owner._namespace_resolvers[prefix]
    if repo is not None and "repo" not in inspect.signature(resolver.resolve).parameters:
        raise ValueError(f"Cross-repo dispatch is not supported by the '{prefix}:' resolver")
    if isinstance(resolver, AdminResolver):
        await resolver.ensure_ready(name)
        await require_target_hosting(owner._resolve_static(name), operation="admin readiness")
        return None
    if not isinstance(resolver, CliNamespaceResolver):
        raise unsupported_receiver(f"{prefix} namespace")
    target = await owner._call_resolver(
        resolver, name, extra_plugins=[], repo=repo, repo_remote=repo_remote,
    )
    if target.type == "session":
        return target
    if activate and target.codespace:
        await _activate_provider_target(resolver, target)
        # Only a launch entry may ask the venue owner to activate before a
        # fresh read. Resolution checks again before staging or child creation.
        return None
    await require_target_hosting(target, operation="namespace readiness")
    return None


async def _activate_provider_target(
    resolver: Any, target: SpawnTarget, *, check_current: Callable[[], None] | None = None,
    retained_target: SpawnTarget | None = None,
) -> None:
    from .portable_policy import codespace_receiving_command, selected_context
    from .provider_hosting import CodeSpaceNotRunning
    from .venue_launch_policy import gate_raw_codespace_spawn

    metadata = target.codespace or {}
    name = metadata.get("name")
    if (
        not isinstance(name, str) or not name.strip()
        or name != name.strip() or "\0" in name
    ):
        raise AgentHostingError("Portable activation requires an exact receiving venue")
    await asyncio.to_thread(selected_context)
    if target.codespace:
        codespace_receiving_command(metadata)
    await gate_raw_codespace_spawn(target)
    if target.codespace:
        try:
            if retained_target is not None:
                await _require_retained_codespace_checkout(retained_target)
            await require_target_hosting(retained_target or target, operation="namespace readiness")
        except CodeSpaceNotRunning as exc:
            declaration = metadata.get("portable_receiving_policy")
            if (
                not isinstance(declaration, dict)
                or type(declaration.get("version")) is not int or declaration["version"] != 1
                or declaration.get("activation") != "start"
            ):
                raise AgentHostingError(
                    "Selected CodeSpace provider cannot admit activation; "
                    "activate it through its venue owner before launch"
                ) from exc
            if check_current is not None:
                check_current()
            activation = asyncio.create_task(resolver._run(["start", name], timeout=240))
            try:
                result = await asyncio.shield(activation)
            except asyncio.CancelledError:
                # The provider's native call can outlive cancellation of its thread join.
                while not activation.done():
                    try:
                        await asyncio.shield(activation)
                    except asyncio.CancelledError:
                        continue
                activation.result()
                raise
            if check_current is not None:
                check_current()
            if result is None or result[0]:
                raise AgentHostingError(
                    "CodeSpace owner activation failed: "
                    + ((result[2] or result[1]).strip() if result else "unsupported provider")
                ) from exc


def _is_trusted_driver_exec_venue(venue: Any) -> bool:
    if not isinstance(venue, dict):
        return False
    if (
        venue.get("transport") != "driver-exec"
        or venue.get("effective_security_profile") != "trusted"
        or venue.get("security_profile") != "trusted"
        or venue.get("dispatch_only")
    ):
        return False
    for key in ("configured_security_profile", "observed_security_profile"):
        if key in venue and venue.get(key) != "trusted":
            return False
    return True


def _candidate_repo_info(candidate: SpawnTarget) -> tuple[bool, str | None]:
    """Return ``(handled, repo)`` when *candidate* already carries its trust/repo outcome."""
    for meta in (candidate.container, candidate.venue):
        if not isinstance(meta, dict):
            continue
        if (
            meta.get("security_profile") == "restricted"
            or meta.get("effective_security_profile") == "restricted"
        ):
            return True, None
        repo = meta.get("repo")
        if isinstance(repo, str) and repo.strip():
            return True, repo.strip()
    return False, None


async def resolve_namespace_with_plugins(
    owner: AgentResolver, resolver: NamespaceResolver, name: str, *,
    repo: str | None = None, repo_remote: str | None = None,
) -> SpawnTarget:
    """Revalidate before plugin staging and before publishing the final target."""
    import inspect

    from .admin_resolver import AdminResolver

    if isinstance(resolver, AdminResolver):
        return await owner._call_resolver(
            resolver, name, extra_plugins=[], repo=repo, repo_remote=repo_remote,
        )
    candidate = await owner._call_resolver(
        resolver, name, extra_plugins=[], repo=repo, repo_remote=repo_remote,
    )
    await require_target_hosting(candidate)
    handled, candidate_repo = _candidate_repo_info(candidate)
    if handled:
        extra = []
        if candidate_repo:
            try:
                from .related_plugins import related_plugins_for_repo
                extra = related_plugins_for_repo(candidate_repo)
            except Exception:  # pragma: no cover - defensive
                extra = []
    else:
        extra = await owner._related_plugins_for(resolver, name)
    accepts_extra = "extra_plugins" in inspect.signature(resolver.resolve).parameters
    if extra and accepts_extra:
        target = await owner._call_resolver(
            resolver, name, extra_plugins=extra, repo=repo, repo_remote=repo_remote,
        )
        await require_target_hosting(target)
    else:
        target = candidate
    metadata = target.codespace or target.container
    if metadata is None and _is_trusted_driver_exec_venue(target.venue):
        metadata = target.venue
    if metadata is not None:
        metadata["related_plugins"] = [
            ref.selection() for ref in extra
        ]
    return target


async def resolve_elevated_relay(owner: AgentResolver, name: str) -> SpawnTarget | None:
    """Check the local execution repository before starting the known privileged relay."""
    import asyncio

    from . import elevated
    from .spawn_target import SpawnTarget

    config = owner._agents.get(name)
    if config is None or not config.requires_admin or not elevated.relay_applicable(config.requires_admin):
        return None
    target = owner._resolve_static(name)
    await require_target_hosting(target, operation="elevated relay")
    await asyncio.to_thread(elevated.ensure_running)
    return SpawnTarget(
        type="command", spawn_command=elevated.relay_spawn_command(name),
        project=target.project, cwd=target.cwd, worktree_id=target.worktree_id,
        explicit_cwd=target.explicit_cwd, elevated=True,
    )
