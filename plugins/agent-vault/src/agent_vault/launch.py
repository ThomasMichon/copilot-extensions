"""Detached launch of the vault service daemon.

The CLI's ``start`` path and the service's own Windows self-daemonize path
start the same resident daemon, so both go through :func:`spawn_service`.
"""

from __future__ import annotations

from agent_procutil.daemon_instances import DaemonInstanceSpec

import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent_procutil.daemon_broker import WindowsDaemonProcess

from agent_procutil import spawn_daemon, windowless_python, windowless_python_env

from . import config
from .cache import CACHE_DIR_ENV

SERVICE_STDIO_LOG = "service-stdio.log"
_SERVICE_BOOTSTRAP = (
    "import sys;sys.path.insert(0,sys.argv.pop(1));"
    "import runpy;runpy.run_module('agent_vault.service',run_name='__main__',alter_sys=True)"
)
# Every filesystem override the service reads (the client-side endpoint is a
# dial spec, not a path).
_PATH_OVERRIDES = (
    config.CONFIG_ENV, config.RUN_DIR_ENV, config.PID_ENV, config.LOG_ENV, config.SOCKET_ENV,
    CACHE_DIR_ENV, "KPDB", "AGENT_VAULT_KEK_DIR", "AGENT_VAULT_WINDOWS_RUN_DIR",
    "AGENT_VAULT_CORE_RUN_DIR",
)


_STARTUP_LOCK_WAIT_SECONDS = 10.0
_STARTUP_LOCK_POLL_SECONDS = 0.05
_PENDING_START_FILE = "startup-pending.json"


def _pending_start_path(root: Path) -> Path:
    return root / _PENDING_START_FILE


def _clear_pending_start(root: Path) -> None:
    try:
        _pending_start_path(root).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _launched_generation() -> str:
    from .service_generation import PROCESS_GENERATION

    return PROCESS_GENERATION


def _intended_generation(root: Path) -> str:
    from .service_generation import slot_generation

    try:
        name = (root / "current-version").read_text(encoding="utf-8").strip()
    except OSError:
        return _launched_generation()
    if name and name not in {".", ".."} and "/" not in name and "\\" not in name:
        return slot_generation(root / "versions" / name)
    return _launched_generation()


def _read_pending_start(root: Path) -> tuple[int, str, str] | None:
    path = _pending_start_path(root)
    try:
        if path.is_symlink() or not path.is_file():
            return None
        raw = path.read_bytes()
        if len(raw) > 4096:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    pid, birth, generation = data.get("pid"), data.get("birth"), data.get("generation")
    if (
        type(pid) is not int or pid <= 0
        or not isinstance(birth, str) or not birth
        or not isinstance(generation, str) or not generation
    ):
        return None
    return pid, birth, generation


def _write_pending_start(root: Path, pid: int, birth: str, generation: str) -> None:
    path = _pending_start_path(root)
    payload = json.dumps(
        {"pid": pid, "birth": birth, "generation": generation}, ensure_ascii=True,
    ).encode("utf-8")
    tmp = root / f".{_PENDING_START_FILE}.{os.getpid()}.tmp"
    try:
        tmp.write_bytes(payload)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def _process_identity(process: object) -> tuple[int, str] | None:
    from agent_procutil._daemon_instance_identity import birth_identity, created_process_identity

    observed = created_process_identity(process)
    if observed is not None:
        return int(observed[0]), str(observed[1])
    pid = getattr(process, "pid", None)
    if type(pid) is not int or pid <= 0:
        return None
    try:
        return pid, str(birth_identity(pid))
    except (OSError, ValueError):
        return None


def _pending_start_live(root: Path, generation: str) -> bool:
    from agent_procutil._daemon_instance_identity import identity_state

    pending = _read_pending_start(root)
    if pending is None:
        return False
    pid, birth, recorded_generation = pending
    if recorded_generation != generation:
        return False
    if identity_state(pid, birth) == "matching":
        return True
    _clear_pending_start(root)
    return False


@contextlib.contextmanager
def startup_lock() -> Iterator[bool]:
    """Serialize daemon startup across processes; yield whether the caller waited."""
    from single_instance_lease.operation import OperationLock, OperationLockedError

    lock = OperationLock(service_root() / "startup.lock")
    waited = False
    deadline = time.monotonic() + _STARTUP_LOCK_WAIT_SECONDS
    while True:
        try:
            lock.acquire()
            break
        except OperationLockedError:
            waited = True
            if time.monotonic() >= deadline:
                raise
            time.sleep(_STARTUP_LOCK_POLL_SECONDS)
    try:
        yield waited
    finally:
        lock.release()


def wait_for_ready(
    ping: Callable[[], dict[str, Any] | None],
    ready: Callable[[dict[str, Any] | None], bool],
) -> bool:
    """Poll daemon readiness for up to 5 seconds."""
    for _ in range(20):
        time.sleep(0.25)
        if ready(ping()):
            return True
    return False


