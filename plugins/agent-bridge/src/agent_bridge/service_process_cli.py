"""Installer-managed daemon lifecycle CLI for ``agent-bridge``."""

from __future__ import annotations

from agent_procutil.daemon_instances import DaemonInstanceSpec

import argparse
import datetime
import json
import os
import shutil
import sys
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from subprocess import Popen

    from agent_procutil.daemon_broker import WindowsDaemonProcess
    from zdd.conditional import ConditionalCutover

from ._kill_pid_identity import _kill_pid  # noqa: F401 -- re-exported for __main__/callers


def _core() -> ModuleType:
    from . import __main__ as core

    return core


#: Memoized result of :func:`_powershell_host`'s ``PATH`` resolution.
_powershell_host_cache: str | None = None


def _powershell_host() -> str:
    """Prefer ``pwsh`` (PowerShell 7); fall back to the legacy Windows
    PowerShell 5.1 binary only when ``pwsh`` isn't on ``PATH``.

    Several call sites in this module poll or spawn via a PowerShell host --
    some in a tight retry loop firing dozens of times per operation. A
    hardcoded ``"powershell"`` sends every one of those through the legacy
    5.1 host even on a machine where ``pwsh`` is installed and preferred.

    Memoized so a tight poll loop (e.g. ``_pid_is_agent_bridge`` retried every
    0.1-0.25s) does not repeat a ``shutil.which`` ``PATH`` scan on every tick.
    """
    global _powershell_host_cache
    if _powershell_host_cache is None:
        _powershell_host_cache = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
    return _powershell_host_cache


def _print_reconcile_status() -> None:
    """Surface background-reconcile staleness/observability.

    Background reconcile is unconditional now (no per-project opt-in --
    agent-bridge-unified-zdd-cutover Phase 0: the opt-in existed only because
    a raw reconcile could race a live daemon/session, and the daemon's own
    update path is always-ZDD, so that justification is gone). What remains
    worth surfacing is *staleness*: how long since the last recorded
    reconcile attempt, so an operator never has to reconstruct that from a
    raw log file.

    The status file is written twice per attempt (see bootstrap-check.sh/
    .ps1): once immediately on launch (``at`` only), then overwritten with
    ``completed_at``/``exit_code``/``success`` once the reconcile actually
    finishes. Reporting must distinguish these -- a launch timestamp alone
    would make a failed or still-wedged reconcile look falsely healthy.
    """
    core = _core()
    print("  Background reconcile: enabled (always-on; no per-project opt-in required)")
    status_path = os.path.join(core._INSTALL_DIR, "reconcile-status.json")
    try:
        with open(status_path, encoding="utf-8") as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        print("  Last auto-reconcile: none recorded yet")
        return
    at = st.get("at", "?")
    frm = st.get("from", "?")
    to = st.get("to", "?")
    log = st.get("log", os.path.join(core._INSTALL_DIR, "reconcile.log"))
    completed_at = st.get("completed_at")
    success = st.get("success")
    if completed_at is None:
        # The launch record hasn't been overwritten with completion info yet
        # -- either still running, or the hook/session exited before the
        # background process could report back.
        age_str = _format_reconcile_age(at)
        started = f"{age_str} ({at})" if age_str else at
        print(f"  Last auto-reconcile: started {started}, still in progress or unreported  {frm} -> {to}")
    else:
        age_str = _format_reconcile_age(completed_at)
        finished = f"{age_str} ({completed_at})" if age_str else completed_at
        outcome = "succeeded" if success else "FAILED"
        print(f"  Last auto-reconcile: {outcome} {finished}  {frm} -> {to}")
    print(f"    log: {log}")


