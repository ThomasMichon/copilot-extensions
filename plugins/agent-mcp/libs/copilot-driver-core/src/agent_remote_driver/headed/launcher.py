"""Run the common broker and exact native child in the caller's existing pane."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
from typing import TYPE_CHECKING, Any, Callable, cast

from agent_procutil import contained_test_mode, no_window_kwargs
from agent_procutil.daemon_instances import INSTANCE_ENV, REGISTRY_ENV

from .backend import HeadedBackend
from .staging import (
    CONNECTOR_ENV, GLOBAL_CONNECTOR_CONTRACT, connector_selection, selected_connector_roots, stage_extension,
)
from .receipt import PROCESS_RECEIPT
from ..native_arguments import VALUE_OPTIONS
from ..windows_env import windows_spawn_env
from ..session_host.host import ChildProcess, SessionHost
from ..session_host.launcher import (
    _ACQUISITION_ENV, _NONCE_ENV, _require_receiving_policy, _resolve_child_exe,
)
from ..session_host.host_state import write_host_state as _write_host_state
from ..session_host.osutil import process_start_time
from ..session_host.startup_admission import CONTEXT_ENV as _STARTUP_ENV, StartupAdmissionClient
from ..session_host import protocol

if TYPE_CHECKING:
    from agent_procutil import JobHandle
    from .auth_child import AuthPaneChild
    from .auth_wait import AuthWaitReceiver
    from .native_handoff import WindowsNativeHandoff

BINDING_ENV = "COPILOT_DRIVER_HEADED_BINDING"
CLIENT_ENV = "COPILOT_DRIVER_HEADED_CLIENT"
PREADMITTED_MANIFEST_SCHEMA = "copilot-driver.headed-preadmitted-v1"
_MANIFEST_MAX_BYTES = 65536


def _regular_non_symlink(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not (getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _support_cache_key(archive: Path, source_hash: str, interpreter: str) -> dict[str, Any]:
    interp_path = Path(interpreter).resolve()
    info = interp_path.stat()
    return {
        "version": 1,
        "source_hash": source_hash,
        "archive_sha256": _sha256_file(archive),
        "interpreter": str(interp_path),
        "interpreter_sha256": _sha256_file(interp_path),
        "interpreter_size": info.st_size,
        "interpreter_mtime_ns": info.st_mtime_ns,
        "protocol_version": protocol.PROTOCOL_VERSION,
        "process_receipt": PROCESS_RECEIPT,
    }


def _support_verified_in_cache(cache_file: Path, expected_key: dict[str, Any]) -> bool:
    if not _regular_non_symlink(cache_file):
        return False
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data == expected_key


def _write_support_cache(cache_file: Path, key: dict[str, Any]) -> None:
    try:
        tmp = cache_file.with_name(f".{cache_file.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        tmp.write_text(json.dumps(key, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        os.replace(tmp, cache_file)
    except OSError:
        pass


def consume_preadmitted_manifest(
    manifest_path: str | os.PathLike[str], *,
    child_argv: list[str], session_id: str, cwd: str,
    attempt_directory: str | os.PathLike[str],
    state_file: str | os.PathLike[str],
) -> dict[str, Any]:
    """Atomically claim and verify a one-shot pre-admitted headed launch handoff file."""
    path = Path(manifest_path)
    if not path.is_absolute() or not _regular_non_symlink(path):
        raise ValueError("Pre-admitted headed launch handoff is missing or invalid")
    # Atomically claim via rename before reading so at most one coordinator can
    # ever consume a given manifest file.
    claimed = path.with_name(f".{path.name}.claimed.{os.getpid()}.{secrets.token_hex(8)}")
    try:
        os.replace(path, claimed)
    except OSError as exc:
        raise ValueError("Pre-admitted headed launch handoff is missing or already consumed") from exc
    try:
        if not _regular_non_symlink(claimed):
            raise ValueError("Pre-admitted headed launch handoff is invalid")
        with claimed.open("rb") as stream:
            raw = stream.read(_MANIFEST_MAX_BYTES + 1)
    finally:
        try:
            claimed.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
    if len(raw) > _MANIFEST_MAX_BYTES:
        raise ValueError("Pre-admitted headed launch handoff exceeds its bound")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Pre-admitted headed launch handoff is malformed") from exc
    if (
        not isinstance(data, dict)
        or set(data) != {
            "schema", "version", "session_id", "cwd", "argv",
            "attempt_directory", "state_file", "nonce", "parent_pid", "parent_birth",
        }
        or data["schema"] != PREADMITTED_MANIFEST_SCHEMA
        or type(data["version"]) is not int or data["version"] != 1
        or data["session_id"] != session_id
        or data["argv"] != child_argv
        or not isinstance(data["cwd"], str)
        or str(Path(data["cwd"]).resolve()) != str(Path(cwd).resolve())
        or not isinstance(data["attempt_directory"], str)
        or str(Path(data["attempt_directory"]).resolve()) != str(Path(attempt_directory).resolve())
        or not isinstance(data["state_file"], str)
        or str(Path(data["state_file"]).resolve()) != str(Path(state_file).resolve())
        or not isinstance(data["nonce"], str) or len(data["nonce"]) != 64
        or any(ch not in "0123456789abcdef" for ch in data["nonce"])
        or type(data["parent_pid"]) is not int or data["parent_pid"] != os.getppid()
        or not isinstance(data["parent_birth"], str) or not data["parent_birth"]
        or process_start_time(os.getppid()) != data["parent_birth"]
    ):
        raise ValueError("Pre-admitted headed launch handoff does not match this launch")
    return data


def prepare_headed_command(
    child_argv: list[str], *, session_id: str, attempt_directory: str | os.PathLike[str],
    state_file: str | os.PathLike[str], cwd: str,
    bundle_cache_dir: str | os.PathLike[str] | None = None,
    startup_manifest: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Retain the executing core outside removable installation slots."""
    _native_request(child_argv, session_id)
    if not all(Path(path).is_absolute() for path in (attempt_directory, state_file, cwd)):
        raise ValueError("Headed execution requires absolute caller-owned paths")
    if bundle_cache_dir is not None and not Path(bundle_cache_dir).is_absolute():
        raise ValueError("Headed bundle cache directory must be absolute")
    if startup_manifest is not None and not Path(startup_manifest).is_absolute():
        raise ValueError("Headed startup manifest must be absolute")
    from agent_procutil._interpreter import physical_executable
    from ..session_host.bundle import build_session_host_bundle

    interpreter = physical_executable(getattr(sys, "_base_executable", sys.executable))
    if interpreter is None:
        raise RuntimeError("Independent headed execution requires a physical base interpreter")
    bundle_dir = Path(bundle_cache_dir) if bundle_cache_dir is not None else (Path(attempt_directory) / "runtime")
    archive, source_hash = build_session_host_bundle(bundle_dir)
    executable = [interpreter, "-I", "-S", str(archive)]
    support_cache = bundle_dir / f"session-host-{source_hash[:16]}.support.json"
    cache_key: dict[str, Any] | None = None
    try:
        cache_key = _support_cache_key(archive, source_hash, interpreter)
    except OSError:
        cache_key = None
    if cache_key is None or not _support_verified_in_cache(support_cache, cache_key):
        selected = subprocess.run(
            [*executable, "--support-json"], capture_output=True, text=True, timeout=15,
            **no_window_kwargs(),
        )
        try:
            support = json.loads(selected.stdout)
            if (
                selected.returncode != 0
                or support.get("contract") != "agent-remote-driver.session-host"
                or type(support.get("version")) is not int or support["version"] != 1
                or type(support.get("protocol_version")) is not int
                or support["protocol_version"] != protocol.PROTOCOL_VERSION
                or any(
                    type(support.get(key)) is not list
                    or not all(type(item) is str for item in support[key])
                    or required not in support[key]
                    for key, required in (
                        ("modes", "headed"), ("transports", "tcp-frame"), ("lifetime_policies", "cli"),
                        ("startup_admission", "live-owner-v1"),
                        ("headed_process_receipts", PROCESS_RECEIPT),
                    )
                )
            ):
                raise ValueError("unsupported selected headed core")
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise RuntimeError("Selected core does not support headed execution") from error
        if cache_key is not None:
            _write_support_cache(support_cache, cache_key)
    manifest_args = ["--startup-manifest", str(startup_manifest)] if startup_manifest is not None else []
    return [
        *executable, "--mode", "headed", "--session-id", session_id,
        "--attempt-directory", str(attempt_directory), "--state-file", str(state_file),
        "--cwd", cwd, *manifest_args, "--", *child_argv,
    ]