def start_systemd(
    ping: Callable[[], dict[str, Any] | None],
    ready: Callable[[dict[str, Any] | None], bool],
) -> bool:
    unit = os.environ.get(config.SYSTEMD_UNIT_ENV)
    if not unit:
        # An application-footprint start must not activate a legacy daemon.
        root = config.home_dir()
        if root.name == "agent-vault" and root.parent.name == "apps":
            return False
        unit = "agent-vault.service"  # marketplace-isolation: allow legacy-compatibility
    try:
        result = subprocess.run(
            ["systemctl", "--user", "is-enabled", unit], capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return False
        subprocess.run(["systemctl", "--user", "start", unit], capture_output=True, timeout=10)
        return wait_for_ready(ping, ready)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def start_serialized(
    tcp_port: int, *,
    ping: Callable[[], dict[str, Any] | None],
    ready: Callable[[dict[str, Any] | None], bool],
) -> bool:
    """Acquire the single-flight startup lock, preserve live slow starts, and wait."""
    from single_instance_lease.operation import OperationLockedError

    root = service_root()
    try:
        with startup_lock():
            selected = _intended_generation(root)
            launched = _launched_generation()
            resp = ping()
            if resp and resp.get("ok"):
                if ready(resp) or wait_for_ready(ping, ready):
                    _clear_pending_start(root)
                    return True
                return False
            if _pending_start_live(root, selected) or (
                launched != selected and _pending_start_live(root, launched)
            ):
                if wait_for_ready(ping, ready):
                    _clear_pending_start(root)
                    return True
                if _pending_start_live(root, selected) or (
                    launched != selected and _pending_start_live(root, launched)
                ):
                    return False
            # spawn_daemon already detaches; --foreground avoids POSIX self-daemonize,
            # --persistent disables the 10m inactivity timeout for managed starts.
            args = ["--tcp-port", str(tcp_port), "--foreground", "--persistent"]
            if request_interactive_owner():
                if wait_for_ready(ping, ready):
                    return True
                from .serving_context import ServingContextError

                raise ServingContextError(
                    "interactive_task_not_ready",
                    "The interactive AgentVault task was requested but no verified Vault became ready; "
                    "check its logon principal and startup diagnostics",
                )
            process = spawn_service(args)
            identity = _process_identity(process)
            if identity is not None:
                _write_pending_start(root, identity[0], identity[1], launched)
            if wait_for_ready(ping, ready):
                _clear_pending_start(root)
                return True
            if identity is not None:
                polled = getattr(process, "poll", None)
                if callable(polled) and polled() is not None:
                    _clear_pending_start(root)
                else:
                    _pending_start_live(root, launched)
            return False
    except OperationLockedError:
        return ready(ping())


def request_interactive_owner() -> bool:
    """Preflight a detached start, requesting the configured task on Windows if needed."""
    from .serving_context import ServingContextError, use_interactive_task, verify

    try:
        verify()
    except ServingContextError as error:
        if use_interactive_task(error):
            return True
        raise
    return False


def service_root() -> Path:
    """Create the lexical runtime selection without hiding redirected custody."""
    root = Path(os.path.abspath(config.home_dir()))
    if root.resolve() != root:
        raise OSError("vault runtime root is redirected")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def spawn_service(args: Sequence[str]) -> subprocess.Popen[bytes] | WindowsDaemonProcess:
    """Start the trusted ``agent_vault.service`` package as a detached daemon.

    Launched through ``agent_procutil.spawn_daemon``: it runs from the vault
    runtime root (never the caller's cwd, which may be a worktree or the plugin
    payload), breaks away from a kill-on-close Job around the caller, and
    appends its stdout/stderr to ``<root>/service-stdio.log`` so a startup crash
    leaves a traceback (the service keeps its own rotating log too). A Job that
    forbids breakaway still starts the service inside that Job, where it always
    ran before, as a logged degradation. The child imports from this package's
    source root, including vendored layouts, rather than selecting its service
    implementation from the runtime cwd or the caller's ambient module path.
    """
    from .configuration import service_configuration_root

    configuration_root = service_configuration_root()
    native_default = config.configuration_selection()[1]
    python = sys.executable
    root = service_root()
    overrides = dict(windowless_python_env(python))
    # The child runs from ``root``: a relative path override would resolve a
    # second time there, apart from the clients' copy. Pass each one resolved
    # against the caller's cwd; unset ones stay unset (the home override's
    # presence selects the cache location).
    if os.environ.get(config.HOME_ENV):
        overrides[config.HOME_ENV] = str(root)
    for name in _PATH_OVERRIDES:
        value = os.environ.get(name)
        if value:
            # Resolved exactly as its readers resolve it: only ``KPDB`` is
            # expanded (``~``, ``$VAR``); every other reader takes the raw path.
            resolved = (
                config._expand_kpdb(value) if name == "KPDB" else os.path.abspath(value)
            )
            assert resolved is not None
            overrides[name] = resolved
    return spawn_daemon(
        [
            windowless_python(python), "-B", "-c", _SERVICE_BOOTSTRAP,
            str(Path(__file__).resolve().parent.parent), *args,
            *([] if "--configuration-root" in args else [
                "--configuration-root", configuration_root,
                *(["--native-default-owner"] if native_default else []),
            ]),
        ],
        cwd=root,
        instance=DaemonInstanceSpec("agent-vault", root, Path(__file__).resolve()),
        log_path=root / SERVICE_STDIO_LOG,
        env_overrides=overrides,
        contained_fallback=True,
        display="agent_vault.service",
    )