def _format_reconcile_age(at: str) -> str | None:
    """Render an ISO-8601 UTC timestamp (``YYYY-MM-DDTHH:MM:SSZ``) as a
    human "N days/hours ago" string, or ``None`` if it can't be parsed."""
    try:
        recorded = datetime.datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc
        )
    except (ValueError, TypeError):
        return None
    delta = datetime.datetime.now(datetime.timezone.utc) - recorded
    total_seconds = delta.total_seconds()
    if total_seconds < 0:
        return "just now"
    days = int(total_seconds // 86400)
    if days >= 1:
        return f"{days} day{'s' if days != 1 else ''} ago"
    hours = int(total_seconds // 3600)
    if hours >= 1:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    minutes = int(total_seconds // 60)
    if minutes >= 1:
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    return "just now"


def _reconcile_service_marker(pid: int, version: str | None) -> None:
    """Point the service-management side files at the post-cutover active daemon."""
    core = _core()
    from .runtime_version import consume_pending_generation_id, write_running_version

    try:
        with open(core._PID_FILE, "w", encoding="utf-8") as fh:
            fh.write(str(pid))
    except OSError:
        pass
    if version:
        # The being-PROMOTED daemon's own boot already staged its real
        # generation_id under its own pid (it must be health-gated, hence
        # already running, before promotion ever reaches here) -- consume
        # that staged entry for this CONFIRMED pid (never an abandoned
        # never-promoted passive's) and pass it straight through so this
        # full-payload rewrite carries it rather than dropping it.
        write_running_version(
            pid=pid, version=version, generation_id=consume_pending_generation_id(pid)
        )


def _pid_on_port(port: int) -> int | None:
    """Best-effort: find the PID listening on *port* (cross-platform)."""
    import subprocess as sp

    if sys.platform == "win32":
        ps = (
            "(Get-NetTCPConnection -LocalPort {0} -State Listen "
            "-ErrorAction SilentlyContinue | Select-Object -First 1)"
            ".OwningProcess".format(port)
        )
        try:
            out = sp.run(
                [_powershell_host(), "-NoProfile", "-Command", ps],
                capture_output=True, text=True, timeout=15,
            )
            val = (out.stdout or "").strip()
            return int(val) if val.isdigit() else None
        except (OSError, sp.TimeoutExpired, ValueError):
            return None
    for cmd in (["ss", "-lptnH", f"sport = :{port}"], ["lsof", "-ti", f"tcp:{port}"]):
        try:
            out = sp.run(cmd, capture_output=True, text=True, timeout=15)
        except (OSError, sp.TimeoutExpired):
            continue
        text = out.stdout or ""
        if cmd[0] == "lsof":
            line = text.strip().splitlines()
            if line and line[0].isdigit():
                return int(line[0])
        else:
            import re

            m = re.search(r"pid=(\d+)", text)
            if m:
                return int(m.group(1))
    return None


# NOTE: identity-bound ``_kill_pid`` and its helpers
# (``_identity_termination_available``, ``_enumerate_descendant_pids_windows``,
# ``_verify_descendant_identity_windows``, ``_kill_pid_tree_windows_if_identity``)
# live in ``_kill_pid_identity.py`` (split out to stay under the module-size
# cap) and are imported below.


def _force_kill_agent_bridge_tree(pid: int) -> None:
    """Force-kill a verified retired daemon and its process group/tree."""
    import signal as _signal

    if sys.platform == "win32":
        _kill_pid(pid)
        return
    from .procgroup import safe_killpg

    if not safe_killpg(pid, _signal.SIGKILL):
        # Known residual PID-reuse window, NOT closed by this function's
        # Windows branch above: unlike `_kill_pid`, this POSIX fallback is
        # a bare, unverified `os.kill` by pid, with no identity-bound
        # recheck immediately beforehand. `zdd.diagnostics
        # .terminate_pid_if_identity` only supports SIGTERM today, not the
        # SIGKILL semantics this force-path needs, so routing through it
        # as-is would change this function's actual behavior, not just its
        # safety -- left open on copilot-extensions#5006 rather than
        # silently claimed closed.
        try:
            os.kill(pid, _signal.SIGKILL)
        except OSError:
            pass


def _ensure_retired_daemon_exited(
    pid: int,
    *,
    graceful_timeout: float = 15.0,
    forced_timeout: float = 10.0,
) -> tuple[bool, bool]:
    """Wait for a retired bridge, then force-reap its verified process tree."""
    import time

    core = _core()
    if pid <= 0 or not core._pid_is_agent_bridge(pid):
        return True, False
    deadline = time.monotonic() + max(0.0, graceful_timeout)
    while time.monotonic() < deadline:
        time.sleep(0.25)
        if not core._pid_is_agent_bridge(pid):
            return True, False

    core._force_kill_agent_bridge_tree(pid)
    deadline = time.monotonic() + max(0.0, forced_timeout)
    while time.monotonic() < deadline:
        time.sleep(0.1)
        if not core._pid_is_agent_bridge(pid):
            return True, True
    return not core._pid_is_agent_bridge(pid), True


def _pid_is_agent_bridge(pid: int, timeout: float = 15.0) -> bool:
    """True if *pid* has a supported Bridge daemon entrypoint command line."""
    if pid <= 0:
        return False
    import subprocess as sp

    from .service_process_identity import bridge_daemon_argv, split_windows_command

    try:
        if sys.platform == "win32":
            out = sp.run(
                [
                    _powershell_host(),
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "(Get-CimInstance Win32_Process -Filter "
                    f"'ProcessId={pid}' -ErrorAction SilentlyContinue).CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
                **_core().no_window_kwargs(),
            )
            return out.returncode == 0 and bool((out.stdout or "").strip()) and bridge_daemon_argv(
                split_windows_command((out.stdout or "").strip()),
            )
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                return bridge_daemon_argv(
                    [os.fsdecode(argument) for argument in fh.read().rstrip(b"\0").split(b"\0")],
                )
        except OSError:
            import psutil

            try:
                return bridge_daemon_argv(psutil.Process(pid).cmdline())
            except psutil.Error:
                return False
    except (OSError, sp.TimeoutExpired, ValueError):
        return False


def _reap_abandoned_passive(
    config_dir_path: str | os.PathLike[str], record: dict[str, Any] | None,
) -> dict[str, Any]:
    """Retire a passive daemon stranded by an abandoned cutover."""
    core = _core()
    try:
        from zdd import routing
        from zdd.breadcrumb import reap_abandoned_passive

        table = routing.read_table(config_dir_path) or {}
        active = table.get("active") if isinstance(table, dict) else None
        active_pid = active.get("pid") if isinstance(active, dict) else None

        def _terminate(pid: int) -> bool:
            from zdd.diagnostics import terminate_pid_if_identity

            result = terminate_pid_if_identity(
                pid, (record or {}).get("new_process_start_time"), exit_timeout=5.0,
            )
            return all(
                result.get(key) is True for key in ("killed", "identity_verified", "exit_confirmed")
            )

        return reap_abandoned_passive(
            config_dir_path,
            pid_alive=core._pid_is_agent_bridge,
            terminate=_terminate,
            active_pid=int(active_pid) if active_pid else None,
            record=record,
        )
    except Exception as exc:
        import logging

        reason = f"native passive recovery unavailable ({type(exc).__name__}); reap refused"
        logging.getLogger("zdd").error(reason)
        return {"reaped": False, "refused": True, "reason": reason, "pid": None}


def _pid_from_lock(port: int) -> int | None:
    """Holder pid of the singleton lock, if it is a live agent-bridge daemon."""
    core = _core()
    from pathlib import Path

    from .singleton import _read_holder_pid

    lock_path = Path(core._INSTALL_DIR) / f"agent-bridge.{port}.lock"
    pid = _read_holder_pid(lock_path)
    if pid and pid != os.getpid() and core._pid_is_agent_bridge(pid):
        return pid
    return None


def _systemd_available() -> bool:
    unit = os.path.expanduser(f"~/.config/systemd/user/{_core()._SYSTEMD_UNIT}")
    return (
        sys.platform != "win32"
        and shutil.which("systemctl") is not None
        and os.path.exists(unit)
    )


def _win_task_exists() -> bool:
    """True when the ``Agent Bridge`` scheduled task is registered."""
    import subprocess as sp

    try:
        out = sp.run(
            ["schtasks", "/Query", "/TN", _core()._WIN_TASK_NAME],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, sp.TimeoutExpired):
        return False
    if out.returncode == 0:
        return True
    blob = f"{out.stdout or ''}\n{out.stderr or ''}".casefold()
    return "access is denied" in blob


def _daemon_launch_argv() -> list[str]:
    """Argv that starts the foreground daemon without the Windows ``.cmd`` shim."""
    import agent_procutil
    from .execution_identity import source_repository
    python_cache_args = getattr(agent_procutil, "python_cache_policy_args", lambda *a, **k: ["-B"])

    core = _core()
    source = source_repository(Path.cwd())
    source_args = ["--source-worktree", str(source)] if source is not None else []
    if sys.executable:
        return [
            sys.executable, *python_cache_args(os.path.abspath(core._INSTALL_DIR)),
            "-m", "agent_bridge", "start", *source_args,
        ]
    venv = os.path.join(core._INSTALL_DIR, "venv")
    py = (
        os.path.join(venv, "Scripts", "python.exe")
        if sys.platform == "win32"
        else os.path.join(venv, "bin", "python")
    )
    if os.path.isfile(py):
        return [
            py, *python_cache_args(os.path.abspath(core._INSTALL_DIR), runtime=py),
            "-m", "agent_bridge", "start", *source_args,
        ]
    exe = shutil.which("agent-bridge")  # marketplace-isolation: allow legacy-compatibility
    if exe:
        return [exe, "start"]
    return ["agent-bridge", "start"]


def _daemon_root_env() -> dict[str, str]:
    """Anchor caller-relative install/config root overrides for the child.

    The daemon runs from its install root, not the caller's cwd, so a relative
    override in the environment would otherwise resolve against the wrong
    directory in the child.
    """
    from .install_paths import CONFIG_DIR_ENV, INSTALL_DIR_ENV

    return {
        name: os.path.abspath(os.path.expanduser(os.environ[name]))
        for name in (INSTALL_DIR_ENV, CONFIG_DIR_ENV)
        if os.environ.get(name)
    }


def _launch_bridge_daemon(
    argv: list[str], *, display: str, contained_last_resort: bool,
) -> Popen[bytes] | WindowsDaemonProcess:
    """Start a bridge daemon through ``spawn_daemon``; return its process handle.

    The daemon breaks away from the caller's Job and runs from the install root
    with ``agent-bridge.log`` and a separate ``agent-bridge-err.log``. Canonical
    native admission verifies escape from tracked caller cleanup Jobs. Persistent
    Bridge callers disable ``contained_last_resort``: a settled refusal must not
    become a caller-owned daemon that dies when the launcher exits.
    """
    core = _core()
    root = os.path.abspath(core._INSTALL_DIR)
    os.makedirs(root, exist_ok=True)
    environment = _daemon_root_env()
    if (
        argv and os.name == "nt" and os.path.isabs(argv[0])
        and os.path.basename(argv[0]).lower() in ("python.exe", "pythonw.exe")
    ):
        from agent_procutil import direct_python

        python, extra_env = direct_python(argv[0])
        argv = [python, *argv[1:]]
        environment.update(extra_env)
    launch = {
        "cwd": root,
        "log_path": os.path.join(root, "agent-bridge.log"),
        "stderr_log_path": os.path.join(root, "agent-bridge-err.log"),
        "env_overrides": environment,
        "console_children": True,
    }
    return cast("Popen[bytes] | WindowsDaemonProcess", core.spawn_daemon(
        argv, display=display, contained_fallback=contained_last_resort,
        instance=DaemonInstanceSpec("agent-bridge", Path(root), Path(__file__).resolve()),
        **launch,
    ))


def _spawn_detached_argv(argv: list[str]) -> Popen[bytes] | WindowsDaemonProcess:
    """Spawn ``argv`` as a detached, job-surviving bridge process; return its handle.

    Never the caller's ambient cwd: this is a long-lived supervised daemon that
    may outlive whatever checkout the caller ran from, so it is rooted at the
    durable install dir where its logs also live.
    """
    return _launch_bridge_daemon(
        argv, display="agent-bridge service", contained_last_resort=False
    )


def _spawn_detached_daemon() -> Popen[bytes] | WindowsDaemonProcess:
    """Spawn ``agent-bridge start`` through the job-surviving launch path."""
    return _spawn_detached_argv(_daemon_launch_argv())


def _spawn_watchdog_replacement(
    *,
    delay: float = 1.0,
    start_args: list[str] | None = None,
    active_port: int | None = None,
) -> None:
    """Schedule a fresh daemon after the wedged Windows process releases its lock."""
    if os.name == "nt":
        from .service_process_identity import WINDOWS_WATCHDOG_START_CODE

        # Windows CRT exec creates a new PID, invalidating the helper's admission.
        code = WINDOWS_WATCHDOG_START_CODE
    else:
        code = (
            "import os,sys,time;"
            "time.sleep(float(sys.argv[1]));"
            "os.execv(sys.executable,[sys.executable,'-m','agent_bridge',*sys.argv[2:]])"
        )
    arguments = iter(sys.argv[1:] if start_args is None else start_args)
    original_args = []
    for argument in arguments:
        if argument == "--serving-launch-id":
            next(arguments)
        elif not argument.startswith("--serving-launch-id="):
            original_args.append(argument)
    if "--passive" in original_args and active_port is not None:
        try:
            port_index = original_args.index("--port") + 1
            serving_port = int(original_args[port_index])
        except (ValueError, IndexError):
            serving_port = None
        if serving_port == active_port:
            original_args.remove("--passive")
    argv = [sys.executable, "-c", code, str(delay), *original_args]
    _core()._spawn_detached_argv(argv)


def _watchdog_dead(reason: str, *, active_port: int | None = None) -> bool:
    """Restart the Windows frontend promptly, then hard-exit the wedged one.

    When no durable replacement can be scheduled (for example a WMI launch
    timing out on a loaded host), exiting would leave no Bridge at all, while
    this process may merely be slow. Keep it alive and return False so the
    watchdog keeps supervising and retries the handoff after a longer wait.
    """
    from .watchdog import _force_exit, _record_event

    _record_event("replacement-requested", reason)
    try:
        _core()._spawn_watchdog_replacement(active_port=active_port)
    except Exception as exc:
        _record_event("replacement-failed", f"{type(exc).__name__}; continuing to serve")
        return False
    _record_event("replacement-scheduled", reason)
    _force_exit(reason)
    return True


def _acquire_ensure_lock() -> int | None:
    """Best-effort single-flight lock so concurrent CLI invocations don't each boot."""
    import time

    core = _core()
    try:
        fd = os.open(core._ENSURE_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        return fd
    except FileExistsError:
        try:
            age = time.time() - os.path.getmtime(core._ENSURE_LOCK)
        except OSError:
            age = core._ENSURE_BACKOFF_S + 1
        if age > core._ENSURE_BACKOFF_S:
            try:
                os.unlink(core._ENSURE_LOCK)
            except OSError:
                return None
            return _acquire_ensure_lock()
        return None
    except OSError:
        return None


def _release_ensure_lock(fd: int) -> None:
    core = _core()
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        os.unlink(core._ENSURE_LOCK)
    except OSError:
        pass


def _wait_for_ensure_owner() -> bool:
    """Follow a concurrent ensure from process appearance through liveness."""
    from .client_read_budget import pause, remaining

    core = _core()
    for _ in range(int(core._ENSURE_BACKOFF_S)):
        remaining()
        if core._service_is_running():
            return True
        if core._service_process_is_live():
            return cast(bool, core._wait_for_service_start())
        if not os.path.exists(core._ENSURE_LOCK):
            return cast(bool, core._wait_for_service_start())
        pause(1.0)
    return cast(bool, core._service_is_running())


#: Waits (seconds) before re-probing a forwarded bridge that did not answer.
_FORWARD_RETRY_DELAYS_S = (1.0, 2.0, 4.0)


def _await_forwarded_bridge(core: ModuleType) -> bool:
    """Re-probe a forwarded bridge with backoff; never start a daemon over it."""
    from .client_read_budget import pause, remaining

    for delay in _FORWARD_RETRY_DELAYS_S:
        remaining()
        pause(delay)
        if core._service_is_running():
            return True
    print(
        "[WARN] agent-bridge: the forwarded bridge in active.json is not "
        "answering; not starting a local daemon over it (that would take the "
        "route over from the host).",
        file=sys.stderr,
    )
    return False


_REAP_LOCK_TIMEOUT_S = 5.0


def _reap_stale_active_route(core: ModuleType) -> bool:
    """Reap an advertised-but-dead active route before spawning a replacement.

    Bounds routing-lock acquisition by the active command deadline, preserves
    deadline expiry, and undrains a promoted ``previous`` daemon before
    reporting recovery. Best-effort for non-deadline failures; never raises
    ordinary IO/routing errors.
    """
    import time
    from .client_read_budget import ReadDeadlineExpired, remaining

    left = remaining()
    budget = min(_REAP_LOCK_TIMEOUT_S, left) if left is not None else _REAP_LOCK_TIMEOUT_S
    lock_deadline = time.monotonic() + max(0.0, budget)
    try:
        from zdd import routing

        healing = routing.reap_stale_active(
            core._INSTALL_DIR,
            service="agent-bridge",
            lock_deadline=lock_deadline,
        )
    except ReadDeadlineExpired:
        raise
    except Exception:
        remaining()
        return False
    remaining()
    promoted = healing.get("promoted_port")
    if not isinstance(promoted, int) or isinstance(promoted, bool) or promoted <= 0:
        return False
    health = core._service_health_on_port(promoted)
    if health is None:
        return False
    if health.get("draining") is True:
        if not core._undrain_service_at(promoted):
            return False
        health = core._service_health_on_port(promoted)
        if health is None or health.get("draining") is True:
            return False
    return bool(core._service_is_running())


def _ensure_daemon() -> bool:
    """Boot the daemon if it is down, so a daemon-touching command self-heals."""
    import time
    from .client_read_budget import pause, remaining

    core = _core()
    remaining()
    if os.environ.get("AGENT_BRIDGE_NO_ENSURE") == "1":
        return cast(bool, core._service_is_running())
    if core._service_is_running():
        return True
    if core._active_endpoint_is_forward():
        return _await_forwarded_bridge(core)
    if core._reconcile_live_dynamic_daemon():
        return True
    if _reap_stale_active_route(core):
        return True
    if core._service_process_is_live() and core._wait_for_service_start():
        return True

    now = time.time()
    try:
        last_attempt = os.path.getmtime(core._ENSURE_MARKER)
    except OSError:
        last_attempt = 0.0
    if now - last_attempt < core._ENSURE_BACKOFF_S:
        if core._service_process_is_live():
            return cast(bool, core._wait_for_service_start())
        if os.path.exists(core._ENSURE_LOCK):
            return cast(bool, core._wait_for_ensure_owner())
        return cast(bool, core._service_is_running())

    fd = core._acquire_ensure_lock()
    if fd is None:
        return cast(bool, core._wait_for_ensure_owner())
    lock_held = True
    try:
        remaining()
        if core._service_is_running():
            return True
        if core._active_endpoint_is_forward():
            core._release_ensure_lock(fd)
            lock_held = False
            return _await_forwarded_bridge(core)
        if core._service_process_is_live():
            core._release_ensure_lock(fd)
            lock_held = False
            return cast(bool, core._wait_for_service_start())
        try:
            with open(core._ENSURE_MARKER, "w") as fh:
                fh.write(str(now))
        except OSError:
            pass
        if core._active_endpoint_is_forward():
            core._release_ensure_lock(fd)
            lock_held = False
            return _await_forwarded_bridge(core)
        core._spawn_detached_daemon()
        for _ in range(20):
            pause(1.0)
            if core._service_is_running():
                return True
        return False
    finally:
        if lock_held:
            core._release_ensure_lock(fd)


def _record_started_pid(handle: Popen[bytes] | WindowsDaemonProcess | None) -> None:
    """Record the actual daemon's pid for direct and brokered starts alike."""
    if handle is None:
        return
    try:
        with open(_core()._PID_FILE, "w", encoding="utf-8") as fh:
            fh.write(str(handle.pid))
    except OSError:
        pass


def _service_start(direct: bool = False) -> None:
    """Start the daemon, through the platform service manager when one is registered.

    ``direct`` skips systemd and the scheduled task -- for an installer that has
    already tried them -- and starts the daemon through the strict job-surviving
    ``spawn_daemon`` launch (never inside the caller's Job); it exits non-zero
    when that launch is impossible or the daemon does not become healthy.
    """
    import subprocess as sp

    core = _core()
    if core._service_is_running():
        print(f"[OK] agent-bridge already running (port {core._service_port()})")
        return
    if core._active_endpoint_is_forward():
        print(
            "[SKIP] agent-bridge: this machine reaches a host bridge through a "
            "forward (active.json) that is not answering; not starting a local "
            "daemon over it",
        )
        if direct:
            sys.exit(1)
        return
    if core._reconcile_live_dynamic_daemon():
        print(f"[OK] agent-bridge recovered dynamic route (port {core._service_port()})")
        return
    if _reap_stale_active_route(core):
        print(f"[OK] agent-bridge recovered live route (port {core._service_port()})")
        return

    platform_manager: str | None = None
    if direct:
        from agent_procutil import DaemonSpawnError

        # Strict: a daemon started inside the caller's Job would die with it,
        # so when breakaway and the WMI broker both fail this start fails.
        try:
            handle = core._launch_bridge_daemon(
                core._daemon_launch_argv(),
                display="agent-bridge service",
                contained_last_resort=False,
            )
        except DaemonSpawnError as exc:
            print(f"[FAIL] agent-bridge: {exc}", file=sys.stderr)
            sys.exit(1)
        _record_started_pid(handle)
    elif core._systemd_available():
        sp.run(["systemctl", "--user", "start", core._SYSTEMD_UNIT])
        platform_manager = "systemd"
    elif sys.platform == "win32" and core._win_task_exists():
        sp.run(["schtasks", "/Run", "/TN", core._WIN_TASK_NAME], capture_output=True, text=True)
        platform_manager = "win_task"
    else:
        core._spawn_detached_daemon()

    def _wait_start(*, mgr: str | None = None) -> bool:
        import inspect

        wait_fn = core._wait_for_service_start
        if mgr is not None:
            try:
                if "platform_manager" in inspect.signature(wait_fn).parameters:
                    return cast(bool, wait_fn(platform_manager=mgr))
            except (TypeError, ValueError):
                pass
        return cast(bool, wait_fn())

    if _wait_start(mgr=platform_manager):
        print(f"[OK] agent-bridge started (port {core._service_port()})")
        return

    if platform_manager is not None:
        from .service_process_state import _ensure_lock_is_fresh, _win_task_is_running

        if core._service_is_running() or core._reconcile_live_dynamic_daemon():
            print(f"[OK] agent-bridge started (port {core._service_port()})")
            return
        in_progress = (
            core._service_process_is_live()
            or _ensure_lock_is_fresh()
            or (platform_manager == "win_task" and _win_task_is_running())
        )
        if in_progress:
            if _wait_start(mgr=platform_manager):
                print(f"[OK] agent-bridge started (port {core._service_port()})")
                return
        else:
            core._spawn_detached_daemon()
            if _wait_start():
                print(f"[OK] agent-bridge started (port {core._service_port()})")
                return

    print(
        "[WARN] agent-bridge start issued but health check did not pass yet "
        "-- check ~/"
        ".agent-bridge/"  # marketplace-isolation: allow deployed-runtime-diagnostics
        "agent-bridge-err.log",
        file=sys.stderr,
    )
    if direct:
        sys.exit(1)


def _service_stop() -> None:
    import subprocess as sp
    import time

    core = _core()
    stopped_any = False

    if core._systemd_available():
        sp.run(["systemctl", "--user", "stop", core._SYSTEMD_UNIT])
        stopped_any = True
    elif sys.platform == "win32" and core._win_task_exists():
        sp.run(["schtasks", "/End", "/TN", core._WIN_TASK_NAME], capture_output=True, text=True)
        stopped_any = True

    port = core._service_port()
    # A local daemon on its configured port (no pid file) may outlive a route
    # rewritten to a forward -- even onto that same port, where it then blocks
    # the forward's bind. Its lock holder is still a victim: the ssh process
    # carrying a forward never holds this lock, and `_pid_from_lock` only
    # returns a live agent-bridge holder.
    cfg_port = core._configured_port()
    fixed_ports = {0, cfg_port} if cfg_port and cfg_port > 0 else {0}
    victims = {core._read_pid_file(), *(core._pid_from_lock(p) for p in fixed_ports)}
    if not core._active_endpoint_is_forward() and port and port > 0:
        # A forwarded port is held by the ssh session carrying the forward.
        victims |= {core._pid_from_lock(port)}
        port_pid = core._pid_on_port(port)
        if port_pid and core._pid_is_agent_bridge(port_pid):
            victims.add(port_pid)
    victims.discard(None)
    for victim in victims:
        # Identity-verify at the point of termination, not only afterward
        # (afterward only confirms no agent-bridge process remains -- it
        # never proves THIS victim pid was one before it was signaled). A
        # stale pid-file/port/lock entry whose pid has since been reused by
        # an unrelated process must never be killed.
        #
        # `_pid_is_agent_bridge` checks the daemon entrypoint, and `_kill_pid`
        # itself now closes the remaining window to its own signal: it
        # re-verifies identity through an OS-object-bound termination
        # (`zdd.diagnostics.terminate_pid_if_identity`) using a start-time
        # token captured immediately before the kill, falling back to a
        # bare signal only where that primitive is unavailable on this
        # platform (never on an actual identity mismatch). Closes
        # copilot-extensions#5006 for this call site.
        if not core._pid_is_agent_bridge(victim):
            continue
        core._kill_pid(victim)
        stopped_any = True
    if victims:
        try:
            os.remove(core._PID_FILE)
        except OSError:
            pass

    if not stopped_any:
        print("[SKIP] agent-bridge does not appear to be running")
        return

    for _ in range(10):
        forwarded = core._active_endpoint_is_forward()
        lock_ports = fixed_ports if forwarded else {core._service_port(), *fixed_ports}
        locks = {core._pid_from_lock(port) for port in lock_ports}
        locks.discard(None)
        live_victims = {victim for victim in victims if core._pid_is_agent_bridge(victim)}
        local_service_down = forwarded or not core._service_is_running()
        if local_service_down and not locks and not live_victims:
            print("[OK] agent-bridge stopped")
            return
        time.sleep(1)
    print("[WARN] agent-bridge stop issued but still responding", file=sys.stderr)


def _cmd_service(
    args: argparse.Namespace, *, conditional: ConditionalCutover | None = None,
    routing_dir: Path | None = None,
) -> None:
    core = _core()
    action = getattr(args, "service_action", None)
    if conditional is not None and action != "restart":
        raise ValueError("conditional service operation only supports restart")
    if action == "start":
        if getattr(args, "direct", False):
            core._service_start(direct=True)
        else:
            core._service_start()
    elif action == "stop":
        core._service_stop()
    elif action == "restart":
        # `restart` is not a distinct behavior: it is the same always-ZDD
        # cutover `deploy` performs (spawn passive -> health-gate -> flip ->
        # drain -> retire). A raw stop-then-start bypasses the health gate
        # and coordinated handoff -- see
        # efforts/active/agent-bridge-unified-zdd-cutover Phase 1.
        from . import venue_cli

        if conditional is None:
            venue_cli._cmd_deploy(args)
        else:
            venue_cli._cmd_deploy(args, conditional=conditional, routing_dir=routing_dir)
    elif action == "status":
        status_args = argparse.Namespace(**vars(args), _service_status_probe=True)
        core._cmd_status(status_args)
        pid = core._service_pid()
        if pid:
            print(f"  PID:  {pid}")
        port = core._service_port()
        if port and port > 0:
            print(f"  Port: {port}")
        else:
            print("  Port: none (no live dynamic endpoint in active.json)")
        core._print_reconcile_status()
    else:
        print("Usage: agent-bridge service {start|stop|restart|status}", file=sys.stderr)
        sys.exit(1)


def register_service_control_commands(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    service_p = sub.add_parser(
        "service",
        help="Control the agent-bridge daemon (start/stop/restart/status)",
    )
    service_sub = service_p.add_subparsers(dest="service_action")
    for _act, _help in (
        ("start", "Start the agent-bridge daemon"),
        (
            "restart",
            "Zero-downtime cutover to a fresh daemon generation (same behavior as `deploy`)",
        ),
        ("stop", "Stop the agent-bridge daemon"),
        ("status", "Show daemon status, port, and PID"),
    ):
        action_p = service_sub.add_parser(_act, help=_help)
        if _act == "start":
            action_p.add_argument(
                "--direct",
                action="store_true",
                help=(
                    "Skip systemd/the scheduled task and start the daemon through the "
                    "job-surviving detached launch (for installers that already tried "
                    "them); exits non-zero if it does not become healthy"
                ),
            )
        if _act == "restart":
            # Same flags as `venue deploy` -- `restart` calls _cmd_deploy
            # directly, via the shared registration helper so the two never
            # drift apart. `--recover` is excluded: it's a deploy-only
            # maintenance mode that exits without restarting anything, which
            # would make `service restart --recover` silently no-op.
            from . import venue_cli

            venue_cli.add_deploy_cutover_flags(action_p, include_recover=False)
    service_p.set_defaults(func=_cmd_service)
