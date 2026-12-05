"""Durable, persistent embedding-engine daemon management.

The engine runs as a long-lived, **warm** daemon from a **durable venv**
that lives **outside** the versioned service runtime -- so a routine service
version cutover never rebuilds the model stack or restarts the engine (effort
agent-index-engine-daemon; vision §warm-durable-engine). The engine root is an
explicit ``AGENT_INDEX_ENGINE_HOME``; else, when this app runs from a Manager
version slot, the sibling ``agent-index-engine`` application once Manager has
recorded its active slot; else the legacy ``~/.agent-index/engine``. The light,
torch-free service runs in ``external`` engine mode and only *talks* to this
daemon.

This module manages the daemon's lifecycle **cross-platform**: resolve the durable
venv's interpreter, start the engine detached + persistent, probe ``/health``, and
stop it. The installer registers a platform-native task that runs
``agent-index engine run`` (a foreground launch of the durable interpreter);
operators use ``agent-index engine {start,stop,status,run}``. The daemon serves the
stable engine HTTP API, so a service of a different code version still talks to it
fine over ``external`` mode -- that decoupling is the whole point.
"""

from __future__ import annotations

from agent_procutil.daemon_instances import DaemonInstanceSpec, spawn_instance

import os
import importlib.util
import ipaddress
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TYPE_CHECKING, cast

import agent_procutil
from agent_procutil import (
    spawn_daemon,
    windowless_python,
    windowless_python_env,
)
from agent_procutil.managed_python import resolve_runtime_python
from agent_procutil.owned_process import OutputLimitExceeded, OwnedCleanupError

from .generation import current_engine_generation

if TYPE_CHECKING:
    from agent_procutil.daemon_broker import WindowsDaemonProcess

python_cache_args = getattr(agent_procutil, "python_cache_policy_args", lambda *a, **k: ["-B"])


class EngineRuntimeAdmissionError(RuntimeError):
    """Application diagnostic retaining the failed lookup's original custody."""

    def __init__(self, error: BaseException) -> None:
        self.operation_error = error
        detail = (
            "UV lookup cleanup is unconfirmed; original process custody is retained"
            if isinstance(error, OwnedCleanupError)
            else "bounded UV runtime lookup failed"
        )
        super().__init__(
            f"{detail}; the engine was not launched. "
            "Inspect the prepared UV prerequisites through explicit installation management."
        )


ENGINE_APPLICATION = "agent-index-engine"
_ENGINE_SELECTORS = ("current-version", "last-known-good")


def _has_engine_selector(root: Path) -> bool:
    """Whether ``root`` carries a plain-file (or symlinked) runtime selector."""
    return any((root / name).is_file() or (root / name).is_symlink() for name in _ENGINE_SELECTORS)


def _own_application_slot() -> Path | None:
    """This process's Manager version slot, when it runs from ``versions/<v>/.venv``."""
    prefix = Path(os.path.abspath(sys.prefix))
    slot = prefix.parent
    if prefix.name != ".venv" or slot.parent.name != "versions":
        return None
    return slot if (slot / "application.json").is_file() else None


def manager_engine_home() -> Path | None:
    """The Manager-owned engine root beside this app, once it has a recorded selection.

    Manager installs every application under one apps root as
    ``<apps>/<name>/versions/<version>``; the engine is the sibling
    ``<apps>/agent-index-engine``. Only a root whose ``current-version`` or
    ``last-known-good`` selector exists counts as recorded.
    """
    slot = _own_application_slot()
    if slot is None:
        return None
    root = slot.parent.parent.parent / ENGINE_APPLICATION
    return root if _has_engine_selector(root) else None


def engine_home() -> Path:
    """Lexical absolute durable engine root, never a dereferenced filesystem alias.

    An explicit ``AGENT_INDEX_ENGINE_HOME`` wins; otherwise a Manager-recorded
    sibling engine application; otherwise the legacy durable root.
    """
    explicit = os.environ.get("AGENT_INDEX_ENGINE_HOME")
    if explicit is not None:
        return Path(os.path.abspath(Path(explicit).expanduser()))
    managed = manager_engine_home()
    if managed is not None:
        return managed
    return _legacy_engine_home()


