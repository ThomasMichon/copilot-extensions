"""Local loopback Copilot Driver ``VenueTransport`` adapter.

Drives the standalone Copilot Driver ``.pyz`` bundle directly on the local
machine using ``DirectTunnel``, authenticated ``far_side_client.terminate``,
and boot_id + Linux ``/proc/<pid>/stat`` start-tick identity verification
before local signaling.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_procutil import no_window_flags

from agent_bridge.session_host import far_side_client, far_side_v2

if TYPE_CHECKING:
    from agent_bridge.transport import SpawnTarget

from .driver_transport import (
    _LAUNCH_REFUSAL_CODES,
    BundleBuilder,
    SecretLookup,
    _default_bundle_builder,
    _registrations_from_listing,
    _terminate_via_protocol,
    _validate_env_overrides,
)
from .transports import (
    DirectTunnel,
    HostRegistration,
    LaunchAdmission,
    LaunchNotStarted,
    TransportUnavailableError,
    TunnelHandle,
    VenueCapabilities,
)

_RESERVED_CONTAINER_ENV = frozenset({
    "AGENT_CONTAINERS_EXEC_COPILOT_ARGS",
    "AGENT_CONTAINERS_EXEC_REPOSITORY_POLICY_CONTEXT",
    "AGENT_CONTAINERS_EXEC_SUBDIR",
})

_SCRUBBED_LOCAL_ENV = frozenset({
    "AGENT_BRIDGE_ORIGINAL_ACQUISITION",
    "AGENT_BRIDGE_STARTUP_CONTEXT",
    "AGENT_BRIDGE_LAUNCH_ID",
    *_RESERVED_CONTAINER_ENV,
})


def _read_local_boot_id() -> str | None:
    if sys.platform != "linux":
        return None
    try:
        text = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return None
    return text or None


class _ProcTicksState(str, Enum):
    PRESENT = "present"
    ABSENT = "absent"
    UNREADABLE = "unreadable"


def _probe_proc_start_ticks(pid: int) -> tuple[_ProcTicksState, int | None]:
    """Return ``(state, start_ticks)`` from Linux ``/proc/<pid>/stat``.

    Distinguishes confirmed process absence (``ABSENT`` when procfs is mounted
    and ``/proc/<pid>/stat`` does not exist) from permission/I/O errors or
    malformed data (``UNREADABLE``), so unreadable identity is never mistaken
    for a confirmed Host exit.
    """
    if sys.platform != "linux" or pid <= 0:
        return _ProcTicksState.UNREADABLE, None
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        if Path("/proc/self").exists():
            return _ProcTicksState.ABSENT, None
        return _ProcTicksState.UNREADABLE, None
    except OSError:
        return _ProcTicksState.UNREADABLE, None
    if b")" not in raw:
        return _ProcTicksState.UNREADABLE, None
    fields = raw.rpartition(b")")[2].split()
    if len(fields) < 20:
        return _ProcTicksState.UNREADABLE, None
    # Exited/zombie processes retain /proc/<pid>/stat with original start ticks until reaped.
    if fields[0] in (b"Z", b"X", b"x"):
        return _ProcTicksState.ABSENT, None
    try:
        return _ProcTicksState.PRESENT, int(fields[19].decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return _ProcTicksState.UNREADABLE, None


def _read_proc_start_ticks(pid: int) -> int | None:
    """Return Linux ``/proc/<pid>/stat`` field 22 (start ticks), or ``None``."""
    state, ticks = _probe_proc_start_ticks(pid)
    return ticks if state is _ProcTicksState.PRESENT else None


async def _stop_local_pid_verified(
    reg: HostRegistration,
    *,
    wait_s: float = 5.0,
    boot_id_reader: Callable[[], str | None] = _read_local_boot_id,
    ticks_probe: Callable[[int], tuple[_ProcTicksState, int | None]] = _probe_proc_start_ticks,
    kill_fn: Callable[[int, int], None] = os.kill,
) -> bool:
    """Verify known matching boot_id and start_ticks before issuing ``SIGTERM`` locally."""
    if ticks_probe is _probe_proc_start_ticks and sys.platform != "linux":
        return False
    current_boot = boot_id_reader()
    if current_boot is not None and reg.boot_id is not None and current_boot != reg.boot_id:
        return True
    state, actual_ticks = ticks_probe(reg.host_pid)
    if state is _ProcTicksState.ABSENT:
        return True
    if state is _ProcTicksState.UNREADABLE or actual_ticks is None:
        return False
    # Start ticks are boot-relative: refuse to signal unless both boot IDs are known and match.
    if current_boot is None or reg.boot_id is None or reg.host_start_ticks is None:
        return False
    if actual_ticks != reg.host_start_ticks:
        return True
    try:
        kill_fn(reg.host_pid, int(signal.SIGTERM))
    except ProcessLookupError:
        return True
    except (PermissionError, OSError):
        return False

    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        poll_state, current = ticks_probe(reg.host_pid)
        if poll_state is _ProcTicksState.ABSENT:
            return True
        if poll_state is _ProcTicksState.PRESENT and current != reg.host_start_ticks:
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.05)


def _filter_live_local_registrations(
    registrations: list[HostRegistration],
    *,
    ticks_probe: Callable[[int], tuple[_ProcTicksState, int | None]] | None = None,
) -> list[HostRegistration]:
    """Exclude conclusively dead or PID-reused registrations while preserving UNREADABLE."""
    probe = ticks_probe if ticks_probe is not None else _probe_proc_start_ticks
    live: list[HostRegistration] = []
    for reg in registrations:
        state, actual_ticks = probe(reg.host_pid)
        if state is _ProcTicksState.ABSENT:
            continue
        if (
            state is _ProcTicksState.PRESENT
            and reg.host_start_ticks is not None
            and actual_ticks != reg.host_start_ticks
        ):
            continue
        live.append(reg)
    return live


class LocalDriverVenueTransport:
    """Local loopback ``VenueTransport`` driving the standalone Copilot Driver ``.pyz`` bundle."""

    def __init__(
        self,
        *,
        child_argv: Sequence[str],
        venue_id: str = "local",
        cwd: str | None = None,
        policy_context: str | None = None,
        bundle_path: Path | str | None = None,
        bundle_builder: BundleBuilder | None = None,
        python_executable: str = sys.executable,
        base_env: Mapping[str, str] | None = None,
        unset_env: Sequence[str] | None = None,
        capabilities: VenueCapabilities | None = None,
        secret_lookup: SecretLookup | None = None,
        prepare_timeout_s: float = 30.0,
        list_timeout_s: float = 30.0,
        launch_timeout_s: float = 90.0,
        terminate_timeout_s: float = far_side_client.TERMINATE_TIMEOUT_S,
        local_stop_wait_s: float = 5.0,
        prepare_target: SpawnTarget | None = None,
        driver_exec_target: SpawnTarget | None = None,
        manual_permissions: bool = False,
    ) -> None:
        if not child_argv or not all(isinstance(arg, str) and arg for arg in child_argv):
            raise ValueError("child_argv must be a non-empty sequence of non-empty strings")
        self._venue_id = venue_id
        self._child_argv = tuple(child_argv)
        self._cwd = cwd
        self._policy_context = policy_context
        self._bundle_path = Path(bundle_path) if bundle_path is not None else None
        self._bundle_builder = bundle_builder or _default_bundle_builder
        self._python_executable = python_executable
        self._base_env = dict(base_env) if base_env is not None else None
        self._unset_env = frozenset(unset_env) if unset_env else frozenset()
        self._capabilities = capabilities or VenueCapabilities(
            allow_passive_probe=True,
            allow_wake_on_reconcile=True,
        )
        self._secret_lookup = secret_lookup
        self._prepare_timeout_s = prepare_timeout_s
        self._list_timeout_s = list_timeout_s
        self._launch_timeout_s = launch_timeout_s
        self._terminate_timeout_s = terminate_timeout_s
        self._local_stop_wait_s = local_stop_wait_s
        self._prepare_target = prepare_target
        self._driver_exec_target = driver_exec_target
        self._manual_permissions = bool(manual_permissions)
        self._prepared_once: tuple[tuple[str, ...], dict[str, str] | None] | None = None
        self._prepared_internal_env: dict[str, str] | None = None
        self._bundle_lock = asyncio.Lock()
        self._secrets: dict[tuple[str, str], str] = {}

    def set_manual_permissions(self, manual_permissions: bool) -> None:
        """Update launch-only permission posture and invalidate cached pre-launch args on change."""
        flag = bool(manual_permissions)
        if flag != self._manual_permissions:
            self._manual_permissions = flag
            self._prepared_once = None

    @property
    def venue_id(self) -> str:
        return self._venue_id

    @property
    def capabilities(self) -> VenueCapabilities:
        return self._capabilities

    def register_secret(self, session_id: str, launch_id: str, secret_hex: str) -> None:
        """Register a launch secret so ``stop_host`` can authenticate after a restart."""
        self._secrets[(session_id, launch_id)] = secret_hex

    def _lookup_secret(self, session_id: str, launch_id: str) -> str | None:
        if self._secret_lookup is not None:
            found = self._secret_lookup(session_id, launch_id)
            if found:
                return found
        return self._secrets.get((session_id, launch_id))

    async def _ensure_bundle(self) -> Path:
        async with self._bundle_lock:
            if self._bundle_path is not None and self._bundle_path.exists():
                return self._bundle_path
            try:
                path, _sha = await asyncio.to_thread(self._bundle_builder)
            except Exception as exc:
                raise TransportUnavailableError(
                    f"local driver bundle build failed ({type(exc).__name__})"
                ) from exc
            self._bundle_path = Path(path)
            return self._bundle_path

    def _subprocess_env(
        self,
        extra: Mapping[str, str] | None = None,
        *,
        internal_env: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        scrubbed = _SCRUBBED_LOCAL_ENV | self._unset_env
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in scrubbed
        }
        if self._base_env is not None:
            env.update(self._base_env)
        for key, value in _validate_env_overrides(extra):
            if key not in _RESERVED_CONTAINER_ENV and key not in self._unset_env:
                env[key] = value
        if internal_env is not None:
            for key, value in _validate_env_overrides(internal_env):
                env[key] = value
        return env

    async def _run_bundle(
        self,
        args: Sequence[str],
        *,
        timeout: float,
        input_bytes: bytes | None = None,
        env: Mapping[str, str] | None = None,
        internal_env: Mapping[str, str] | None = None,
        before_dispatch: LaunchAdmission | None = None,
    ) -> tuple[int, str, str]:
        bundle = await self._ensure_bundle()
        argv = [self._python_executable, "-I", "-S", str(bundle), *args]
        proc_env = self._subprocess_env(env, internal_env=internal_env)
        stdin_pipe = (
            asyncio.subprocess.PIPE
            if input_bytes is not None
            else asyncio.subprocess.DEVNULL
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=stdin_pipe,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=proc_env,
                creationflags=no_window_flags(),
                start_new_session=os.name != "nt",
            )
        except OSError as exc:
            message = f"local driver spawn failed ({type(exc).__name__})"
            if (
                before_dispatch is not None and isinstance(exc, (FileNotFoundError, PermissionError))
                and exc.filename == argv[0]
            ):
                raise LaunchNotStarted(message) from exc
            raise TransportUnavailableError(message) from exc

        def require_input_pipe() -> asyncio.StreamWriter:
            pipe = proc.stdin
            if proc.returncode is not None or pipe is None or pipe.is_closing():
                raise LaunchNotStarted("local driver launch helper closed before input")
            return pipe

        try:
            if before_dispatch is not None:
                if input_bytes is not None:
                    require_input_pipe()
                permit = await before_dispatch()
                if input_bytes is not None:
                    if permit is not None and not permit.is_current():
                        await permit.withdraw()
                        raise LaunchNotStarted("local driver launch admission was withdrawn")
                    pipe = require_input_pipe()
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        pipe.write(input_bytes)
                    pipe.close()
                    input_bytes = None
            out_b, err_b = await asyncio.wait_for(
                proc.communicate(input_bytes) if input_bytes is not None else proc.communicate(),
                timeout=timeout,
            )
        except (TimeoutError, asyncio.TimeoutError) as exc:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
            raise TransportUnavailableError(
                f"local driver command timed out after {timeout:.1f}s"
            ) from exc
        except BaseException:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
            raise
        return (
            int(proc.returncode or 0),
            out_b.decode("utf-8", errors="replace"),
            err_b.decode("utf-8", errors="replace"),
        )

    async def is_target_awake(self) -> bool | None:
        return True

    async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
        return await self.list_registrations(session_id, require_complete=True)

    async def confirm_end_absence(self, _session_id: str, reg: HostRegistration | None) -> bool:
        if reg is None:
            return True
        try:
            pidns = os.readlink("/proc/self/ns/pid")
        except OSError:
            return False
        current_boot = _read_local_boot_id()
        if current_boot is None or reg.boot_id is None or reg.host_start_ticks is None:
            return False
        if reg.boot_id != current_boot:
            from uuid import UUID

            try:
                return UUID(reg.boot_id) != UUID(current_boot)
            except ValueError:
                return False
        return (
            reg.pidns == pidns and not _filter_live_local_registrations([reg])
        )

    async def list_registrations(self, session_id: str, *, require_complete: bool = False) -> list[HostRegistration]:
        try:
            far_side_v2.list_command("bundle.pyz", session_id)
        except far_side_v2.FarSideError as exc:
            raise ValueError(f"invalid session_id: {exc.code}") from None
        args = ["--list-registrations", f"--session={session_id}"]
        if require_complete:
            args.append("--require-complete")
        rc, out, _err = await self._run_bundle(args, timeout=self._list_timeout_s)
        try:
            listing = far_side_v2.parse_list(rc, out, session_id=session_id)
        except far_side_v2.FarSideRefusal as refusal:
            if refusal.code == "bad-session":
                raise ValueError("invalid session_id") from None
            raise TransportUnavailableError(f"registration-list-{refusal.code}") from None
        except far_side_v2.FarSideError as exc:
            raise TransportUnavailableError(f"registration-list-{exc.code}") from None

        regs = _registrations_from_listing(listing, session_id=session_id, require_complete=require_complete)
        if require_complete:
            try:
                pidns = os.readlink("/proc/self/ns/pid")
            except OSError as exc:
                raise TransportUnavailableError("registration-list-instance-unreadable") from exc
            if listing.instance["boot_id"] != _read_local_boot_id() or listing.instance["pidns"] != pidns:
                raise TransportUnavailableError("registration-list-instance-changed")
            return regs
        return _filter_live_local_registrations(regs)

    async def open_tunnel(self, reg: HostRegistration) -> TunnelHandle:
        return DirectTunnel(local_host=reg.host or "127.0.0.1", local_port=reg.remote_port)

    async def _resolve_launch_inputs(
        self,
        env: Mapping[str, str] | None,
    ) -> tuple[tuple[str, ...], dict[str, str] | None]:
        """Resolve local plugin preparation and launch env defaults before ``--launch-v2``."""
        self._prepared_internal_env = None
        if self._prepare_target is None:
            if self._driver_exec_target is None:
                return self._child_argv, (dict(env) if env is not None else None)
            import json
            from agent_bridge.venue_plugins import prepare_driver_exec_plugins

            plugin_dirs = await prepare_driver_exec_plugins(self._driver_exec_target)
            if plugin_dirs:
                merged_args = [
                    *self._driver_exec_target.copilot_args,
                    *(arg for directory in plugin_dirs for arg in ("--plugin-dir", directory)),
                ]
                self._prepared_internal_env = {
                    "AGENT_CONTAINERS_EXEC_COPILOT_ARGS": json.dumps(merged_args),
                }
            return self._child_argv, (dict(env) if env is not None else None)
        from agent_bridge.acp_permission_posture import preapproved_target
        from agent_bridge.hosting_policy import require_path_hosting
        from agent_bridge.local_launch_env import apply_local_launch_env_defaults
        from agent_bridge.transport import _find_copilot, _prepared_plugin_args
        from agent_bridge.venue_plugins import prepare_local_plugins

        target = preapproved_target(
            replace(self._prepare_target, prepared_plugins=None),
            manual_permissions=self._manual_permissions,
        )
        work_dir = self._cwd or target.cwd or os.getcwd()
        require_path_hosting(work_dir)
        base_env = self._subprocess_env(None)
        launch_env = self._subprocess_env(env)
        prepared_context: dict[str, Any] = {}
        replacement = await prepare_local_plugins(
            target, work_dir, launch_env, prepared_context=prepared_context
        )
        native_args = (
            _prepared_plugin_args(target, replacement)
            if replacement is not None
            else list(target.copilot_args)
        )
        apply_local_launch_env_defaults(launch_env, work_dir, plugin_args=native_args)
        copilot_cmd = _find_copilot(launch_env, cwd=work_dir, explicit_path=target.copilot_path)
        resolved_argv = tuple([copilot_cmd, "--acp", *native_args])
        env_overrides = dict(env) if env is not None else {}
        for key, value in launch_env.items():
            if base_env.get(key) != value:
                env_overrides[key] = value
        return resolved_argv, (env_overrides or None)

    async def prepare_launch(self) -> None:
        """Validate and prepare local plugin launch inputs before session registration."""
        if self._prepare_target is None and self._driver_exec_target is None:
            return
        from repository_policy import AgentHostingError

        from agent_bridge.local_launch_preparation import LocalLaunchPreparationError

        try:
            self._prepared_once = await self._resolve_launch_inputs(None)
        except (AgentHostingError, LocalLaunchPreparationError):
            self._prepared_once = None
            raise
        except Exception as exc:
            self._prepared_once = None
            raise LocalLaunchPreparationError(
                f"Local launch preparation failed: {exc}"
            ) from exc

    launch_dispatch_guard = True

    async def launch(
        self,
        *,
        session_id: str,
        launch_id: str,
        secret_hex: str,
        env: Mapping[str, str] | None = None,
        before_dispatch: LaunchAdmission | None = None,
    ) -> HostRegistration:
        try:
            stdin = far_side_v2.launch_input(secret_hex)
            far_side_v2.prepare_command("bundle.pyz", session_id)
        except far_side_v2.FarSideError as exc:
            raise ValueError(f"invalid launch arguments: {exc.code}") from None
        _validate_env_overrides(env)
        cached = self._prepared_once
        cached_internal = self._prepared_internal_env
        self._prepared_once = None
        self._prepared_internal_env = None
        if cached is not None and env is None:
            child_argv, launch_env = cached
            internal_env = cached_internal
        else:
            child_argv, launch_env = await self._resolve_launch_inputs(env)
            internal_env = self._prepared_internal_env
            self._prepared_internal_env = None
        _validate_env_overrides(launch_env)
        _validate_env_overrides(internal_env)

        rc, out, _err = await self._run_bundle(
            ["--prepare-launch", f"--session={session_id}"],
            timeout=self._prepare_timeout_s,
            env=launch_env,
            internal_env=internal_env,
        )
        try:
            prepared = far_side_v2.parse_prepare(rc, out, session_id=session_id)
        except far_side_v2.FarSideRefusal as refusal:
            if refusal.code in _LAUNCH_REFUSAL_CODES:
                raise RuntimeError(f"driver prepare refused: {refusal.code}") from None
            raise TransportUnavailableError(f"driver prepare failed: {refusal.code}") from None
        except far_side_v2.FarSideError as exc:
            raise TransportUnavailableError(f"driver prepare failed: {exc.code}") from None

        try:
            far_side_v2.launch_command(
                "bundle.pyz",
                session_id,
                launch_id,
                prepared.instance,
                child_argv,
                cwd=self._cwd,
                policy_context=self._policy_context,
            )
        except far_side_v2.FarSideError as exc:
            raise ValueError(f"invalid launch arguments: {exc.code}") from None

        init_start = prepared.instance["init_start"]
        args = [
            "--launch-v2",
            f"--session={session_id}",
            f"--launch-id={launch_id}",
            f"--boot-id={prepared.instance['boot_id']}",
            f"--pidns={prepared.instance['pidns']}",
            f"--dir-token={prepared.instance['dir_token']}",
            f"--init-start={'none' if init_start is None else init_start}",
        ]
        if self._cwd is not None:
            args.append(f"--cwd={self._cwd}")
        if self._policy_context is not None:
            args.append(f"--repository-policy-context={self._policy_context}")
        args.extend(["--", *child_argv])

        from .launch_input import remember_admission

        admit_launch = remember_admission(before_dispatch, self._secrets, (session_id, launch_id), secret_hex)

        try:
            rc, out, _err = await self._run_bundle(
                args,
                timeout=self._launch_timeout_s,
                input_bytes=stdin,
                env=launch_env,
                internal_env=internal_env,
                before_dispatch=admit_launch,
            )
        except LaunchNotStarted:
            self._secrets.pop((session_id, launch_id), None)
            raise
        boot_id = str(prepared.instance["boot_id"])
        outcome = far_side_v2.parse_launch(rc, out, launch_id=launch_id, boot_id=boot_id)
        if isinstance(outcome, far_side_v2.LaunchFailure):
            if outcome.code in _LAUNCH_REFUSAL_CODES:
                self._secrets.pop((session_id, launch_id), None)
                error_type = LaunchNotStarted if outcome.before_fork else RuntimeError
                raise error_type(f"driver launch refused: {outcome.code}")
            raise TransportUnavailableError(f"driver launch unsettled: {outcome.code}")

        raw_pidns = prepared.instance.get("pidns")
        pidns = raw_pidns if isinstance(raw_pidns, str) and raw_pidns.strip() else None
        return HostRegistration(
            session_id=session_id,
            launch_id=outcome.launch_id,
            remote_port=outcome.port,
            host_pid=outcome.host_pid,
            host_start_ticks=outcome.host_start_ticks,
            boot_id=outcome.boot_id,
            pidns=pidns,
            host="127.0.0.1",
            protocol_version=2,
        )

    async def stop_host(self, reg: HostRegistration) -> bool:
        secret_hex = self._lookup_secret(reg.session_id, reg.launch_id)
        if secret_hex is not None and reg.host_start_ticks is not None and reg.boot_id is not None:
            try:
                complete = await _terminate_via_protocol(
                    reg.host or "127.0.0.1",
                    reg.remote_port,
                    reg,
                    secret_hex,
                    timeout=self._terminate_timeout_s,
                )
            except far_side_v2.FarSideError:
                complete = False
            if complete:
                self._secrets.pop((reg.session_id, reg.launch_id), None)
                return True

        stopped = await _stop_local_pid_verified(reg, wait_s=self._local_stop_wait_s)
        if stopped:
            self._secrets.pop((reg.session_id, reg.launch_id), None)
        return stopped

    async def stop_exact_host(self, reg: HostRegistration, *, before_dispatch: far_side_client.StopDispatch) -> bool:
        if await self.confirm_end_absence(reg.session_id, reg):
            return not await self.list_registrations_for_end(reg.session_id)
        secret_hex = self._lookup_secret(reg.session_id, reg.launch_id)
        if secret_hex is None:
            return False
        try:
            complete = await _terminate_via_protocol(
                reg.host or "127.0.0.1", reg.remote_port, reg, secret_hex,
                timeout=self._terminate_timeout_s, before_dispatch=before_dispatch,
            )
        except far_side_v2.FarSideError:
            return False
        if complete:
            self._secrets.pop((reg.session_id, reg.launch_id), None)
        return complete
