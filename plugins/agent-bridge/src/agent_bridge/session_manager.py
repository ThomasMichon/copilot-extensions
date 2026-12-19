"""Session manager -- lifecycle, persistence, and event routing.

Manages all active sessions. Each session wraps one ACP client (which
owns the subprocess) and an EventLog for SSE streaming. State is
persisted to SQLite so sessions survive service restarts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import shlex
import shutil
import subprocess
import time
from typing import TYPE_CHECKING, Any

from agent_procutil import no_window_flags

from .events import EventLog
from .session_status import SessionStatus
from .provider_process import run_captured
from .session_host_liveness import _HostLivenessMixin
from .session_launch_lock import SessionLaunchLock
from .session_lifecycle_cli import _agent_worktrees_environment, _agent_worktrees_launch_prefix
from .session_recovery_dormancy import (
    _BACKGROUND_RECOVERY_IDLE_DORMANCY_AFTER,  # noqa: F401 -- re-exported for tests
    _DISCONNECTED_REATTACH_ESCALATE_AFTER,  # noqa: F401 -- re-exported for tests
    _background_recovery_backoff_seconds,  # noqa: F401 -- re-exported for tests
    _RecoveryDormancyMixin,
)
from .spawn_target import REQUEST_OVERRIDES_KEY as _REQUEST_OVERRIDES_KEY
from .transport import SpawnTarget, spawn
from .startup_progress import _AcpLaunchTiming as _AcpLaunchTiming

if TYPE_CHECKING:
    from .acp_client import AcpClient
    from .native_turn_transport import NativeTurnTransport
    from .acquisition_host_transport import AcquisitionHostTransport
    from .local_launch_owner import LocalLaunchOwner


def __getattr__(name: str) -> type[AcpClient]:
    if name == "AcpClient":
        from .acp_client import AcpClient

        globals()[name] = AcpClient
        return AcpClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


log = logging.getLogger("agent-bridge")

# The resume recovery ladder (#1468): a resume stall is Copilot CLI's ACP
# startup race, not a broken session -- so on a failed/stalled resume attempt we
# stop the wedged child and re-resume (a fresh Copilot launch re-rolls the race)
# against the SAME persisted ACP session, preserving prior-turn context. Only
# after this many rounds all fail is the resume surfaced as a failure (the
# caller's end+create is then the last resort).
_MAX_RESUME_ROUNDS = 3

def _format_optional_hours(value_s: float | None) -> str:
    """Render an optional age in hours for compact GC observability."""
    if value_s is None:
        return "-"
    return f"{value_s / 3600.0:.1f}h"


def _codespace_provider_command() -> list[str] | None:
    from .provider_sources import discover_provider_manifests

    manifest = discover_provider_manifests().get("codespace")
    if manifest is not None and manifest.command:
        return list(manifest.command)
    binstub = shutil.which("agent-codespaces")  # marketplace-isolation: allow provider-management
    return [binstub] if binstub else None


# The provider CLI's own launch chain can take several seconds on a loaded
# host; share the 30-second deadline used by the other finite provider calls.
RELAY_LAUNCH_ENV_TIMEOUT_SECONDS = 30


def _resolve_relay_launch_env(
    codespace_name: str, relay_port: int | None
) -> tuple[str, int | None]:
    """Resolve ``(prelude, port)`` for a detached CodeSpace launch's relay env.

    Process-boundary **only** (#1643): shell out to ``agent-codespaces
    relay-launch-env`` (from agent-codespaces' **own** venv) so a fix there
    reaches the dispatch path with **no agent-bridge redeploy** (retires the #733
    class). ``relay_port`` is the daemon's actually-bound live port (agent-bridge's
    own signal), injected via ``--relay-port``.

    There is **no** in-process ``agent_codespaces`` import fallback: the daemon
    runs from its own isolated venv where a provider package is neither importable
    nor on ``PATH`` (see :mod:`agent_bridge.provider_sources`). Prefer the
    registered provider command and its installation context. When that provider
    is unavailable or fails, preparation fails explicitly rather than silently losing
    authentication. A successful provider's explicit ``("", None)`` still
    supports relay opt-out without a new wire field.
    """
    command = _codespace_provider_command()
    if not command:
        raise RuntimeError("Required CodeSpace relay provider is unavailable")
    argv = [*command, "relay-launch-env", codespace_name]
    if relay_port is not None:
        argv += ["--relay-port", str(relay_port)]
    try:
        r = run_captured(argv, timeout=RELAY_LAUNCH_ENV_TIMEOUT_SECONDS)
    except Exception as exc:
        raise RuntimeError(
            f"Required CodeSpace relay preparation failed ({type(exc).__name__})"
        ) from exc
    if r.returncode != 0:
        raise RuntimeError(
            f"Required CodeSpace relay preparation exited {r.returncode}"
        )
    try:
        data = json.loads(r.stdout)
        prelude, port = data["prelude"], data["port"]
        if not isinstance(prelude, str) or (
            port is not None and (type(port) is not int or not 1 <= port <= 65535)
        ):
            raise ValueError("invalid relay environment")
        return prelude, port
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeError("Required CodeSpace relay provider returned invalid output") from exc


def _resolve_codespace_ai_plugin_dirs(
    codespace_name: str, repo: str | None, repo_dir: str | None = None,
) -> list[str]:
    """Resolve the CodeSpace repo's OWN enabled ``.ai`` plugin dirs to fold into
    the Session-Host launch as ``--plugin-dir`` (dotfiles#1274 WS1-skills).

    **In-agent-bridge resolve** (PR2, dotfiles#1422): ships the vendored
    ``plugin_resolve`` package to the CodeSpace over the transport-exec seam
    (:mod:`target_exec` -> ``agent-codespaces ssh --remote-cmd``) and runs the
    canonical resolver against the workspace checkout -- the *same* logic as the
    local :func:`repo_own_plugins.repo_plugin_dir_args`. Replaces the retired
    ``agent-codespaces resolve-ai-plugin-dirs`` shell-out (agent-bridge is the
    session brain; agent-codespaces is the transport).

    ``repo_dir`` is the target's **concrete** ``workspace_folder`` (e.g.
    ``/workspaces/example-web``); the codespace spawn command frequently carries
    **no** ``--repo`` but ``workspace_folder`` is always known (parsed from the
    launch ``cd``), so the resolve keys off ``repo_dir``. ``repo`` is accepted
    for call-site compatibility.

    ``copilot --acp`` ignores ``enabledPlugins`` and only surfaces plugin skills
    via ``--plugin-dir``, so without this a dispatched agent never loads the
    product repo's own in-repo ``.ai`` skills/MCP. Best-effort: returns ``[]`` on
    any failure so the dispatch proceeds unchanged, never blocking the connect.
    """
    if not repo_dir:
        return []
    from . import repo_own_plugins_remote as rpr

    session = {"agent_name": f"codespace:{codespace_name}"}
    resolved, unresolved = rpr.resolve_remote_repo_ai_plugin_dirs(session, repo_dir)
    if resolved:
        log.info(
            "Resolved %d repo-own .ai plugin(s) for %s at %s -> --plugin-dir: %s",
            len(resolved), codespace_name, repo_dir, resolved,
        )
    if unresolved:
        log.info(
            "repo-own plugins for %s not locally resolvable (remote marketplace "
            "or missing) -- NOT staged: %s", codespace_name, unresolved,
        )
    return resolved


async def _resolve_remote_ai_plugin_dirs(
    transport: Any,
    venue_name: str,
    repo_dir: str | None,
) -> list[str]:
    """Resolve repo-own plugins through the selected remote venue transport."""
    if not repo_dir:
        return []
    from . import repo_own_plugins_remote as rpr

    resolved, unresolved = await rpr.resolve_remote_repo_ai_plugin_dirs_via(
        transport.run,
        repo_dir,
    )
    if resolved:
        log.info(
            "Resolved %d repo-own .ai plugin(s) for %s at %s: %s",
            len(resolved),
            venue_name,
            repo_dir,
            resolved,
        )
    if unresolved:
        log.info(
            "Repo-own plugins for %s were not remote-local directories: %s",
            venue_name,
            unresolved,
        )
    return resolved


def _append_plugin_dirs(acp_command: str, plugin_dirs: list[str]) -> str:
    """Append shell-safe Copilot ``--plugin-dir`` arguments."""
    return acp_command + "".join(
        f" --plugin-dir={shlex.quote(directory)}"
        for directory in plugin_dirs
    )


def _container_remote_child_argv(
    container_target: dict[str, Any],
    prepared: dict[str, Any],
    plugin_dirs: list[str],
    *,
    acp_command_override: str | None = None,
    copilot_args: list[str] | None = None,
    remote_cwd: str | None = None,
) -> list[str]:
    """Build the far-side child command from provider env + bridge policy."""
    from .container_preference_launch import container_child_argv

    if remote_cwd and not acp_command_override:
        from .subtree_targeting import retarget_container_inputs

        container_target, prepared = retarget_container_inputs(
            container_target, prepared, remote_cwd,
        )
    return container_child_argv(
        container_target, prepared, plugin_dirs,
        acp_command_override=acp_command_override, copilot_args=copilot_args,
    )


def _failed_acp_handshake_command() -> str:
    """Return a deterministic non-ACP child that rejects initialize."""
    script = (
        "import json,sys;"
        "request=json.loads(sys.stdin.readline());"
        "print(json.dumps({'jsonrpc':'2.0','id':request.get('id'),"
        "'error':{'code':-32603,'message':'injected handshake failure'}}),"
        "flush=True)"
    )
    return f"exec python3 -c {shlex.quote(script)}"


# ``agent-codespaces claim`` exits with this code on a live claim conflict
# (a different, still-alive worktree already controls the CodeSpace). Kept in
# sync with ``agent_codespaces.__main__._BUSY_EXIT``.
_CODESPACE_BUSY_EXIT = 75
_CODESPACE_COORDINATION_EXIT = 78


class CodespaceClaimConflictError(Exception):
    """Raised when a CodeSpace is exclusively claimed by another worktree.

    A CodeSpace is fronted by exactly one agent-bridge Session Host (#897), so a
    second worktree dispatching to an already-claimed CodeSpace is bounced here
    rather than clobbering the incumbent's control. Carries the CLI's actionable
    guidance (let the owner finish, dispatch elsewhere, or take over with
    ``--force-claim``).
    """

    def __init__(self, codespace: str, owner: str, detail: str) -> None:
        self.codespace = codespace
        self.owner = owner
        self.detail = detail
        super().__init__(
            detail
            or (
                f"CodeSpace '{codespace}' is exclusively claimed by another "
                f"worktree; refusing to dispatch '{owner}' over it."
            )
        )


class CodespaceCoordinationRejectedError(Exception):
    """Raised when durable coordination rejects a CodeSpace dispatch."""

    def __init__(self, codespace: str, owner: str, detail: str) -> None:
        self.codespace = codespace
        self.owner = owner
        self.detail = detail
        super().__init__(
            detail
            or (
                f"CodeSpace '{codespace}' cannot be claimed for '{owner}' "
                "until durable coordination is repaired."
            )
        )


class RemoteHostRecoveryPendingError(RuntimeError):
    """Remote Session Host liveness is inconclusive; never spawn a duplicate."""


def _codespace_claim_key(target: "SpawnTarget") -> tuple[str, str] | None:
    """Use recorded claim identity, falling back to caller_worktree for legacy targets.

    Known skipped admission has no lease. Caller provenance is never rewritten.
    """
    name: str | None = None
    cs = getattr(target, "codespace", None)
    if isinstance(cs, dict) and cs.get("name"):
        name = cs["name"]
    elif command := getattr(target, "spawn_command", None):
        from .session_host.codespace_transport import parse_codespace_target

        parsed = parse_codespace_target(command)
        if parsed:
            name = parsed.get("name")
    if not name:
        return None
    venue = getattr(target, "venue", None)
    overrides = venue.get(_REQUEST_OVERRIDES_KEY) if isinstance(venue, dict) else None
    if isinstance(overrides, dict) and "codespace_claim" in overrides:
        identity = overrides["codespace_claim"]
        if not isinstance(identity, dict):
            return None
        claim_name, claim_owner = identity.get("name"), identity.get("owner")
        if isinstance(claim_name, str) and claim_name and isinstance(claim_owner, str) and claim_owner:
            return claim_name, claim_owner
        return None
    owner = getattr(target, "caller_worktree", None)
    if not owner:
        return None
    return name, owner


_VENUE_CLAIM_TIMEOUT_SECONDS = 90


def _run_venue_claim(
    command: list[str], *, target_name: str, kind: str, cwd: str | None = None,
) -> tuple[str, str]:
    """Shell a claim-provider CLI's conflict-check command and interpret its
    busy/coordination-rejected/ok exit code."""
    try:
        result = run_captured(command, timeout=_VENUE_CLAIM_TIMEOUT_SECONDS, cwd=cwd) if cwd is not None else run_captured(command, timeout=_VENUE_CLAIM_TIMEOUT_SECONDS)
    except Exception as exc:
        log.info("%s claim skipped for %s: %s", kind, target_name, exc)
        return "ok", ""
    if result.returncode == _CODESPACE_BUSY_EXIT:
        return "conflict", (result.stderr or result.stdout or "").strip()
    if result.returncode == _CODESPACE_COORDINATION_EXIT:
        return (
            "coordination-rejected",
            (result.stderr or result.stdout or "").strip(),
        )
    if result.returncode != 0:
        # Any other non-zero is a bookkeeping error, not a conflict -- never
        # block the dispatch on it (degrade-safe, mirroring the direct path).
        log.info(
            "%s claim for %s exited %s: %s",
            kind, target_name, result.returncode, (result.stderr or "").strip(),
        )
    return "ok", ""


def _claim_codespace(
    codespace_name: str,
    owner: str,
    *,
    holder_ref: str | None = None,
) -> tuple[str, str]:
    """Acquire the exclusive, worktree-keyed CodeSpace claim before the
    Session-Host transport is established (#897 Increment B step 2).

    Session-Host dispatch never runs ``agent-codespaces ssh``, so the
    direct-path claim enforcement is bypassed for a bridge dispatch -- this is
    where the daemon closes that gap. Shells the ``agent-codespaces claim`` seam
    rather than importing ``agent_codespaces`` in the bridge venv (#796), so the
    two separately-versioned plugin venvs stay decoupled; mirrors
    ``gh_account``'s shell-out-to-a-sibling-binstub pattern.

    Returns ``("ok", "")`` after an allowed claim attempt,
    ``("skipped", "")`` when no claim was attempted,
    ``("conflict", detail)`` for a live owner conflict, or
    ``("coordination-rejected", detail)`` for a compatible binding rejection.
    Uncertain attempted outcomes conservatively remain cleanup-owned.
    """
    if os.environ.get("AGENT_CODESPACES_DISABLE_CLAIM") and not holder_ref:
        return "skipped", ""
    if not codespace_name or (not owner and not holder_ref):
        return "skipped", ""
    provider = _codespace_provider_command()
    if not provider:
        return "skipped", ""
    command = [*provider, "claim", codespace_name]
    if owner:
        command.extend(["--owner", owner])
    if holder_ref:
        command.extend(["--holder-ref", holder_ref])
    return _run_venue_claim(command, target_name=codespace_name, kind="CodeSpace", cwd=owner if owner and os.path.isdir(owner) else None)


def _release_codespace_claim(codespace_name: str, owner: str) -> bool:
    """Release a Session-Host CodeSpace claim and report success.

    Callers retain the session, receipt and TargetLock until this confirms
    release, including ordinary teardown and destructive parity rollback.
    """
    if not owner or not codespace_name:
        return True
    command = _codespace_provider_command()
    if not command:
        log.warning("CodeSpace claim release provider is unavailable")
        return False
    try:
        release_env = {k: v for k, v in os.environ.items() if k.upper() != "AGENT_CODESPACES_DISABLE_CLAIM"}
        argv = [*command, "release-claim", codespace_name, "--owner", owner]
        result = run_captured(argv, timeout=_VENUE_CLAIM_TIMEOUT_SECONDS, env=release_env, cwd=owner) if os.path.isdir(owner) else run_captured(argv, timeout=_VENUE_CLAIM_TIMEOUT_SECONDS, env=release_env)
    except Exception as exc:
        log.warning("CodeSpace claim release failed (%s): %s", type(exc).__name__, exc)
        return False
    if result.returncode:
        detail = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()[:240]
        log.warning("CodeSpace claim release exited %s%s", result.returncode, f": {detail}" if detail else "")
    return result.returncode == 0


class ContainerClaimConflictError(Exception):
    """Raised when a container is exclusively leased by another worktree.

    Mirrors :class:`CodespaceClaimConflictError` for agent-containers' fleet
    lease broker (codespace-venue-pool Phase 2b container-claim parity).
    """

    def __init__(self, container: str, owner: str, detail: str) -> None:
        self.container = container
        self.owner = owner
        self.detail = detail
        super().__init__(
            detail
            or (
                f"Container '{container}' is exclusively leased by another "
                f"worktree; refusing to dispatch '{owner}' over it."
            )
        )


def _container_claim_key(target: "SpawnTarget") -> tuple[str, str] | None:
    """Resolve ``(container_name, owner_worktree)`` for a container target --
    the container counterpart to :func:`_codespace_claim_key`."""
    container = getattr(target, "container", None)
    name = container.get("name") if isinstance(container, dict) else None
    if not name:
        return None
    owner = getattr(target, "caller_worktree", None)
    if not owner:
        return None
    return name, owner


def _claim_container(container_name: str, owner: str) -> tuple[str, str]:
    """Acquire the exclusive, worktree-keyed container lease before the
    Session-Host transport is established -- the container counterpart to
    :func:`_claim_codespace` (codespace-venue-pool Phase 2b parity).

    Containers have no cross-machine coordination leg, so only ``"ok"`` and
    ``"conflict"`` are ever returned here (never ``"coordination-rejected"``).
    """
    if os.environ.get("AGENT_CONTAINERS_DISABLE_CLAIM"):
        return "ok", ""
    if not container_name or not owner:
        return "ok", ""
    binstub = shutil.which("agent-containers")  # marketplace-isolation: allow provider-management
    if not binstub:
        return "ok", ""
    command = [binstub, "borrow", owner, "--container", container_name]
    return _run_venue_claim(command, target_name=container_name, kind="Container")


def _release_container_claim(container_name: str, owner: str) -> bool:
    """Release a Session-Host container lease and report success.

    Mirrors :func:`_release_codespace_claim`; ``owner`` is accepted for
    symmetry but unused -- ``agent-containers release`` releases by target
    name regardless of holder (idempotent no-op if unheld).
    """
    if os.environ.get("AGENT_CONTAINERS_DISABLE_CLAIM"):
        return True
    if not container_name:
        return True
    binstub = shutil.which("agent-containers")
    if not binstub:
        return False
    try:
        result = subprocess.run([binstub, "release", container_name], capture_output=True, text=True, timeout=_VENUE_CLAIM_TIMEOUT_SECONDS, creationflags=no_window_flags())
    except Exception as exc:
        log.warning("Container claim release failed (%s): %s", type(exc).__name__, exc)
        return False
    if result.returncode:
        detail = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()[:240]
        log.warning("Container claim release exited %s%s", result.returncode, f": {detail}" if detail else "")
    return result.returncode == 0


# Session states that "occupy" a workspace -- a workspace with a session
# in any of these states cannot accept a second concurrent session.
# STOPPED is included because it is resumable (the ACP session persists),
# so it still owns the workspace until explicitly ended.
_ACTIVE_STATES = frozenset({
    SessionStatus.STARTING,
    SessionStatus.RUNNING,
    SessionStatus.IDLE,
    SessionStatus.STOPPING,
    SessionStatus.STOPPED,
})


class SessionConflictError(Exception):
    """Raised when an agent already has an active session and concurrent
    sessions are not allowed.

    CodeSpace (command-type) agents share a single checkout that cannot be
    safely multiplexed, so only one active session is permitted per agent.
    """

    def __init__(self, agent_name: str, existing_session_id: str) -> None:
        self.agent_name = agent_name
        self.existing_session_id = existing_session_id
        super().__init__(
            f"Agent '{agent_name}' already has an active session "
            f"{existing_session_id}; only one session per CodeSpace is "
            "allowed. Reuse it (send to the session id) or end it first."
        )


class SessionBusyError(Exception):
    """Raised when a stop/end is refused because the session is hosting active
    background sub-agents.

    Tearing the Copilot process down would kill the in-process background
    agents it is running (e.g. the PR daemon, or another agent session a
    conversation is waiting on). Callers that genuinely intend to abandon that
    work pass ``force=True`` to override.
    """

    def __init__(self, session_id: str, active_background_tasks: list[str]) -> None:
        self.session_id = session_id
        self.active_background_tasks = active_background_tasks
        summary = ", ".join(active_background_tasks) or "(unknown)"
        super().__init__(
            f"Session {session_id} has active background tasks [{summary}]; "
            "tearing it down would kill them. Wait for them to finish, then "
            "end the session."
        )


class DaemonDrainingError(Exception):
    """Raised when new work is refused because the daemon is draining.

    During a zero-downtime handoff the daemon stops accepting new sessions and
    new turns so in-flight work can settle before it exits. Callers should
    retry against the routing-table endpoint -- by the time they retry, the
    successor daemon owns the route and answers.
    """

    def __init__(self, what: str = "request") -> None:
        self.what = what
        super().__init__(
            f"agent-bridge is draining for a redeploy and is not accepting a "
            f"new {what}; retry shortly (the successor daemon will answer)."
        )


class ProviderTargetRefreshError(RuntimeError):
    """A persisted provider target cannot be refreshed safely."""

    public_message = (
        "Provider target could not be refreshed safely; retry after repairing "
        "provider configuration or recreate the session."
    )


def _workspace_key(
    agent_name: str | None,
    target: SpawnTarget,
    caller_id: str | None,
) -> tuple[str, str] | None:
    """Compute the concurrency key for a session, or None if unguarded.

    A "workspace" is a checkout that can hold at most one active session.

    - Command-type (CodeSpace / provider) agents share one checkout that
      cannot be multiplexed, so the key is the agent name alone -- every
      caller maps to the same single session regardless of worktree.
    - Local / SSH / worktree agents can run concurrent sessions against
      separate checkouts (each local worktree has its own caller_id), so
      they are not hard-guarded here (returns None).
    """
    if agent_name and target.type == "command":
        return ("agent", agent_name)
    return None

# -- Name generator ----------------------------------------------------------

_ADJECTIVES = [
    "swift", "bright", "calm", "deft", "eager", "fair", "keen", "bold",
    "warm", "wise", "neat", "glad", "true", "pure", "crisp", "clear",
]
_NOUNS = [
    "falcon", "cedar", "river", "spark", "forge", "bloom", "ridge", "crest",
    "grove", "haven", "quest", "drift", "flame", "stone", "brook", "dawn",
]


def _generate_name() -> str:
    return f"{random.choice(_ADJECTIVES)}-{random.choice(_NOUNS)}"  # noqa: S311


# Structured milestone markers: a dispatched agent reports progress with lines
# like ``PROGRESS: build=ok`` or ``PROGRESS commit=<sha> pr=123`` (the colon is
# optional, matching the dispatch skill's documented convention). The bridge
# captures the latest value per key and exposes it in status, so a watcher gets
# ground-truth milestones (did it build? push? open a PR?) without grepping the
# free-text feed or shelling into the host (#46.3 / #46.4).
_PROGRESS_LINE_RE = re.compile(r"\bPROGRESS:?\s+(.+)")
_PROGRESS_KV_RE = re.compile(r"([\w-]+)=(\S+)")


def _parse_progress_markers(text: str) -> dict[str, str]:
    """Extract ``PROGRESS: key=value`` milestone markers from agent text."""
    found: dict[str, str] = {}
    if not text or "PROGRESS" not in text:
        return found
    for line in text.splitlines():
        m = _PROGRESS_LINE_RE.search(line)
        if not m:
            continue
        for key, value in _PROGRESS_KV_RE.findall(m.group(1)):
            found[key] = value
    return found


async def _cleanup_worktree(target: SpawnTarget, turn_count: int) -> None:
    """Attempt to clean up the worktree associated with a session.

    For 0-turn sessions (unused worktrees), asks the owner to clean only that
    worktree with --include-unused and its normal prune-safety checks. For
    sessions with turns, logs a notice -- manual finalization is required.
    """
    worktree_id = target.worktree_id
    if not worktree_id or not target.project:
        return

    if turn_count > 0:
        log.info(
            "Worktree %s has %d turn(s) -- skipping automatic cleanup "
            "(manual finalization required)",
            worktree_id, turn_count,
        )
        return

    try:
        prefix = _agent_worktrees_launch_prefix()
        if not prefix:
            raise RuntimeError("worktree owner capability is unavailable")
    except RuntimeError as exc:
        log.warning("Cannot cleanup worktree %s: %s", worktree_id, exc)
        return

    env = _agent_worktrees_environment()
    env["PYTHONUTF8"] = "1"

    # Global --project (before the subcommand); the ambient $WORKTREE_PROJECT
    # identity fallback was retired (cwd-resolution Phase 3) and this cleanup
    # runs from a neutral daemon cwd outside the target repo.
    cmd = [*prefix, "--project", target.project,
           "cleanup", "--worktree-id", worktree_id, "--automatic", "--json", "--include-unused"]
    log.info("Cleaning up unused worktrees (session %s was 0-turn): %s", worktree_id, " ".join(cmd))

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            creationflags=no_window_flags(),
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode == 0:
            log.info("Worktree cleanup completed successfully")
            if stdout:
                for line in stdout.decode(errors="replace").strip().splitlines():
                    log.debug("cleanup: %s", line)
        else:
            err = stderr.decode(errors="replace").strip() or stdout.decode(errors="replace").strip()
            log.warning("Worktree cleanup failed (exit %d): %s", proc.returncode, err)
    except Exception as exc:
        log.warning("Worktree cleanup error: %s", exc)


def _venue_workspace_cwd(target: SpawnTarget) -> str | None:
    """The venue's concrete workspace folder (a container fleet's repo checkout),
    surfaced by the provider's ``namespace-resolve`` as ``venue.workspace_folder``.

    Used as the ACP ``session/new`` cwd so a dispatched agent runs from the repo
    checkout inside the venue rather than the home-dir default (the agent
    otherwise works blind). Returns ``None`` when the provider surfaced no
    workspace, preserving the existing default. This is the ACP *session* cwd
    (interpreted inside the venue by the launched Copilot), NOT the host spawn
    subprocess cwd -- ``target.cwd`` is left untouched.
    """
    venue = getattr(target, "venue", None)
    if isinstance(venue, dict):
        ws = venue.get("workspace_folder")
        if isinstance(ws, str) and ws.strip():
            return ws.strip()
    return None


def _default_cwd(target: SpawnTarget) -> str:
    """Derive a plausible default CWD for a spawn target.

    The ACP runtime validates this path before it creates or loads a session, so
    the fallback must be a directory that is sensible for the target platform
    even when the SSH profile does not expose a user name.
    """
    user = target.user
    if target.ssh_shell in ("pwsh", "powershell", "cmd"):
        if not user or user.lower() == "root":
            return "C:\\"
        return f"C:\\Users\\{user}"
    if user == "root":
        return "/root"
    if not user:
        return "/"
    return f"/home/{user}"


# Liveness (#145): a RUNNING session whose ACP event stream has produced no
# frame for this long -- while its transport is still alive -- is treated as a
# silent mid-turn *stall* (distinct from a healthy long reasoning step). Chosen
# so a normal deep-reasoning step never trips it: modern models routinely think
# silently (no ACP frame, no tool call) for 3-4 minutes on a hard step -- live
# dispatch traces show single reasoning turns of 191-223s (12k+ reasoning
# tokens) -- so the earlier 180s cutoff cried "stalled" on healthy thinking and
# made the operator recreate a working session (dotfiles#1276). 300s clears the
# observed deep-think band with margin while still catching a genuine wedge.
_STALL_AFTER_S = 300.0


class Session:
    """In-memory state for a single agent-bridge session."""

    def __init__(
        self,
        session_id: str,
        name: str,
        target: SpawnTarget,
        agent_name: str | None = None,
        caller_id: str | None = None,
        caller_session_id: str | None = None,
        *,
        preserve_target: bool = False,
    ) -> None:
        self.session_id = session_id
        self.name = name
        self.agent_name = agent_name
        self.caller_id = caller_id
        self.caller_session_id = caller_session_id
        self.target = target
        from .container_preference_launch import migrate_selected_instance

        if not preserve_target:
            migrate_selected_instance(target)
        self.client: AcpClient | None = None
        self._local_launch_owner: LocalLaunchOwner | None = None
        self._retained_recovery_owner: Any = None
        self._remote_recovery_probes = 0
        self._native_turn_transport: NativeTurnTransport | AcquisitionHostTransport | None = None
        self._handoff_in_progress = False
        self.awaiting_maintenance_refresh = False
        self.refreshed_status: tuple[int, SessionStatus] | None = None
        self._remote_affinity_cookies: Any = None
        self._remote_requested_session_id: str | None = None
        self.status = SessionStatus.CREATED
        # Status read from durable storage during daemon startup before
        # rehydrate converts an adoptable session to STOPPED. Used only by the
        # startup reattach path to decide whether a surviving Session Host needs
        # an explicit driver nudge.
        self.restart_status: str | None = None
        # Gates startup/heartbeat auto-recovery; stop clears it, resume arms it.
        self.background_recovery_enabled = True
        self.turn_count = 0
        self.context_size: int | None = None
        self.context_used: int | None = None
        self.usage_model: str | None = None
        # Per-session model / reasoning-effort override (agent-bridge create
        # --model/--effort), re-applied to the ACP client on within-daemon
        # resume / reattach. In-memory only (a survivable child already holds the
        # value it was given at session/new; not persisted across daemon restart).
        self.model_override: str | None = None
        self.effort_override: str | None = None
        self.last_usage_at: float | None = None
        self._crossed_thresholds: set[str] = set()
        self.created_at = time.time()
        self.updated_at = self.created_at
        # Liveness tracking (#145). ``last_output_at`` advances on EVERY ACP
        # frame -- unlike ``updated_at``, which only moves at turn boundaries, so
        # a healthy long turn is otherwise indistinguishable from a wedge.
        # ``last_heartbeat_at`` is a periodic transport-liveness beat. Together
        # they separate a *stalled* agent (output stale, channel alive) from a
        # *dead* channel (heartbeat stale). In-memory only; live sessions only.
        self.last_output_at: float | None = None
        self.last_heartbeat_at: float | None = None
        # Count of active event subscribers (SSE streams / attached fronts).
        # Drives the idle reaper (#1826): a session with zero subscribers is
        # "unwatched" and eligible for idle reclamation. In-memory only.
        self.subscriber_count = 0
        self.event_log: EventLog | None = None
        self.acp_session_id: str | None = None
        self.successor_id: str | None = None
        # Effective per-session MCP configuration for any within-daemon fresh
        # recreation. Deliberately in-memory only: MCP definitions may contain
        # launch credentials and must not be serialized into sessions.db.
        self.mcp_servers: list[dict[str, Any]] = []
        self.parity_fault_result: dict[str, Any] | None = None
        # Structured milestone markers the dispatched agent has reported via
        # `PROGRESS: key=value` lines (e.g. build=ok, commit=<sha>, pr=<id>) --
        # captured from agent_message text and surfaced in status (#46.3).
        self.progress: dict[str, str] = {}
        self._prompt_task: asyncio.Task[None] | None = None
        self._lifecycle_lock = SessionLaunchLock()
        self._codespace_ownership_lock = asyncio.Lock()
        self._turn_start_lock = asyncio.Lock()
        # Set when a context-pressure handoff is owed but the session is not yet
        # idle (usage crosses critical mid-turn). The turn-settle path fires the
        # deferred handoff once the session is idle. In-memory only.
        self._handoff_pending = False
        self._stop_requested = False  # a stop's notice was admitted: no auto-handoff until stopped/resumed
        self._stop_notices = 0  # every stop notice admitted, ever: a handoff detects one arriving mid-flight
        self._stop_settling = False  # an explicit stop is cancelling the turn: no new turn, drain or auto-handoff

    @property
    def pid(self) -> int | None:
        if self.client and self.client.is_running:
            return self.client.pid
        return None

    @property
    def active_background_tasks(self) -> list[str]:
        """Copilot agent_ids of background sub-agents this session is hosting.

        Empty when the client is gone or no sub-agents are running. Surfaced in
        status and used to gate teardown (see SessionBusyError).
        """
        if self.client:
            return self.client.active_background_tasks
        return []

    @property
    def has_active_background_tasks(self) -> bool:
        return bool(self.client and self.client.has_active_background_tasks)

    @property
    def context_pct(self) -> float | None:
        """Context usage as a percentage, or None if unknown."""
        if self.context_size and self.context_used is not None:
            return round(self.context_used / self.context_size * 100, 1)
        return None

    def touch(self) -> None:
        self.updated_at = time.time()

    def finish_inherited_refresh(self) -> None:
        """Record the status this refresh applied, so readers never mistake a transient local status for it."""
        self.awaiting_maintenance_refresh = False
        self.refreshed_status = ((self.refreshed_status[0] if self.refreshed_status else 0) + 1, self.status)

    def metadata_in_use(self, *, include_readers: bool = True) -> bool:
        return (
            self.client is not None
            or self._local_launch_owner is not None
            or self._native_turn_transport is not None
            or self._handoff_in_progress
            or (include_readers and self.subscriber_count > 0)
            or self._lifecycle_lock.locked()
            or self._codespace_ownership_lock.locked()
            or self._turn_start_lock.locked()
            or (self._prompt_task is not None and not self._prompt_task.done())
        )

    def note_heartbeat(self, now: float | None = None) -> None:
        """Record that the transport was confirmed alive (periodic beat)."""
        self.last_heartbeat_at = now if now is not None else time.time()

    def liveness_state(
        self, now: float | None = None, stall_after_s: float = _STALL_AFTER_S,
    ) -> str | None:
        """Derive a liveness signal for a RUNNING session, else ``None``.

        Uses output-flow vs transport-liveness -- which the turn-boundary
        ``updated_at`` cannot (#145):

        - ``active``       -- an ACP frame flowed within ``stall_after_s``.
        - ``stalled``      -- transport alive (client running) but no ACP frame
                              for ``stall_after_s`` (silent mid-turn stall).
        - ``disconnected`` -- transport is gone (client not running).

        Returns ``None`` for non-RUNNING sessions (liveness is about an
        in-flight turn; idle/stopped/ended have nothing to stall).
        """
        if self.status != SessionStatus.RUNNING:
            return None
        now = now if now is not None else time.time()
        if not (self.client and self.client.is_running):
            return "disconnected"
        if self.last_output_at is None:
            return "active"
        if now - self.last_output_at > stall_after_s:
            return "stalled"
        return "active"

    def is_at_rest(self) -> bool:
        """Return whether the durable ACP event tail says the turn ended."""
        if self.status == SessionStatus.IDLE:
            return True
        if self.status != SessionStatus.RUNNING or self.event_log is None:
            return False
        return (
            self.event_log.telemetry_conversation_state
            in {"end-turn", "cancelled"}
            and self.event_log.active_tool_call(include_nested=False) is None
        )

    def public_state(self) -> tuple[SessionStatus, bool, str | None]:
        """Return a consistent status, at-rest, and liveness projection."""
        at_rest = self.is_at_rest()
        return (SessionStatus.IDLE if at_rest else self.status, at_rest, None if at_rest else self.liveness_state())


from .session_core import _SessionCoreMixin
from .session_handoff import _SessionHandoffMixin
from .session_host_connection import _SessionHostConnectionMixin
from .remote_probe_custody import _RemoteProbeCustodyMixin
from .session_host_recovery import _SessionHostRecoveryMixin
from .session_lifecycle import _SessionLifecycleMixin
from .session_monitoring import _SessionMonitoringMixin
from .session_parity import _SessionParityMixin
from .session_prompts import _SessionPromptMixin
from .session_resume import _SessionResumeMixin
from .session_runtime import _SessionRuntimePolicyMixin, session_manager_from_config
from .session_start import _SessionStartMixin

__all__ = [
    "AcpClient",
    "CodespaceClaimConflictError",
    "CodespaceCoordinationRejectedError",
    "ContainerClaimConflictError",
    "DaemonDrainingError",
    "ProviderTargetRefreshError",
    "RemoteHostRecoveryPendingError",
    "Session",
    "SessionBusyError",
    "SessionConflictError",
    "SessionManager",
    "SessionStatus",
    "_BACKGROUND_RECOVERY_IDLE_DORMANCY_AFTER",
    "_DISCONNECTED_REATTACH_ESCALATE_AFTER",
    "_MAX_RESUME_ROUNDS",
    "_background_recovery_backoff_seconds",
    "_claim_codespace",
    "_claim_container",
    "_release_codespace_claim",
    "_release_container_claim",
    "_resolve_relay_launch_env",
    "_resolve_remote_ai_plugin_dirs",
    "session_manager_from_config",
    "spawn",
]


class SessionManager(
    _SessionCoreMixin,
    _SessionRuntimePolicyMixin,
    _RecoveryDormancyMixin,
    _HostLivenessMixin,
    _SessionHostConnectionMixin,
    _SessionParityMixin,
    _RemoteProbeCustodyMixin,
    _SessionHostRecoveryMixin,
    _SessionMonitoringMixin,
    _SessionStartMixin,
    _SessionResumeMixin,
    _SessionPromptMixin,
    _SessionLifecycleMixin,
    _SessionHandoffMixin,
):
    """Manages all agent-bridge sessions with SQLite persistence."""