def _legacy_engine_home() -> Path:
    _default = "~/.agent-index/engine"  # marketplace-isolation: allow legacy-compatibility
    return Path(os.path.abspath(Path(_default).expanduser()))


def _engine_resolver_candidates(home: Path) -> list[Path]:
    """Resolver locations in precedence order: the engine root's staged copy, then this slot's bootstrap copy."""
    candidates = [home / "versioned_runtime.py"]
    slot = _own_application_slot()
    if slot is not None:
        candidates.append(slot / ".runtime-bootstrap" / "versioned_runtime.py")
    return candidates


def _engine_resolver_source(home: Path) -> Path | None:
    """The first usable resolver; a symlinked bootstrap copy is never trusted."""
    helper, *bootstrap = _engine_resolver_candidates(home)
    if helper.is_file():
        return helper
    for candidate in bootstrap:
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


def engine_venv_python(home: Path | None = None) -> Path:
    """Resolve a completed engine slot, retaining pre-migration legacy engines."""
    home = home or engine_home()
    if _has_engine_selector(home):
        helper = _engine_resolver_source(home)
        if helper is None:
            attempted = ", ".join(str(path) for path in _engine_resolver_candidates(home))
            raise FileNotFoundError(f"Durable engine runtime resolver is unavailable (looked for: {attempted})")
        spec = importlib.util.spec_from_file_location("_agent_index_engine_runtime", helper)
        if spec is None or spec.loader is None:
            raise FileNotFoundError("Durable engine runtime resolver is unavailable")
        runtime = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = runtime
        spec.loader.exec_module(runtime)
        python = runtime.resolve_python(home)
        if python is None:
            raise FileNotFoundError("No completed durable engine runtime is selectable")
        return cast(Path, python)
    root = home / ".venv"
    if os.name == "nt":
        return root / "Scripts" / "python.exe"
    return root / "bin" / "python"


def _pid_file(home: Path | None = None) -> Path:
    return (home or engine_home()) / "engine.pid"


def engine_endpoint() -> tuple[str, int]:
    """(host, port) the engine daemon binds/serves on."""
    host = os.environ.get("AGENT_INDEX_ENGINE_HOST", "127.0.0.1")
    current_port = os.environ.get("AGENT_INDEX_ENGINE_PORT", "").strip()
    if current_port:
        port = int(current_port)
    else:
        legacy_port = os.environ.get("AGENT_INDEX_PORT", "").strip()
        try:
            port = int(legacy_port) if legacy_port else 8421
        except ValueError:
            port = 8421
    return host, port


def is_healthy(host: str, port: int, *, timeout: float = 3.0) -> bool:
    """True if the engine's ``/health`` answers (model load optional)."""
    import httpx

    try:
        resp = httpx.get(f"http://{host}:{port}/health", timeout=timeout)
        return resp.status_code == 200
    except (httpx.HTTPError, OSError):
        return False


def health(host: str, port: int, *, timeout: float = 3.0) -> dict[str, Any]:
    """Return the engine health payload, or a normalized unreachable result."""
    import httpx

    try:
        resp = httpx.get(f"http://{host}:{port}/health", timeout=timeout)
        resp.raise_for_status()
        payload = resp.json()
        if isinstance(payload, dict):
            return payload
    except (httpx.HTTPError, OSError, ValueError):
        pass
    return {
        "status": "unreachable",
        "generation": None,
        "gpu_deps_installed": False,
        "model_loaded": False,
        "model_name": None,
        "device": None,
        "cuda_available": None,
        "python_executable": None,
        "detail": f"Engine not reachable at http://{host}:{port}",
    }


def _write_pid(pid: int, home: Path | None = None) -> None:
    pf = _pid_file(home)
    pf.parent.mkdir(parents=True, exist_ok=True)
    pf.write_text(str(pid), encoding="ascii")


