"""Namespace-resolver contracts and CLI-backed implementations."""

from __future__ import annotations

import asyncio
import builtins
import inspect
import json
import logging
import os
import shutil
import subprocess
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from concurrent.futures import Future
from typing import Any, Literal, overload

from agent_procutil import no_window_flags
from agent_procutil.metrics import CpuObservation

from .agent_registry_common import NamespaceAgentInfo
from .namespace_launch_plan import NamespaceLaunchPlanner, ObservedRun
from .transport import PluginRef, SpawnTarget
from .reader_admission import ReaderAdmission
from .reader_command import OwnedReaderCommand
from .reader_observation import ReaderCpuObservation
from .ssh_command_guard import refuse_unless_codespace

log = logging.getLogger("agent-bridge")

# Opt-in diagnostics: each CPU sample walks the host's whole process table.
READER_CPU_OBSERVATION_ENV = "AGENT_BRIDGE_READER_CPU_OBSERVATION"


async def _owned_reader_run(
    cmd: list[str],
    *,
    timeout: float,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run an owned, unobserved namespace read, forwarding a replayed launch's env/cwd."""
    if env is None and cwd is None:
        return await asyncio.to_thread(OwnedReaderCommand().run, cmd, timeout=timeout)
    return await asyncio.to_thread(
        OwnedReaderCommand().run, cmd, timeout=timeout, env=env, cwd=cwd,
    )


def reader_cpu_observation_enabled() -> bool:
    """Whether namespace-list reads run the per-read CPU sampler."""
    value = os.environ.get(READER_CPU_OBSERVATION_ENV, "")
    return value.strip().lower() in ("1", "true", "yes", "on")


_NS_NOT_FOUND_EXIT = 3
_NS_BAD_STATE_EXIT = 4


class NamespaceListIncomplete(RuntimeError):
    """A namespace provider's enumeration could not be trusted as complete.

    Raised by ``CliNamespaceResolver.list()`` for a genuine failure after
    the binstub was found (execution error/timeout, non-zero exit,
    unparseable output) -- never for a missing binstub, which is a
    legitimate "this namespace contributes nothing on this machine"
    absence and returns an empty list instead. ``AgentResolver.
    list_agents_async()`` catches this (via its generic exception
    handling) to mark the namespace incomplete rather than treating the
    empty/partial result as an authoritative roster.
    """


def _escape_non_printable(text: str) -> str:
    return "".join(
        ch if ch.isprintable()
        else (f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else f"\\u{ord(ch):04x}")
        for ch in text
    )


def _stderr_tail(stderr: str, *, max_lines: int = 3, max_chars: int = 240) -> str:
    """Return a bounded, single-line tail of provider stderr for daemon logs."""
    if not stderr:
        return ""
    lines = [
        _escape_non_printable(" ".join(line.split()))
        for line in stderr.splitlines()
        if line.strip()
    ]
    if not lines:
        return ""
    tail = " | ".join(lines[-max_lines:])
    if len(tail) > max_chars:
        return "..." + tail[-(max_chars - 3):]
    return tail


class NamespaceResolver(ABC):
    """Pluggable resolver for a namespace of agents."""

    @property
    @abstractmethod
    def prefix(self) -> str:
        """The namespace prefix this resolver handles (e.g. ``codespace``)."""
        ...

    @abstractmethod
    async def resolve(
        self,
        name: str,
        *,
        extra_plugins: Sequence[PluginRef] = (),
        repo: str | None = None,
        repo_remote: str | None = None,
    ) -> SpawnTarget:
        """Resolve a bare name (without prefix) to a SpawnTarget."""
        ...

    @abstractmethod
    async def list(self) -> list[NamespaceAgentInfo]:
        """Enumerate available agents in this namespace."""
        ...

    @property
    def bare_addressable(self) -> bool:
        """Whether this namespace participates in bare-name resolution."""
        return True

    async def ensure_ready(self, name: str) -> None:
        """Optional hook called before ``resolve()``."""

    async def target_repo(self, name: str) -> str | None:
        """The workspace repo this target hosts, or ``None``."""
        return None

    @property
    def pending_list_task(self) -> asyncio.Task[builtins.list[NamespaceAgentInfo]] | None:
        """Actual enumeration holder, if it can outlive a cancelled caller."""
        return None

    @property
    def pending_cpu_sample_future(self) -> Future[CpuObservation] | None:
        """Native sampling holder, independent of enumeration completion."""
        return None


class CliNamespaceResolver(NamespaceResolver):
    """Drive a namespace provider over a process boundary."""

    def __init__(
        self,
        prefix: str,
        binstub: str,
        fallback: NamespaceResolver | None = None,
        *,
        command: list[str] | None = None,
    ) -> None:
        self._prefix = prefix
        self._binstub = binstub
        self._fallback = fallback
        self._command = list(command) if command else None
        self._list_cache: tuple[float, list[NamespaceAgentInfo]] | None = None
        self._list_task: asyncio.Task[list[NamespaceAgentInfo]] | None = None
        self._list_admission = ReaderAdmission()
        self._list_timed_out = False
        self._list_native_success = False
        self._cpu_observation = ReaderCpuObservation(prefix)
        self._observe_cpu = reader_cpu_observation_enabled()
        self._launch_planner = NamespaceLaunchPlanner()

    def invalidate_list_cache(self) -> None:
        """Drop the cached ``list()`` result so the next call re-queries live."""
        self._list_cache = None

    @property
    def pending_list_task(self) -> asyncio.Task[list[NamespaceAgentInfo]] | None:
        return self._list_task

    @property
    def pending_cpu_sample_future(self) -> Future[CpuObservation] | None:
        return self._cpu_observation.pending_sample_future

    @property
    def prefix(self) -> str:
        return self._prefix

    @property
    def bare_addressable(self) -> bool:
        if self._fallback is not None:
            return self._fallback.bare_addressable
        return True

    async def _run(
        self, argv: list[str], *, timeout: float = 90.0,
    ) -> tuple[int, str, str] | None:
        """Run the provider, preserving launch failures for owner-only resolution."""
        from .container_fleet_context import check_provider_arguments, provider_arguments

        owner_only_resolve = argv[:1] == ["namespace-resolve"] and self._fallback is None
        if self._command:
            command = self._command
        else:
            exe = shutil.which(self._binstub)
            if not exe:
                if owner_only_resolve:
                    raise RuntimeError("CLI namespace provider executable is unavailable")
                return None
            command = [exe]
        arguments = await provider_arguments(command, self.prefix, argv)
        cmd = [*command, *arguments]

        def _call() -> subprocess.CompletedProcess[str]:
            creationflags = no_window_flags()
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=creationflags,
            )

        try:
            if argv == ["namespace-list"]:
                reader: ObservedRun = (
                    self._cpu_observation.run if self._observe_cpu else _owned_reader_run
                )
                if self._launch_planner.accepts(command, arguments):
                    result = await self._launch_planner.run(cmd, reader, timeout=timeout)
                else:
                    result = await reader(cmd, timeout=timeout)
            else:
                result = await asyncio.to_thread(_call)
        except subprocess.TimeoutExpired:
            if owner_only_resolve:
                raise RuntimeError("CLI namespace provider timed out during resolution") from None
            if argv == ["namespace-list"]:
                self._list_timed_out = True
            log.warning("CLI namespace call exceeded execution timeout: %s %s", self._binstub, argv)
            return None
        except Exception as exc:
            if owner_only_resolve:
                if isinstance(exc, FileNotFoundError):
                    raise RuntimeError("CLI namespace provider executable is unavailable") from None
                raise RuntimeError("CLI namespace provider could not execute resolution") from None
            log.debug(
                "CLI namespace call failed: %s %s",
                self._binstub,
                argv,
                exc_info=True,
            )
            return None

        check_provider_arguments(arguments, result.returncode, result.stderr)
        return result.returncode, result.stdout, result.stderr

    @overload
    async def _fallback_or_raise(self, method: Literal["list"]) -> builtins.list[NamespaceAgentInfo]: ...

    @overload
    async def _fallback_or_raise(self, method: Literal["resolve"], name: str, **kwargs: Any) -> SpawnTarget: ...

    @overload
    async def _fallback_or_raise(self, method: Literal["ensure_ready"], name: str) -> None: ...

    async def _fallback_or_raise(self, method: str, *args: Any, **kwargs: Any) -> Any:
        if self._fallback is None:
            raise RuntimeError(
                f"{self._binstub} {method} unavailable and no in-process "
                f"fallback resolver for namespace '{self._prefix}:'"
            )
        fn = getattr(self._fallback, method)
        if kwargs:
            try:
                params = inspect.signature(fn).parameters
                kwargs = {k: v for k, v in kwargs.items() if k in params}
            except (TypeError, ValueError):
                kwargs = {}
        return await fn(*args, **kwargs)

    async def list(self, *, timeout: float | None = None) -> list[NamespaceAgentInfo]:
        """Join the provider's owned enumeration without cancelling its worker.

        The first admitted caller sets the subprocess execution timeout.
        Later callers retain their own outer wait budgets; cancellation only
        ends their join, not the thread/subprocess or its admission slot.
        """
        task = self._list_task
        if task is None or task.done():
            task = asyncio.create_task(self._list_once(timeout=timeout))
            self._list_task = task
            task.add_done_callback(self._on_list_done)
        return await asyncio.shield(task)

    def _on_list_done(self, task: asyncio.Task[builtins.list[NamespaceAgentInfo]]) -> None:
        if self._list_task is task:
            self._list_task = None
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                log.warning("Namespace '%s:' enumeration failed: %s", self._prefix, error)

    async def _list_once(self, *, timeout: float | None = None) -> builtins.list[NamespaceAgentInfo]:
        """Enumerate this namespace's agents.

        A missing binstub (the provider isn't installed on this machine) is
        a legitimate "this namespace contributes nothing here" absence and
        returns an empty list without complaint. Any failure *after* that
        -- a non-zero exit, an execution error/timeout (``_run`` returning
        ``None`` despite a found executable), or unparseable output -- is a
        genuine failure instead: it raises ``NamespaceListIncomplete`` (when
        there's no in-process fallback to cover it) so a caller can't
        mistake it for a clean, authoritative empty roster.
        """
        from . import agent_registry as compat

        ttl = compat._namespace_list_ttl()
        if ttl > 0 and self._list_cache is not None:
            stamped_at, cached = self._list_cache
            if (time.monotonic() - stamped_at) <= ttl:
                return cached

        if not self._list_admission.admit(time.monotonic()):
            log.debug("Namespace '%s:' native enumeration admission suppressed", self._prefix)
            if self._fallback is None:
                executable = self._command[0] if self._command else self._binstub
                if shutil.which(executable) is None:
                    log.debug(
                        "Namespace '%s:' provider unavailable while admission is suppressed",
                        self._prefix,
                    )
                    return []
                raise NamespaceListIncomplete(
                    f"{self._binstub} namespace-list admission circuit is open",
                )
            return await self._fallback_or_raise("list")
        self._list_timed_out = False
        self._list_native_success = False
        previous_deadline = self._list_admission.retry_at
        try:
            return await self._enumerate_once(timeout=timeout, ttl=ttl)
        finally:
            self._list_admission.complete(
                time.monotonic(), timed_out=self._list_timed_out,
                native_success=self._list_native_success,
            )
            if (
                self._list_admission.retry_at is not None
                and self._list_admission.retry_at != previous_deadline
            ):
                log.warning(
                    "Namespace '%s:' native enumeration circuit opened for 60 seconds",
                    self._prefix,
                )

    async def _enumerate_once(
        self, *, timeout: float | None, ttl: float,
    ) -> builtins.list[NamespaceAgentInfo]:

        exe_candidate = self._command[0] if self._command else self._binstub
        binstub_present = shutil.which(exe_candidate) is not None
        run_kwargs = {} if timeout is None else {"timeout": timeout}
        res = await self._run(["namespace-list"], **run_kwargs)

        if res is not None and res[0] == 0:
            try:
                agents = [NamespaceAgentInfo(**doc) for doc in json.loads(res[1])]
            except Exception as exc:
                log.warning(
                    "namespace-list output unparseable (%s) -- falling back",
                    self._binstub,
                    exc_info=True,
                )
                if self._fallback is None:
                    raise NamespaceListIncomplete(
                        f"{self._binstub} namespace-list produced unparseable "
                        "output"
                    ) from exc
                return await self._fallback_or_raise("list")
            if ttl > 0:
                self._list_cache = (time.monotonic(), agents)
            self._list_native_success = True
            return agents

        if not binstub_present:
            log.debug(
                "namespace '%s:': provider '%s' unavailable and no in-process "
                "fallback -- contributing no dynamic agents",
                self._prefix,
                self._binstub,
            )
            if self._fallback is None:
                return []
            return await self._fallback_or_raise("list")

        if res is not None and res[0] != 0:
            tail = _stderr_tail(res[2])
            if tail:
                log.warning(
                    "CLI namespace '%s:' enumeration failed (exit %d): %s",
                    self._prefix,
                    res[0],
                    tail,
                )
            else:
                log.warning(
                    "CLI namespace '%s:' enumeration failed (exit %d)",
                    self._prefix,
                    res[0],
                )

        reason = "failed to execute" if res is None else f"exited {res[0]}"
        if self._fallback is None:
            raise NamespaceListIncomplete(f"{self._binstub} namespace-list {reason}")
        return await self._fallback_or_raise("list")

    async def resolve(
        self,
        name: str,
        *,
        extra_plugins: Sequence[PluginRef] = (),
        repo: str | None = None,
        repo_remote: str | None = None,
    ) -> SpawnTarget:
        """Resolve via the CLI seam (full-capability signature)."""
        return await self._resolve_impl(
            name,
            extra_plugins=extra_plugins,
            repo=repo,
            repo_remote=repo_remote,
        )

    async def _resolve_impl(
        self,
        name: str,
        *,
        extra_plugins: Sequence[PluginRef] = (),
        repo: str | None = None,
        repo_remote: str | None = None,
    ) -> SpawnTarget:
        from . import agent_registry as compat
        from plugin_resolve.reflection import selection_cli_args

        argv = ["namespace-resolve", name]
        if repo:
            argv += ["--repo", repo]
        if repo_remote:
            argv += ["--repo-remote", repo_remote]
        for plugin in extra_plugins or ():
            source = getattr(plugin, "source", None)
            if source:
                argv += selection_cli_args({
                    "source": source, "enable": getattr(plugin, "enable", True),
                    "allow_missing": getattr(plugin, "allow_missing", False),
                })
        res = await self._run(argv)
        if res is not None:
            rc, out, err = res
            if rc == compat._NS_NOT_FOUND_EXIT:
                raise KeyError(err.strip() or name)
            if rc == compat._NS_BAD_STATE_EXIT:
                raise ValueError(err.strip() or f"{name} is not spawnable")
            if rc == 0:
                try:
                    spec = json.loads(out)
                except (ValueError, RecursionError):
                    if self._fallback is None:
                        raise RuntimeError(
                            "CLI namespace provider returned malformed resolution JSON"
                        ) from None
                    log.warning(
                        "namespace-resolve output unparseable (%s) -- falling "
                        "back",
                        self._binstub,
                        exc_info=True,
                    )
                else:
                    if not isinstance(spec, dict):
                        raise RuntimeError("CLI namespace provider returned a non-object resolution")
                    raw_venue = spec.get("venue")
                    if raw_venue is not None and not isinstance(raw_venue, dict):
                        raise RuntimeError(
                            f"{self._binstub} namespace-resolve returned a "
                            "non-object venue contract"
                        )
                    venue = dict(raw_venue or {})
                    workspace = spec.get("workspace_folder")
                    security_profile = spec.get("security_profile")
                    if workspace is not None and (
                        not isinstance(workspace, str) or not workspace.strip()
                    ):
                        raise RuntimeError(
                            f"{self._binstub} namespace-resolve returned an "
                            "invalid workspace_folder"
                        )
                    if security_profile is not None and security_profile not in (
                        "trusted", "restricted",
                    ):
                        raise RuntimeError(
                            f"{self._binstub} namespace-resolve returned an "
                            "invalid security_profile"
                        )
                    for key in (
                        "provider",
                        "kind",
                        "target_id",
                        "scope",
                        "fleet",
                        "workspace_folder",
                        "security_profile",
                        "configured_security_profile",
                        "observed_security_profile",
                        "effective_security_profile",
                        "state",
                        "transport",
                    ):
                        value = venue.get(key)
                        if value is not None and (
                            not isinstance(value, str) or not value.strip()
                        ):
                            raise RuntimeError(
                                f"{self._binstub} namespace-resolve venue.{key} "
                                "must be a non-empty string"
                            )
                    instance_id = venue.get("instance_id")
                    if instance_id is not None and (
                        not isinstance(instance_id, str) or not instance_id.strip()
                    ):
                        raise RuntimeError(
                            f"{self._binstub} namespace-resolve venue.instance_id "
                            "must be null or a non-empty string"
                        )
                    for key in ("ready", "posture_verified"):
                        if key in venue and not isinstance(venue[key], bool):
                            raise RuntimeError(
                                f"{self._binstub} namespace-resolve venue.{key} "
                                "must be boolean"
                            )
                    if "schema_version" in venue and (
                        not isinstance(venue["schema_version"], int)
                        or isinstance(venue["schema_version"], bool)
                        or venue["schema_version"] < 1
                    ):
                        raise RuntimeError(
                            f"{self._binstub} namespace-resolve "
                            "venue.schema_version must be a positive integer"
                        )
                    capabilities = venue.get("capabilities")
                    if capabilities is not None and (
                        not isinstance(capabilities, dict)
                        or not all(
                            isinstance(capability, str)
                            and capability
                            and isinstance(enabled, bool)
                            for capability, enabled in capabilities.items()
                        )
                    ):
                        raise RuntimeError(
                            f"{self._binstub} namespace-resolve "
                            "venue.capabilities must be boolean flags"
                        )
                    if workspace:
                        venue_workspace = venue.get("workspace_folder")
                        if venue_workspace and venue_workspace != workspace:
                            raise RuntimeError(
                                f"{self._binstub} namespace-resolve returned "
                                "conflicting workspace_folder values"
                            )
                        venue["workspace_folder"] = workspace
                    if security_profile:
                        venue_profile = venue.get("security_profile")
                        if venue_profile and venue_profile != security_profile:
                            if "restricted" not in {venue_profile, security_profile}:
                                raise RuntimeError(
                                    f"{self._binstub} namespace-resolve returned "
                                    "conflicting security_profile values"
                                )
                            venue["security_profile"] = "restricted"
                            venue["ready"] = False
                        else:
                            venue["security_profile"] = security_profile
                    target_type = spec.get("type", "command")
                    if target_type == "session":
                        # A provider that has no spawnable target at all --
                        # e.g. agent-dispatch's `dispatch:` namespace
                        # resolving a completed *headless* task (#3389
                        # extension, `agent-fabric-endpoint-discovery`
                        # Phase 2.5a): there is no worktree to bind and
                        # nothing to spawn, only a durable session
                        # reference (`venue["task"]["owner_session_id"]` /
                        # an attachment's `session_id`) for a caller doing
                        # read-only *resolve-by-any-origin-reference*
                        # session lookup (`dispatch_task_resolution
                        # .candidate_session_ids`). Carry the venue through
                        # unspawnable -- a caller that tries to actually
                        # spawn/connect this target (rather than just read
                        # its `.venue`) gets a clear failure from the
                        # missing `spawn_command`/`worktree_id`, never a
                        # silent wrong-target spawn.
                        self.invalidate_list_cache()
                        return SpawnTarget(
                            type="session",
                            venue=venue or None,
                        )
                    if target_type == "worktree":
                        # A provider that resolves to an existing worktree
                        # (e.g. agent-dispatch's `dispatch:` namespace,
                        # #3389) delegates transport/spawn construction to
                        # agent-bridge's own already-correct worktree
                        # resolution (`transport.py`'s `_resolve_worktree`/
                        # `_resolve_worktree_remote`) instead of building a
                        # raw spawn_command itself -- it only needs to name
                        # *which* worktree, never how to reach it.
                        worktree_id = spec.get("worktree_id")
                        if (
                            not isinstance(worktree_id, str)
                            or not worktree_id.strip()
                        ):
                            raise RuntimeError(
                                f"{self._binstub} namespace-resolve returned "
                                "an invalid worktree_id"
                            )
                        host = spec.get("host")
                        if host is not None and (
                            not isinstance(host, str) or not host.strip()
                        ):
                            raise RuntimeError(
                                f"{self._binstub} namespace-resolve returned "
                                "an invalid host"
                            )
                        project = spec.get("project")
                        if project is not None and (
                            not isinstance(project, str) or not project.strip()
                        ):
                            raise RuntimeError(
                                f"{self._binstub} namespace-resolve returned "
                                "an invalid project"
                            )
                        self.invalidate_list_cache()
                        return SpawnTarget(
                            type="ssh" if host else "local",
                            worktree_id=worktree_id,
                            project=project,
                            host=host,
                            user=spec.get("user"),
                            venue=venue or None,
                        )
                    spawn_command = spec.get("spawn_command")
                    if target_type != "command":
                        raise RuntimeError(
                            f"{self._binstub} namespace-resolve returned "
                            "an unsupported target type"
                        )
                    if (
                        not isinstance(spawn_command, list)
                        or not spawn_command
                        or not all(
                            isinstance(part, str) and part and "\x00" not in part
                            for part in spawn_command
                        )
                    ):
                        raise RuntimeError(
                            f"{self._binstub} namespace-resolve returned an "
                            "invalid spawn_command"
                        )
                    refuse_unless_codespace(spawn_command, spec.get("codespace"), agent=name)
                    self.invalidate_list_cache()
                    return SpawnTarget(
                        type=target_type,
                        spawn_command=spawn_command,
                        user=spec.get("user"),
                        codespace=spec.get("codespace"),
                        container=spec.get("container"),
                        venue=venue or None,
                    )
            else:
                tail = _stderr_tail(err)
                if tail:
                    log.warning(
                        "CLI namespace '%s:' resolution failed (exit %d): %s",
                        self._prefix,
                        rc,
                        tail,
                    )
                else:
                    log.warning(
                        "CLI namespace '%s:' resolution failed (exit %d)",
                        self._prefix,
                        rc,
                    )
                if self._fallback is None:
                    raise RuntimeError(
                        f"CLI namespace provider exited with status {rc} during resolution"
                    )
        return await self._fallback_or_raise(
            "resolve",
            name,
            extra_plugins=extra_plugins,
            repo=repo,
            repo_remote=repo_remote,
        )

    async def ensure_ready(self, name: str) -> None:
        res = await self._run(["namespace-ensure-ready", name])
        if res is None:
            await self._fallback_or_raise("ensure_ready", name)
            return
        rc, _out, err = res
        if rc == 0:
            self.invalidate_list_cache()
            return
        raise RuntimeError(err.strip() or f"{self._prefix}:{name} is not ready")

    async def target_repo(self, name: str) -> str | None:
        res = await self._run(["namespace-target-repo", name])
        if res is not None and res[0] == 0:
            return res[1].strip() or None
        if self._fallback is not None:
            return await self._fallback.target_repo(name)
        return None


class RestrictedCliNamespaceResolver(CliNamespaceResolver):
    """CLI-backed namespace resolver without cross-repo / plugin kwargs."""

    async def resolve(self, name: str) -> SpawnTarget:  # type: ignore[override]
        return await self._resolve_impl(name)