def _native_request(argv: list[str], session_id: str) -> str | None:
    if not argv or not isinstance(session_id, str) or not 1 <= len(session_id) <= 256:
        raise ValueError("Headed execution requires the caller's selected native session")
    identities: list[str] = []
    prompts: list[str] = []
    index = 1
    while index < len(argv):
        argument = argv[index]
        if argument == "--":
            break
        name, separator, value = argument.partition("=")
        if name in {"--acp", "--stdio", "-p", "--prompt", "--ahp", "--connect", "--continue"}:
            raise ValueError("Headed execution requires interactive native arguments")
        if name in {"--session-id", "--resume", "-i", "--interactive"}:
            if not separator:
                index += 1
                if index >= len(argv):
                    raise ValueError("Missing native session or interactive prompt argument")
                value = argv[index]
            (identities if name in {"--session-id", "--resume"} else prompts).append(value)
        elif not separator and (name in VALUE_OPTIONS or name == "-C"):
            index += 1
            if index >= len(argv):
                raise ValueError(f"Missing native value for {name}")
        index += 1
    if identities != [session_id] or len(prompts) > 1:
        raise ValueError("Headed execution requires one matching native session and at most one seed")
    return prompts[0] if prompts else None


def _extension_command(argv: list[str], plugin: Path | None) -> list[str]:
    index = 1
    experimental = False
    while index < len(argv):
        argument = argv[index]
        if argument == "--":
            break
        experimental = experimental or argument == "--experimental"
        index += 2 if argument in VALUE_OPTIONS | {"-C", "--resume"} else 1
    additions = ["--plugin-dir", str(plugin)] if plugin is not None else []
    if not experimental:
        additions.append("--experimental")
    return [*argv[:index], *additions, *argv[index:]]