def _read_pid(home: Path | None = None) -> int | None:
    pf = _pid_file(home)
    try:
        return int(pf.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def _pid_owner_home(home: Path, observed: Mapping[str, Any] | None = None) -> Path:
    """The root whose ``engine.pid`` names the running engine.

    A legacy engine started before the Manager engine was selected keeps its
    PID in the legacy root. While the Manager root records no live engine, the
    legacy root is adopted only when a loopback endpoint identifies that local
    legacy engine (see :func:`_serves_legacy_engine`), so a reused PID, another
    port's engine or a remote engine is never adopted. ``observed`` reuses a
    ``/health`` result the caller already fetched.
    """
    pid = _read_pid(home)
    if pid is not None and _pid_alive(pid):
        return home
    if os.environ.get("AGENT_INDEX_ENGINE_HOME") is not None or home != manager_engine_home():
        return home
    legacy = _legacy_engine_home()
    legacy_pid = _read_pid(legacy)
    if legacy_pid is None or not _pid_alive(legacy_pid):
        return home
    return legacy if _serves_legacy_engine(legacy_pid, legacy, observed) else home


def _is_loopback(host: str) -> bool:
    name = host.strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _is_within(path: Path, root: Path) -> bool:
    return any(
        candidate.is_relative_to(base)
        for candidate in (Path(os.path.abspath(path)), path.resolve())
        for base in (Path(os.path.abspath(root)), root.resolve())
    )


def _serves_legacy_engine(
    pid: int, legacy: Path, observed: Mapping[str, Any] | None = None
) -> bool:
    """True if the configured endpoint is this host's legacy engine ``pid``.

    A non-loopback endpoint (e.g. ``host.docker.internal``) may report a PID
    from another host or PID namespace, so it never identifies a local
    process. A loopback endpoint must report both ``pid`` and an interpreter
    inside the legacy engine root.
    """
    host, port = engine_endpoint()
    if not _is_loopback(host):
        return False
    report = health(host, port) if observed is None else observed
    executable = report.get("python_executable")
    return (
        report.get("pid") == pid
        and isinstance(executable, str)
        and bool(executable)
        and _is_within(Path(executable), legacy)
    )


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(  # noqa: S603
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],  # noqa: S607
            capture_output=True,
            text=True,
        )
        return str(pid) in out.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


#: Uvicorn log level for the engine. Spawned engines default to ``warning`` so
#: their append-only stdio log carries startup failures, not one access line
#: per embedding request; a foreground ``engine run`` keeps ``info``.
ENGINE_LOG_LEVEL_ENV = "AGENT_INDEX_ENGINE_LOG_LEVEL"


def engine_log_path(home: Path | None = None) -> Path:
    """Append-only stdout/stderr log of a spawned persistent engine."""
    return Path(os.path.abspath(home or engine_home())) / "logs" / "engine-stdio.log"


#: Runs ``agent_index_engine.app`` as ``__main__`` with ``uvicorn.run`` taking
#: its level from :data:`ENGINE_LOG_LEVEL_ENV`. The durable engine venv is
#: preserved across service updates, so its installed app may predate that
#: variable and hard-code ``info``; this keeps its access lines out of the
#: append-only log without rebuilding the engine.
_LOG_LEVEL_BOOTSTRAP = (
    "import os, runpy, uvicorn\n"
    "_run = uvicorn.run\n"
    "def _run_at_level(*args, **kwargs):\n"
    f"    kwargs['log_level'] = os.environ.get({ENGINE_LOG_LEVEL_ENV!r}) or kwargs.get('log_level', 'info')\n"
    "    return _run(*args, **kwargs)\n"
    "uvicorn.run = _run_at_level\n"
    "runpy.run_module('agent_index_engine.app', run_name='__main__', alter_sys=True)\n"
)


def _with_log_level_bootstrap(cmd: list[str]) -> list[str]:
    try:
        offset = cmd.index("-m")
    except ValueError:
        return list(cmd)
    if cmd[offset:offset + 2] == ["-m", "agent_index_engine.app"]:
        return [*cmd[:offset], "-c", _LOG_LEVEL_BOOTSTRAP, *cmd[offset + 2:]]
    return list(cmd)


def _spawn(
    cmd: list[str], *, python: str, home: Path, contained_fallback: bool = True
) -> subprocess.Popen[Any] | WindowsDaemonProcess:
    """Launch the persistent engine through ``spawn_daemon``.

    Runs from its durable engine home, never the caller's cwd (a checkout that
    may be deleted, or the plugin payload), breaks away from a kill-on-close
    Job around the caller where allowed (otherwise, unless
    ``contained_fallback`` is false, it starts inside it, as it always did),
    and appends stdout/stderr to :func:`engine_log_path` at the
    :data:`ENGINE_LOG_LEVEL_ENV` level, whatever engine app version is installed.
    """
    root = Path(os.path.abspath(home))
    root.mkdir(parents=True, exist_ok=True)
    host, port = engine_endpoint()
    env = os.environ.copy()
    env["AGENT_INDEX_ENGINE_HOME"] = str(root)
    env["AGENT_INDEX_ENGINE_HOST"] = host
    env["AGENT_INDEX_ENGINE_PORT"] = str(port)
    env["AGENT_INDEX_PORT"] = str(port)
    env.update(windowless_python_env(python))
    env.setdefault(ENGINE_LOG_LEVEL_ENV, "warning")
    return spawn_daemon(
        _with_log_level_bootstrap(cmd),
        instance=DaemonInstanceSpec("agent-index-engine", root, Path(__file__).resolve()),
        cwd=root,
        log_path=engine_log_path(root),
        env=env,
        console_children=True,
        contained_fallback=contained_fallback,
        display="agent_index_engine.app",
    )


def engine_command(home: Path | None = None) -> list[str]:
    """The argv that launches the engine from the durable venv (host/port bound).

    Uses the venv's ``pythonw.exe`` sibling on Windows: the console-subsystem
    ``python.exe`` launcher re-execs the base interpreter as a child even under
    ``CREATE_NO_WINDOW``, and that child allocates its own visible console (a
    single long-lived server, so there is no recurring-console-descendant need
    for a console interpreter here -- unlike the Docker daemon-with-recurring-
    children case).
    """
    return _engine_command(engine_venv_python(home), home)


def _engine_command(py: Path, home: Path | None) -> list[str]:
    host, port = engine_endpoint()
    try:
        resolve_runtime_python(py, uv=os.environ.get("AGENT_INDEX_UV"))
    except (subprocess.TimeoutExpired, OutputLimitExceeded, UnicodeError, OwnedCleanupError) as error:
        raise EngineRuntimeAdmissionError(error) from error
    return [
        windowless_python(str(py)),
        "-I",
        *python_cache_args(os.path.abspath(home or engine_home()), runtime=py),
        "-X",
        "utf8",
        "-m",
        "agent_index_engine.app",
        "--host",
        host,
        "--port",
        str(port),
    ]


def start(
    home: Path | None = None, *, wait_timeout: float | None = None, strict: bool = False
) -> str:
    """Start the persistent engine daemon from the durable venv.

    Returns a short status string. Idempotent: a no-op when already healthy.
    Raises :class:`FileNotFoundError` if the durable engine venv is missing (the
    engine runtime hasn't been provisioned -- run the installer / provisioning).
    With ``strict`` (installers), a caller's Job that forbids breakaway raises
    :class:`agent_procutil.DaemonSpawnError` instead of starting an engine that
    would die with that Job.

    ``wait_timeout`` defaults to a generous 300s: a cold process import of
    torch + the embedding model (before uvicorn even starts listening) has
    been observed to take upwards of two minutes on a CPU-only host, well
    past what a short timeout tuned for a lightweight service would allow --
    this is a one-time cost per process start, not a steady-state latency,
    so a long ceiling here costs nothing once healthy. Overridable via
    ``AGENT_INDEX_ENGINE_START_TIMEOUT`` for a host that needs longer still
    (e.g. a slow disk or first-ever model download).
    """
    if wait_timeout is None:
        wait_timeout = float(os.environ.get("AGENT_INDEX_ENGINE_START_TIMEOUT", "300"))
    home = home or engine_home()
    host, port = engine_endpoint()
    if is_healthy(host, port):
        return f"already running at {host}:{port}"

    py = engine_venv_python(home)
    if not py.exists():
        raise FileNotFoundError(
            f"durable engine venv not found at {py}; provision the engine runtime "
            f"first (installer, or 'agent-index engine install')"
        )

    proc = _spawn(
        _engine_command(py, home), python=str(py), home=home, contained_fallback=not strict
    )
    _write_pid(proc.pid, home)

    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"engine daemon exited early (code {proc.returncode}) at {host}:{port}; "
                f"see {engine_log_path(home)}"
            )
        if is_healthy(host, port):
            return f"started (pid {proc.pid}) at {host}:{port}"
        time.sleep(1.0)
    raise TimeoutError(
        f"engine daemon did not become healthy within {wait_timeout:.0f}s at "
        f"{host}:{port}"
    )