class _PaneChild:
    def __init__(self, *, session_id: str = "") -> None:
        self.proc: subprocess.Popen[Any] | None = None
        self.started = asyncio.Event()
        self.job: JobHandle | None = None
        self._cleanup_task: asyncio.Task[None] | None = None
        self._session_id = session_id
        self._launched_birth: str | None = None
        self._active_pid: int | None = None
        self._active_birth: str | None = None
        self._session_state_root: Path | None = None
        self._survivor_waiting = False
        self._survivor_alive = False
        self._logical_returncode: int | None = None
        self._survivor_task: asyncio.Task[int | None] | None = None
        self._terminating = False

    def _record_survivor(self, pid: int, creation_ft: int) -> None:
        self._active_pid = pid
        self._active_birth = str(creation_ft)
        self._survivor_alive = True

    def admits_native_pid(self, native_pid: int) -> bool:
        """Accept the outer PID or a verified inner Copilot CLI survivor for this session."""
        if self.pid is not None and native_pid == self.pid:
            return True
        if self.proc is not None and native_pid == self.proc.pid:
            return True
        if sys.platform != "win32" or not self._session_id or not self._launched_birth:
            return False
        from . import survivor_wait

        min_birth = survivor_wait._parse_birth_ticks(self._launched_birth)
        if min_birth is None:
            return False
        creation_ft = survivor_wait.verify_session_copilot_pid(
            self._session_id,
            native_pid,
            min_birth_filetime=min_birth,
            session_state_root=self._session_state_root,
        )
        if creation_ft is None:
            return False
        self._record_survivor(native_pid, creation_ft)
        return True

    def launch(
        self, argv: list[str], *, native_handoff: WindowsNativeHandoff | None = None,
        **kwargs: Any,
    ) -> None:
        if self.proc is not None:
            raise RuntimeError("A native incarnation cannot be launched twice")
        from . import survivor_wait

        raw_env = kwargs.get("env")
        self._session_state_root = survivor_wait.session_state_root_from_env(
            raw_env if isinstance(raw_env, dict) else None,
        )
        if native_handoff is None:
            # headless-guard: allow: the interactive child inherits the caller's existing pane console
            self.proc = subprocess.Popen(argv, **kwargs)
        else:
            self.proc, self.job = native_handoff.launch(argv, **kwargs)
        self._launched_birth = process_start_time(self.proc.pid)
        self._active_pid = self.proc.pid
        self._active_birth = self._launched_birth
        self.started.set()

    def _settle_handoff(self) -> None:
        from agent_procutil.owned_process import OwnedCleanupError

        assert self.proc is not None and self.job is not None
        try:
            self.job.terminate_and_wait(5)
            self.proc.wait(timeout=5)
        except BaseException as error:
            raise OwnedCleanupError(self.proc, self.job) from error
        self.job = None

    @property
    def pid(self) -> int | None:
        if self._active_pid is not None:
            return self._active_pid
        return self.proc.pid if self.proc is not None else None

    @property
    def returncode(self) -> int | None:
        if self.proc is None or self._survivor_waiting or self._survivor_alive:
            return None
        if self._logical_returncode is not None:
            return self._logical_returncode
        if sys.platform == "win32" and self._session_id and not self._terminating:
            return None
        return self.proc.poll()

    async def wait(self) -> int:
        if self._logical_returncode is not None:
            return self._logical_returncode
        await self.started.wait()
        assert self.proc is not None
        try:
            while (result := self.proc.poll()) is None:
                await asyncio.sleep(0.05)
            if self._logical_returncode is not None:
                return self._logical_returncode
            if not self._terminating and self._session_id and sys.platform == "win32":
                from . import survivor_wait

                self._survivor_waiting = True
                try:
                    if self._survivor_task is None:
                        self._survivor_task = asyncio.create_task(
                            survivor_wait.wait_for_session_survivors(
                                self._session_id,
                                exited_pid=self.proc.pid,
                                launched_birth=self._launched_birth,
                                stop_requested=lambda: self._terminating,
                                session_state_root=self._session_state_root,
                                on_survivor=self._record_survivor,
                            )
                        )
                    survivor_rc = await asyncio.shield(self._survivor_task)
                    if survivor_rc is not None:
                        result = survivor_rc
                finally:
                    if self._survivor_task is None or self._survivor_task.done():
                        self._survivor_waiting = False
                        self._survivor_alive = False
            if self.job is not None or self._cleanup_task is not None:
                await self._finish_handoff()
            self._logical_returncode = result
            return result
        finally:
            if self._survivor_task is None or self._survivor_task.done():
                self._survivor_waiting = False
                self._survivor_alive = False

    async def _finish_handoff(self) -> None:
        from agent_procutil.owned_process import OwnedCleanupError

        try:
            if self._cleanup_task is None:
                worker = asyncio.to_thread(self._settle_handoff)
                try:
                    self._cleanup_task = asyncio.create_task(worker)
                except BaseException:
                    worker.close()
                    raise
            await asyncio.shield(self._cleanup_task)
        except OwnedCleanupError:
            raise
        except BaseException as error:
            if (
                isinstance(error, asyncio.CancelledError) and self._cleanup_task is not None
                and self._cleanup_task.done() and not self._cleanup_task.cancelled()
            ):
                try:
                    self._cleanup_task.result()
                except OwnedCleanupError:
                    raise
                except BaseException as cleanup_error:
                    error = cleanup_error
                else:
                    raise
            failure = OwnedCleanupError(self.proc, self.job)
            setattr(failure, "cleanup_task", self._cleanup_task)
            failure.cleanup_error = error
            raise failure from error

    async def terminate(self) -> None:
        self._terminating = True
        self._survivor_alive = False
        if self.job is not None or self._cleanup_task is not None:
            await self._finish_handoff()
        elif self.proc is not None and self.proc.poll() is None:
            # The retained Popen owns this exact child; never re-resolve a PID or mux name.
            self.proc.kill()
        await self.wait()