def stop(home: Path | None = None) -> str:
    """Stop the persistent engine daemon (best-effort)."""
    requested = home or engine_home()
    home = _pid_owner_home(requested)
    pid = _read_pid(home)
    if pid is None or not _pid_alive(pid):
        _pid_file(home).unlink(missing_ok=True)
        return "not running"
    if home != requested and not _serves_legacy_engine(pid, home):
        return "not running"
    if os.name == "nt":
        subprocess.run(  # noqa: S603
            ["taskkill", "/PID", str(pid), "/T", "/F"],  # noqa: S607
            capture_output=True,
        )
    else:
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            pass
    _pid_file(home).unlink(missing_ok=True)
    return f"stopped (pid {pid})"


def status(home: Path | None = None) -> dict[str, Any]:
    """Report the daemon's health, bound endpoint, pid, and durable venv presence."""
    home = home or engine_home()
    host, port = engine_endpoint()
    observed = health(host, port)
    pid = _read_pid(_pid_owner_home(home, observed))
    try:
        python = engine_venv_python(home)
    except FileNotFoundError:
        python = None
    return {
        "healthy": observed.get("status") != "unreachable",
        "host": host,
        "port": port,
        "pid": pid,
        "pid_alive": bool(pid and _pid_alive(pid)),
        "engine_home": str(home),
        "venv_python": str(python) if python is not None else None,
        "provisioned": python is not None and python.exists(),
        "generation": current_engine_generation(),
        "observed_generation": observed.get("generation"),
        "gpu_deps_installed": observed.get("gpu_deps_installed"),
        "model_loaded": observed.get("model_loaded"),
        "cuda_available": observed.get("cuda_available"),
        "python_executable": observed.get("python_executable"),
        "detail": observed.get("detail"),
    }


def run_foreground() -> int:
    """Exec the engine in the FOREGROUND from the durable venv.

    This is what a platform-native daemon task invokes: it replaces the current
    process (or falls back to a blocking child) with the durable-venv engine so
    the OS task supervises the real engine process.
    """
    try:
        selected = engine_venv_python(None)
        cmd = _engine_command(selected, None)
        py = Path(cmd[0])
        if not py.exists():
            raise FileNotFoundError(
                f"durable engine venv not found at {py}; provision the engine runtime first"
            )
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    host, port = engine_endpoint()
    env = os.environ.copy()
    env["AGENT_INDEX_ENGINE_HOME"] = str(engine_home())
    env["AGENT_INDEX_ENGINE_HOST"] = host
    env["AGENT_INDEX_ENGINE_PORT"] = str(port)
    env["AGENT_INDEX_PORT"] = str(port)
    env.update(windowless_python_env(str(selected)))
    if os.name != "nt":
        os.execve(str(py), cmd, env)  # replace this process; never returns  # noqa: S606
    proc = spawn_instance(
        cmd, instance=DaemonInstanceSpec(
            "agent-index-engine", engine_home(), Path(__file__).resolve(),
        ),
        env=env,
    )
    return int(proc.wait())