def _interactive_console() -> bool:
    if sys.stdin is None or not sys.stdin.isatty():
        return False
    if os.name == "nt":
        import ctypes

        return bool(getattr(ctypes, "windll").kernel32.GetConsoleCP())
    return True


async def run_headed(
    child_argv: list[str], *, session_id: str, attempt_directory: str | os.PathLike[str],
    state_file: str | os.PathLike[str], cwd: str | None = None,
    env: dict[str, str] | None = None, port: int = 0, ws_port: int | None = None,
    nonce: str = "", policy_context: str | None = None,
    before_exec: Callable[[], None] | None = None,
    auth_wait: dict[str, Any] | None = None,
    native_handoff: WindowsNativeHandoff | None = None,
    startup_manifest: str | os.PathLike[str] | None = None,
) -> int:
    """Run legacy headed execution, or an explicitly source-authorized receiver."""
    if native_handoff is not None:
        from .native_handoff import WindowsNativeHandoff

        if (
            type(native_handoff) is not WindowsNativeHandoff
            or os.name != "nt" or auth_wait is not None
        ):
            raise ValueError("Native handoff requires the Windows non-auth headed creation owner")
    if startup_manifest is not None and auth_wait is not None:
        raise ValueError("Pre-admitted startup manifest cannot be combined with auth-wait")
    arguments: dict[str, Any] = dict(
        session_id=session_id, attempt_directory=attempt_directory, state_file=state_file,
        cwd=cwd, env=env, port=port, ws_port=ws_port, nonce=nonce,
        policy_context=policy_context, before_exec=before_exec,
        native_handoff=native_handoff,
        startup_manifest=startup_manifest,
    )
    if auth_wait is None:
        return await _run_headed_once(child_argv, **arguments)
    from .auth_child import require_auth_custody
    from .auth_wait import AuthWaitReceiver

    require_auth_custody()
    _native_request(child_argv, session_id)
    resumed_argv = _seedless_resume(child_argv, session_id)
    receiver = AuthWaitReceiver(session_id, auth_wait)
    await receiver.serve()
    try:
        argv = child_argv
        while True:
            result = await _run_headed_once(argv, **arguments, auth_receiver=receiver)
            if not receiver.stopped_for_auth:
                return result
            await receiver.next_grant()
            # A cold resume is a new process, never a repetition of the launch seed.
            argv = resumed_argv
            arguments["auth_resume"] = True
            arguments["before_exec"] = None
            arguments["env"] = {
                key: value for key, value in (env or {}).items()
                if key not in {_STARTUP_ENV, _ACQUISITION_ENV}
            }
    finally:
        await receiver.close()


def _seedless_resume(argv: list[str], session_id: str) -> list[str]:
    result = [argv[0]]
    index = 1
    while index < len(argv):
        argument = argv[index]
        name, separator, _ = argument.partition("=")
        if name == "--":
            # Positional launch text is not silently carried across recovery.
            if index != len(argv) - 1:
                raise ValueError("Auth recovery cannot replay positional launch input")
            break
        if name in {"--session-id", "--resume", "-i", "--interactive"}:
            if not separator:
                index += 1
        else:
            if not name.startswith("-") or name.startswith("-i") and not name.startswith("--"):
                raise ValueError("Auth recovery cannot replay positional launch input")
            result.append(argument)
            if not separator and (name in VALUE_OPTIONS or name == "-C"):
                index += 1
                result.append(argv[index])
        index += 1
    result.extend(("--resume", session_id))
    _native_request(result, session_id)
    return result


async def _run_headed_once(
    child_argv: list[str], *, session_id: str, attempt_directory: str | os.PathLike[str],
    state_file: str | os.PathLike[str], cwd: str | None = None,
    env: dict[str, str] | None = None, port: int = 0, ws_port: int | None = None,
    nonce: str = "", policy_context: str | None = None,
    before_exec: Callable[[], None] | None = None, auth_receiver: AuthWaitReceiver | None = None,
    auth_resume: bool = False,
    native_handoff: WindowsNativeHandoff | None = None,
    startup_manifest: str | os.PathLike[str] | None = None,
) -> int:
    startup_prompt = _native_request(child_argv, session_id)
    cwd = str(Path(cwd or os.getcwd()).resolve())
    if not 0 <= port <= 65535 or ws_port is not None and not 0 <= ws_port <= 65535:
        raise ValueError("Headed execution requires valid loopback ports")
    preadmitted: dict[str, Any] | None = None
    if startup_manifest is not None and not auth_resume:
        preadmitted = consume_preadmitted_manifest(
            startup_manifest, child_argv=child_argv, session_id=session_id, cwd=cwd,
            attempt_directory=attempt_directory, state_file=state_file,
        )
        nonce = nonce or str(preadmitted["nonce"])
    _require_receiving_policy(cwd, policy_context)
    if ws_port is not None:
        from ..session_host.ws_transport import WebSocketTransport
    owner: _PaneChild | AuthPaneChild
    if auth_receiver is None:
        owner = _PaneChild()
        owner._session_id = session_id
    else:
        from .auth_child import AuthPaneChild

        owner = AuthPaneChild()
    backend = HeadedBackend(
        owner, session_id=session_id, nonce=secrets.token_hex(32), startup_prompt=startup_prompt,
        auth_wait=auth_receiver,
    )
    nonce = nonce or (env or {}).get(_NONCE_ENV) or os.environ.get(_NONCE_ENV) or secrets.token_hex(32)
    child_env = {**os.environ, **(env or {})}
    connector = connector_selection(child_env, session_id=session_id, cwd=cwd)
    global_connector = connector is not None and connector["contract"] == GLOBAL_CONNECTOR_CONTRACT
    native_argv = child_argv
    if connector is not None:
        native_argv = selected_connector_roots(connector, child_argv, value_options=VALUE_OPTIONS)
    plugin = stage_extension(
        Path(attempt_directory), **({"native_connector": True} if connector is not None else {}),
    )
    if connector is not None:
        child_env[CONNECTOR_ENV] = json.dumps({
            **connector, "connectorPluginRoot": connector["driverPluginRoot"] if global_connector else str(plugin),
        })
    startup_context = None if (auth_resume or preadmitted is not None) else child_env.get(_STARTUP_ENV)
    if not auth_resume and child_env.get(_ACQUISITION_ENV) is not None and before_exec is None:
        raise ValueError("Original launch context requires its receiving owner")
    startup = StartupAdmissionClient(startup_context) if startup_context is not None else None
    for key in ("COPILOT_PLUGIN_ROOT", _NONCE_ENV, _ACQUISITION_ENV, _STARTUP_ENV):
        child_env.pop(key, None)
    daemon_env = {INSTANCE_ENV, REGISTRY_ENV}
    for key in [
        name for name in child_env
        if (name.upper() if os.name == "nt" else name) in daemon_env
    ]:
        child_env.pop(key, None)
    host, websocket = None, None
    tasks: list[asyncio.Task[Any]] = []
    state: dict[str, Any] = {}
    expiry_task: asyncio.Task[None] | None = None

    def publish(status: str) -> None:
        state["state"] = status
        if auth_receiver is not None:
            state["auth_wait"] = auth_receiver.declaration()
        _write_host_state(Path(state_file), state)

    async def expire() -> None:
        assert auth_receiver is not None
        await auth_receiver.expiry()
        publish("auth_stopping")
        await backend.freeze_auth()
        await backend.retire_auth()
        publish("auth_wait" if auth_receiver.hold is None else "auth_held")

    try:
        # Headed pane execution is self-admitted, never launched through a
        # spawn_daemon reservation; drop any leaked ancestor reservation pair.
        if os.environ.pop(INSTANCE_ENV, None) is not None:
            os.environ.pop(REGISTRY_ENV, None)
        await backend.serve()
        child_env[BINDING_ENV] = json.dumps(backend.declaration())
        child_env[CLIENT_ENV] = json.dumps({
            "contract": "copilot-driver.headed-client", "version": 1,
            "sessionId": session_id, "cwd": cwd, "stateFile": str(Path(state_file).absolute()),
            "nonce": nonce, "hostPid": os.getpid(),
            "client": str(plugin / "extensions" / "copilot-driver-headed" / "host-client.mjs"),
        })
        argv = _extension_command(
            _resolve_child_exe(native_argv, child_env.get("PATH")), None if global_connector else plugin,
        )
        _require_receiving_policy(cwd, policy_context)
        if startup is not None:
            startup.check(child_argv, cwd, session_id, {**os.environ, **(env or {})})
        if before_exec is not None:
            before_exec()
        if os.name == "nt" and not contained_test_mode() and not (
            auth_receiver is not None and auth_resume
        ):
            from ..winjob import setup_kill_on_close_job

            if not setup_kill_on_close_job(allow_breakaway=False):
                raise RuntimeError("The headed coordinator could not contain its native child")
        # headless-guard: allow: the interactive child inherits the caller's existing pane console
        native_kwargs = dict(
            cwd=cwd, env=windows_spawn_env(child_env), **({} if _interactive_console() else no_window_kwargs()),
        )
        if auth_receiver is None:
            owner.launch(argv, native_handoff=native_handoff, **native_kwargs)
        else:
            if not auth_receiver.authorized():
                raise RuntimeError("Source authorization expired before native launch")
            owner.launch(argv, **native_kwargs)
            expiry_task = asyncio.create_task(expire())
            tasks.append(expiry_task)
        if startup is not None:
            startup.close()
            startup = None
        native_pid = owner.pid
        assert native_pid is not None
        state.update({
            "version": 2, "mode": "headed", "session_id": session_id,
            "cwd": cwd, "headed_client": ["native-send-v1"],
            "process_receipt": PROCESS_RECEIPT,
            "pid": os.getpid(), "host_pid": os.getpid(), "child_pid": owner.pid,
            "host_process_start_time": process_start_time(os.getpid()),
            "child_process_start_time": process_start_time(native_pid),
            "protocol_version": protocol.PROTOCOL_VERSION, "nonce": nonce,
            "lifetime_policy": "cli", "automatic_idle_retirement": "unavailable",
            "extension_assets": str(plugin), "restoration": "unqualified",
        })
        publish("native_starting")
        publish_backend_state = getattr(backend, "publish_state_file", None)
        if callable(publish_backend_state):
            try:
                publish_backend_state(Path(state_file))
            except (OSError, ValueError, RuntimeError):
                pass
        native_exit = asyncio.create_task(owner.wait())
        binding = asyncio.create_task(backend.bound.wait())
        tasks.extend((native_exit, binding))
        done, _ = await asyncio.wait(
            (native_exit, binding, *([expiry_task] if expiry_task is not None else [])),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if expiry_task is not None and expiry_task in done:
            await expiry_task
            return await native_exit
        if native_exit in done:
            if auth_receiver is not None and auth_receiver.stopped_for_auth:
                assert expiry_task is not None
                await expiry_task
            state["child_exit_code"] = native_exit.result()
            if auth_receiver is None or not auth_receiver.stopped_for_auth:
                publish("child_exited")
            return native_exit.result()
        host = SessionHost(cast(ChildProcess, backend), nonce=nonce, lifetime_policy="cli")
        state["port"] = await host.serve(port=port)
        state["host_instance_id"] = host.instance_id
        state["extension_pid"] = backend.extension_pid
        bound_pid = getattr(backend, "native_pid", None)
        if isinstance(bound_pid, int) and bound_pid > 0 and bound_pid != state.get("child_pid"):
            state["child_pid"] = bound_pid
            state["child_process_start_time"] = (
                getattr(owner, "_active_birth", None) or process_start_time(bound_pid)
            )
        if ws_port is not None:
            websocket = WebSocketTransport(state["port"], nonce)
            await websocket.serve(ws_port)
            state["websocket"] = {
                "contract": "acp.v1", "url": f"ws://127.0.0.1:{websocket.port}/acp",
                "nonce": websocket.nonce,
            }
        if auth_receiver is not None and auth_receiver.authorized():
            auth_receiver.phase = "running"
        publish("control_unavailable" if backend.lost.is_set() else "running")
        host.publish_state_file(Path(state_file))
        lost = asyncio.create_task(backend.lost.wait())
        tasks.append(lost)
        done, _ = await asyncio.wait(
            (native_exit, lost, *([expiry_task] if expiry_task is not None else [])),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if expiry_task is not None and expiry_task in done:
            await expiry_task
        if not native_exit.done() and (
            auth_receiver is None or not auth_receiver.stopped_for_auth
        ):
            publish("control_unavailable")
        if expiry_task is not None and not native_exit.done():
            done, _ = await asyncio.wait(
                (native_exit, expiry_task), return_when=asyncio.FIRST_COMPLETED,
            )
            if expiry_task in done:
                await expiry_task
        result = await native_exit
        if auth_receiver is not None and auth_receiver.stopped_for_auth:
            assert expiry_task is not None
            await expiry_task
        state["child_exit_code"] = result
        if auth_receiver is None or not auth_receiver.stopped_for_auth:
            publish("child_exited")
        return result
    except Exception as error:
        if native_handoff is not None:
            from agent_procutil.owned_process import OwnedCleanupError

            if isinstance(error, OwnedCleanupError):
                raise
        if owner.proc is None:
            raise
        if auth_receiver is not None:
            auth_receiver.preserve_hold("coordinator-unavailable")
            await owner.terminate()
            auth_receiver.stopped(None)
            publish("auth_held")
            return await owner.wait()
        # A broker/bootstrap failure after native creation is not authority to
        # retire a user's interactive session or retry its original seed.
        state["control_error"] = "coordinator-unavailable"
        try:
            publish("control_unavailable")
        except OSError:
            pass
        return await owner.wait()
    finally:
        try:
            if auth_receiver is not None and owner.proc is not None:
                # Cancellation must not leave the native scope alive during transport drainage.
                await owner.terminate()
        finally:
            try:
                if startup is not None:
                    startup.close()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                try:
                    if websocket is not None:
                        await websocket.close(drain=True)
                finally:
                    try:
                        if host is not None:
                            await host.close()
                    finally:
                        try:
                            await backend.close()
                        finally:
                            if owner.proc is not None and (
                                native_handoff is not None
                                or auth_receiver is not None or owner.returncode is None
                            ):
                                await owner.terminate()
